from __future__ import annotations

import inspect
from typing import Any

from ...runtime_smoke_correlation import (
    action_sample_provenance,
    attach_sample_correlation,
    debug_identity_spec,
    raw_correlation_from_values,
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
        and status == "PASS"
    ):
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
    )
    if probe.get("correlation_source"):
        envelope_output["correlation_source"] = str(probe["correlation_source"])
    return envelope_output


async def _read_debug_identity(
    context: Any,
    identity_spec: dict[str, str],
) -> dict[str, Any] | None:
    """Read engine and instance identity from the debuggee, not from the plan.

    Each value comes back through its own evaluate call, so a running target
    exercises ``quick_evaluate`` and a stopped target exercises ``evaluate``.
    """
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
