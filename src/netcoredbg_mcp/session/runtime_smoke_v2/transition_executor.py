from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from ..runtime_smoke_correlation import (
    capture_transition_boundary,
    correlation_samples,
    redact_correlation_provenance,
    redact_raw_correlation,
    redact_sensitive_tokens,
    transition_correlation,
    transition_correlation_policy,
)
from .actions import ActionContext, action_id_fallback, dispatch_action
from .diff import compute_diff
from .evidence import blocked_details_from_record
from .metrics import capture_metric_snapshot, finish_transition_metrics
from .probe_dispatcher import (
    ProbeContext,
    dispatch_probe,
    probe_path,
    probe_runs_in_phase,
)
from .probes.app_diagnostics import capture_app_diagnostic_baselines
from .run_confidence import (
    INPUT_MONITOR_ADAPTER,
    blocked_details_for_confidence,
    confidence_from_monitor_result,
    no_operator_confidence_requested,
)
from .timing import sleep_ms

DEFAULT_IDLE_MS = 250
DEFAULT_TRACEPOINT_TIMEOUT_MS = 2000
TRACEPOINT_POLL_MS = 50


async def execute_transition(
    transition: dict[str, Any],
    action_context: ActionContext,
    *,
    timeout_seconds: float | None = None,
    case_identity_tokens: set[str],
) -> tuple[dict[str, Any], int]:
    """Execute one transition and attach its opt-in correlation envelope."""
    policy = transition_correlation_policy(transition)
    result, action_count = await _run_transition(
        transition,
        replace(action_context, correlation_enabled=policy is not None),
        timeout_seconds=timeout_seconds,
    )
    if policy is None:
        return result, action_count
    state = action_context.correlation_state
    if state is not None:
        case_identity_tokens.update(state.pop("transition_sensitive_values", ()))
    enriched = _apply_transition_correlation(result, policy)
    return enriched, action_count


