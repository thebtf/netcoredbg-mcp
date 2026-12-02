from __future__ import annotations

from typing import Any

from ...runtime_smoke_correlation import (
    action_sample_provenance,
    attach_sample_correlation,
    redact_raw_correlation,
    split_composite_identity,
    trace_boundary_monotonic,
)
from ...tracepoint_policy import (
    SAFE_TRACEPOINT_EXPRESSION_GUIDANCE,
    classify_tracepoint_logs,
    tracepoint_expression_policy_error,
)
from ._common import (
    attach_expected_and_status,
    blocked_probe,
    evidence_ref,
    probe_name,
    service_available,
)


async def handle_debug_tracepoint(
    probe: dict[str, Any],
    context: Any,
    *,
    phase: str,
) -> dict[str, Any]:
    kind = "debug.tracepoint"
    if not service_available(context, kind):
        return _correlate(
            blocked_probe(
                probe,
                kind=kind,
                requested={
                    "file": probe.get("file"),
                    "line": probe.get("line"),
                    "expression": probe.get("expression"),
                },
                next_step="Attach a tracepoint-capable debug adapter before running this probe.",
            ),
            probe,
            context,
            logs=None,
        )

    line, line_error = _optional_int(probe.get("line"), field_name="line")
    if line_error is not None:
        return _correlate(
            _invalid_numeric_probe(probe, kind=kind, reason=line_error),
            probe,
            context,
            logs=None,
        )
    expression = str(probe.get("expression") or "")
    policy_error = tracepoint_expression_policy_error(expression)
    if policy_error is not None:
        return _correlate(
            {
                "name": probe_name(probe, kind),
                "kind": kind,
                "status": "FAIL",
                "classification": "UNSAFE_EXPRESSION",
                "reason": "unsafe tracepoint expression",
                "value": None,
                "accepted": {
                    "expression": SAFE_TRACEPOINT_EXPRESSION_GUIDANCE,
                },
            },
            probe,
            context,
            logs=None,
        )

    result = await context.call_adapter(
        kind,
        file=str(probe.get("file") or ""),
        line=line,
        expression=expression,
        phase=phase,
    )
    status = str(result.get("status", "PASS"))
    logs: list[Any] = list(result.get("logs") or [])
    value = {
        "hit_count": _coerce_int(result.get("hit_count"), default=0),
        "logs": logs,
    }
    if (
        phase == "after"
        and probe.get("correlation_source")
        and getattr(context.action_context, "correlation_enabled", False)
    ):
        boundary = trace_boundary_monotonic(context.action_context)
        current_logs = (
            [] if boundary is None else [entry for entry in logs if _is_after(entry, boundary)]
        )
        value = {"hit_count": len(current_logs), "logs": current_logs}
    output = {
        "name": probe_name(probe, kind),
        "kind": kind,
        "status": status,
        "value": value,
    }
    if result.get("reason"):
        output["reason"] = result["reason"]
    ref = evidence_ref(result)
    if ref:
        output["evidence_ref"] = ref
    classification, classification_reason = classify_tracepoint_logs(value["logs"])
    if classification is not None:
        output["status"] = "BLOCKED"
        output["classification"] = classification
        output["reason"] = classification_reason
        return _correlate(output, probe, context, logs=logs)
    if "expected_hit_count" in probe:
        expected, expected_error = _required_int(
            probe["expected_hit_count"],
            field_name="expected_hit_count",
        )
        if expected_error is not None:
            output["status"] = "FAIL"
            output["reason"] = expected_error
            return _correlate(output, probe, context, logs=logs)
        expected_payload: dict[str, Any] = {"hit_count": expected}
        if probe.get("expected_route"):
            expected_payload["route"] = str(probe["expected_route"])
        output["expected"] = expected_payload
        if (
            phase == "after"
            and status == "PASS"
            and expected > 0
            and value["hit_count"] == 0
            and probe.get("expected_route")
        ):
            output["status"] = "BLOCKED"
            output["classification"] = "NO_ROUTE_HIT"
            output["reason"] = "expected tracepoint route was not hit"
            output["next_step"] = "Verify handler routing before blaming the debugger."
            return _correlate(output, probe, context, logs=logs)
        if phase == "after" and status == "PASS" and value["hit_count"] != expected:
            output["status"] = "FAIL"
            output["reason"] = "tracepoint hit count did not match"
        return _correlate(output, probe, context, logs=logs)
    return _correlate(
        attach_expected_and_status(output, probe=probe, phase=phase, value=value),
        probe,
        context,
        logs=logs,
    )


