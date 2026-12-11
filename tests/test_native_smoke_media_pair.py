import hashlib
import json

import pytest

from .native_smoke_media_pair import (
    DELTA,
    EvidenceError,
    MediaCase,
    assert_comparison,
    check_public_text,
    public_replies,
)

SCHEMA = "netcoredbg.runtime_smoke.correlation.v1"
IDENTITY = ("candidate-engine", "receiver-A")
CONFLICT = ("candidate-engine", "previous-receiver")
LABELS = ["play-action", "engine-state", "play-handler", "app-state"]


def fixture_digests(identity):
    return dict(
        zip(
            ("media_engine_sha256", "media_instance_sha256"),
            [hashlib.sha256(value.encode()).hexdigest() for value in identity],
            strict=True,
        )
    )


def emitted_comparison(name):
    case = MediaCase(
        name, "run-19", 321, IDENTITY, 12, "session-3", CONFLICT if name == "conflict" else None
    )
    source_rows = []
    for label in LABELS:
        identity = CONFLICT if label == "app-state" and name == "conflict" else IDENTITY
        source = {
            "correlation_source": label,
            "status": "PASS",
            "correlation": {
                "schema": SCHEMA,
                "status": "OBSERVED",
                "media_identity": fixture_digests(identity),
                "provenance": {
                    "session_id": "session-3",
                    "debuggee": {"pid": 321, "generation": "original"},
                    "run": {
                        "id": "run-19",
                        "case_id": name,
                        "transition_id": "play",
                        "transition_index": 0,
                        "action": {"id": "play-action", "kind": "ui.invoke"},
                    },
                    "thread_id": 12,
                    "frame_id": 42,
                },
            },
        }
        source_rows.append(source)
    summary = {
        "schema": SCHEMA,
        "scope": "media_instance",
        "status": "PASS",
        "comparison": "SAME_MEDIA_INSTANCE",
        "identity": fixture_digests(IDENTITY),
        "sources": LABELS.copy(),
    }
    status = "PASS"
    if name in {"missing", "stale", "conflict"}:
        status = "BLOCKED"
        summary.update(status="BLOCKED", comparison="NOT_COMPARABLE", identity=None)
        if name == "missing":
            summary["sources"].append("absent-source")
            summary["missing_sources"] = ["absent-source"]
        elif name == "stale":
            summary["invalid_sources"] = ["app-state"]
            source_rows[-1]["correlation"].update(status="NOT_COMPARABLE", media_identity=None)
        else:
            summary["reason"] = "correlation tuples are unequal"
    elif name == "ordinary-fail":
        status = "FAIL"
        source_rows.append({"name": "ordinary-false", "status": "FAIL"})
    transition = {
        "id": "play",
        "status": status,
        "correlation": summary,
        "actions": source_rows[:1],
        "probes": {"after": source_rows[1:]},
    }
    return case, {
        "run_id": "run-19",
        "status": status,
        "cases": [{"id": name, "transitions": [transition]}],
        "correlations": [dict(summary, case_id=name, transition_id="play", transition_index=0)],
    }


@pytest.mark.parametrize("name", ["positive", "stale", "missing", "conflict", "ordinary-fail"])
def test_comparison_distinguishes_public_verdicts_from_missing_or_foreign_evidence(name):
    case, body = emitted_comparison(name)
    assert_comparison(body, case)
    probes = body["cases"][0]["transitions"][0]["probes"]["after"]
    probes[0]["correlation"]["provenance"]["run"]["id"] = "old-run"
    with pytest.raises(EvidenceError, match="foreign run"):
        assert_comparison(body, case)


def test_agreement_needs_every_observation_and_the_independent_digest():
    case, body = emitted_comparison("positive")
    probes = body["cases"][0]["transitions"][0]["probes"]["after"]
    probes[0]["correlation"]["media_identity"] = fixture_digests(CONFLICT)
    with pytest.raises(EvidenceError, match="wrong identity"):
        assert_comparison(body, case)
    probes.pop(0)
    with pytest.raises(EvidenceError, match="missing, reordered or duplicate"):
        assert_comparison(body, case)


def test_redacted_transition_without_its_public_envelope_is_not_observed():
    case, body = emitted_comparison("positive")
    del body["cases"][0]["transitions"][0]["correlation"]
    with pytest.raises(EvidenceError, match="missing transition correlation envelope"):
        assert_comparison(body, case)


def smoke_frame(direction, message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


def test_public_replies_preserve_clean_originals_and_reject_missing_or_wrong_run():
    calls = {11: {"tool": DELTA, "phase": "live", "case": "held", "runId": "original"}}
    request = {
        "id": 11,
        "method": "tools/call",
        "params": {"name": DELTA, "arguments": {"cursor": {"run_id": "original"}}},
    }
    response = {
        "id": 11,
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "data": {
                                "run_id": "original",
                                "status": "PASS",
                                "media_identity": fixture_digests(IDENTITY),
                                "evidence_refs": {"redacted#1": "first", "redacted#2": "second"},
                            }
                        }
                    ),
                }
            ]
        },
    }
    pair = [smoke_frame("sent", request), smoke_frame("received", response)]
    [kept] = public_replies(pair, calls, set(IDENTITY))
    assert (
        kept["text"] == pair[1]["text"] and kept["runId"] == "original" and kept["phase"] == "live"
    )
    with pytest.raises(EvidenceError, match="missing expected"):
        public_replies(pair[:1], calls, set(IDENTITY))
    request["params"]["arguments"]["cursor"]["run_id"] = "replacement"
    with pytest.raises(EvidenceError, match="run binding"):
        public_replies([smoke_frame("sent", request), pair[1]], calls, set(IDENTITY))


@pytest.mark.parametrize(
    "payload",
    [
        '{"message":"failure mentions receiver-A"}',
        '{"label-candidate-engine":"stale"}',
        r'{"message":"receiver\u002dA"}',
        r'{"content":[{"text":"{\"receiver\\u002dA\":\"trace\"}"}]}',
        r'{"content":[{"text":"{\"media\\u005finstance_id\": null}"}]}',
        r'{"message":"escaped composite: \"candidate\\u002dengine|receiver\\u002dA\""}',
        '{"evidence_refs":{"redacted":"first","redacted":"second"}}',
        r'{"content":[{"text":"{\"redacted\":1,\"redacted\":2}"}]}',
    ],
)
def test_public_wire_refuses_literal_escaped_raw_fields_and_ambiguous_keys(payload):
    with pytest.raises(EvidenceError):
        check_public_text(payload, set(IDENTITY))


def test_public_wire_scans_earlier_rows_against_the_later_conflicting_identity():
    early = '{"content":[{"text":"diagnostics before comparison: previous-receiver"}]}'
    check_public_text(early, set(IDENTITY))
    with pytest.raises(EvidenceError, match="raw identity"):
        check_public_text(early, {*IDENTITY, CONFLICT[1]})
