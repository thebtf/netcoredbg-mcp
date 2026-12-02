from __future__ import annotations

import inspect
from typing import Any

from ...runtime_smoke_correlation import (
    action_sample_provenance,
    attach_sample_correlation,
    debug_identity_spec,
    raw_correlation_from_values,
    split_composite_identity,
)

KIND = "debug.evaluate"


async def handle_debug_evaluate(
    probe: dict[str, Any],
    context: Any,
    *,
    phase: str,
) -> dict[str, Any]:
    expression = str(probe.get("expression") or "")
    result = await _evaluate_probe_expression(context, expression)
    result = _normalize_evaluate_result(result)
    status = str(result.get("status", "PASS"))
    value = result.get("value")
    expected = probe.get("expected")
    if phase == "after" and "expected" in probe and status == "PASS" and value != expected:
        status = "FAIL"
    output = {
        "name": str(probe.get("name") or expression or KIND),
        "kind": KIND,
        "status": status,
        "value": value,
    }
    if "expected" in probe:
        output["expected"] = expected
    if status == "FAIL":
        output["reason"] = result.get("reason", "expected value did not match")
    if status == "BLOCKED":
        output["reason"] = result.get("reason", "debug evaluation blocked")

    raw_correlation = None
    identity_spec = debug_identity_spec(probe)
    if (
        getattr(context.action_context, "correlation_enabled", False)
        and identity_spec is not None
    ):
        # Read the identity regardless of the assertion outcome so a failing
        # sample still has its raw value redacted. Eligibility below decides
        # only whether the sample may count in the comparison.
        raw_correlation = await _read_debug_identity(context, identity_spec)
    if not getattr(context.action_context, "correlation_enabled", False):
        return output
    envelope_output = attach_sample_correlation(
        output,
        raw_correlation,
        provenance=action_sample_provenance(
            context.action_context,
            raw_result=result,
        ),
        source_label=str(probe.get("correlation_source") or "") or None,
        correlate=status == "PASS",
    )
    if probe.get("correlation_source"):
        envelope_output["correlation_source"] = str(probe["correlation_source"])
    return envelope_output


async def _read_debug_identity(
    context: Any,
    identity_spec: dict[str, str],
) -> dict[str, Any] | None:
    """Read engine and instance identity from the debuggee, not from the plan.

    A composite expression is evaluated once, so both ids come from one pause
    window even while the target runs. The separate expressions are only used
    for a stopped target, where ``evaluate`` does not resume the program; on a
    running target without a composite expression no identity is claimed, rather
    than splicing a pair from two independent pauses.
    """
    separator = identity_spec.get("separator")
    composite = identity_spec.get("composite_expression")
    if composite is not None and separator is not None:
        result = _normalize_evaluate_result(
            await _evaluate_probe_expression(context, composite)
        )
        if result.get("status") != "PASS":
            return None
        return split_composite_identity(result.get("value"), separator=separator)
    if separator is None and composite is None and _target_is_running(context):
        # Two reads would each pause and resume the target, so the pair could
        # describe two different program states.
        return None
    engine = await _evaluate_probe_expression(context, identity_spec["engine_expression"])
    instance = await _evaluate_probe_expression(
        context, identity_spec["instance_expression"]
    )
    engine_value = _normalize_evaluate_result(engine)
    instance_value = _normalize_evaluate_result(instance)
    if engine_value.get("status") != "PASS" or instance_value.get("status") != "PASS":
        return None
    return raw_correlation_from_values(
        engine_value.get("value"),
        instance_value.get("value"),
    )


def _target_is_running(context: Any) -> bool:
    """Return whether the debuggee is running, i.e. an evaluate would resume it."""
    session = getattr(context, "session", None)
    state = getattr(session, "state", None)
    raw_state = getattr(state, "state", None)
    return str(getattr(raw_state, "value", raw_state) or "").lower() == "running"


async def _evaluate_probe_expression(context: Any, expression: str) -> Any:
    adapters = context.action_context.service_adapters
    if KIND in adapters:
        return await context.call_adapter(KIND, expression=expression)
    evaluate = getattr(context.session, "evaluate_expression", None)
    if evaluate is None:
        return {
            "status": "BLOCKED",
            "reason": "no stopped frame",
            "value": None,
        }
    result = evaluate(expression)
    if inspect.isawaitable(result):
        return await result
    return result


def _normalize_evaluate_result(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {"status": "PASS", "value": result}
    normalized = dict(result)
    if "status" not in normalized:
        if "error" in normalized:
            normalized["status"] = "BLOCKED"
            normalized.setdefault("reason", str(normalized["error"]))
        else:
            normalized["status"] = "PASS"
    elif str(normalized["status"]).upper() in {"OK", "SUCCESS"}:
        normalized["status"] = "PASS"
    if "value" not in normalized:
        normalized["value"] = normalized.get("result")
    return normalized
