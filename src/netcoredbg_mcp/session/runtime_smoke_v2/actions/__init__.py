from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from ....ui.hover import HOVER_SUCCESS_FIELDS, validate_hover_evidence, validate_hover_timeout
from ...runtime_smoke_correlation import (
    action_sample_provenance,
    advance_receipt_sequence,
    attach_sample_correlation,
    mark_action_boundary,
    parse_receipt_correlation,
    receipt_baseline,
    record_receipt_baseline,
    redacted_correlation_label,
)
from ..blocked import build_blocked
from ..timing import sleep_ms
from .ui_drag import handle_ui_drag
from .ui_key_sequence import handle_ui_key_sequence
from .ui_text_input import handle_ui_text_type_replace_selection

ActionHandler = Callable[[dict[str, Any], "ActionContext"], Awaitable[dict[str, Any]]]
_INTEGER_TEXT = re.compile(r"-?\d+")

_ACTION_REGISTRY: dict[str, ActionHandler] = {}

InputClassification = Literal[
    "REQUIRES_GLOBAL_INPUT",
    "BACKGROUND_SAFE",
    "APP_DISPATCH_SAFE",
    "UNSUPPORTED_BY_PROVIDER",
]

_INPUT_CLASSIFICATION_REQUIRES_GLOBAL: InputClassification = "REQUIRES_GLOBAL_INPUT"
_INPUT_CLASSIFICATION_BACKGROUND_SAFE: InputClassification = "BACKGROUND_SAFE"
_INPUT_CLASSIFICATION_APP_DISPATCH_SAFE: InputClassification = "APP_DISPATCH_SAFE"
_INPUT_CLASSIFICATION_UNSUPPORTED: InputClassification = "UNSUPPORTED_BY_PROVIDER"
_GLOBAL_INPUT_CAPABILITY = "global keyboard/mouse/foreground"

_REQUIRES_GLOBAL_INPUT_ACTION_KINDS = frozenset(
    {
        "ui.click_verified",
        "ui.double_click_verified",
        "ui.drag",
        "ui.hover",
        "ui.grid.click_row",
        "ui.grid.double_click_row",
        "ui.grid.right_click_row",
        "ui.key_sequence",
        "ui.right_click_verified",
        "ui.text.type_replace_selection",
    }
)
_BACKGROUND_SAFE_ACTION_KINDS = frozenset(
    {
        "noop",
        "ui.noop",
        "wait",
        "ui.grid.assert_range",
        "ui.grid.ensure_visible",
        "ui.grid.get_state",
        "ui.grid.select",
        "ui.grid.select_row",
    }
)
_APP_DISPATCH_SAFE_ACTION_KINDS = frozenset({"ui.click", "ui.invoke"})

# Receipt polling must leave room for the transition's post-action probes: an
# action that consumed the whole budget to claim a receipt would make the very
# probes that verify it time out.
RECEIPT_TIME_RESERVE_SECONDS = 0.25