def _correlate(
    output: dict[str, Any],
    probe: dict[str, Any],
    context: Any,
    *,
    logs: list[Any] | None,
) -> dict[str, Any]:
    """Attach a sample whose identity came from the delivered trace log."""
    if not getattr(context.action_context, "correlation_enabled", False):
        return output
    identity = probe.get("identity")
    separator = identity.get("separator") if isinstance(identity, dict) else None
    tokens: set[str] = set()
    if isinstance(separator, str) and separator:
        for entry in logs or []:
            if not isinstance(entry, dict):
                continue
            value = entry.get("value")
            if isinstance(value, str) and value:
                tokens.add(value)
            raw = split_composite_identity(value, separator=separator)
            if raw is not None:
                tokens.update((raw["media_engine_id"], raw["media_instance_id"]))
    raw_correlation = _raw_correlation_from_logs(probe, logs, context)
    enriched = attach_sample_correlation(
        redact_raw_correlation(output, sensitive_values=frozenset(tokens)),
        raw_correlation,
        provenance=action_sample_provenance(
            context.action_context,
            raw_result={"thread_id": None, "frame_id": None},
        ),
        source_label=str(probe.get("correlation_source") or "") or None,
        correlate=output.get("status") == "PASS",
    )
    if probe.get("correlation_source"):
        enriched["correlation_source"] = str(probe["correlation_source"])
    return enriched


def _raw_correlation_from_logs(
    probe: dict[str, Any],
    logs: list[Any] | None,
    context: Any,
) -> dict[str, Any] | None:
    """Split the newest trace value delivered after this transition's action.

    The trace buffer holds every hit for the tracepoint, so without a boundary a
    transition that produced no hit of its own would inherit the previous
    transition's identity while labelling it with the current action.
    """
    identity = probe.get("identity")
    if not isinstance(identity, dict) or not isinstance(logs, list) or not logs:
        return None
    separator = identity.get("separator")
    if not isinstance(separator, str) or not separator:
        return None
    boundary = trace_boundary_monotonic(getattr(context, "action_context", context))
    if boundary is None:
        return None
    newest = _newest_log_after_boundary(logs, boundary)
    if newest is None:
        return None
    return split_composite_identity(newest.get("value"), separator=separator)


def _newest_log_after_boundary(
    logs: list[Any],
    boundary: float,
) -> dict[str, Any] | None:
    """Return the newest log entry stamped after ``boundary``, if any.

    Entries are stamped with ``time.monotonic`` by the client-side tracepoint
    manager in this same process, so the comparison is clock-skew free and a
    wrapped buffer cannot resurrect an earlier transition's hit.
    """
    return next((entry for entry in reversed(logs) if _is_after(entry, boundary)), None)


def _is_after(entry: Any, boundary: float) -> bool:
    timestamp = entry.get("timestamp") if isinstance(entry, dict) else None
    return (
        isinstance(timestamp, (int, float))
        and not isinstance(timestamp, bool)
        and timestamp > boundary
    )



def _optional_int(value: Any, *, field_name: str) -> tuple[int, str | None]:
    if value in (None, ""):
        return 0, None
    return _required_int(value, field_name=field_name)


def _required_int(value: Any, *, field_name: str) -> tuple[int, str | None]:
    try:
        return int(value), None
    except (TypeError, ValueError):
        return 0, f"invalid {field_name}"


def _coerce_int(value: Any, *, default: int) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


def _invalid_numeric_probe(
    probe: dict[str, Any],
    *,
    kind: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "name": probe_name(probe, kind),
        "kind": kind,
        "status": "FAIL",
        "reason": reason,
        "value": None,
    }
