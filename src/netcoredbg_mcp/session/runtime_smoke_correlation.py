"""Opt-in same-media-instance correlation for runtime smoke v2 transitions.

A transition selects the feature with ``correlation.scope = media_instance`` and
names the sources it needs. Each declared source contributes exactly one sample
envelope. A transition is comparable only when every required source produced a
sample whose media identity was read from the running product, and every sample
shares one bound session/debuggee/run/action provenance.

The plan selects *where* to read an identity (a selector, an expression, a file).
The plan never supplies the identity itself, and raw identity text never reaches
a label, a mapping key or retained evidence: only SHA-256 digests leave this
module.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

CORRELATION_SCHEMA = "netcoredbg.runtime_smoke.correlation.v1"
MEDIA_INSTANCE_SCOPE = "media_instance"
NOT_COMPARABLE = "NOT_COMPARABLE"
SAME_MEDIA_INSTANCE = "SAME_MEDIA_INSTANCE"

# A diagnostic sample is only comparable when the cursor that filtered its read
# came from an independently observed boundary, never from nothing at all.
TRUSTED_BOUNDARY_SOURCES = ("launch", "probe")
UNBOUNDED_DIAGNOSTIC_SOURCE = "unbounded"

_REDACTED = "<redacted correlation identity>"
_RAW_IDENTITY_FIELDS = ("media_engine_id", "media_instance_id")
_SAMPLE_RECORD_KEYS = frozenset({
    "name", "kind", "status", "value", "expected", "reason", "result", "selector",
    "duration_ms", "route", "blocked", "evidence_ref", "correlation_source",
})
_SAMPLE_DISCRIMINATORS = frozenset({"kind", "status", "route"})


def validate_correlation_payload(
    prefix: str,
    payload: Any,
    errors: list[str],
) -> None:
    """Validate an optional transition ``correlation`` policy."""
    if payload is None:
        return
    if not isinstance(payload, Mapping):
        errors.append(f"{prefix}.correlation must be an object")
        return
    unsupported = sorted(set(payload) - {"scope", "required_sources"})
    if unsupported:
        errors.append(f"{prefix}.correlation has unsupported fields: {unsupported}")
    if payload.get("scope") != MEDIA_INSTANCE_SCOPE:
        errors.append(f"{prefix}.correlation.scope must be {MEDIA_INSTANCE_SCOPE}")
    _validate_required_sources(prefix, payload.get("required_sources"), errors)


def _validate_required_sources(prefix: str, value: Any, errors: list[str]) -> None:
    if not isinstance(value, list) or not value:
        errors.append(f"{prefix}.correlation.required_sources must be a non-empty list")
        return
    seen: set[str] = set()
    for index, source in enumerate(value):
        source_path = f"{prefix}.correlation.required_sources[{index}]"
        if not isinstance(source, str) or not source.strip():
            errors.append(f"{source_path} must be a non-empty string")
            continue
        if source in seen:
            errors.append(f"{source_path} duplicates earlier source: {source}")
            continue
        seen.add(source)


def validate_correlation_source(prefix: str, payload: Mapping[str, Any], errors: list[str]) -> None:
    """Validate an optional ``correlation_source`` label on an action or probe."""
    if "correlation_source" not in payload:
        return
    source = payload["correlation_source"]
    if isinstance(source, str) and source.strip():
        return
    errors.append(f"{prefix}.correlation_source must be a non-empty string")


def correlation_source(payload: Mapping[str, Any], *, fallback: str) -> str:
    """Return the declared correlation source, or the structural fallback."""
    source = payload.get("correlation_source")
    if isinstance(source, str) and source.strip():
        return source
    return fallback


def action_sample_provenance(
    context: Any,
    *,
    raw_result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the bound session/debuggee/run/action provenance for one sample."""
    raw_result = raw_result or {}
    session = getattr(context, "session", None)
    state = getattr(session, "state", None)
    thread_value = raw_result.get("thread_id", getattr(state, "current_thread_id", None))
    frame_value = raw_result.get("frame_id", getattr(state, "current_frame_id", None))
    thread_id = _int_or_none(thread_value)
    frame_id = _int_or_none(frame_value)
    invalid_optional_fields: list[str] = []
    if thread_value is not None and thread_id is None:
        invalid_optional_fields.append("thread_id")
    if frame_value is not None and frame_id is None:
        invalid_optional_fields.append("frame_id")
    provenance: dict[str, Any] = {
        "session_id": _text_or_none(getattr(session, "session_id", None)),
        "debuggee": _bound_or_live_debuggee(context, state),
        "run": {
            "id": _text_or_none(getattr(context, "run_id", None)),
            "case_id": _text_or_none(getattr(context, "case_id", None)),
            "transition_id": _text_or_none(getattr(context, "transition_id", None)),
            "transition_index": _int_or_none(getattr(context, "transition_index", None)),
            "action": {
                "id": _text_or_none(getattr(context, "action_id", None)),
                "kind": _text_or_none(getattr(context, "action_kind", None)),
            },
        },
        "thread_id": thread_id,
        "frame_id": frame_id,
    }
    if invalid_optional_fields:
        provenance["invalid_optional_fields"] = invalid_optional_fields
    return provenance