@dataclass(frozen=True)
class ActionContext:
    service_adapters: dict[str, Callable[..., Any]]
    clock: Callable[[], float]
    session: Any | None = None
    diagnostic_launch: dict[str, Any] | None = None
    case_id: str | None = None
    input_policy: dict[str, Any] | None = None
    run_confidence: dict[str, Any] | None = None
    transition_index: int | None = None
    app_diagnostics_progress_notifier: Callable[[dict[str, Any]], Any] | None = None
    run_id: str | None = None
    transition_id: str | None = None
    action_id: str | None = None
    action_kind: str | None = None
    correlation_state: dict[str, Any] | None = None
    correlation_enabled: bool = False

    async def call_adapter(self, name: str, **kwargs: Any) -> dict[str, Any]:
        adapter = self.service_adapters.get(name)
        if adapter is None:
            blocked = build_blocked(
                reason="service adapter not available",
                requested={"adapter": name},
                accepted={"adapter_names": sorted(self.service_adapters)},
                next_step="Connect a service adapter that exposes the requested route.",
            )
            return {"status": "BLOCKED", **blocked}
        result = adapter(**kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result if isinstance(result, dict) else {"status": "PASS", "value": result}

    def elapsed_ms(self, started: float) -> int:
        return int(max(0.0, self.clock() - started) * 1000)

    async def publish_app_diagnostics_progress(self, entry: dict[str, Any]) -> None:
        notifier = self.app_diagnostics_progress_notifier
        if notifier is None:
            return
        try:
            result = notifier(entry)
            if inspect.isawaitable(result):
                await result
        except Exception:
            pass


def register_action(kind: str, handler: ActionHandler) -> None:
    if not kind:
        raise ValueError("action kind is required")
    _ACTION_REGISTRY[kind] = handler


def accepted_action_kinds() -> list[str]:
    return sorted(_ACTION_REGISTRY)


async def dispatch_action(
    action: dict[str, Any],
    context: ActionContext,
    *,
    receipt_deadline: float | None = None,
) -> dict[str, Any]:
    kind = str(action.get("kind") or "")
    handler = _ACTION_REGISTRY.get(kind)
    if handler is None:
        blocked = build_blocked(
            reason="unsupported action kind",
            requested={"kind": kind},
            accepted={"action_kinds": accepted_action_kinds()},
            next_step="Use one of the accepted action kinds.",
        )
        return await _attach_action_correlation(
            {"status": "BLOCKED", **blocked},
            action,
            context,
        )
    input_policy = _effective_input_policy(action, context)
    input_classification = _input_classification_for_action(action)
    # UNSUPPORTED_BY_PROVIDER reaches this branch only for registered but
    # unclassified kinds; unknown kinds return at the registry guard above.
    if _no_global_input_enabled(input_policy) and input_classification in {
        _INPUT_CLASSIFICATION_REQUIRES_GLOBAL,
        _INPUT_CLASSIFICATION_UNSUPPORTED,
    }:
        blocked_result = _no_global_input_blocked_action(
            action,
            input_policy=input_policy,
            input_classification=input_classification,
        )
        return _attach_input_policy_evidence(
            await _attach_action_correlation(blocked_result, action, context),
            input_policy=input_policy,
            input_classification=input_classification,
        )
    if not getattr(context, "correlation_enabled", False):
        result = await handler(action, context)
        return _attach_input_policy_evidence(
            result,
            input_policy=input_policy,
            input_classification=input_classification,
        )
    # Pre-action baseline first, so a receipt left over from an earlier run can
    # never certify this action.
    budget = _receipt_time_budget(context, receipt_deadline)
    baseline_evidence: dict[str, Any] = {}
    if budget is None or budget > 0:
        baseline_observed = await _capture_receipt_baseline(action, context, budget_seconds=budget)
        if not baseline_observed:
            baseline_evidence["baseline"] = "unobserved"
    else:
        baseline_evidence["baseline"] = "deferred"
    mark_action_boundary(context)
    result = await handler(action, context)
    # The handler already ran: its result is recorded even if no receipt can be
    # read inside what is left of the transition.
    budget = _receipt_time_budget(context, receipt_deadline)
    if budget is None or budget > 0:
        receipt = await _observe_handler_receipt(
            action,
            context,
            budget_seconds=budget,
        )
    else:
        receipt = {"raw_correlation": None, "evidence": {"receipt": "timed_out"}}
    receipt_evidence = dict(receipt.get("evidence") or {})
    receipt_evidence.update(baseline_evidence)
    return _attach_input_policy_evidence(
        await _attach_action_correlation(
            result,
            action,
            context,
            raw_correlation=receipt.get("raw_correlation"),
            receipt_evidence=receipt_evidence,
        ),
        input_policy=input_policy,
        input_classification=input_classification,
    )


def _receipt_time_budget(
    context: ActionContext,
    receipt_deadline: float | None,
) -> float | None:
    """Return seconds available for receipt work, reserving probe time.

    ``None`` means "no outer deadline": the receipt's own timeout applies.
    """
    if receipt_deadline is None:
        return None
    return max(0.0, receipt_deadline - context.clock() - RECEIPT_TIME_RESERVE_SECONDS)


def action_id_fallback(action: Mapping[str, Any]) -> str | None:
    """Return the id an action and its probes must agree on.

    A plan action without ``id`` still needs a stable label for correlation: the
    action sample, the probe provenance and the trace sample must all use the
    same string or the samples look like different actions.
    """
    return str(action.get("id") or action.get("kind") or "") or None


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


async def _read_receipt(
    context: ActionContext,
    selector: dict[str, Any],
    *,
    timeout_ms: int | None = None,
) -> dict[str, Any]:
    """One bounded read of the receipt control.

    Returns ``observed=False`` when the read itself failed. The production
    ``ui.text.read`` adapter reports transport errors and selector misses as
    ``BLOCKED``/``FAIL``, and those must not be mistaken for "the application has
    no receipt yet": a failed baseline would let any pre-existing receipt certify
    the action once the UI recovers.
    """
    read = context.call_adapter("ui.text.read", selector=selector)
    if timeout_ms is not None and timeout_ms > 0:
        try:
            result = await asyncio.wait_for(read, timeout=timeout_ms / 1000)
        except asyncio.TimeoutError:
            return {
                "observed": False, "raw_correlation": None,
                "evidence": {"receipt": "unreadable"},
            }
    else:
        result = await read
    status = str(result.get("status") or "PASS").upper()
    if status in {"FAIL", "BLOCKED", "IMPASSE"}:
        return {"observed": False, "raw_correlation": None, "evidence": {"receipt": "unreadable"}}
    text = result.get("text")
    if not isinstance(text, str):
        return {"observed": False, "raw_correlation": None, "evidence": {"receipt": "unreadable"}}
    raw_correlation, evidence = parse_receipt_correlation(text)
    return {
        "observed": True,
        "text": text,
        "raw_correlation": raw_correlation,
        "evidence": evidence,
    }


def _receipt_settings(spec: dict[str, Any]) -> tuple[dict[str, Any], str, float, int]:
    raw_selector = spec.get("selector")
    selector = dict(raw_selector) if isinstance(raw_selector, Mapping) else {}
    selector_key = json.dumps(selector, sort_keys=True)
    timeout_seconds = (_int_or_none(spec.get("timeout_ms")) or 0) / 1000
    poll_ms = max(0, _int_or_none(spec.get("poll_interval_ms")) or 0)
    return selector, selector_key, timeout_seconds, poll_ms


def _receipt_spec(action: dict[str, Any]) -> dict[str, Any] | None:
    receipt = action.get("receipt")
    return dict(receipt) if isinstance(receipt, Mapping) else None


async def _capture_receipt_baseline(
    action: dict[str, Any],
    context: ActionContext,
    *,
    budget_seconds: float | None,
) -> bool:
    """Observe the pre-action receipt sequence before the handler can run.

    The baseline is taken from the application itself, including on the first
    action of a run. An empty successful read records "no receipt yet", which is
    a real observation; a failed read records "unobserved" so nothing can be
    certified from a later read. Returns whether the baseline was observed.
    """
    spec = _receipt_spec(action)
    if spec is None:
        return False
    selector, selector_key, timeout_seconds, _ = _receipt_settings(spec)
    read = await _read_receipt(
        context, selector, timeout_ms=_receipt_read_timeout_ms(timeout_seconds, budget_seconds)
    )
    raw_correlation = read.get("raw_correlation")
    sequence = (
        _int_or_none(read["evidence"].get("sequence"))
        if raw_correlation is not None
        else None
    )
    observed = bool(read.get("observed")) and (sequence is not None or not read["text"].strip())
    record_receipt_baseline(context.correlation_state, selector_key, sequence, observed=observed)
    return observed


async def _observe_handler_receipt(
    action: dict[str, Any],
    context: ActionContext,
    *,
    budget_seconds: float | None = None,
) -> dict[str, Any]:
    """Read the controlled handler's receipt text for this action.

    The receipt must strictly advance past the pre-action baseline captured for
    the same selector. Each read is bounded by the receipt timeout, the whole
    wait is bounded by that timeout and by whatever is left of the transition,
    and a stale read keeps polling: an asynchronous UI invocation can publish the
    fresh receipt after the handler returns.
    """
    spec = _receipt_spec(action)
    if spec is None:
        return {}
    selector, selector_key, timeout_seconds, poll_ms = _receipt_settings(spec)
    cap = timeout_seconds if budget_seconds is None else min(timeout_seconds, budget_seconds)
    deadline = context.clock() + max(0.0, cap)
    baseline_observed, baseline_sequence = receipt_baseline(
        context.correlation_state, selector_key
    )
    evidence: dict[str, Any] = {"receipt": "unreadable"}
    raw_correlation: dict[str, Any] | None = None
    if not baseline_observed:
        evidence["receipt"] = "no_baseline"
        return {"raw_correlation": None, "evidence": evidence}
    first_attempt = True
    while True:
        remaining = deadline - context.clock()
        if remaining <= 0 and (timeout_seconds > 0 or not first_attempt):
            evidence["timed_out"] = True
            break
        first_attempt = False
        read = await _read_receipt(
            context, selector,
            timeout_ms=_receipt_read_timeout_ms(remaining, budget_seconds),
        )
        raw_correlation = read.get("raw_correlation")
        evidence = read["evidence"]
        sequence = _int_or_none(evidence.get("sequence"))
        if raw_correlation is not None and sequence is not None:
            if sequence > (baseline_sequence or 0):
                previous = advance_receipt_sequence(
                    context.correlation_state, selector_key, sequence
                )
                if previous is None or sequence > previous:
                    break
            evidence["receipt"] = "stale_sequence"
        raw_correlation = None
        remaining = deadline - context.clock()
        if remaining <= 0:
            if timeout_seconds > 0:
                evidence["timed_out"] = True
            break
        await sleep_ms(context.clock, min(max(1, poll_ms), max(1, int(remaining * 1000))))
    if raw_correlation is not None:
        evidence["observable"] = True
        evidence["baseline_sequence"] = baseline_sequence
    return {"raw_correlation": raw_correlation, "evidence": evidence}


def _receipt_read_timeout_ms(seconds: float, budget_seconds: float | None) -> int | None:
    if seconds > 0:
        return max(1, int(min(seconds, budget_seconds or seconds) * 1000))
    if budget_seconds is not None:
        return max(1, int(budget_seconds * 1000))
    return None


async def _attach_action_correlation(
    result: dict[str, Any],
    action: dict[str, Any],
    context: ActionContext,
    *,
    raw_correlation: Any = None,
    receipt_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach this action's correlation sample envelope."""
    # The transition executor resolves the same fallback once, so an action with
    # no explicit id is labelled identically in the action sample and in probes.
    fallback_id = getattr(context, "action_id", None) or action_id_fallback(action)
    provenance = action_sample_provenance(
        replace(
            context,
            action_id=fallback_id,
            action_kind=str(action.get("kind") or ""),
        ),
        raw_result={"thread_id": None, "frame_id": None},
    )
    output = attach_sample_correlation(
        result,
        raw_correlation,
        provenance=provenance,
        context=context,
        source_label=str(action.get("correlation_source") or "") or None,
    )
    if receipt_evidence:
        output["receipt"] = receipt_evidence
    if action.get("correlation_source"):
        output["correlation_source"] = redacted_correlation_label(
            str(action["correlation_source"]), raw_correlation
        )
    return output


def _effective_input_policy(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, bool]:
    no_global_input = False
    if isinstance(context.input_policy, Mapping):
        no_global_input = context.input_policy.get("no_global_input") is True
    raw_action_policy = action.get("input_policy")
    if isinstance(raw_action_policy, Mapping):
        # Action-level policy can only tighten a plan-level policy.
        # It cannot disable plan-level no_global_input.
        no_global_input = no_global_input or raw_action_policy.get("no_global_input") is True
    return {"no_global_input": no_global_input}


def _no_global_input_enabled(input_policy: Mapping[str, Any]) -> bool:
    return input_policy.get("no_global_input") is True


def _input_classification_for_action(action: dict[str, Any]) -> InputClassification:
    kind = str(action.get("kind") or "")
    if kind in _REQUIRES_GLOBAL_INPUT_ACTION_KINDS:
        return _INPUT_CLASSIFICATION_REQUIRES_GLOBAL
    if kind == "ui.input.ensure_target":
        require = action.get("require")
        if isinstance(require, Mapping) and require.get("focus") is True:
            return _INPUT_CLASSIFICATION_REQUIRES_GLOBAL
        return _INPUT_CLASSIFICATION_BACKGROUND_SAFE
    if kind in _APP_DISPATCH_SAFE_ACTION_KINDS:
        return _INPUT_CLASSIFICATION_APP_DISPATCH_SAFE
    if kind in _BACKGROUND_SAFE_ACTION_KINDS:
        return _INPUT_CLASSIFICATION_BACKGROUND_SAFE
    return _INPUT_CLASSIFICATION_UNSUPPORTED


def _no_global_input_blocked_action(
    action: dict[str, Any],
    *,
    input_policy: dict[str, bool],
    input_classification: InputClassification,
) -> dict[str, Any]:
    kind = str(action.get("kind") or "")
    target = _requested_target_from_action(action)
    blocked = build_blocked(
        reason="global input prohibited by no_global_input policy",
        requested={
            "action": kind,
            "target": target,
            "input_policy": dict(input_policy),
            "input_classification": input_classification,
        },
        accepted={
            "input_classification": [
                _INPUT_CLASSIFICATION_BACKGROUND_SAFE,
                _INPUT_CLASSIFICATION_APP_DISPATCH_SAFE,
            ],
            "input_policy": {"no_global_input": False},
            "capability": "background-safe UI automation route",
        },
        next_step=(
            "Use a background-safe action, add an app-dispatch route, or run the "
            "scenario in an isolated physical-input runner."
        ),
    )
    return {
        "status": "BLOCKED",
        **blocked,
        "action": kind,
        "input_policy": dict(input_policy),
        "input_classification": input_classification,
        "physical_fallback_attempted": False,
        "operator_isolated": True,
        "required_capability": _GLOBAL_INPUT_CAPABILITY,
        "requested_target": target,
    }


def _requested_target_from_action(action: dict[str, Any]) -> dict[str, Any]:
    raw_selector = action.get("selector")
    if isinstance(raw_selector, Mapping):
        return dict(raw_selector)
    for container_key in ("source", "drop", "target"):
        raw_container = action.get(container_key)
        if isinstance(raw_container, Mapping):
            nested_selector = raw_container.get("selector")
            if isinstance(nested_selector, Mapping):
                return dict(nested_selector)
    return {}


def _attach_input_policy_evidence(
    result: dict[str, Any],
    *,
    input_policy: dict[str, bool],
    input_classification: InputClassification,
) -> dict[str, Any]:
    if not _no_global_input_enabled(input_policy):
        return result
    enriched = dict(result)
    enriched.setdefault("input_policy", dict(input_policy))
    enriched.setdefault("input_classification", input_classification)
    enriched.setdefault("physical_fallback_attempted", False)
    enriched.setdefault("operator_isolated", input_classification in {
        _INPUT_CLASSIFICATION_BACKGROUND_SAFE,
        _INPUT_CLASSIFICATION_APP_DISPATCH_SAFE,
    })
    return enriched


async def _handle_ui_invoke(action: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "invoke",
        }
    adapter = "ui.invoke.app_dispatch" if _no_global_input_enabled(
        _effective_input_policy(action, context)
    ) else "ui.invoke"
    result = await context.call_adapter(adapter, selector=selector)
    return _action_result(
        status=result.get("status", "PASS"),
        route="invoke",
        selector=selector,
        duration_ms=context.elapsed_ms(started),
        result=result,
    )


async def _handle_ui_hover(action: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "hover",
        }

    raw_timeout_ms = action.get("timeout_ms", 5000)
    try:
        timeout_ms = validate_hover_timeout(raw_timeout_ms)
    except ValueError:
        invalid = build_blocked(
            reason="invalid ui.hover timeout_ms",
            requested={"timeout_ms": raw_timeout_ms},
            accepted={"timeout_ms": "integer from 1 to 30000"},
            next_step="Provide ui.hover timeout_ms as an integer from 1 to 30000.",
        )
        return {
            "status": "BLOCKED",
            **invalid,
            "route": "hover",
            "selector": selector,
            "duration_ms": context.elapsed_ms(started),
        }

    result = await context.call_adapter(
        "ui.hover",
        selector=selector,
        timeout_ms=timeout_ms,
    )
    validated = validate_hover_evidence(result)
    status = str(validated.get("status") or "BLOCKED").upper()
    output = _action_result(
        status=status,
        route="hover",
        selector=selector,
        timeout_ms=timeout_ms,
        duration_ms=context.elapsed_ms(started),
        result=validated,
    )
    if status == "PASS":
        for field in HOVER_SUCCESS_FIELDS:
            output[field] = validated[field]
        output["runner_input"] = {
            "source": "runner_injected",
            "kind": "ui.hover",
            "window": "action",
            "route": "hover",
        }
    return output


async def _handle_ui_click(action: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "click",
        }
    adapter = "ui.click.app_dispatch" if _no_global_input_enabled(
        _effective_input_policy(action, context)
    ) else "ui.click"
    result = await context.call_adapter(adapter, selector=selector)
    return _action_result(
        status=result.get("status", "PASS"),
        route="click",
        selector=selector,
        duration_ms=context.elapsed_ms(started),
        result=result,
    )


async def _handle_ui_input_ensure_target(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "input_ensure_target",
        }
    require, blocked = _target_requirements_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "input_ensure_target",
        }
    target = await _ensure_input_target(
        selector,
        require=require,
        context=context,
        started=started,
        route="input_ensure_target",
    )
    return target


async def _handle_verified_click_variant(
    action: dict[str, Any],
    context: ActionContext,
    *,
    route: str,
    adapter: str,
    default_reason: str,
) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": route,
        }
    postcondition, blocked = _postcondition_from_action(action, default_selector=selector)
    if blocked is not None:
        return {
            "status": "BLOCKED",
            **blocked,
            "route": route,
            "selector": selector,
            "duration_ms": context.elapsed_ms(started),
        }
    target_result = await _ensure_input_target(
        selector,
        require={"visible": True, "enabled": True, "focus": True},
        context=context,
        started=started,
        route=route,
    )
    if target_result.get("status") != "PASS":
        target_result["route"] = route
        return target_result

    click_result = await context.call_adapter(adapter, selector=selector)
    if not _is_adapter_success(click_result):
        failed = _adapter_failure_result(
            click_result,
            route=route,
            duration_ms=context.elapsed_ms(started),
            default_reason=default_reason,
        )
        failed["selector"] = selector
        failed["target"] = target_result["target"]
        failed["click"] = _bounded_result(click_result)
        return failed

    click_blocked = _click_evidence_failure(click_result)
    if click_blocked is not None:
        return {
            "status": "BLOCKED",
            **click_blocked,
            "route": route,
            "selector": selector,
            "target": target_result["target"],
            "click": _bounded_result(click_result),
            "duration_ms": context.elapsed_ms(started),
        }
    post_result = await _verify_postcondition(
        postcondition,
        context=context,
        started=started,
        route=route,
    )
    if post_result.get("status") != "PASS":
        post_result["selector"] = selector
        post_result["target"] = target_result["target"]
        post_result["click"] = _bounded_result(click_result)
        return post_result

    return {
        "status": "PASS",
        "route": route,
        "selector": selector,
        "target": target_result["target"],
        "click": _bounded_result(click_result),
        "postcondition": post_result["postcondition"],
        "duration_ms": context.elapsed_ms(started),
    }


