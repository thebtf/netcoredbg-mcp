from __future__ import annotations

import inspect
from typing import Any

from ...runtime_smoke_correlation import (
    action_sample_provenance,
    attach_sample_correlation,
    debug_identity_spec,
    decode_dap_string_value,
    raw_correlation_from_values,
    redacted_correlation_label,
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
    thread_id, thread_error = _requested_thread_id(probe.get("thread_id"))
    if thread_error is not None:
        return {
            "name": str(probe.get("name") or expression or KIND),
            "kind": KIND,
            "status": "BLOCKED",
            "value": None,
            "reason": thread_error,
        }
    frame_name = probe.get("frame_name")
    correlation_enabled = getattr(context.action_context, "correlation_enabled", False)
    identity_spec = debug_identity_spec(probe) if correlation_enabled else None
    if (
        identity_spec is not None
        and _target_is_running(context)
        and identity_spec.get("composite_expression") != expression
    ):
        return {
            "name": str(probe.get("name") or KIND), "kind": KIND, "status": "BLOCKED",
            "reason": "running identity requires the same composite as the probe expression",
            "value": None,
        }
    result = await _evaluate_probe_expression(
        context, expression, thread_id=thread_id, frame_name=frame_name
    )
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
    identity_metadata: dict[str, Any] = {}
    if identity_spec is not None:
        # Read the identity regardless of the assertion outcome so a failing
        # sample still has its raw value redacted. Eligibility below decides
        # only whether the sample may count in the comparison.
        composite = identity_spec.get("composite_expression")
        separator = identity_spec.get("separator")
        if composite == expression and separator is not None:
            if result.get("status") == "PASS":
                raw_correlation = split_composite_identity(value, separator=separator)
                identity_metadata = _observed_probe_metadata(result)
        else:
            raw_correlation, identity_metadata = await _read_debug_identity(
                context,
                identity_spec,
                thread_id=thread_id,
                frame_name=frame_name,
            )
    if not getattr(context.action_context, "correlation_enabled", False):
        return output
    observed = _observed_probe_metadata(result)
    observed.update(identity_metadata)
    envelope_output = attach_sample_correlation(
        output,
        raw_correlation,
        provenance=action_sample_provenance(
            context.action_context,
            raw_result=observed,
        ),
        context=context.action_context,
        source_label=str(probe.get("correlation_source") or "") or None,
        correlate=status == "PASS",
    )
    if probe.get("correlation_source"):
        envelope_output["correlation_source"] = redacted_correlation_label(
            str(probe["correlation_source"]), raw_correlation
        )
    return envelope_output


def _observed_probe_metadata(result: dict[str, Any]) -> dict[str, Any]:
    """Return only the thread/frame metadata the adapter actually reported.

    A requested ``thread_id`` is an instruction, not an observation, so it is
    never promoted here. A session that reports neither leaves the provenance to
    the live state, exactly as before this option existed.
    """
    observed: dict[str, Any] = {}
    for field in ("thread_id", "frame_id"):
        value, error = _requested_thread_id(result.get(field))
        if value is not None and error is None:
            observed[field] = value
    return observed


def _requested_thread_id(value: Any) -> tuple[int | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None, f"thread_id must be a positive integer, got {value!r}"
    return value, None


async def _read_debug_identity(
    context: Any,
    identity_spec: dict[str, str],
    *,
    thread_id: int | None = None,
    frame_name: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Read engine and instance identity from the debuggee, not from the plan.

    A composite expression is evaluated once, so both ids come from one pause
    window even while the target runs. The separate expressions are only used
    for a stopped target, where ``evaluate`` does not resume the program; on a
    running target without a composite expression no identity is claimed, rather
    than splicing a pair from two independent pauses.

    The observed thread and frame of the read that produced the identity are
    returned with it, so provenance reports the frame the identity came from
    rather than whichever call happened to run first.
    """
    separator = identity_spec.get("separator")
    composite = identity_spec.get("composite_expression")
    if composite is not None and separator is not None:
        result = _normalize_evaluate_result(
            await _evaluate_probe_expression(
                context, composite, thread_id=thread_id, frame_name=frame_name
            )
        )
        if result.get("status") != "PASS":
            return None, {}
        return (
            split_composite_identity(result.get("value"), separator=separator),
            _observed_probe_metadata(result),
        )
    if separator is None and composite is None and _target_is_running(context):
        # Two reads would each pause and resume the target, so the pair could
        # describe two different program states.
        return None, {}
    engine = await _evaluate_probe_expression(
        context, identity_spec["engine_expression"], thread_id=thread_id, frame_name=frame_name
    )
    instance = await _evaluate_probe_expression(
        context, identity_spec["instance_expression"], thread_id=thread_id, frame_name=frame_name
    )
    engine_value = _normalize_evaluate_result(engine)
    instance_value = _normalize_evaluate_result(instance)
    if engine_value.get("status") != "PASS" or instance_value.get("status") != "PASS":
        observed = {
            field: decode_dap_string_value(read.get("value"))
            for field, read in (
                ("media_engine_id", engine_value), ("media_instance_id", instance_value)
            )
            if read.get("status") == "PASS"
        }
        return observed, {}
    # Both reads share the one stopped frame, so the engine read is authoritative
    # and the instance read only fills a field the engine read did not report.
    metadata = _observed_probe_metadata(engine_value)
    for field, value in _observed_probe_metadata(instance_value).items():
        metadata.setdefault(field, value)
    return (
        raw_correlation_from_values(
            engine_value.get("value"),
            instance_value.get("value"),
        ),
        metadata,
    )


def _target_is_running(context: Any) -> bool:
    """Return whether the debuggee is running, i.e. an evaluate would resume it."""
    session = getattr(context, "session", None)
    state = getattr(session, "state", None)
    raw_state = getattr(state, "state", None)
    return str(getattr(raw_state, "value", raw_state) or "").lower() == "running"


async def _evaluate_probe_expression(
    context: Any,
    expression: str,
    *,
    thread_id: int | None = None,
    frame_name: str | None = None,
) -> Any:
    adapters = context.action_context.service_adapters
    if KIND in adapters:
        if thread_id is None:
            return await context.call_adapter(KIND, expression=expression)
        if frame_name is None:
            return await context.call_adapter(KIND, expression=expression, thread_id=thread_id)
        return await context.call_adapter(
            KIND, expression=expression, thread_id=thread_id, frame_name=frame_name
        )
    if thread_id is not None or frame_name is not None:
        return {
            "status": "BLOCKED", "reason": "debug frame selection requires an evaluate adapter",
            "value": None,
        }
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