def attach_sample_correlation(
    result: dict[str, Any],
    raw_correlation: Any,
    *,
    provenance: Mapping[str, Any],
    source_label: str | None = None,
    boundary_source: str | None = None,
    correlate: bool = True,
    context: Any = None,
    extra_sensitive_values: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Redact raw identity from ``result`` and attach its sample envelope.

    ``correlate=False`` keeps a failed sample out of the comparison while still
    redacting the identity the probe just read, so a failing assertion can never
    echo raw identity back to the caller.
    """
    raw_values = _raw_media_identity_values(raw_correlation)
    media_identity, reason = _media_identity(raw_correlation)
    if not correlate:
        media_identity = None
        reason = "sample is not eligible for correlation"
    if media_identity is not None and boundary_source is not None:
        if boundary_source not in TRUSTED_BOUNDARY_SOURCES:
            media_identity = None
            reason = "diagnostic freshness boundary was not independently observed"
    emitted_values = _provenance_scalar_values(provenance)
    if source_label is not None:
        emitted_values.add(source_label)
    if media_identity is not None and raw_values & emitted_values:
        media_identity = None
        reason = "media identity collides with emitted provenance"
    sensitive_values = raw_values | extra_sensitive_values
    state = getattr(context, "correlation_state", None)
    if isinstance(state, dict) and sensitive_values:
        state.setdefault("transition_sensitive_values", set()).update(sensitive_values)
    pattern = _sensitive_pattern(sensitive_values)
    output = _redact(result, pattern, False, preserve_keys=_SAMPLE_RECORD_KEYS)
    for key in _SAMPLE_DISCRIMINATORS & result.keys():
        output[key] = result[key]
    envelope: dict[str, Any] = {
        "schema": CORRELATION_SCHEMA,
        "status": "OBSERVED" if media_identity is not None else NOT_COMPARABLE,
        "provenance": redact_correlation_provenance(_copy_provenance(provenance), sensitive_values),
        "media_identity": media_identity,
    }
    if reason is not None:
        envelope["reason"] = reason
    output["correlation"] = envelope
    return output


def transition_correlation(
    policy: Mapping[str, Any] | None,
    samples: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Compare one sample per required source; return the transition envelope."""
    if policy is None:
        return None

    required_sources = [str(source) for source in policy.get("required_sources", [])]
    selected: dict[str, list[Mapping[str, Any]]] = {source: [] for source in required_sources}
    for sample in samples:
        source = str(sample.get("correlation_source") or "")
        if source in selected:
            selected[source].append(sample)

    missing = [source for source in required_sources if not selected[source]]
    ambiguous = [source for source in required_sources if len(selected[source]) > 1]
    invalid = [
        source
        for source in required_sources
        if len(selected[source]) == 1 and _sample_status(selected[source][0]) != "OBSERVED"
    ]
    if missing or ambiguous or invalid:
        return _not_comparable(
            required_sources,
            reason="required correlation identity is unavailable",
            missing_sources=missing,
            invalid_sources=invalid,
            ambiguous_sources=ambiguous,
        )

    envelopes = [selected[source][0]["correlation"] for source in required_sources]
    identities = [envelope["media_identity"] for envelope in envelopes]
    provenance = [envelope["provenance"] for envelope in envelopes]
    if not _same_core_provenance(provenance) or not _same_identity(identities):
        return _not_comparable(required_sources, reason="correlation tuples are unequal")

    return {
        "schema": CORRELATION_SCHEMA,
        "scope": MEDIA_INSTANCE_SCOPE,
        "status": "PASS",
        "comparison": SAME_MEDIA_INSTANCE,
        "identity": dict(identities[0]),
        "sources": required_sources,
    }


def transition_correlation_policy(transition: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the validated opt-in policy of one transition, or ``None``."""
    policy = transition.get("correlation")
    if not isinstance(policy, Mapping):
        return None
    return dict(policy)


def correlation_samples(
    actions: Sequence[Mapping[str, Any]],
    probe_results: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Collect correlatable records contributed by one transition."""
    samples: list[Mapping[str, Any]] = []
    for record in (*actions, *probe_results):
        if isinstance(record.get("correlation"), Mapping) and record.get("correlation_source"):
            samples.append(record)
    return samples


def parse_receipt_correlation(raw_text: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Parse a handler-written receipt into a raw correlation plus its evidence.

    The controlled application writes a monotonically numbered receipt from its
    own event handler. Only a well-formed, forward-numbered receipt is accepted;
    anything else yields ``(None, evidence)`` so the sample stays unobservable.
    """
    evidence: dict[str, Any] = {"receipt": "unreadable"}
    text = (raw_text or "").strip()
    if not text:
        return None, evidence
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        evidence["receipt"] = "not_json"
        return None, evidence
    if not isinstance(parsed, Mapping):
        evidence["receipt"] = "not_object"
        return None, evidence

    sequence = parsed.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
        evidence["receipt"] = "missing_sequence"
        return None, evidence
    evidence["sequence"] = sequence

    engine = _text_or_none(parsed.get("media_engine_id"))
    instance = _text_or_none(parsed.get("media_instance_id"))
    if engine is None or instance is None:
        evidence["receipt"] = "missing_identity"
        return None, evidence
    if parsed.get("schema") != CORRELATION_SCHEMA:
        evidence["receipt"] = "schema_mismatch"
        return None, evidence

    evidence["receipt"] = "parsed"
    return {
        "schema": CORRELATION_SCHEMA,
        "media_engine_id": engine,
        "media_instance_id": instance,
    }, evidence


def capture_transition_boundary(context: Any) -> None:
    """Bind one live debuggee generation for a transition.

    The correlation state is owned by the runner and therefore shared by every
    transition of a plan. The boundary is replaced here, at the start of each
    transition, and then stays fixed across that transition's samples: ordinary
    logging between the action and an after-probe must not look like a different
    debuggee, and a later transition must not inherit an earlier action's
    boundary.
    """
    state = getattr(context, "correlation_state", None)
    if not isinstance(state, dict):
        return
    session = getattr(context, "session", None)
    session_state = getattr(session, "state", None)
    epoch = getattr(session_state, "activity_epoch", None)
    session_id = _text_or_none(getattr(session, "session_id", None))
    pid = _int_or_none(getattr(session_state, "process_id", None))
    previous = state.get("provenance_boundary")
    if (
        not isinstance(previous, dict)
        or previous["epoch"] is not epoch
        or previous["session_id"] != session_id
        or previous["pid"] != pid
    ):
        state.pop("receipt_sequences", None)
    state.pop("receipt_baselines", None)
    state["provenance_boundary"] = {
        "session_id": session_id,
        "pid": pid,
        "sequence": _int_or_none(getattr(session_state, "output_sequence", None)),
        # Object identity is stable for one debuggee epoch and changes when the
        # manager replaces per-debuggee state.
        "generation": None if epoch is None else _sha256(str(id(epoch)))[:16],
        "epoch": epoch,
    }
    # The pre-action file baseline belongs to one path for one transition.
    state["diagnostic_baselines"] = {}
    state.pop("transition_sensitive_values", None)
    state.pop("trace_boundary_monotonic", None)


def mark_action_boundary(context: Any) -> None:
    state = getattr(context, "correlation_state", None)
    if isinstance(state, dict):
        state["trace_boundary_monotonic"] = time.monotonic()


def transition_provenance_boundary(context: Any) -> Mapping[str, Any] | None:
    state = getattr(context, "correlation_state", None)
    if not isinstance(state, dict):
        return None
    boundary = state.get("provenance_boundary")
    return boundary if isinstance(boundary, Mapping) else None


def trace_boundary_monotonic(context: Any) -> float | None:
    """Return the instant before this transition's action, in monotonic seconds."""
    state = getattr(context, "correlation_state", None)
    if not isinstance(state, dict):
        return None
    value = state.get("trace_boundary_monotonic")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def record_diagnostic_baseline(
    state: Mapping[str, Any] | None,
    path_key: str,
    baseline: Mapping[str, Any],
) -> None:
    """Record the pre-action state of one diagnostics file for this transition.

    ``present=False`` is a real observation: the file did not exist before the
    action, so any later file at that path was produced by this transition.
    """
    if not isinstance(state, dict) or not path_key:
        return
    baselines = state.setdefault("diagnostic_baselines", {})
    if not isinstance(baselines, dict):
        return
    baselines[path_key] = dict(baseline)


def diagnostic_baseline(
    state: Mapping[str, Any] | None,
    path_key: str,
) -> Mapping[str, Any] | None:
    """Return one path's pre-action baseline, or ``None`` when it was not observed."""
    if not isinstance(state, dict) or not path_key:
        return None
    baselines = state.get("diagnostic_baselines")
    if not isinstance(baselines, dict):
        return None
    entry = baselines.get(path_key)
    return entry if isinstance(entry, Mapping) else None


def record_receipt_baseline(
    state: Mapping[str, Any] | None,
    selector_key: str,
    sequence: int | None,
    *,
    observed: bool,
) -> None:
    """Record the pre-action receipt baseline for one selector.

    ``observed=False`` means the read itself failed, so nothing can be certified.
    ``observed=True`` with ``sequence=None`` is a real observation: the app had
    no receipt yet, which is the honest first-run baseline.
    """
    if not isinstance(state, dict):
        return
    baselines = state.setdefault("receipt_baselines", {})
    if not isinstance(baselines, dict):
        return
    baselines[selector_key] = {
        "observed": bool(observed),
        "sequence": _int_or_none(sequence),
    }


def receipt_baseline(
    state: Mapping[str, Any] | None,
    selector_key: str,
) -> tuple[bool, int | None]:
    """Return ``(observed, sequence)`` for one selector's pre-action baseline."""
    if not isinstance(state, dict):
        return False, None
    baselines = state.get("receipt_baselines")
    if not isinstance(baselines, dict):
        return False, None
    entry = baselines.get(selector_key)
    if not isinstance(entry, Mapping) or entry.get("observed") is not True:
        return False, None
    sequence = entry.get("sequence")
    if isinstance(sequence, int) and not isinstance(sequence, bool):
        return True, sequence
    return True, None


def advance_receipt_sequence(
    state: Mapping[str, Any] | None,
    selector_key: str,
    sequence: int,
) -> int | None:
    """Record an accepted receipt sequence and return the highest one so far.

    The store only ever moves forward. A lower sequence read after a higher one
    is a stale snapshot, so it must not lower the floor that the next read is
    compared against.
    """
    if not isinstance(state, dict):
        return None
    store = state.setdefault("receipt_sequences", {})
    if not isinstance(store, dict):
        return None
    previous = store.get(selector_key)
    highest = previous if isinstance(previous, int) and not isinstance(previous, bool) else None
    if highest is None or sequence > highest:
        store[selector_key] = sequence
    return highest



def debug_identity_spec(payload: Mapping[str, Any]) -> dict[str, str] | None:
    """Return the declared read-only identity expressions of a debug probe.

    A ``composite_expression`` plus ``separator`` reads both ids in one evaluate
    window, which is the only safe shape for a running target. The separate
    engine/instance expressions stay valid for a stopped target, where an
    evaluate does not resume the program.
    """
    identity = payload.get("identity")
    if not isinstance(identity, Mapping):
        return None
    engine = _text_or_none(identity.get("engine_expression"))
    instance = _text_or_none(identity.get("instance_expression"))
    composite = _text_or_none(identity.get("composite_expression"))
    separator = _text_or_none(identity.get("separator"))
    if composite is not None and separator is not None:
        spec = {"composite_expression": composite, "separator": separator}
        if engine is not None and instance is not None:
            spec["engine_expression"] = engine
            spec["instance_expression"] = instance
        return spec
    if engine is None or instance is None:
        return None
    return {"engine_expression": engine, "instance_expression": instance}


def split_composite_identity(
    value: Any,
    *,
    separator: str,
) -> dict[str, Any] | None:
    """Split one debuggee-read composite value into a raw correlation.

    The value is first decoded from its DAP scalar form, so a JSON-quoted string
    read from the product compares equal to the same unquoted identity written by
    an application handler.
    """
    decoded = decode_dap_string_value(value)
    if not isinstance(decoded, str) or not separator:
        return None
    engine, found, instance = decoded.partition(separator)
    if not found:
        return None
    # The composite scalar was decoded once already: decoding its components a
    # second time would strip quotes that are part of a real identity, so the
    # same product identity would hash differently from its receipt.
    return _raw_correlation_from_decoded(engine, instance)


def decode_dap_string_value(value: Any) -> Any:
    """Decode a JSON-quoted string scalar, and only that.

    ``"a|b"`` becomes ``a|b``; a plain ``a|b`` and any non-string are returned
    unchanged, so an identity that legitimately starts with a quote is untouched
    unless it is also a well-formed, fully-quoted JSON string.
    """
    text = _text_or_none(value)
    if text is None or len(text) < 2 or not text.startswith('"') or not text.endswith('"'):
        return value
    try:
        decoded = json.loads(text)
    except json.JSONDecodeError:
        return value
    return decoded if isinstance(decoded, str) else value


def raw_correlation_from_values(engine: Any, instance: Any) -> dict[str, Any] | None:
    """Build a raw correlation from two debuggee-read values.

    Both values are decoded from their DAP scalar form first, so a quoted
    product value and an unquoted one compare equal.
    """
    return _raw_correlation_from_decoded(
        decode_dap_string_value(engine),
        decode_dap_string_value(instance),
    )


def _raw_correlation_from_decoded(engine: Any, instance: Any) -> dict[str, Any] | None:
    """Build a raw correlation from components a caller already decoded."""
    engine_text = _text_or_none(engine)
    instance_text = _text_or_none(instance)
    if engine_text is None or instance_text is None:
        return None
    return {
        "schema": CORRELATION_SCHEMA,
        "media_engine_id": engine_text,
        "media_instance_id": instance_text,
    }


def redact_raw_correlation(
    value: Any,
    *,
    sensitive_values: frozenset[str] = frozenset(),
    redact_condition_values: bool = False,
) -> Any:
    """Recursively remove raw media identity fields and literals."""
    return _redact(value, _sensitive_pattern(sensitive_values), redact_condition_values)


def _redact(
    value: Any,
    pattern: re.Pattern[str] | None,
    redact_condition_values: bool,
    *,
    preserve_keys: frozenset[str] = frozenset(),
) -> Any:
    if isinstance(value, dict):
        is_condition_metadata = isinstance(value.get("jsonpath"), str)
        condition_values_are_sensitive = is_condition_metadata and (
            redact_condition_values or _condition_targets_raw_media_identity(value)
        )
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if _is_raw_media_identity_field(key, item) or (
                condition_values_are_sensitive and key in {"expected", "value"}
            ):
                continue
            if pattern is not None and isinstance(key, str) and key not in preserve_keys:
                key = _unambiguous_key(pattern.sub(_REDACTED, key), redacted)
            redacted[key] = _redact(item, pattern, redact_condition_values)
        if condition_values_are_sensitive and any(key in value for key in {"expected", "value"}):
            redacted["redacted_fields"] = [key for key in ("expected", "value") if key in value]
        return redacted
    if isinstance(value, list):
        return [_redact(item, pattern, redact_condition_values) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact(item, pattern, redact_condition_values) for item in value)
    if isinstance(value, str) and pattern is not None:
        return pattern.sub(_REDACTED, value)
    return value


def redact_correlation_provenance(
    provenance: Mapping[str, Any], sensitive_values: frozenset[str]
) -> dict[str, Any]:
    pattern = _sensitive_pattern(sensitive_values)

    def redact_value(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: redact_value(item) for key, item in value.items()}
        if isinstance(value, str) and pattern is not None:
            return pattern.sub(_REDACTED, value)
        return value

    return redact_value(provenance)


def redact_sensitive_tokens(value: str, sensitive_values: frozenset[str]) -> str:
    """Replace whole-token occurrences of raw identity text."""
    pattern = _sensitive_pattern(sensitive_values)
    return value if pattern is None else pattern.sub(_REDACTED, value)


def _sensitive_pattern(sensitive_values: frozenset[str]) -> re.Pattern[str] | None:
    if not sensitive_values:
        return None
    variants = {
        variant
        for candidate in sensitive_values
        if candidate
        for variant in (
            candidate,
            json.dumps(candidate, ensure_ascii=True)[1:-1],
            json.dumps(candidate, ensure_ascii=False)[1:-1],
        )
    }
    if not variants:
        return None
    alternatives = "|".join(re.escape(item) for item in sorted(variants, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{alternatives})(?![A-Za-z0-9_])")


def redacted_correlation_label(label: str, raw_correlation: Any) -> str:
    """Return a correlation label with any observed raw identity removed.

    A caller that writes its own ``correlation_source`` after the sample was
    attached bypasses the sample redaction, so the label has to be sanitized
    with the same observed values the sample used.
    """
    return redact_sensitive_tokens(label, _raw_media_identity_values(raw_correlation))


def _unambiguous_key(key: str, taken: Mapping[Any, Any]) -> str:
    """Return ``key``, suffixed only as far as needed to stay distinct."""
    if key not in taken:
        return key
    index = 2
    while f"{key}#{index}" in taken:
        index += 1
    return f"{key}#{index}"


def _is_raw_media_identity_field(key: str, value: Any) -> bool:
    if key in _RAW_IDENTITY_FIELDS:
        return True
    if key != "correlation" or not isinstance(value, Mapping):
        return False
    return value.get("schema") == CORRELATION_SCHEMA or (
        "media_engine_id" in value and "media_instance_id" in value
    )


def _condition_targets_raw_media_identity(value: Mapping[str, Any]) -> bool:
    jsonpath = value.get("jsonpath")
    return isinstance(jsonpath, str) and any(field in jsonpath for field in _RAW_IDENTITY_FIELDS)


def _raw_media_identity_values(value: Any) -> frozenset[str]:
    if not isinstance(value, Mapping):
        return frozenset()
    return frozenset(
        raw
        for field in _RAW_IDENTITY_FIELDS
        if (raw := _text_or_none(value.get(field))) is not None
    )


def _provenance_scalar_values(value: Any) -> set[str]:
    if isinstance(value, Mapping):
        return {scalar for item in value.values() for scalar in _provenance_scalar_values(item)}
    if isinstance(value, (list, tuple, set)):
        return {scalar for item in value for scalar in _provenance_scalar_values(item)}
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return {str(value)}
    return set()


def _media_identity(value: Any) -> tuple[dict[str, str] | None, str | None]:
    if not isinstance(value, Mapping):
        return None, "product media identity was not observed"
    if value.get("schema") != CORRELATION_SCHEMA:
        return None, f"correlation.schema must be {CORRELATION_SCHEMA}"
    engine = _text_or_none(value.get("media_engine_id"))
    media = _text_or_none(value.get("media_instance_id"))
    if engine is None or media is None:
        return None, "media_engine_id and media_instance_id are required"
    return {
        "media_engine_sha256": _sha256(engine),
        "media_instance_sha256": _sha256(media),
    }, None


def _debuggee_generation(state: Any) -> str | None:
    """Return a stable per-debuggee-generation token.

    The manager replaces per-debuggee state on each new adapter/debuggee, so the
    identity of that state object is stable for one process generation. Deriving
    a short digest keeps the token opaque while making it comparable.
    """
    epoch = getattr(state, "activity_epoch", None)
    if epoch is None:
        return None
    return _sha256(str(id(epoch)))[:16]


def _bound_or_live_debuggee(context: Any, state: Any) -> dict[str, Any]:
    """Return the transition's captured debuggee identity, else the live one.

    The captured boundary is what makes ordinary DAP output between the action
    and an after-probe irrelevant: every sample of one transition reports the
    same pid/generation even though the live output cursor advanced.
    """
    live = {
        "pid": _int_or_none(getattr(state, "process_id", None)),
        "generation": _debuggee_generation(state),
    }
    boundary = transition_provenance_boundary(context)
    if boundary is None:
        return {**live, "generation_state": "live"}
    session = getattr(context, "session", None)
    if (
        boundary.get("session_id") != _text_or_none(getattr(session, "session_id", None))
        or boundary.get("pid") != live["pid"]
        or boundary.get("epoch") is not getattr(state, "activity_epoch", None)
    ):
        return {}
    return {
        "pid": live["pid"],
        "sequence": _int_or_none(boundary.get("sequence")),
        "generation": _text_or_none(boundary.get("generation")),
        "generation_state": "bound",
    }


def _copy_provenance(value: Mapping[str, Any]) -> dict[str, Any]:
    debuggee = value.get("debuggee")
    run = value.get("run")
    action = run.get("action") if isinstance(run, Mapping) else None
    copied: dict[str, Any] = {
        "session_id": _text_or_none(value.get("session_id")),
        "debuggee": {
            "pid": _int_or_none(debuggee.get("pid") if isinstance(debuggee, Mapping) else None),
            "sequence": _int_or_none(
                debuggee.get("sequence") if isinstance(debuggee, Mapping) else None
            ),
            "generation": _text_or_none(
                debuggee.get("generation") if isinstance(debuggee, Mapping) else None
            ),
        },
        "run": {
            "id": _text_or_none(run.get("id") if isinstance(run, Mapping) else None),
            "case_id": _text_or_none(run.get("case_id") if isinstance(run, Mapping) else None),
            "transition_id": _text_or_none(
                run.get("transition_id") if isinstance(run, Mapping) else None
            ),
            "transition_index": _int_or_none(
                run.get("transition_index") if isinstance(run, Mapping) else None
            ),
            "action": {
                "id": _text_or_none(action.get("id") if isinstance(action, Mapping) else None),
                "kind": _text_or_none(action.get("kind") if isinstance(action, Mapping) else None),
            },
        },
        "thread_id": _int_or_none(value.get("thread_id")),
        "frame_id": _int_or_none(value.get("frame_id")),
    }
    invalid_optional_fields = value.get("invalid_optional_fields")
    if isinstance(invalid_optional_fields, list) and all(
        isinstance(field, str) for field in invalid_optional_fields
    ):
        copied["invalid_optional_fields"] = list(invalid_optional_fields)
    return copied


def _sample_status(sample: Mapping[str, Any]) -> str:
    correlation = sample.get("correlation")
    if not isinstance(correlation, Mapping):
        return NOT_COMPARABLE
    return str(correlation.get("status") or NOT_COMPARABLE)


def _same_core_provenance(provenance: Sequence[Mapping[str, Any]]) -> bool:
    if not provenance:
        return False
    first = _core_provenance_tuple(provenance[0])
    return first is not None and all(
        _core_provenance_tuple(candidate) == first for candidate in provenance[1:]
    )


def _core_provenance_tuple(
    value: Mapping[str, Any],
) -> tuple[str, int, str, str, str, str, int, str, str] | None:
    debuggee = value.get("debuggee")
    run = value.get("run")
    action = run.get("action") if isinstance(run, Mapping) else None
    if value.get("invalid_optional_fields"):
        return None
    # The debuggee is identified by process plus generation. The output cursor is
    # deliberately absent: ordinary logging advances it without changing which
    # process produced the sample.
    fields = (
        _text_or_none(value.get("session_id")),
        _int_or_none(debuggee.get("pid") if isinstance(debuggee, Mapping) else None),
        _text_or_none(debuggee.get("generation") if isinstance(debuggee, Mapping) else None),
        _text_or_none(run.get("id") if isinstance(run, Mapping) else None),
        _text_or_none(run.get("case_id") if isinstance(run, Mapping) else None),
        _text_or_none(run.get("transition_id") if isinstance(run, Mapping) else None),
        _int_or_none(run.get("transition_index") if isinstance(run, Mapping) else None),
        _text_or_none(action.get("id") if isinstance(action, Mapping) else None),
        _text_or_none(action.get("kind") if isinstance(action, Mapping) else None),
    )
    if any(field is None for field in fields):
        return None
    return fields  # type: ignore[return-value]


def _same_identity(identities: Sequence[Mapping[str, Any]]) -> bool:
    if not identities:
        return False
    first = dict(identities[0])
    return all(dict(candidate) == first for candidate in identities[1:])


def _not_comparable(
    sources: Sequence[str],
    *,
    reason: str,
    missing_sources: Sequence[str] | None = None,
    invalid_sources: Sequence[str] | None = None,
    ambiguous_sources: Sequence[str] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "schema": CORRELATION_SCHEMA,
        "scope": MEDIA_INSTANCE_SCOPE,
        "status": "BLOCKED",
        "comparison": NOT_COMPARABLE,
        "reason": reason,
        "sources": list(sources),
    }
    if missing_sources:
        result["missing_sources"] = list(missing_sources)
    if invalid_sources:
        result["invalid_sources"] = list(invalid_sources)
    if ambiguous_sources:
        result["ambiguous_sources"] = list(ambiguous_sources)
    return result


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _text_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value