async def _handle_ui_click_verified(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    return await _handle_verified_click_variant(
        action,
        context,
        route="click_verified",
        adapter="ui.click",
        default_reason="failed to click verified target",
    )


async def _handle_ui_right_click_verified(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    return await _handle_verified_click_variant(
        action,
        context,
        route="right_click_verified",
        adapter="ui.right_click",
        default_reason="failed to right-click verified target",
    )


async def _handle_ui_double_click_verified(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    return await _handle_verified_click_variant(
        action,
        context,
        route="double_click_verified",
        adapter="ui.double_click",
        default_reason="failed to double-click verified target",
    )


async def _handle_ui_grid_select(action: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_select",
        }
    row_identities, blocked = _row_identities_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_select",
        }
    if row_identities:
        identity = _mapping_from_action(action, "identity")
        rows = _mapping_from_action(action, "rows")
        columns = _list_from_action(action, "columns")
        result = await context.call_adapter(
            "ui.grid.select_identities",
            selector=selector,
            row_identities=row_identities,
            identity=identity,
            rows=rows,
            columns=columns,
        )
        return _action_result(
            status=result.get("status", "PASS"),
            route="grid_select",
            selector=selector,
            row_identities=row_identities,
            identity=identity,
            rows=rows,
            columns=columns,
            duration_ms=context.elapsed_ms(started),
            result=result,
        )
    indices, blocked = _indices_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_select",
        }
    result = await context.call_adapter(
        "ui.grid.select_indices",
        selector=selector,
        indices=indices,
    )
    return _action_result(
        status=result.get("status", "PASS"),
        route="grid_select",
        selector=selector,
        indices=indices,
        duration_ms=context.elapsed_ms(started),
        result=result,
    )


async def _handle_ui_grid_get_state(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_get_state",
        }
    identity = _mapping_from_action(action, "identity")
    rows = _mapping_from_action(action, "rows")
    columns = _list_from_action(action, "columns")
    result = await context.call_adapter(
        "ui.grid.get_state",
        selector=selector,
        identity=identity,
        rows=rows,
        columns=columns,
    )
    return _action_result(
        status=result.get("status", "PASS"),
        route="grid_get_state",
        selector=selector,
        identity=identity,
        rows=rows,
        columns=columns,
        duration_ms=context.elapsed_ms(started),
        result=result,
    )


async def _handle_ui_grid_assert_range(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_assert_range",
        }
    start_index, end_index, blocked = _range_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_assert_range",
        }
    result = await context.call_adapter(
        "ui.grid.assert_range",
        selector=selector,
        start_index=start_index,
        end_index=end_index,
    )
    return _action_result(
        status=result.get("status", "PASS"),
        route="grid_assert_range",
        selector=selector,
        start_index=start_index,
        end_index=end_index,
        duration_ms=context.elapsed_ms(started),
        result=result,
    )