def _apply_transition_correlation(
    result: dict[str, Any],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """Attach the transition envelope and fail closed on a non-comparable run.

    Only current-action samples count: the action itself plus probes that ran in
    the ``after`` phase. A ``before`` probe describes pre-action state and cannot
    certify what the action did.
    """
    probes = result.get("probes")
    after_results = probes.get("after", []) if isinstance(probes, dict) else []
    actions = result.get("actions", [])
    samples = correlation_samples(actions, after_results)
    envelope = transition_correlation(policy, samples)
    if envelope is None:
        return result
    enriched = dict(result)
    enriched["correlation"] = envelope
    if envelope.get("comparison") != "SAME_MEDIA_INSTANCE" and enriched.get("status") == "PASS":
        enriched["status"] = "BLOCKED"
        enriched["reason"] = "media correlation is not comparable"
        enriched["blocked"] = {
            "reason": str(envelope.get("reason") or "media correlation is not comparable"),
            "requested": {"scope": envelope.get("scope"), "sources": envelope.get("sources")},
            "accepted": {"comparison": "SAME_MEDIA_INSTANCE"},
            "next_step": (
                "Observe each required source from independent product evidence "
                "inside one run, debuggee and action window."
            ),
        }
    return enriched


def project_case_correlation(
    transitions: list[dict[str, Any]], sensitive_values: frozenset[str]
) -> None:
    """Project evidence once, after the last source has been observed."""
    fields = ("before", "after", "diff")
    path_bases: dict[str, str] = {}
    used_paths: set[str] = set()
    for transition in transitions:
        for phase in fields:
            for path in transition.get(phase, {}):
                if "correlation" not in transition:
                    used_paths.add(path)
                elif path not in path_bases:
                    base = redact_sensitive_tokens(path, sensitive_values)
                    path_bases[path] = base
                    if base == path:
                        used_paths.add(path)
    paths: dict[str, str] = {}
    for transition in transitions:
        envelope = transition.get("correlation")
        if envelope is None:
            continue
        for phase in fields:
            for path in transition.get(phase, {}):
                if path not in paths:
                    base = path_bases[path]
                    unique = base
                    suffix = 2
                    while unique in used_paths and unique != path:
                        unique = f"{base}#{suffix}"
                        suffix += 1
                    paths[path] = unique
                    used_paths.add(unique)
        for records in (transition["actions"], *transition["probes"].values()):
            for record in records:
                sample = record.get("correlation")
                if isinstance(sample, dict) and isinstance(sample.get("provenance"), dict):
                    sample["provenance"] = redact_correlation_provenance(
                        sample["provenance"], sensitive_values
                    )
                if (path := record.get("path")) in paths:
                    record["path"] = paths[path]
                for field in ("id", "name", "correlation_source", "value", "expected"):
                    if field in record:
                        record[field] = redact_raw_correlation(
                            record[field], sensitive_values=sensitive_values
                        )
        if isinstance(transition.get("id"), str):
            transition["id"] = redact_sensitive_tokens(transition["id"], sensitive_values)
        for phase in fields:
            if phase in transition:
                transition[phase] = {
                    paths[path]: redact_raw_correlation(value, sensitive_values=sensitive_values)
                    for path, value in transition[phase].items()
                }
        for key in ("sources", "missing_sources", "invalid_sources", "ambiguous_sources"):
            if key in envelope:
                envelope[key] = [
                    redact_sensitive_tokens(label, sensitive_values) for label in envelope[key]
                ]
        requested = transition.get("blocked", {}).get("requested", {})
        if "sources" in requested:
            requested["sources"] = envelope["sources"]


async def _run_transition(
    transition: dict[str, Any],
    action_context: ActionContext,
    *,
    timeout_seconds: float | None = None,
) -> tuple[dict[str, Any], int]:
    probes = [dict(probe) for probe in transition.get("probes", [])]
    raw_action = transition.get("action")
    action_for_context = dict(raw_action) if isinstance(raw_action, dict) else {}
    action_context = replace(
        action_context,
        transition_id=str(transition.get("id") or f"transition-{action_context.transition_index}"),
        action_kind=str(action_for_context.get("kind") or "") or None,
        action_id=action_id_fallback(action_for_context),
    )
    # One debuggee generation and clock boundary for the whole transition, so
    # later logging cannot make samples look like a different process.
    capture_transition_boundary(action_context)
    probe_context = ProbeContext(action_context=action_context)
    before_probes = _probes_for_phase(probes, "before")
    after_probes = _probes_for_phase(probes, "after")
    deadline = (
        None if timeout_seconds is None else action_context.clock() + timeout_seconds
    )
    try:
        run_confidence = await _with_remaining_timeout(
            lambda: _collect_run_confidence(
                transition,
                action_context,
                window="before_action",
            ),
            deadline=deadline,
            context=action_context,
        )
    except asyncio.TimeoutError:
        return _timeout_transition_result(transition), 0
    if run_confidence is not None and not run_confidence.get("product_verdict_allowed"):
        return _confidence_blocked_transition_result(
            transition,
            run_confidence=run_confidence,
        ), 0
    try:
        before_results = await _with_remaining_timeout(
            lambda: _collect_probe_results(
                before_probes, probe_context, phase="before"
            ),
            deadline=deadline,
            context=action_context,
        )
    except asyncio.TimeoutError:
        return _timeout_transition_result(transition), 0
    before = _probe_value_map(before_probes, before_results)

    metrics_started = capture_metric_snapshot(action_context)
    action_count = 0
    actions: list[dict[str, Any]] = []
    action_result: dict[str, Any] | None = None
    if action_for_context:
        try:
            if transition_correlation_policy(transition) is not None:
                await _with_remaining_timeout(
                    lambda: capture_app_diagnostic_baselines(after_probes, action_context),
                    deadline=deadline,
                    context=action_context,
                )
            action_result = await _with_remaining_timeout(
                lambda: dispatch_action(
                    dict(action_for_context), action_context, receipt_deadline=deadline
                ),
                deadline=deadline,
                context=action_context,
            )
        except asyncio.TimeoutError:
            return (
                _timeout_transition_result(
                    transition,
                    metrics=finish_transition_metrics(metrics_started, action_context),
                    before=before,
                    before_results=before_results,
                    run_confidence=run_confidence,
                ),
                0,
            )
        action_count = 1
        actions = [action_result]
        if action_result.get("status") != "PASS":
            status = _status_from_records([action_result])
            reason = str(action_result.get("reason") or "action failed")
            if _action_status_expected(action_for_context, status):
                try:
                    settle = await _with_remaining_timeout(
                        lambda: _settle(
                            dict(transition.get("settle") or {}), action_context
                        ),
                        deadline=deadline,
                        context=action_context,
                    )
                except asyncio.TimeoutError:
                    return (
                        _timeout_transition_result(
                            transition,
                            actions=actions,
                            metrics=finish_transition_metrics(
                                metrics_started, action_context
                            ),
                            before=before,
                            before_results=before_results,
                            run_confidence=run_confidence,
                        ),
                        action_count,
                    )
                metrics = finish_transition_metrics(metrics_started, action_context)
                try:
                    after_results = await _with_remaining_timeout(
                        lambda: _collect_probe_results(
                            after_probes, probe_context, phase="after"
                        ),
                        deadline=deadline,
                        context=action_context,
                    )
                except asyncio.TimeoutError:
                    return (
                        _timeout_transition_result(
                            transition,
                            actions=actions,
                            metrics=metrics,
                            before=before,
                            before_results=before_results,
                            settle=settle,
                            run_confidence=run_confidence,
                        ),
                        action_count,
                    )
                after = _probe_value_map(after_probes, after_results)
                diff = compute_diff(before=before, after=after)
                try:
                    (
                        run_confidence,
                        confidence_blocked,
                    ) = await _complete_run_confidence_window(
                        transition,
                        action_context,
                        run_confidence,
                        deadline=deadline,
                        action_result=action_result,
                    )
                except asyncio.TimeoutError:
                    return (
                        _timeout_transition_result(
                            transition,
                            actions=actions,
                            metrics=metrics,
                            before=before,
                            before_results=before_results,
                            settle=settle,
                            run_confidence=run_confidence,
                        ),
                        action_count,
                    )
                if confidence_blocked is not None:
                    return confidence_blocked, action_count
                evidence_status = _status_from_records(
                    [*before_results, *after_results, settle]
                )
                if evidence_status == "FAIL":
                    status = "FAIL"
                    reason = _reason_from_records(
                        [*after_results, *before_results, settle]
                    )
                result = {
                    "id": transition.get("id"),
                    "status": status,
                    "reason": reason,
                    "actions": actions,
                    "metrics": metrics,
                    "settle": settle,
                    "before": before,
                    "after": after,
                    "diff": diff,
                    "probes": {"before": before_results, "after": after_results},
                }
                if status == "BLOCKED":
                    result["blocked"] = _blocked_from_record(action_result)
                if run_confidence is not None:
                    result["run_confidence"] = run_confidence
                return result, action_count
            try:
                (
                    run_confidence,
                    confidence_blocked,
                ) = await _complete_run_confidence_window(
                    transition,
                    action_context,
                    run_confidence,
                    deadline=deadline,
                    action_result=action_result,
                )
            except asyncio.TimeoutError:
                return (
                    _timeout_transition_result(
                        transition,
                        actions=actions,
                        metrics=finish_transition_metrics(
                            metrics_started, action_context
                        ),
                        before=before,
                        before_results=before_results,
                        run_confidence=run_confidence,
                    ),
                    action_count,
                )
            if confidence_blocked is not None and not _preserve_action_result(
                action_result
            ):
                return confidence_blocked, action_count
            result = {
                "id": transition.get("id"),
                "status": status,
                "reason": reason,
                "actions": actions,
                "metrics": finish_transition_metrics(metrics_started, action_context),
                "before": before,
                "after": {},
                "diff": {},
                "probes": {"before": before_results, "after": []},
            }
            if status == "BLOCKED":
                result["blocked"] = _blocked_from_record(action_result)
            if run_confidence is not None:
                result["run_confidence"] = run_confidence
            return result, action_count

    try:
        settle = await _with_remaining_timeout(
            lambda: _settle(dict(transition.get("settle") or {}), action_context),
            deadline=deadline,
            context=action_context,
        )
    except asyncio.TimeoutError:
        return (
            _timeout_transition_result(
                transition,
                actions=actions,
                metrics=finish_transition_metrics(metrics_started, action_context),
                before=before,
                before_results=before_results,
                run_confidence=run_confidence,
            ),
            action_count,
        )
    metrics = finish_transition_metrics(metrics_started, action_context)
    if settle.get("status") != "PASS":
        status = _status_from_records([*before_results, settle])
        reason = _reason_from_records([settle, *before_results])
        try:
            run_confidence, confidence_blocked = await _complete_run_confidence_window(
                transition,
                action_context,
                run_confidence,
                deadline=deadline,
                action_result=action_result,
            )
        except asyncio.TimeoutError:
            return (
                _timeout_transition_result(
                    transition,
                    actions=actions,
                    metrics=metrics,
                    before=before,
                    before_results=before_results,
                    settle=settle,
                    run_confidence=run_confidence,
                ),
                action_count,
            )
        if confidence_blocked is not None:
            return confidence_blocked, action_count
        result = {
            "id": transition.get("id"),
            "status": status,
            "reason": reason,
            "actions": actions,
            "metrics": metrics,
            "settle": settle,
            "before": before,
            "after": {},
            "diff": {},
            "probes": {"before": before_results, "after": []},
            **(
                {"blocked": _blocked_from_record(settle)} if status == "BLOCKED" else {}
            ),
        }
        if run_confidence is not None:
            result["run_confidence"] = run_confidence
        return result, action_count
    try:
        after_results = await _with_remaining_timeout(
            lambda: _collect_probe_results(after_probes, probe_context, phase="after"),
            deadline=deadline,
            context=action_context,
        )
    except asyncio.TimeoutError:
        return (
            _timeout_transition_result(
                transition,
                actions=actions,
                metrics=metrics,
                before=before,
                before_results=before_results,
                settle=settle,
                run_confidence=run_confidence,
            ),
            action_count,
        )
    after = _probe_value_map(after_probes, after_results)
    diff = compute_diff(before=before, after=after)
    try:
        run_confidence, confidence_blocked = await _complete_run_confidence_window(
            transition,
            action_context,
            run_confidence,
            deadline=deadline,
            action_result=action_result,
        )
    except asyncio.TimeoutError:
        return (
            _timeout_transition_result(
                transition,
                actions=actions,
                metrics=metrics,
                before=before,
                before_results=before_results,
                settle=settle,
                run_confidence=run_confidence,
            ),
            action_count,
        )
    if confidence_blocked is not None:
        return confidence_blocked, action_count

    status = _status_from_records([*before_results, *after_results, settle])
    reason = _reason_from_records([*after_results, *before_results, settle])
    blocked_record = _find_blocked_record([*before_results, *after_results])
    result = {
        "id": transition.get("id"),
        "status": status,
        "reason": reason,
        "actions": actions,
        "metrics": metrics,
        "settle": settle,
        "before": before,
        "after": after,
        "diff": diff,
        "probes": {"before": before_results, "after": after_results},
        **(
            {"blocked": _blocked_from_record(blocked_record)}
            if status == "BLOCKED"
            else {}
        ),
    }
    if run_confidence is not None:
        result["run_confidence"] = run_confidence
    return result, action_count


async def _with_remaining_timeout(
    awaitable_factory: Callable[[], Awaitable[Any]],
    *,
    deadline: float | None,
    context: ActionContext,
) -> Any:
    if deadline is None:
        return await awaitable_factory()
    remaining = deadline - context.clock()
    if remaining <= 0:
        raise asyncio.TimeoutError()
    return await asyncio.wait_for(awaitable_factory(), timeout=max(0.001, remaining))


def _timeout_transition_result(
    transition: dict[str, Any],
    *,
    actions: list[dict[str, Any]] | None = None,
    metrics: dict[str, Any] | None = None,
    before: dict[str, Any] | None = None,
    before_results: list[dict[str, Any]] | None = None,
    settle: dict[str, Any] | None = None,
    run_confidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": transition.get("id"),
        "status": "IMPASSE",
        "reason": "elapsed time budget exhausted",
        "actions": list(actions or []),
        "metrics": dict(metrics or {}),
        **({"settle": settle} if settle is not None else {}),
        "before": dict(before or {}),
        "after": {},
        "diff": {},
        "probes": {"before": list(before_results or []), "after": []},
        **({"run_confidence": run_confidence} if run_confidence is not None else {}),
    }


async def _collect_run_confidence(
    transition: dict[str, Any],
    context: ActionContext,
    *,
    window: str,
    action_result: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not no_operator_confidence_requested(context.run_confidence):
        return None
    runner_input = _runner_input_metadata(action_result)
    adapter_kwargs: dict[str, Any] = {
        "case_id": context.case_id,
        "transition_id": transition.get("id"),
        "transition_index": context.transition_index,
        "window": window,
        "input_policy": dict(context.input_policy or {}),
        "run_confidence": dict(context.run_confidence or {}),
        "action": dict(transition.get("action") or {}),
    }
    if runner_input is not None:
        adapter_kwargs["runner_input"] = runner_input
    monitor_result = await context.call_adapter(INPUT_MONITOR_ADAPTER, **adapter_kwargs)
    if runner_input is not None:
        monitor_result = {
            **monitor_result,
            "runner_input": runner_input,
            "action": adapter_kwargs["action"],
        }
    return confidence_from_monitor_result(monitor_result, window=window)


async def _complete_run_confidence_window(
    transition: dict[str, Any],
    context: ActionContext,
    run_confidence: dict[str, Any] | None,
    *,
    deadline: float | None,
    action_result: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if run_confidence is None:
        return None, None
    completed_confidence = await _with_remaining_timeout(
        lambda: _collect_run_confidence(
            transition,
            context,
            window="after_action",
            action_result=action_result,
        ),
        deadline=deadline,
        context=context,
    )
    if completed_confidence is None:
        return run_confidence, None
    if not completed_confidence.get("product_verdict_allowed"):
        return completed_confidence, _confidence_blocked_transition_result(
            transition,
            run_confidence=completed_confidence,
        )
    return completed_confidence, None


def _runner_input_metadata(
    action_result: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(action_result, dict):
        return None
    runner_input = action_result.get("runner_input")
    return dict(runner_input) if isinstance(runner_input, dict) else None


def _preserve_action_result(action_result: dict[str, Any] | None) -> bool:
    return (
        isinstance(action_result, dict)
        and str(action_result.get("status") or "").upper() != "PASS"
    )


def _confidence_blocked_transition_result(
    transition: dict[str, Any],
    *,
    run_confidence: dict[str, Any],
) -> dict[str, Any]:
    blocked = blocked_details_for_confidence(run_confidence)
    return {
        "id": transition.get("id"),
        "status": "BLOCKED",
        "reason": blocked["reason"],
        "actions": [],
        "metrics": {},
        "before": {},
        "after": {},
        "diff": {},
        "probes": {"before": [], "after": []},
        "blocked": blocked,
        "run_confidence": run_confidence,
    }


def _probes_for_phase(probes: list[dict[str, Any]], phase: str) -> list[dict[str, Any]]:
    return [probe for probe in probes if probe_runs_in_phase(probe, phase)]


async def _collect_probe_results(
    probes: list[dict[str, Any]],
    context: ProbeContext,
    *,
    phase: str,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for probe in probes:
        result = await dispatch_probe(probe, context, phase=phase)
        result["path"] = probe_path(probe)
        results.append(result)
    return results


def _probe_value_map(
    probes: list[dict[str, Any]],
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        probe_path(probe): result.get("value")
        for probe, result in zip(probes, results, strict=True)
    }


async def _settle(
    settle: dict[str, Any],
    context: ActionContext,
) -> dict[str, Any]:
    tracepoint_id = settle.get("await_tracepoint_id")
    if tracepoint_id:
        timeout_ms = int(
            settle.get("tracepoint_timeout_ms", DEFAULT_TRACEPOINT_TIMEOUT_MS)
        )
        deadline = context.clock() + (timeout_ms / 1000)
        while context.clock() <= deadline:
            result = await context.call_adapter(
                "debug.tracepoint_status",
                tracepoint_id=str(tracepoint_id),
            )
            if result.get("status") == "PASS" and result.get("hit") is True:
                return {
                    "status": "PASS",
                    "await_tracepoint_id": str(tracepoint_id),
                    "tracepoint_timeout_ms": timeout_ms,
                }
            if context.clock() >= deadline:
                break
            await _sleep_ms(context, TRACEPOINT_POLL_MS)
        return {
            "status": "BLOCKED",
            "reason": "settle condition not met",
            "await_tracepoint_id": str(tracepoint_id),
            "tracepoint_timeout_ms": timeout_ms,
        }

    idle_ms = int(settle.get("idle_ms", DEFAULT_IDLE_MS))
    await _sleep_ms(context, idle_ms)
    return {"status": "PASS", "idle_ms": idle_ms}


async def _sleep_ms(context: ActionContext, idle_ms: int) -> None:
    await sleep_ms(context.clock, idle_ms)


def _action_status_expected(action: dict[str, Any], status: str) -> bool:
    expect = action.get("expect")
    if not isinstance(expect, dict):
        return False
    return str(expect.get("status") or "") == status


def _status_from_records(records: list[dict[str, Any]]) -> str:
    statuses = [str(record.get("status", "PASS")) for record in records]
    if "FAIL" in statuses:
        return "FAIL"
    if "BLOCKED" in statuses:
        return "BLOCKED"
    if "IMPASSE" in statuses:
        return "IMPASSE"
    if any(status != "PASS" for status in statuses):
        return "BLOCKED"
    return "PASS"


def _reason_from_records(records: list[dict[str, Any]]) -> str:
    for preferred_status in ("FAIL", "BLOCKED", "IMPASSE"):
        for record in records:
            if record.get("status") == preferred_status:
                return str(record.get("reason") or preferred_status.lower())
    for record in records:
        status = str(record.get("status", "PASS"))
        if status != "PASS":
            return str(record.get("reason") or f"unexpected record status: {status}")
    return "transition passed"


def _blocked_from_record(record: dict[str, Any]) -> dict[str, Any]:
    return blocked_details_from_record(record)


def _find_blocked_record(records: list[dict[str, Any]]) -> dict[str, Any]:
    for record in records:
        if record.get("status") == "BLOCKED":
            return record
    return {}