async def _handle_ui_grid_select_row(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_select_row",
        }
    row, blocked = _row_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_select_row",
        }
    identity = _mapping_from_action(action, "identity")
    rows = _mapping_from_action(action, "rows")
    columns = _list_from_action(action, "columns")
    ensure_visible = action.get("ensure_visible") is True
    max_scrolls = action.get("max_scrolls")
    scroll_settle_ms = action.get("scroll_settle_ms")
    ensure_visible_result: dict[str, Any] | None = None
    if ensure_visible:
        ensure_visible_result = await context.call_adapter(
            "ui.grid.ensure_visible",
            selector=selector,
            row=row,
            identity=identity,
            rows=rows,
            columns=columns,
            max_scrolls=max_scrolls,
            scroll_settle_ms=scroll_settle_ms,
        )
        non_object_failure = _object_only_adapter_failure(
            ensure_visible_result,
            reason="grid ensure-visible returned non-object result",
            raw_key="ensure_visible_result",
        )
        if non_object_failure is not None:
            non_object_failure["action_skipped"] = True
            return _action_result(
                status="BLOCKED",
                route="grid_select_row",
                selector=selector,
                row=row,
                identity=identity,
                rows=rows,
                columns=columns,
                ensure_visible=True,
                max_scrolls=max_scrolls,
                scroll_settle_ms=scroll_settle_ms,
                action_skipped=True,
                duration_ms=context.elapsed_ms(started),
                result=non_object_failure,
            )
        if not _is_adapter_success(ensure_visible_result):
            result = dict(ensure_visible_result)
            status = _terminal_failure_status(str(result.get("status", "BLOCKED")).upper())
            result["status"] = status
            result["ensure_visible_result"] = ensure_visible_result
            result["action_skipped"] = True
            return _action_result(
                status=status,
                route="grid_select_row",
                selector=selector,
                row=row,
                identity=identity,
                rows=rows,
                columns=columns,
                ensure_visible=True,
                max_scrolls=max_scrolls,
                scroll_settle_ms=scroll_settle_ms,
                action_skipped=True,
                duration_ms=context.elapsed_ms(started),
                result=result,
            )
    result = await context.call_adapter(
        "ui.grid.select_row",
        selector=selector,
        row=row,
        identity=identity,
        rows=rows,
        columns=columns,
    )
    non_object_failure = _object_only_adapter_failure(
        result,
        reason="grid row selection returned non-object result",
        raw_key="adapter_result",
    )
    if non_object_failure is not None:
        return _action_result(
            status="BLOCKED",
            route="grid_select_row",
            selector=selector,
            row=row,
            identity=identity,
            rows=rows,
            columns=columns,
            duration_ms=context.elapsed_ms(started),
            result=non_object_failure,
        )
    if ensure_visible_result is not None:
        result = dict(result)
        result["ensure_visible_result"] = ensure_visible_result
    action_payload = {
        "status": result.get("status", "PASS"),
        "route": "grid_select_row",
        "selector": selector,
        "row": row,
        "identity": identity,
        "rows": rows,
        "columns": columns,
        "duration_ms": context.elapsed_ms(started),
        "result": result,
    }
    if ensure_visible:
        action_payload["ensure_visible"] = True
        if max_scrolls is not None:
            action_payload["max_scrolls"] = max_scrolls
        if scroll_settle_ms is not None:
            action_payload["scroll_settle_ms"] = scroll_settle_ms
    return _action_result(**action_payload)


async def _handle_ui_grid_ensure_visible(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_ensure_visible",
        }
    row, blocked = _row_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_ensure_visible",
        }
    identity = _mapping_from_action(action, "identity")
    rows = _mapping_from_action(action, "rows")
    columns = _list_from_action(action, "columns")
    max_scrolls = action.get("max_scrolls")
    scroll_settle_ms = action.get("scroll_settle_ms")
    result = await context.call_adapter(
        "ui.grid.ensure_visible",
        selector=selector,
        row=row,
        identity=identity,
        rows=rows,
        columns=columns,
        max_scrolls=max_scrolls,
        scroll_settle_ms=scroll_settle_ms,
    )
    return _action_result(
        status=result.get("status", "PASS"),
        route="grid_ensure_visible",
        selector=selector,
        row=row,
        identity=identity,
        rows=rows,
        columns=columns,
        max_scrolls=max_scrolls,
        scroll_settle_ms=scroll_settle_ms,
        duration_ms=context.elapsed_ms(started),
        result=result,
    )


async def _handle_ui_grid_click_row(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_click_row",
        }
    row, blocked = _row_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_click_row",
        }
    identity = _mapping_from_action(action, "identity")
    rows = _mapping_from_action(action, "rows")
    columns = _list_from_action(action, "columns")
    column = action.get("column")
    ensure_visible = action.get("ensure_visible") is True
    max_scrolls = action.get("max_scrolls")
    scroll_settle_ms = action.get("scroll_settle_ms")
    ensure_visible_result: dict[str, Any] | None = None
    if ensure_visible:
        ensure_visible_result = await context.call_adapter(
            "ui.grid.ensure_visible",
            selector=selector,
            row=row,
            identity=identity,
            rows=rows,
            columns=columns,
            max_scrolls=max_scrolls,
            scroll_settle_ms=scroll_settle_ms,
        )
        non_object_failure = _object_only_adapter_failure(
            ensure_visible_result,
            reason="grid ensure-visible returned non-object result",
            raw_key="ensure_visible_result",
        )
        if non_object_failure is not None:
            non_object_failure["action_skipped"] = True
            return _action_result(
                status="BLOCKED",
                route="grid_click_row",
                selector=selector,
                row=row,
                identity=identity,
                rows=rows,
                columns=columns,
                column=str(column) if column is not None else None,
                ensure_visible=True,
                max_scrolls=max_scrolls,
                scroll_settle_ms=scroll_settle_ms,
                action_skipped=True,
                duration_ms=context.elapsed_ms(started),
                result=non_object_failure,
            )
        if not _is_adapter_success(ensure_visible_result):
            result = dict(ensure_visible_result)
            status = _terminal_failure_status(str(result.get("status", "BLOCKED")).upper())
            result["status"] = status
            result["ensure_visible_result"] = ensure_visible_result
            result["action_skipped"] = True
            return _action_result(
                status=status,
                route="grid_click_row",
                selector=selector,
                row=row,
                identity=identity,
                rows=rows,
                columns=columns,
                column=str(column) if column is not None else None,
                ensure_visible=True,
                max_scrolls=max_scrolls,
                scroll_settle_ms=scroll_settle_ms,
                action_skipped=True,
                duration_ms=context.elapsed_ms(started),
                result=result,
            )
    result = await context.call_adapter(
        "ui.grid.click_row",
        selector=selector,
        row=row,
        identity=identity,
        rows=rows,
        columns=columns,
        column=str(column) if column is not None else None,
    )
    non_object_failure = _object_only_adapter_failure(
        result,
        reason="grid row click returned non-object result",
        raw_key="adapter_result",
    )
    if non_object_failure is not None:
        return _action_result(
            status="BLOCKED",
            route="grid_click_row",
            selector=selector,
            row=row,
            identity=identity,
            rows=rows,
            columns=columns,
            column=str(column) if column is not None else None,
            duration_ms=context.elapsed_ms(started),
            result=non_object_failure,
        )
    if ensure_visible_result is not None:
        result = dict(result)
        result["ensure_visible_result"] = ensure_visible_result
    action_payload = {
        "status": result.get("status", "PASS"),
        "route": "grid_click_row",
        "selector": selector,
        "row": row,
        "identity": identity,
        "rows": rows,
        "columns": columns,
        "column": str(column) if column is not None else None,
        "duration_ms": context.elapsed_ms(started),
        "result": result,
    }
    if ensure_visible:
        action_payload["ensure_visible"] = True
        if max_scrolls is not None:
            action_payload["max_scrolls"] = max_scrolls
        if scroll_settle_ms is not None:
            action_payload["scroll_settle_ms"] = scroll_settle_ms
    return _action_result(**action_payload)


async def _handle_ui_grid_right_click_row(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_right_click_row",
        }
    row, blocked = _row_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_right_click_row",
        }
    identity = _mapping_from_action(action, "identity")
    rows = _mapping_from_action(action, "rows")
    columns = _list_from_action(action, "columns")
    column = action.get("column")
    ensure_visible = action.get("ensure_visible") is True
    max_scrolls = action.get("max_scrolls")
    scroll_settle_ms = action.get("scroll_settle_ms")
    ensure_visible_result: dict[str, Any] | None = None
    if ensure_visible:
        ensure_visible_result = await context.call_adapter(
            "ui.grid.ensure_visible",
            selector=selector,
            row=row,
            identity=identity,
            rows=rows,
            columns=columns,
            max_scrolls=max_scrolls,
            scroll_settle_ms=scroll_settle_ms,
        )
        non_object_failure = _object_only_adapter_failure(
            ensure_visible_result,
            reason="grid ensure-visible returned non-object result",
            raw_key="ensure_visible_result",
        )
        if non_object_failure is not None:
            non_object_failure["action_skipped"] = True
            return _action_result(
                status="BLOCKED",
                route="grid_right_click_row",
                selector=selector,
                row=row,
                identity=identity,
                rows=rows,
                columns=columns,
                column=str(column) if column is not None else None,
                ensure_visible=True,
                max_scrolls=max_scrolls,
                scroll_settle_ms=scroll_settle_ms,
                action_skipped=True,
                duration_ms=context.elapsed_ms(started),
                result=non_object_failure,
            )
        if not _is_adapter_success(ensure_visible_result):
            result = dict(ensure_visible_result)
            status = _terminal_failure_status(str(result.get("status", "BLOCKED")).upper())
            result["status"] = status
            result["ensure_visible_result"] = ensure_visible_result
            result["action_skipped"] = True
            return _action_result(
                status=status,
                route="grid_right_click_row",
                selector=selector,
                row=row,
                identity=identity,
                rows=rows,
                columns=columns,
                column=str(column) if column is not None else None,
                ensure_visible=True,
                max_scrolls=max_scrolls,
                scroll_settle_ms=scroll_settle_ms,
                action_skipped=True,
                duration_ms=context.elapsed_ms(started),
                result=result,
            )
    result = await context.call_adapter(
        "ui.grid.right_click_row",
        selector=selector,
        row=row,
        identity=identity,
        rows=rows,
        columns=columns,
        column=str(column) if column is not None else None,
    )
    non_object_failure = _object_only_adapter_failure(
        result,
        reason="grid row right click returned non-object result",
        raw_key="adapter_result",
    )
    if non_object_failure is not None:
        return _action_result(
            status="BLOCKED",
            route="grid_right_click_row",
            selector=selector,
            row=row,
            identity=identity,
            rows=rows,
            columns=columns,
            column=str(column) if column is not None else None,
            duration_ms=context.elapsed_ms(started),
            result=non_object_failure,
        )
    if ensure_visible_result is not None:
        result = dict(result)
        result["ensure_visible_result"] = ensure_visible_result
    action_payload = {
        "status": result.get("status", "PASS"),
        "route": "grid_right_click_row",
        "selector": selector,
        "row": row,
        "identity": identity,
        "rows": rows,
        "columns": columns,
        "column": str(column) if column is not None else None,
        "duration_ms": context.elapsed_ms(started),
        "result": result,
    }
    if ensure_visible:
        action_payload["ensure_visible"] = True
        if max_scrolls is not None:
            action_payload["max_scrolls"] = max_scrolls
        if scroll_settle_ms is not None:
            action_payload["scroll_settle_ms"] = scroll_settle_ms
    return _action_result(**action_payload)


async def _handle_ui_grid_double_click_row(
    action: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    started = context.clock()
    selector, blocked = _selector_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_double_click_row",
        }
    row, blocked = _row_from_action(action)
    if blocked is not None:
        return {
            **blocked,
            "duration_ms": context.elapsed_ms(started),
            "route": "grid_double_click_row",
        }
    identity = _mapping_from_action(action, "identity")
    rows = _mapping_from_action(action, "rows")
    columns = _list_from_action(action, "columns")
    column = action.get("column")
    ensure_visible = action.get("ensure_visible") is True
    max_scrolls = action.get("max_scrolls")
    scroll_settle_ms = action.get("scroll_settle_ms")
    ensure_visible_result: dict[str, Any] | None = None
    if ensure_visible:
        ensure_visible_result = await context.call_adapter(
            "ui.grid.ensure_visible",
            selector=selector,
            row=row,
            identity=identity,
            rows=rows,
            columns=columns,
            max_scrolls=max_scrolls,
            scroll_settle_ms=scroll_settle_ms,
        )
        non_object_failure = _object_only_adapter_failure(
            ensure_visible_result,
            reason="grid ensure-visible returned non-object result",
            raw_key="ensure_visible_result",
        )
        if non_object_failure is not None:
            non_object_failure["action_skipped"] = True
            return _action_result(
                status="BLOCKED",
                route="grid_double_click_row",
                selector=selector,
                row=row,
                identity=identity,
                rows=rows,
                columns=columns,
                column=str(column) if column is not None else None,
                ensure_visible=True,
                max_scrolls=max_scrolls,
                scroll_settle_ms=scroll_settle_ms,
                action_skipped=True,
                duration_ms=context.elapsed_ms(started),
                result=non_object_failure,
            )
        if not _is_adapter_success(ensure_visible_result):
            result = dict(ensure_visible_result)
            status = _terminal_failure_status(str(result.get("status", "BLOCKED")).upper())
            result["status"] = status
            result["ensure_visible_result"] = ensure_visible_result
            result["action_skipped"] = True
            return _action_result(
                status=status,
                route="grid_double_click_row",
                selector=selector,
                row=row,
                identity=identity,
                rows=rows,
                columns=columns,
                column=str(column) if column is not None else None,
                ensure_visible=True,
                max_scrolls=max_scrolls,
                scroll_settle_ms=scroll_settle_ms,
                action_skipped=True,
                duration_ms=context.elapsed_ms(started),
                result=result,
            )
    result = await context.call_adapter(
        "ui.grid.double_click_row",
        selector=selector,
        row=row,
        identity=identity,
        rows=rows,
        columns=columns,
        column=str(column) if column is not None else None,
    )
    non_object_failure = _object_only_adapter_failure(
        result,
        reason="grid row double click returned non-object result",
        raw_key="adapter_result",
    )
    if non_object_failure is not None:
        return _action_result(
            status="BLOCKED",
            route="grid_double_click_row",
            selector=selector,
            row=row,
            identity=identity,
            rows=rows,
            columns=columns,
            column=str(column) if column is not None else None,
            duration_ms=context.elapsed_ms(started),
            result=non_object_failure,
        )
    if ensure_visible_result is not None:
        result = dict(result)
        result["ensure_visible_result"] = ensure_visible_result
    action_payload = {
        "status": result.get("status", "PASS"),
        "route": "grid_double_click_row",
        "selector": selector,
        "row": row,
        "identity": identity,
        "rows": rows,
        "columns": columns,
        "column": str(column) if column is not None else None,
        "duration_ms": context.elapsed_ms(started),
        "result": result,
    }
    if ensure_visible:
        action_payload["ensure_visible"] = True
        if max_scrolls is not None:
            action_payload["max_scrolls"] = max_scrolls
        if scroll_settle_ms is not None:
            action_payload["scroll_settle_ms"] = scroll_settle_ms
    return _action_result(**action_payload)


async def _handle_wait(action: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    started = context.clock()
    idle_ms, blocked = _idle_ms_from_action(action)
    if blocked is not None:
        return {**blocked, "duration_ms": context.elapsed_ms(started), "route": "wait"}
    await _sleep_ms(context, idle_ms)
    return {
        "status": "PASS",
        "route": "wait",
        "idle_ms": idle_ms,
        "duration_ms": context.elapsed_ms(started),
    }


async def _handle_noop(action: dict[str, Any], context: ActionContext) -> dict[str, Any]:
    started = context.clock()
    return {
        "status": "PASS",
        "route": "noop",
        "duration_ms": context.elapsed_ms(started),
    }


async def _find_element_with_realization_retry(
    selector: dict[str, Any],
    context: ActionContext,
    *,
    attempts: int = 5,
    retry_delay_ms: int = 1200,
) -> dict[str, Any]:
    """find_element with bounded retry for lazily-realized UIA subtrees.

    WPF realizes parts of the automation tree lazily (virtualized panels,
    settings panes); a selector that resolves manually can miss on the first
    walk right after launch — and, measured live 2026-07-11, intermittently
    mid-run right after key input (the miss moves between elements run to
    run). Retry only the clean found=false miss — adapter failures propagate
    immediately.
    """
    find_result: dict[str, Any] = {}
    for attempt in range(max(1, attempts)):
        if attempt > 0:
            await _sleep_ms(context, retry_delay_ms)
        find_result = await context.call_adapter("ui.find_element", selector=selector)
        if find_result.get("found") is not False:
            return find_result
    return find_result


async def _ensure_input_target(
    selector: dict[str, Any],
    *,
    require: dict[str, Any],
    context: ActionContext,
    started: float,
    route: str,
) -> dict[str, Any]:
    find_result = await _find_element_with_realization_retry(selector, context)
    if find_result.get("found") is False:
        blocked = build_blocked(
            reason="selector not found",
            requested={"selector": selector},
            accepted={"selector": "visible enabled UI target"},
            next_step="Refresh the UI tree and provide a selector that resolves uniquely.",
        )
        return {
            "status": "BLOCKED",
            **blocked,
            "route": route,
            "selector": selector,
            "duration_ms": context.elapsed_ms(started),
            "find_result": _bounded_result(find_result),
        }
    if not _is_adapter_success(find_result):
        failed = _adapter_failure_result(
            find_result,
            route=route,
            duration_ms=context.elapsed_ms(started),
            default_reason="failed to find target element",
        )
        failed["selector"] = selector
        return failed

    target = _target_evidence(selector, find_result)
    blocked = _target_requirement_failure(target, require)
    if blocked is not None:
        return {
            "status": "BLOCKED",
            **blocked,
            "route": route,
            "selector": selector,
            "target": target,
            "duration_ms": context.elapsed_ms(started),
        }

    if require.get("focus") is True:
        focus_result = await context.call_adapter("ui.set_focus", selector=selector)
        if not _is_adapter_success(focus_result):
            failed = _adapter_failure_result(
                focus_result,
                route=route,
                duration_ms=context.elapsed_ms(started),
                default_reason="failed to focus target element",
            )
            failed["selector"] = selector
            failed["target"] = target
            return failed
        focus = _bounded_result(focus_result)
        focus_within = focus.get("focus_within")
        focused = focus.get("focused")
        if focus_within is False or focused is False:
            blocked = build_blocked(
                reason="target focus evidence failed",
                requested={"focus_within": focus_within, "focused": focused},
                accepted={"focus_within": True, "focused": True},
                next_step="Ensure focus remains inside the requested input target.",
            )
            return {
                "status": "BLOCKED",
                **blocked,
                "route": route,
                "selector": selector,
                "target": {**target, "focus": focus},
                "duration_ms": context.elapsed_ms(started),
            }
        if focus_within is not True and focused is not True:
            blocked = build_blocked(
                reason="target focus evidence missing",
                requested={"focus_within": focus_within, "focused": focused},
                accepted={"focus_within": True, "focused": True},
                next_step="Return positive focus evidence after focusing the input target.",
            )
            return {
                "status": "BLOCKED",
                **blocked,
                "route": route,
                "selector": selector,
                "target": {**target, "focus": focus},
                "duration_ms": context.elapsed_ms(started),
            }
        target["focus"] = focus

    target["verified"] = True
    return {
        "status": "PASS",
        "route": route,
        "selector": selector,
        "verified": True,
        "target": target,
        "duration_ms": context.elapsed_ms(started),
    }


async def _verify_postcondition(
    postcondition: dict[str, Any],
    *,
    context: ActionContext,
    started: float,
    route: str,
) -> dict[str, Any]:
    op_name = str(postcondition.get("op") or "")
    if op_name != "ui.get_property":
        blocked = build_blocked(
            reason="unsupported click postcondition",
            requested={"op": op_name},
            accepted={"op": "ui.get_property"},
            next_step="Use a bounded property postcondition for ui.click_verified.",
        )
        return {
            "status": "BLOCKED",
            **blocked,
            "route": route,
            "duration_ms": context.elapsed_ms(started),
        }
    selector = dict(postcondition["selector"])
    property_name = str(postcondition["property"])
    expected = postcondition["equals"]
    result = await context.call_adapter(
        "ui.get_property",
        selector=selector,
        property_name=property_name,
    )
    if not _is_adapter_success(result):
        failed = _adapter_failure_result(
            result,
            route=route,
            duration_ms=context.elapsed_ms(started),
            default_reason="failed to verify click postcondition",
        )
        failed["postcondition"] = {
            "op": op_name,
            "selector": selector,
            "property": property_name,
            "expected": expected,
            "result": _bounded_result(result),
            "verified": False,
        }
        return failed

    actual = result.get("value", result.get("actual"))
    if actual != expected:
        return {
            "status": "FAIL",
            "reason": "click postcondition mismatch",
            "route": route,
            "postcondition": {
                "op": op_name,
                "selector": selector,
                "property": property_name,
                "expected": expected,
                "actual": actual,
                "result": _bounded_result(result),
                "verified": False,
            },
            "duration_ms": context.elapsed_ms(started),
        }

    return {
        "status": "PASS",
        "route": route,
        "postcondition": {
            "op": op_name,
            "selector": selector,
            "property": property_name,
            "expected": expected,
            "actual": actual,
            "result": _bounded_result(result),
            "verified": True,
        },
        "duration_ms": context.elapsed_ms(started),
    }


def _action_result(**payload: Any) -> dict[str, Any]:
    result = dict(payload.get("result") or {})
    action = dict(payload)
    if str(action.get("status", "PASS")) != "PASS":
        for key in ("reason", "requested", "accepted", "next_step"):
            if key in result:
                action[key] = result[key]
    return action


def _target_requirements_from_action(
    action: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    raw_require = action.get("require", {})
    if not isinstance(raw_require, Mapping):
        blocked = build_blocked(
            reason="invalid target requirements",
            requested={"require": raw_require},
            accepted={"require": "object with visible/enabled/focus booleans"},
            next_step="Provide require as an object.",
        )
        return {}, {"status": "BLOCKED", **blocked}
    require = dict(raw_require)
    for key in ("visible", "enabled", "focus"):
        if key in require and not isinstance(require[key], bool):
            blocked = build_blocked(
                reason="invalid target requirement",
                requested={key: require[key]},
                accepted={key: "boolean"},
                next_step=f"Provide require.{key} as true or false.",
            )
            return {}, {"status": "BLOCKED", **blocked}
    return require, None


def _postcondition_from_action(
    action: dict[str, Any],
    *,
    default_selector: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    raw_postcondition = action.get("postcondition")
    if not isinstance(raw_postcondition, Mapping):
        blocked = build_blocked(
            reason="click postcondition required",
            requested={"postcondition": raw_postcondition},
            accepted={"postcondition": "object with op=ui.get_property and equals"},
            next_step="Provide a bounded postcondition for ui.click_verified.",
        )
        return {}, {"status": "BLOCKED", **blocked}
    postcondition = dict(raw_postcondition)
    op_name = str(postcondition.get("op") or "")
    if op_name != "ui.get_property":
        blocked = build_blocked(
            reason="unsupported click postcondition",
            requested={"op": op_name},
            accepted={"op": "ui.get_property"},
            next_step="Use a bounded property postcondition for ui.click_verified.",
        )
        return {}, {"status": "BLOCKED", **blocked}
    selector = postcondition.get("selector", default_selector)
    if not isinstance(selector, Mapping):
        blocked = build_blocked(
            reason="invalid click postcondition selector",
            requested={"selector": selector},
            accepted={"selector": "object"},
            next_step="Provide postcondition.selector as an object.",
        )
        return {}, {"status": "BLOCKED", **blocked}
    property_name = postcondition.get("property", postcondition.get("property_name"))
    if not isinstance(property_name, str) or not property_name.strip():
        blocked = build_blocked(
            reason="click postcondition property required",
            requested={"property": property_name},
            accepted={"property": "non-empty string"},
            next_step="Provide the UI property that must be verified after the click.",
        )
        return {}, {"status": "BLOCKED", **blocked}
    if "equals" not in postcondition:
        blocked = build_blocked(
            reason="click postcondition expected value required",
            requested={"equals": None},
            accepted={"equals": "bounded expected value"},
            next_step="Provide postcondition.equals so the click result can be verified.",
        )
        return {}, {"status": "BLOCKED", **blocked}
    return {
        "op": op_name,
        "selector": dict(selector),
        "property": property_name.strip(),
        "equals": postcondition["equals"],
    }, None


def _target_requirement_failure(
    target: dict[str, Any],
    require: dict[str, Any],
) -> dict[str, Any] | None:
    for key in ("visible", "enabled"):
        if require.get(key) is True and target.get(key) is not True:
            return build_blocked(
                reason="target precondition failed",
                requested={key: target.get(key)},
                accepted={key: True},
                next_step="Choose a target that is visible and enabled before input/click.",
            )
    return None


def _target_evidence(
    selector: dict[str, Any],
    find_result: dict[str, Any],
) -> dict[str, Any]:
    target: dict[str, Any] = {
        "selector": selector,
        "found": find_result.get("found", True),
    }
    _copy_first_present(target, find_result, "visible", ("visible", "isVisible"))
    _copy_first_present(target, find_result, "enabled", ("enabled", "isEnabled"))
    for key in (
        "focusable",
        "isVisible",
        "isEnabled",
        "controlType",
        "control_type",
        "automationId",
        "automation_id",
        "name",
    ):
        if key in find_result:
            target[key] = find_result[key]
    return target


def _copy_first_present(
    target: dict[str, Any],
    source: Mapping[str, Any],
    output_key: str,
    input_keys: tuple[str, ...],
) -> None:
    for key in input_keys:
        if key in source:
            target[output_key] = source[key]
            return


def _is_adapter_success(result: dict[str, Any]) -> bool:
    return str(result.get("status", "PASS")).upper() in {"PASS", "OK", "SUCCESS"}


def _terminal_failure_status(adapter_status: str) -> str:
    if adapter_status in {"FAIL", "BLOCKED", "IMPASSE"}:
        return adapter_status
    if adapter_status in {"UNSUPPORTED", "INVALID_SETUP"}:
        return "BLOCKED"
    return "FAIL"


def _object_only_adapter_failure(
    result: dict[str, Any],
    *,
    reason: str,
    raw_key: str,
) -> dict[str, Any] | None:
    if (
        str(result.get("status", "PASS")).upper() == "PASS"
        and "value" in result
        and len(result) == 2
    ):
        return {
            "status": "BLOCKED",
            "reason": reason,
            raw_key: result.get("value"),
        }
    return None


def _adapter_failure_result(
    result: dict[str, Any],
    *,
    route: str,
    duration_ms: int,
    default_reason: str,
) -> dict[str, Any]:
    adapter_status = str(result.get("status") or "BLOCKED").upper()
    failed: dict[str, Any] = {
        "status": _terminal_failure_status(adapter_status),
        "reason": str(result.get("reason") or default_reason),
        "route": route,
        "duration_ms": duration_ms,
        "adapter_status": adapter_status,
        "result": _bounded_result(result),
    }
    for key in ("requested", "accepted", "next_step"):
        if key in result:
            failed[key] = result[key]
    return failed


def _click_evidence_failure(result: dict[str, Any]) -> dict[str, Any] | None:
    if result.get("clicked") is True or result.get("invoked") is True:
        return None
    return build_blocked(
        reason="click activation evidence failed",
        requested={"clicked": result.get("clicked"), "invoked": result.get("invoked")},
        accepted={"clicked": True, "invoked": True},
        next_step="Return positive click activation evidence before verifying postconditions.",
    )


def _bounded_result(result: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in result.items()
        if key not in {"full_tree", "raw_tree", "ui_tree", "window_tree"}
    }


def _indices_from_action(action: dict[str, Any]) -> tuple[list[int], dict[str, Any] | None]:
    raw_indices = action.get("indices")
    if not isinstance(raw_indices, list) or not raw_indices:
        blocked = build_blocked(
            reason="invalid grid selection indices",
            requested={"indices": raw_indices},
            accepted={"indices": "non-empty list of non-negative integers"},
            next_step="Provide indices for each selected grid row.",
        )
        return [], {"status": "BLOCKED", **blocked}
    indices: list[int] = []
    for raw_index in raw_indices:
        if isinstance(raw_index, bool):
            blocked = build_blocked(
                reason="invalid grid selection index",
                requested={"index": raw_index},
                accepted={"index": "non-negative integer"},
                next_step="Use integer row indices.",
            )
            return [], {"status": "BLOCKED", **blocked}
        if isinstance(raw_index, int):
            index = raw_index
        elif isinstance(raw_index, str) and _INTEGER_TEXT.fullmatch(raw_index.strip()):
            index = int(raw_index)
        else:
            blocked = build_blocked(
                reason="invalid grid selection index",
                requested={"index": raw_index},
                accepted={"index": "non-negative integer"},
                next_step="Use integer row indices.",
            )
            return [], {"status": "BLOCKED", **blocked}
        if index < 0:
            blocked = build_blocked(
                reason="invalid grid selection index",
                requested={"index": raw_index},
                accepted={"index": "non-negative integer"},
                next_step="Use non-negative row indices.",
            )
            return [], {"status": "BLOCKED", **blocked}
        indices.append(index)
    return indices, None


def _range_from_action(
    action: dict[str, Any],
) -> tuple[int, int, dict[str, Any] | None]:
    start_index = _grid_range_index(action.get("start_index"), field_name="start_index")
    if isinstance(start_index, dict):
        return 0, 0, start_index
    end_index = _grid_range_index(action.get("end_index"), field_name="end_index")
    if isinstance(end_index, dict):
        return 0, 0, end_index
    return start_index, end_index, None


def _grid_range_index(value: Any, *, field_name: str) -> int | dict[str, Any]:
    if isinstance(value, bool):
        return _invalid_grid_range_index(field_name, value)
    if isinstance(value, int):
        index = value
    elif isinstance(value, str) and _INTEGER_TEXT.fullmatch(value.strip()):
        index = int(value)
    else:
        return _invalid_grid_range_index(field_name, value)
    if index < 0:
        return _invalid_grid_range_index(field_name, value)
    return index


def _row_identities_from_action(
    action: dict[str, Any],
) -> tuple[list[str], dict[str, Any] | None]:
    if "row_identities" not in action:
        return [], None
    raw_identities = action.get("row_identities")
    if not isinstance(raw_identities, list) or not raw_identities:
        blocked = build_blocked(
            reason="invalid grid selection identities",
            requested={"row_identities": raw_identities},
            accepted={"row_identities": "non-empty list of row identity strings"},
            next_step="Provide row_identities for each selected grid row.",
        )
        return [], {"status": "BLOCKED", **blocked}
    identities: list[str] = []
    for raw_identity in raw_identities:
        identity = str(raw_identity or "").strip()
        if not identity:
            blocked = build_blocked(
                reason="invalid grid selection identity",
                requested={"row_identity": raw_identity},
                accepted={"row_identity": "non-empty string"},
                next_step="Use stable row identity strings.",
            )
            return [], {"status": "BLOCKED", **blocked}
        identities.append(identity)
    return identities, None


def _row_from_action(action: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    raw_row = action.get("row")
    if not isinstance(raw_row, Mapping):
        blocked = build_blocked(
            reason="invalid grid row payload",
            requested={"row": raw_row},
            accepted={"row": "object with integer index or string identity"},
            next_step="Provide row.index or row.identity for a visible DataGrid row.",
        )
        return {}, {"status": "BLOCKED", **blocked}
    if "index" in raw_row:
        raw_index = raw_row.get("index")
        if isinstance(raw_index, bool):
            return {}, _invalid_grid_row_index(raw_index)
        if isinstance(raw_index, int):
            index = raw_index
        elif isinstance(raw_index, str) and _INTEGER_TEXT.fullmatch(raw_index.strip()):
            index = int(raw_index)
        else:
            return {}, _invalid_grid_row_index(raw_index)
        if index < 0:
            return {}, _invalid_grid_row_index(raw_index)
        return {"index": index}, None
    identity = raw_row.get("identity", raw_row.get("key"))
    if identity is None or not str(identity):
        blocked = build_blocked(
            reason="invalid grid row identity",
            requested={"row": dict(raw_row)},
            accepted={"row": "object with integer index or string identity"},
            next_step="Provide row.identity for a unique visible DataGrid row.",
        )
        return {}, {"status": "BLOCKED", **blocked}
    return {"identity": str(identity)}, None


def _invalid_grid_row_index(raw_index: Any) -> dict[str, Any]:
    blocked = build_blocked(
        reason="invalid grid row index",
        requested={"index": raw_index},
        accepted={"index": "non-negative integer"},
        next_step="Use an integer row index for visible DataGrid row actions.",
    )
    return {"status": "BLOCKED", **blocked}


def _invalid_grid_range_index(field_name: str, value: Any) -> dict[str, Any]:
    blocked = build_blocked(
        reason="invalid grid range index",
        requested={field_name: value},
        accepted={field_name: "non-negative integer"},
        next_step=f"Use a non-negative integer for {field_name}.",
    )
    return {"status": "BLOCKED", **blocked}


def _mapping_from_action(action: dict[str, Any], key: str) -> dict[str, Any]:
    value = action.get(key)
    return dict(value) if isinstance(value, Mapping) else {}


def _list_from_action(action: dict[str, Any], key: str) -> list[Any]:
    value = action.get(key)
    return list(value) if isinstance(value, list) else []


def _idle_ms_from_action(action: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
    raw_idle_ms = action.get("idle_ms", 0)
    if isinstance(raw_idle_ms, bool) or (
        isinstance(raw_idle_ms, float) and not raw_idle_ms.is_integer()
    ):
        blocked = build_blocked(
            reason="invalid wait duration",
            requested={"idle_ms": raw_idle_ms},
            accepted={"idle_ms": "non-negative integer milliseconds"},
            next_step="Provide wait idle_ms as a non-negative integer.",
        )
        return 0, {"status": "BLOCKED", **blocked}
    try:
        idle_ms = int(raw_idle_ms)
    except (TypeError, ValueError):
        blocked = build_blocked(
            reason="invalid wait duration",
            requested={"idle_ms": raw_idle_ms},
            accepted={"idle_ms": "non-negative integer milliseconds"},
            next_step="Provide wait idle_ms as a non-negative integer.",
        )
        return 0, {"status": "BLOCKED", **blocked}
    if idle_ms < 0:
        blocked = build_blocked(
            reason="invalid wait duration",
            requested={"idle_ms": raw_idle_ms},
            accepted={"idle_ms": "non-negative integer milliseconds"},
            next_step="Provide wait idle_ms as a non-negative integer.",
        )
        return 0, {"status": "BLOCKED", **blocked}
    return idle_ms, None


async def _sleep_ms(context: ActionContext, idle_ms: int) -> None:
    await sleep_ms(context.clock, idle_ms)


def _selector_from_action(
    action: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    raw_selector = action.get("selector")
    if raw_selector is None:
        return {}, None
    if not isinstance(raw_selector, Mapping):
        blocked = build_blocked(
            reason="invalid selector payload",
            requested={"selector": raw_selector},
            accepted={"selector_type": "object"},
            next_step="Provide selector as an object.",
        )
        return {}, {"status": "BLOCKED", **blocked}
    return dict(raw_selector), None


register_action("noop", _handle_noop)
register_action("ui.noop", _handle_noop)
register_action("ui.click", _handle_ui_click)
register_action("ui.click_verified", _handle_ui_click_verified)
register_action("ui.right_click_verified", _handle_ui_right_click_verified)
register_action("ui.double_click_verified", _handle_ui_double_click_verified)
register_action("ui.drag", handle_ui_drag)
register_action("ui.hover", _handle_ui_hover)
register_action("ui.grid.get_state", _handle_ui_grid_get_state)
register_action("ui.grid.assert_range", _handle_ui_grid_assert_range)
register_action("ui.grid.ensure_visible", _handle_ui_grid_ensure_visible)
register_action("ui.grid.select_row", _handle_ui_grid_select_row)
register_action("ui.grid.click_row", _handle_ui_grid_click_row)
register_action("ui.grid.right_click_row", _handle_ui_grid_right_click_row)
register_action("ui.grid.double_click_row", _handle_ui_grid_double_click_row)
register_action("ui.grid.select", _handle_ui_grid_select)
register_action("ui.input.ensure_target", _handle_ui_input_ensure_target)
register_action("ui.invoke", _handle_ui_invoke)
register_action("ui.key_sequence", handle_ui_key_sequence)
register_action("ui.text.type_replace_selection", handle_ui_text_type_replace_selection)
register_action("wait", _handle_wait)
