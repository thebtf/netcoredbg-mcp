"""Deterministic checks for the installed expression consumer; no server is launched.

These cover the parts that decide whether a comparison is honest: the golden capture
checking its own span/capture/selection, the per-route classification of refusals and
platform limits, the platform-specific process creation, and cleanup accounting. The
stdio journeys themselves are exercised by ``python -m tests.native_expression_consumer``
against the installed pair on CI.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import platform
import select
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests import native_expression_consumer as consumer

FIXTURES = Path(__file__).parent / "fixtures"


def _corpus() -> dict:
    return json.loads((FIXTURES / "native_expression_cases.json").read_bytes())


def _golden() -> dict:
    return json.loads((FIXTURES / "native_expression_expected.json").read_bytes())


def _case(case_id: str) -> dict:
    return next(case for case in _corpus()["regex"] if case["id"] == case_id)


def _golden_regex(case_id: str) -> dict:
    return _golden()["regex"][case_id]


def _golden_jsonpath(case_id: str) -> dict:
    return _golden()["jsonpath"][case_id]


# --------------------------------------------------------------------- golden capture


@pytest.mark.parametrize(
    "case",
    _corpus()["regex"],
    ids=[case["id"] for case in _corpus()["regex"]],
)
def test_captured_regex_rows_are_internally_consistent(case: dict) -> None:
    assert consumer.golden_regex_consistency(case, _golden_regex(case["id"])) == []


@pytest.mark.parametrize(
    "case",
    _corpus()["jsonpath"],
    ids=[case["id"] for case in _corpus()["jsonpath"]],
)
def test_captured_jsonpath_rows_are_internally_consistent(case: dict) -> None:
    assert consumer.golden_jsonpath_consistency(_golden_jsonpath(case["id"])) == []


@pytest.mark.parametrize("field, wrong", [("message", None), ("message", 12), ("errorType", ""), ("errorType", 12)])
def test_empty_message_does_not_waive_the_error_record(field, wrong):
    row = _golden_jsonpath("undefined-intersection")
    assert row["message"] == "" and row["errorType"] == "NotImplementedError"
    row.pop(field)
    assert consumer.golden_jsonpath_consistency(row)
    assert consumer.golden_jsonpath_consistency({**row, field: wrong})


def test_substituted_capture_text_is_rejected() -> None:
    case = _case("astral-capture-offsets")
    row = copy.deepcopy(_golden_regex("astral-capture-offsets"))
    row["text"] = "🍏🛰🛰z"
    assert "span does not slice to the recorded match text" in consumer.golden_regex_consistency(
        case, row
    )


def test_substituted_span_is_rejected_even_when_it_still_slices() -> None:
    case = _case("plain")
    row = copy.deepcopy(_golden_regex("plain"))
    row["span"] = [0, 5]
    assert "span does not slice to the recorded match text" in consumer.golden_regex_consistency(
        case, row
    )


def test_span_is_counted_in_code_points_not_utf16_units() -> None:
    """A UTF-16 span is rejected: it either leaves the text or slices the wrong one."""
    case = _case("astral-capture-offsets")
    assert len(list(case["text"])) == 4  # four code points, six UTF-16 units
    row = copy.deepcopy(_golden_regex("astral-capture-offsets"))
    row["span"] = [2, 6]  # what a UTF-16 offset would produce
    problems = consumer.golden_regex_consistency(case, row)
    assert problems
    assert all("span" in problem for problem in problems)


def test_substituted_group_capture_is_rejected() -> None:
    case = _case("python-named-group-backref")
    row = copy.deepcopy(_golden_regex("python-named-group-backref"))
    row["groups"] = ["beta"]
    problems = consumer.golden_regex_consistency(case, row)
    assert "groupSpans[0] does not slice to groups[0]" in problems


def test_unmatched_group_must_be_null() -> None:
    case = _case("unmatched-optional-group")
    row = copy.deepcopy(_golden_regex("unmatched-optional-group"))
    row["groups"] = [""]
    assert (
        "groups[0] must be null for an unmatched group"
        in consumer.golden_regex_consistency(case, row)
    )


def test_named_capture_must_belong_to_the_recorded_groups() -> None:
    case = _case("python-named-group-backref")
    row = copy.deepcopy(_golden_regex("python-named-group-backref"))
    row["named"] = {"word": "gamma"}
    assert (
        "named['word'] is not one of the recorded groups"
        in consumer.golden_regex_consistency(case, row)
    )


def test_substituted_jsonpath_selection_is_rejected() -> None:
    row = copy.deepcopy(_golden_jsonpath("field-union"))
    row["matches"] = [1, 2]
    assert consumer.golden_jsonpath_consistency(row) == [
        "value does not match the recorded selections"
    ]


def test_missing_and_matched_null_share_a_value_but_not_matches() -> None:
    assert _golden_jsonpath("missing")["value"] is None
    assert _golden_jsonpath("matched-null")["value"] is None
    assert _golden_jsonpath("missing")["matches"] == []
    assert _golden_jsonpath("matched-null")["matches"] == [None]


# ---------------------------------------------------------------------- route outcomes


def _envelope(data: dict) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps({"state": "idle", "data": data})}],
        "structuredContent": {"state": "idle", "data": data},
        "isError": False,
    }


def _error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def test_refusal_kind_separates_pattern_errors_from_missing_routes() -> None:
    assert consumer.refusal_kind("missing ), unterminated subpattern") == "invalid_pattern"
    assert consumer.refusal_kind("Unknown tool: search_source") == "unavailable"
    assert consumer.refusal_kind("Debug session cleanup is unconfirmed.") == "refused"


def test_a_group_name_corpus_row_is_a_pattern_refusal_not_a_plain_refusal() -> None:
    # The released CPython diagnostic for the corpus row ``invalid-symbol-id-start``.
    assert (
        consumer.refusal_kind("bad character in group name '\U0001F6F0' at position 4")
        == "invalid_pattern"
    )
    assert consumer.refusal_kind("unknown extension ?<g at position 1") == "invalid_pattern"


def test_an_expired_budget_is_not_an_invalid_argument_and_not_a_no_match() -> None:
    # Both peers word the expiry differently; neither wording may be read as bad input.
    for detail in (
        "search_source exceeded 0.00s timeout",
        "search_source exceeded its cooperative timeout",
    ):
        assert consumer.refusal_kind(detail) == "deadline_exceeded"
    assert consumer.refusal_kind("timeout_seconds must be positive") == "refused"
    assert consumer.refusal_kind("") == "refused"


def test_regex_norm_reports_a_pattern_refusal_as_such() -> None:
    norm = consumer.regex_route_norm(_error("missing ), unterminated subpattern"))
    assert norm["outcome"] == "invalid_pattern"


def test_regex_norm_reads_both_envelope_shapes() -> None:
    match = consumer.regex_route_norm(
        _envelope(
            {
                "results": [{"file": "plain.cs", "line": 1, "context": "two token values"}],
                "count": 1,
            }
        )
    )
    assert match == {
        "outcome": "match",
        "count": 1,
        "rows": [{"file": "plain.cs", "line": 1, "context": "two token values"}],
        "line": 1,
        "context": "two token values",
    }
    assert consumer.regex_route_norm(_envelope({"results": [], "count": 0}))["outcome"] == (
        "no_match"
    )


def test_regex_case_agrees_only_on_comparable_facts() -> None:
    capability = {"blockers": [], "unobserved": ["span"]}
    reference = {"outcome": "match", "count": 1, "line": 1, "context": "two token values"}
    candidate = dict(reference)
    assert consumer.regex_case_status(_golden_regex("plain"), capability, reference, candidate) == (
        "AGREE",
        [],
    )


def test_a_matching_row_from_another_file_is_not_agreement() -> None:
    """Both sides naming ``other.cs`` proves they agree with each other, not the case.

    The case asked for ``plain.cs``; a row from a different file is the wrong case even
    when the two peers return byte-identical answers.
    """
    capability = {"blockers": [], "unobserved": []}
    reference = {
        "outcome": "match",
        "count": 1,
        "rows": [{"file": "other.cs", "line": 1, "context": "two token values"}],
        "line": 1,
        "context": "two token values",
    }
    candidate = copy.deepcopy(reference)
    status, notes = consumer.regex_case_status(
        _golden_regex("plain"), capability, reference, candidate,
        expected_file=consumer.case_source_file(_case("plain")),
    )
    assert status == "DIVERGENT"
    assert "other.cs" in notes[0] and "plain.cs" in notes[0]


def test_a_matching_row_from_the_requested_file_is_agreement() -> None:
    capability = {"blockers": [], "unobserved": []}
    reference = {
        "outcome": "match",
        "count": 1,
        "rows": [{"file": "plain.cs", "line": 1, "context": "two token values"}],
        "line": 1,
        "context": "two token values",
    }
    assert consumer.regex_case_status(
        _golden_regex("plain"), capability, dict(reference), copy.deepcopy(reference),
        expected_file=consumer.case_source_file(_case("plain")),
    ) == ("AGREE", [])


def test_the_stray_file_is_rejected_even_under_a_route_blocker() -> None:
    """The weaker ROUTE_ONLY branch compares the two answers too; it must not skip the path."""
    capability = {"blockers": ["UNREPRESENTABLE_LINE_ORIENTED"], "unobserved": []}
    reference = {
        "outcome": "match",
        "count": 1,
        "rows": [{"file": "other.cs", "line": 1, "context": "x"}],
        "line": 1,
        "context": "x",
    }
    status, _ = consumer.regex_case_status(
        _golden_regex("plain"), capability, reference, copy.deepcopy(reference),
        expected_file="plain.cs",
    )
    assert status == "DIVERGENT"


def test_the_probe_writes_and_searches_only_the_case_file() -> None:
    case = _case("plain")
    assert consumer.case_source_file(case) == "plain.cs"


def test_regex_case_is_divergent_when_the_matched_line_differs() -> None:
    capability = {"blockers": [], "unobserved": []}
    reference = {"outcome": "match", "count": 1, "line": 1, "context": "two token values"}
    candidate = {"outcome": "match", "count": 1, "line": 2, "context": "two token values"}
    status, notes = consumer.regex_case_status(
        _golden_regex("plain"), capability, reference, candidate
    )
    assert status == "DIVERGENT"
    assert "candidate matching line differs" in notes


def test_regex_case_does_not_claim_agreement_for_a_missing_route() -> None:
    capability = {"blockers": [], "unobserved": []}
    missing = {"outcome": "unavailable", "detail": "search_source is not advertised"}
    status, _ = consumer.regex_case_status(
        _golden_regex("plain"), capability, dict(missing), dict(missing)
    )
    assert status == "UNAVAILABLE"


def test_regex_case_reports_one_setting_apart_as_partial() -> None:
    capability = {"blockers": [], "unobserved": []}
    pattern = {"outcome": "invalid_pattern", "detail": "missing )"}
    opaque = {"outcome": "refused", "detail": "Debug session cleanup is unconfirmed."}
    status, notes = consumer.regex_case_status(
        _golden_regex("unclosed-group"), capability, dict(pattern), dict(opaque)
    )
    assert status == "PARTIAL"
    assert "only one as a pattern error" in notes[0]


def test_regex_capability_blocks_unwritable_text() -> None:
    assert consumer.golden_regex_capability(
        _golden_regex("surrogate-literal"), _case("surrogate-literal")["text"]
    )["blockers"] == ["UNREPRESENTABLE_UTF8_SOURCE"]
    assert consumer.golden_regex_capability(
        _golden_regex("unicode-name-alias"), _case("unicode-name-alias")["text"]
    )["blockers"] == ["UNREPRESENTABLE_LINE_ORIENTED"]


def test_zero_width_match_is_unobserved_not_blocked() -> None:
    capability = consumer.golden_regex_capability(
        _golden_regex("first-empty-match"), _case("first-empty-match")["text"]
    )
    assert capability["blockers"] == []
    assert "zero-width match length" in capability["unobserved"]


def test_inline_flag_is_expanded_and_recorded() -> None:
    plan = {case["id"]: case for case in consumer.planned_regex(_corpus()["regex"])}
    assert plan["ignore-case-ascii"]["pattern_sent"] == "(?i)token"
    assert plan["ignore-case-ascii"]["ignore_case_expanded"] is True
    assert plan["plain"]["pattern_sent"] == "token"
    assert plan["plain"]["ignore_case_expanded"] is False


# --------------------------------------------------------------------------- jsonpath


def _jsonpath_result(status: str, reason: str, value=None) -> dict:
    return _envelope(
        {
            "status": status,
            "reason": reason,
            "cases": [
                {
                    "transitions": [
                        {
                            "probes": {
                                "after": [
                                    {"kind": "file.json", "status": status, "reason": reason, "value": value}
                                ]
                            }
                        }
                    ]
                }
            ],
        }
    )


def test_jsonpath_norm_reads_an_accepted_selection() -> None:
    norm = consumer.jsonpath_route_norm(
        _jsonpath_result("PASS", "transition passed", {"a": 1})
    )
    assert norm == {"outcome": "accepted", "value": {"a": 1}}


def test_jsonpath_norm_reads_a_grammar_refusal() -> None:
    norm = consumer.jsonpath_route_norm(
        _jsonpath_result("FAIL", "jsonpath evaluation failed")
    )
    assert norm["outcome"] == "invalid_expression"


def test_jsonpath_norm_reads_a_windows_only_refusal() -> None:
    result = _envelope(
        {"status": "BLOCKED", "reason": "native file observation is currently Windows-only"}
    )
    assert consumer.jsonpath_route_norm(result)["outcome"] == "unsupported_platform"


def test_jsonpath_norm_treats_a_missing_tool_as_unavailable() -> None:
    assert (
        consumer.jsonpath_route_norm(_error("Unknown tool: run_runtime_smoke"))["outcome"]
        == "unavailable"
    )


@pytest.mark.parametrize("change", ["none", "protocol", "missing-actions", "state", "detail", "is-error", "probe", "conflicting-mirror", "parser"])
@pytest.mark.parametrize("case_id", ["minimum-signed-index", "undefined-intersection"])
def test_evaluation_error_must_match_the_released_application_reply(change, case_id):
    golden = _golden_jsonpath(case_id)
    envelope = {"error": golden["message"], "state": "idle",
                "next_actions": ["start_debug", "attach_debug", "get_progress"],
                "message": f"Error: {golden['message']}. Try one of the suggested next_actions."}

    def wire(body):
        return {"result": {"isError": False, "content": [{"type": "text", "text": json.dumps(body)}]}}

    reference = consumer.jsonpath_reply_norm(wire(envelope))
    actual = wire(envelope)
    if change == "protocol":
        actual = {"error": {"code": -32603, "message": golden["message"]}}
    elif change == "missing-actions":
        actual = wire({k: v for k, v in envelope.items() if k != "next_actions"})
    elif change == "state":
        actual = wire({**envelope, "state": "running"})
    elif change == "detail":
        actual = wire({**envelope, "error": "another error"})
    elif change == "is-error":
        actual["result"]["isError"] = True
    elif change == "probe":
        actual = {"result": _jsonpath_result("FAIL", "jsonpath evaluation failed")}
    elif change == "conflicting-mirror":
        actual["result"]["structuredContent"] = {**envelope, "state": "stopped"}
    elif change == "parser":
        golden = {**golden, "errorType": "JsonPathParserError"}
    status, _ = consumer.jsonpath_case_status(golden, reference, consumer.jsonpath_reply_norm(actual), True)
    assert (status == "AGREE") == (change == "none")
    assert reference["outcome"] == "application_error"


def test_windows_only_refusal_is_never_parity() -> None:
    golden = _golden_jsonpath("dotted")
    accepted = {"outcome": "accepted", "value": "ok"}
    refused = {"outcome": "unsupported_platform", "detail": "Windows-only"}
    status, notes = consumer.jsonpath_case_status(
        golden, accepted, refused, platform_supported=False
    )
    assert status == "CONTROLLED_REFUSAL"
    assert "Windows-only" in notes[0]
    status, _ = consumer.jsonpath_case_status(
        golden, accepted, refused, platform_supported=True
    )
    assert status == "DIVERGENT"


def test_selected_value_must_match_the_golden_capture() -> None:
    golden = _golden_jsonpath("dotted")
    good = {"outcome": "accepted", "value": "ok"}
    bad = {"outcome": "accepted", "value": "nope"}
    assert consumer.jsonpath_case_status(golden, good, good, True)[0] == "AGREE"
    status, notes = consumer.jsonpath_case_status(golden, good, bad, True)
    assert status == "DIVERGENT"
    assert "candidate value differs from golden" in notes


def test_null_selection_is_partial_because_the_route_cannot_distinguish_it() -> None:
    golden = _golden_jsonpath("missing")
    matched = {"outcome": "accepted", "value": None}
    status, notes = consumer.jsonpath_case_status(golden, matched, matched, True)
    assert status == "ROUTE_ONLY"
    assert "no selection from a selected null" in notes[0]


def test_grammar_refusal_on_the_candidate_is_not_expression_agreement() -> None:
    golden = _golden_jsonpath("invalid-bracket")
    reference = {"outcome": "invalid_expression", "detail": "Parse error"}
    candidate = {"outcome": "unsupported_expression", "detail": "dotted identifiers only"}
    status, notes = consumer.jsonpath_case_status(golden, reference, candidate, True)
    assert status == "PARTIAL"
    assert notes == ["candidate refused the grammar, not the expression"]


def test_generic_failures_cannot_replace_a_syntax_diagnostic():
    same_generic = {"outcome": "refused", "detail": "not supported"}
    assert consumer.regex_case_status(_golden_regex("unclosed-group"), {"blockers": []}, same_generic, same_generic)[0] == "PARTIAL"
    case = next(row for row in _corpus()["jsonpath"] if row["id"] == "invalid-bracket")
    golden = _golden_jsonpath(case["id"])
    exact = {"outcome": "invalid_expression", "error": golden["message"], "expression": case["expression"]}
    assert consumer.jsonpath_case_status(golden, exact, exact, True, case)[0] == "AGREE"
    assert consumer.jsonpath_case_status(golden, exact, {**exact, "error": "invalid"}, True, case)[0] == "DIVERGENT"


def test_missing_smoke_route_is_unavailable_on_both_sides() -> None:
    golden = _golden_jsonpath("root")
    missing = {"outcome": "unavailable", "detail": "run_runtime_smoke is not advertised"}
    assert consumer.jsonpath_case_status(golden, missing, dict(missing), True)[0] == "UNAVAILABLE"


def test_file_json_plan_is_one_inline_case_with_one_after_probe(tmp_path: Path) -> None:
    case = _corpus()["jsonpath"][0]
    plan = consumer.file_json_plan(case, tmp_path / "doc.json")
    assert plan["schema"] == "netcoredbg.runtime_smoke.v2"
    assert len(plan["cases"]) == 1
    (probe,) = plan["cases"][0]["transitions"][0]["probes"]
    assert probe["kind"] == "file.json"
    assert probe["phase"] == "after"
    assert probe["jsonpath"] == case["expression"]
    assert probe["path"] == str(tmp_path / "doc.json")


def test_json_document_keeps_a_lone_surrogate_as_an_escape(tmp_path: Path) -> None:
    case = next(item for item in _corpus()["jsonpath"] if item["id"] == "surrogate-value")
    path = consumer.write_json_document(tmp_path, case)
    raw = path.read_text(encoding="utf-8")
    assert "\\udfff" in raw
    assert json.loads(raw) == case["document"]


# --------------------------------------------------------------------- output journey


def _output_facts(**overrides) -> dict:
    facts = {
        "available": True,
        "missingTools": None,
        "launched": True,
        "output_ready": True,
        "refused_successes": [],
        "stop": {"call_observed": True, "success": True, "error": None},
        "expression": {"search_lines": [consumer.EXPRESSION_OUTPUT_LINE], "assert_status": "PASS",
                       "assert_lines": [consumer.EXPRESSION_OUTPUT_LINE],
                       "smoke_default": "PASS", "smoke_count": 1, "smoke_literal": "FAIL",
                       "smoke_literal_missing": [consumer.EXPRESSION_OUTPUT_PATTERN]},
        "checkpoint": {"status": "PASS"},
        "search_output": {"match_count": 2, "line_numbers": [1, 2], "refused_invalid": True, "invalid_error": "Invalid regex: missing ), unterminated subpattern at position 0"},
        "assert_required": {"status": "PASS", "matched_line_count": 1, "missing_count": 0},
        "assert_forbidden": {"status": "FAIL", "forbidden_count": 1},
        "assert_missing": {"status": "FAIL", "missing_count": 1},
        "assert_invalid": {"refused": True, "reason": "invalid regex", "regex_error": "missing ), unterminated subpattern at position 0"},
        "assert_oversized_matches": {"refused": False, "error": None, "matched": True},
        "search_output_oversized": {"refused": False, "error": None, "echo_and_no_matches": True},
        "search_source_zero_timeout": {"refused": True, "detail": "timeout_seconds must be positive"},
        "search_source_expired_budget": {
            "outcome": "deadline_exceeded",
            "expired": True,
            "partial_results": False,
            "detail": "search_source exceeded 0.00s timeout",
            "count": None,
        },
    }
    facts.update(overrides)
    return facts


def test_output_journey_agrees_on_the_full_journey() -> None:
    facts = _output_facts()
    assert consumer.output_journey_status(facts, copy.deepcopy(facts), [1, 2]) == (
        "AGREE",
        [],
        [],
    )


@pytest.mark.parametrize("bad", ["search_lines", "assert_lines", "assert_status", "smoke_count", "smoke_literal_missing"])
def test_a_different_native_expression_observation_cannot_pass(bad):
    expected = _output_facts()
    actual = copy.deepcopy(expected)
    actual["expression"][bad] = None
    status, notes, _ = consumer.output_journey_status(expected, actual, [1, 2])
    assert status == "DIVERGENT" and any("expression." + bad in note for note in notes)


def test_a_passing_line_with_a_failing_assertion_status_cannot_agree() -> None:
    # The finding: a reply that returns the right line but is itself a refusal or a
    # FAIL was read as agreement because only the matched line was compared.
    expected = _output_facts()
    actual = copy.deepcopy(expected)
    actual["expression"]["assert_status"] = "FAIL"
    status, notes, _ = consumer.output_journey_status(expected, actual, [1, 2])
    assert status == "DIVERGENT"
    assert any("expression.assert_status" in note for note in notes)


def test_an_ignored_positive_budget_cannot_agree() -> None:
    expected = _output_facts()
    actual = copy.deepcopy(expected)
    actual["search_source_expired_budget"] = {
        "outcome": "no_match", "expired": False, "detail": None, "count": 0,
    }
    status, notes, _ = consumer.output_journey_status(expected, actual, [1, 2])
    assert status == "DIVERGENT"
    assert any("search_source_expired_budget" in note for note in notes)


def test_a_broken_journey_is_never_graded_as_agreement() -> None:
    expected = _output_facts()
    actual = copy.deepcopy(expected)
    actual["complete"] = False
    actual["error"] = "TimeoutError()"
    status, notes, _ = consumer.output_journey_status(expected, actual, [1, 2])
    assert status == "PARTIAL"
    assert "TimeoutError()" in notes[0]


def test_output_journey_never_agrees_when_a_tool_is_absent() -> None:
    reference = _output_facts()
    candidate = _output_facts(available=False, missingTools=["output_assert_since"])
    status, notes, guards = consumer.output_journey_status(reference, candidate, [1, 2])
    assert status == "UNAVAILABLE"
    assert "output_assert_since" in notes[0]
    assert guards == []


def test_output_journey_never_agrees_without_a_launched_debuggee() -> None:
    reference = _output_facts()
    candidate = _output_facts(launched=False, output_ready=False)
    status, notes, _ = consumer.output_journey_status(reference, candidate, [1, 2])
    assert status == "DIVERGENT"
    assert notes == ["debuggee did not launch: candidate"]


def test_output_journey_never_agrees_without_fixture_stdout() -> None:
    reference = _output_facts()
    candidate = _output_facts(output_ready=False)
    status, notes, _ = consumer.output_journey_status(reference, candidate, [1, 2])
    assert status == "DIVERGENT"
    assert "candidate" in notes[0]


def test_output_journey_requires_stop_evidence() -> None:
    reference = _output_facts()
    candidate = _output_facts(stop={"call_observed": False, "error": None})
    status, notes, _ = consumer.output_journey_status(reference, candidate, [1, 2])
    assert status == "PARTIAL"
    assert notes == ["no stop call was observed for candidate"]


def test_output_journey_reports_a_real_fact_mismatch() -> None:
    reference = _output_facts()
    candidate = _output_facts(
        search_output={"match_count": 1, "line_numbers": [1], "refused_invalid": True}
    )
    status, notes, _ = consumer.output_journey_status(reference, candidate, [1, 2])
    assert status == "DIVERGENT"
    assert "candidate search_output.match_count=1 != 2" in notes


def test_a_payload_that_ignores_its_outer_error_cannot_agree() -> None:
    """A reply with ``isError: true`` around a complete payload is still a refusal.

    The payload can list the expected line and the right status; the outer bit says the
    call failed, so it cannot certify a successful observation.
    """
    reference = _output_facts()
    candidate = _output_facts(refused_successes=["expression_assert"])
    status, notes, _ = consumer.output_journey_status(reference, candidate, [1, 2])
    assert status == "DIVERGENT"
    assert "candidate refused a call that must succeed: expression_assert" in notes


def test_an_ordinary_successful_output_call_keeps_its_success_bit() -> None:
    """The expected-refusal calls are not in the must-succeed set and keep their own checks."""
    reference = _output_facts()
    assert consumer.output_journey_status(reference, copy.deepcopy(reference), [1, 2])[0] == "AGREE"


def test_tool_facts_keeps_the_outer_error_bit() -> None:
    """``tool_facts`` merges the payload; the envelope's refusal bit must survive."""
    refused = {
        "isError": True,
        "content": [{"type": "text", "text": "{}"}],
        "structuredContent": {
            "status": "PASS",
            "matches": [{"text": consumer.EXPRESSION_OUTPUT_LINE}],
        },
    }
    facts = consumer.tool_facts(refused)
    assert facts["isError"] is True
    assert facts["status"] == "PASS"
    ok = consumer.tool_facts({**refused, "isError": False})
    assert ok["isError"] is False
    # A payload with a per-tool ``error`` but no outer bit is not a transport refusal.
    inner = consumer.tool_facts(
        {"content": [{"type": "text", "text": json.dumps({"error": "bad input"})}]}
    )
    assert inner.get("isError") is None and inner["error"] == "bad input"


def test_an_expected_refusal_with_the_outer_error_still_reads_its_diagnostic() -> None:
    """Invalid pattern, zero budget and expired deadline are judged by their own reply.

    Both peers mark every refusal with the outer bit, so excluding the expected ones from
    the must-succeed set is what keeps their diagnostics readable.
    """
    raw = {
        "available": True, "missingTools": None, "launched": True, "output_ready": True,
        "search_output_invalid": {"isError": True, "error": "Invalid regex: missing )"},
        "output_assert_since_invalid": {
            "isError": True, "reason": "invalid regex", "regex_error": "missing )"},
        "search_source_zero_timeout": {
            "isError": True, "error": "timeout_seconds must be positive"},
        "search_source_expired_budget": {
            "isError": True, "error": "search_source exceeded 0.01s timeout",
            "results": [], "count": 0},
    }
    facts = consumer.output_facts_norm(raw)
    assert facts["refused_successes"] == []
    assert facts["search_source_expired_budget"]["expired"] is True
    assert facts["assert_invalid"]["regex_error"] == "missing )"
    assert facts["assert_invalid"]["refused"] is True


@pytest.mark.parametrize("section", ["search_output_oversized", "assert_oversized_matches"])
def test_one_sided_limit_cannot_be_reported_as_parity(section):
    reference = _output_facts()
    candidate = copy.deepcopy(reference)
    candidate[section]["refused"] = True
    status, notes, _ = consumer.output_journey_status(reference, candidate, [1, 2])
    assert status == "DIVERGENT" and any(section in reason for reason in notes)


# ---------------------------------------------------------------------- infrastructure


def test_side_environment_removes_python_search_and_pinned_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "shadow"))
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "venv"))
    monkeypatch.setenv("CONDA_PREFIX", str(tmp_path / "conda"))
    monkeypatch.setenv("NETCOREDBG_PROJECT_ROOT", str(tmp_path / "pinned"))
    monkeypatch.setenv("MCP_PROJECT_ROOT", str(tmp_path / "mcp"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SYSTEMROOT_TEST_MARKER", "kept")
    environment = consumer.side_environment(tmp_path / "netcoredbg.exe", tmp_path / "runtime")
    for name in (
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "NETCOREDBG_PROJECT_ROOT",
        "MCP_PROJECT_ROOT",
    ):
        assert name not in environment
    assert environment["HOME"] == str(tmp_path / "home")
    assert "SYSTEMROOT_TEST_MARKER" not in environment
    assert environment["PATH"].split(os.pathsep)[0] == str(tmp_path / "runtime")
    assert environment["NETCOREDBG_PATH"] == str(tmp_path / "netcoredbg.exe")
    assert environment["PYTHONNOUSERSITE"] == "1"


def test_spawn_options_are_native_per_platform() -> None:
    expected = {"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}
    assert consumer.spawn_options() == expected


class _ScriptedWire(consumer.Peer):
    """A Peer whose inbound messages are a fixed script; no process is started."""

    def __init__(self, script):
        self.script = list(script)
        self.roots = Path(".")
        self.server_requests = []
        self.tools = None
        self.late_replies = []
        self.frames = []
        self.next_id = 1

    async def receive(self):
        return self.script.pop(0)

    async def send(self, **fields):
        self.frames.append({"direction": "sent", "text": json.dumps(fields, ensure_ascii=True)})

    async def begin(self, method, params):
        request_id = self.next_id
        self.next_id += 1
        return request_id


def test_a_late_reply_is_kept_and_does_not_desynchronise_the_next_request() -> None:
    # Finding: after a timeout, the abandoned answer was read as the answer to the
    # next request and the whole session collapsed. The abandoned reply must be
    # retained as evidence and skipped, so request 2 still reads reply 2.
    stale = {"jsonrpc": "2.0", "id": 1, "result": {"stale": True}}
    current = {"jsonrpc": "2.0", "id": 2, "result": {"current": True}}
    wire = _ScriptedWire([stale, current])
    assert asyncio.run(wire.response(2)) == current
    assert wire.late_replies == [stale]


def test_late_replies_are_bounded_rather_than_drained_without_limit() -> None:
    wire = _ScriptedWire([{"jsonrpc": "2.0", "id": n, "result": {}} for n in range(1, 20)])
    with pytest.raises(ValueError, match="too many unanswered replies"):
        asyncio.run(wire.response(19))


def test_the_runner_watchdog_fires_after_the_consumer_finishes_its_own_cleanup() -> None:
    from tests import native_expression_consumer as module

    assert module.WATCHDOG_GRACE > 0
    assert module.SCENARIO_TIMEOUT + module.WATCHDOG_GRACE == 1800
    assert consumer.CALL_TIMEOUT < consumer.SCENARIO_TIMEOUT


def test_the_timeout_probe_uses_a_positive_budget_and_an_absent_literal() -> None:
    arguments = consumer.timeout_probe_arguments()
    assert arguments["timeout_seconds"] == consumer.TIMEOUT_PROBE_SECONDS > 0
    assert arguments["pattern"] == consumer.TIMEOUT_PROBE_PATTERN
    assert arguments["file_glob"] == consumer.TIMEOUT_PROBE_GLOB
    assert consumer.TIMEOUT_PROBE_PATTERN not in consumer.FIXTURE_STDOUT
    assert all(consumer.TIMEOUT_PROBE_PATTERN not in line for line in consumer.FIXTURE_STDOUT)


def test_remaining_processes_walks_nested_cleanup_reports() -> None:
    report = {
        "reference/source": {"remaining": 0},
        "reference/jsonpath": {
            "cleanup": {"remaining": 2},
            "restarts": [{"cleanup": {"remaining": 1}}],
        },
        "candidate/output": {"remaining": 0},
    }
    assert consumer.remaining_processes(report) == 3


@pytest.mark.parametrize(("code", "detail", "outcome"), [
    (-32602, "Runtime smoke input contains an unpaired Unicode surrogate.", "unicode_transport_refusal"),
    (-32603, "Runtime smoke input contains an unpaired Unicode surrogate.", "protocol_error"),
    (-32602, "An error occurred.", "protocol_error"),
])
def test_only_the_typed_unicode_parameter_refusal_is_recognized(code, detail, outcome):
    reply = {"jsonrpc": "2.0", "id": 4, "error": {"code": code, "message": detail}}
    assert consumer.jsonpath_reply_norm(reply) == {"outcome": outcome, "code": code, "detail": detail}


def test_the_unanswered_attestation_needs_the_asyncio_timeout_class(monkeypatch) -> None:
    """The attestation reads ``asyncio.TimeoutError``; on 3.10 the builtin is a different class.

    Passing the builtin there would silently degrade a known unanswered request to an
    ordinary transport error on Python 3.10, which is the interp the fixture must also
    work on.
    """
    class Python310TimeoutError(Exception):
        pass

    monkeypatch.setattr(asyncio, "TimeoutError", Python310TimeoutError)
    case = next(row for row in _corpus()["jsonpath"] if row["id"] == "surrogate-key")
    params = {
        "name": "run_runtime_smoke",
        "arguments": {"plan": consumer.file_json_plan(case, Path("doc.json"))},
    }
    frames = [
        {
            "direction": "sent",
            "text": json.dumps(
                {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": params}
            ),
        },
        {"direction": "received", "text": json.dumps({
            "jsonrpc": "2.0", "method": "notifications/message",
            "params": {"level": "error", "logger": "mcp.server.exception_handler",
                       "data": "Internal Server Error"}})},
    ]
    assert consumer.interrupted_json_call(
        case, params, frames, Python310TimeoutError()
    )["norm"]["outcome"] == "unanswered_unicode_request"
    assert consumer.interrupted_json_call(
        case, params, frames, TimeoutError()
    )["norm"]["outcome"] == "transport_error"


def test_unanswered_key_needs_a_sent_request_an_actual_server_error_and_no_reply():
    case = next(row for row in _corpus()["jsonpath"] if row["id"] == "surrogate-key")
    params = {"name": "run_runtime_smoke", "arguments": {"plan": consumer.file_json_plan(case, Path("doc.json"))}}
    def frame(direction, **message):
        return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})}
    sent = frame("sent", id=12, method="tools/call", params=params)
    notification = frame("received", method="notifications/message", params={
        "level": "error", "logger": "mcp.server.exception_handler", "data": "Internal Server Error"})
    observed = consumer.interrupted_json_call(
        case, params, [sent, notification], asyncio.TimeoutError()
    )
    assert observed["request"]["id"] == 12 and observed["norm"]["outcome"] == "unanswered_unicode_request"
    assert observed["inbound"] == [json.loads(notification["text"])]
    for frames in ([sent], [notification], [sent, notification, frame("received", id=12, error={"code": -32603})]):
        # The exception must be the class ``interrupted_json_call`` matches. On Python
        # 3.10 the builtin ``TimeoutError`` is a different class, which would make these
        # negative assertions pass for the wrong reason.
        outcome = consumer.interrupted_json_call(
            case, params, frames, asyncio.TimeoutError()
        )["norm"]["outcome"]
        assert outcome == "transport_error"
    golden = _golden_jsonpath(case["id"])
    explicit = {"outcome": "unicode_transport_refusal", "detail": "unpaired Unicode surrogate"}
    assert consumer.jsonpath_case_status(golden, observed["norm"], explicit, True, case)[0] == "ROUTE_ONLY"
    assert consumer.jsonpath_case_status(golden, {"outcome": "transport_error"}, explicit, True, case)[0] != "ROUTE_ONLY"


@pytest.mark.parametrize("fault", ["absent", "forced", "unknown_exit", "lost_debuggee", "open_stderr", "no_pre_exit_capture", "no_lookalike_scan", "source_failed_open", "jsonpath_failed_open"])
def test_missing_cleanup_or_process_evidence_cannot_pass(fault):
    def closed(roles):
        return {"exit_code": 0, "stderr_closed": True, "forced_terminations": 0, "remaining": 0,
                "remaining_identities": [], "roles": roles, "observed": [{"role": r} for r in roles],
                "observed_total": len(roles), "captured_before_exit": len(roles),
                "lookalike_scan": {"performed": True, "error": None, "suspects": []}, "unowned_suspects": 0}
    reports = {"candidate/source": closed(["server"]), "candidate/jsonpath": {"cleanup": closed(["server"]), "restarts": []},
               "candidate/output": closed(["server", "debugger", "debuggee"])}
    assert consumer.complete_cleanup(["candidate"], reports)
    if fault.endswith("_failed_open"):
        reports["candidate/" + fault.split("_")[0]]["failedOpen"] = {"frames": [], "cleanup": None}
    if fault == "absent": del reports["candidate/source"]
    if fault == "forced": reports["candidate/output"]["forced_terminations"] = 1
    if fault == "unknown_exit": reports["candidate/source"]["exit_code"] = None
    if fault == "lost_debuggee": reports["candidate/output"]["roles"].remove("debuggee")
    if fault == "open_stderr": reports["candidate/jsonpath"]["cleanup"]["stderr_closed"] = False
    if fault == "no_pre_exit_capture": del reports["candidate/output"]["captured_before_exit"]
    if fault == "no_lookalike_scan": reports["candidate/output"]["lookalike_scan"] = {"performed": False, "error": "denied", "suspects": []}
    assert not consumer.complete_cleanup(["candidate"], reports)


@pytest.mark.parametrize("platform_name", ["posix", "nt"])
def test_only_the_original_debugger_child_can_refresh_after_exec(monkeypatch, tmp_path, platform_name):
    debugger = tmp_path / "netcoredbg"
    fixture = tmp_path / "app.dll"
    owned = consumer.Owned(tmp_path / "entry", debugger, fixture)
    owned.client = (1, 1.0)
    monkeypatch.setattr(consumer, "os", SimpleNamespace(name=platform_name, path=os.path))

    def process(pid, parent, image, *arguments):
        child = Mock(pid=pid)
        child.create_time.return_value = float(pid)
        child.ppid.return_value = parent
        child.exe.return_value = str(image)
        child.cmdline.return_value = list(arguments)
        return child

    server = process(2, 1, tmp_path / "python")
    adapter = process(3, 2, debugger)
    fork = process(4, 3, debugger)
    helper = process(5, 3, tmp_path / "python3")
    live = {owned.client: object(), (2, 2.0): server, (3, 3.0): adapter, (4, 4.0): fork, (5, 5.0): helper}
    monkeypatch.setattr(owned, "live", live.get)
    monkeypatch.setattr(consumer.psutil, "Process", lambda pid: live[(pid, float(pid))])
    owned.bind(2)
    owned.admit((2, 2.0), adapter)
    owned.admit((3, 3.0), fork)
    owned.admit((3, 3.0), helper)
    monkeypatch.setattr(owned, "MAX", 4)

    target = process(4, 3, tmp_path / "dotnet", "exec", str(fixture))
    live[(4, 4.0)] = target
    owned.admit((3, 3.5), target)
    assert owned.rows[(4, 4.0)]["role"] == "debugger"
    owned.admit((3, 3.0), fork)
    expected = ("debuggee", target.exe()) if platform_name == "posix" else ("debugger", fork.exe())
    child = owned.rows[(4, 4.0)]
    assert (child["role"], child["executable"]) == expected
    assert child["parent"] == (3, 3.0)
    with pytest.raises(ValueError, match="bound"):
        owned.admit((3, 3.0), process(6, 3, debugger))

    live[(5, 5.0)] = process(5, 3, tmp_path / "dotnet", "exec", str(fixture))
    owned.admit((3, 3.0), live[(5, 5.0)])
    assert owned.rows[(5, 5.0)]["executable"] == helper.exe()
    assert owned.rows[(5, 5.0)]["role"] == "descendant"
    live[(2, 2.0)] = process(2, 1, tmp_path / "other")
    owned.admit(owned.client, live[(2, 2.0)])
    assert owned.rows[(2, 2.0)]["role"] == "server"
    assert owned.rows[(2, 2.0)]["executable"] == server.exe()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX fork and exec")
def test_forked_debugger_exec_is_observed_and_retires_as_one_target(tmp_path):
    fixture = tmp_path / "app.dll"
    # Hold the subshell on each side of exec until the observer has taken its snapshot.
    script = """
        (
            echo forked
            read -r go || exit 1
            exec "$1" -c 'import sys; print("started", flush=True); sys.stdin.readline()' "$2"
        )
        exit $?
    """
    with subprocess.Popen(["/bin/sh", "-c", script, "debugger", sys.executable, str(fixture)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as shell:
        assert shell.stdout is not None and shell.stdin is not None
        assert select.select([shell.stdout], [], [], 5)[0] and shell.stdout.readline() == "forked\n"
        adapter = consumer.psutil.Process(shell.pid)
        owned = consumer.Owned(tmp_path / "entry", Path(adapter.exe()), fixture)
        owned.admit(owned.client, adapter)
        parent, fork = owned.observe()
        assert parent["role"] == fork["role"] == "debugger"

        shell.stdin.write("go\n")
        shell.stdin.flush()
        assert select.select([shell.stdout], [], [], 5)[0] and shell.stdout.readline() == "started\n"
        debugger, target = owned.observe()
        assert debugger == parent
        assert target == {**fork, "role": "debuggee", "executable": str(Path(sys.executable).resolve())}
        shell.stdin.close()
        assert shell.wait(timeout=5) == 0

    cleanup = owned.cleanup()
    assert cleanup["observed"][1] == {**target, "parent": (shell.pid, parent["create_time"])}
    assert cleanup["remaining"] == cleanup["forced_terminations"] == 0


def test_a_lookalike_is_refused_but_never_signalled(monkeypatch) -> None:
    # A path is not shutdown authority. A process that merely shares the debugger's
    # image is reported as a suspect and can fail the run, but no signal is sent to
    # it: kill authority stays on the admitted immediate-parent identity only.
    owned = consumer.Owned(Path("S:/run/candidate.exe"), Path("S:/run/netcoredbg"), Path("S:/run/app.dll"))
    victim = type("P", (), {"pid": 4242, "create_time": lambda self: 1.0, "exe": lambda self: "S:/run/netcoredbg"})()
    signalled: list[int] = []

    class Root:
        pid, create_time = 1, 1.0
        def children(self, recursive=False):
            return [victim]

    monkeypatch.setattr(consumer.Owned, "live", staticmethod(lambda identity: Root()))
    monkeypatch.setattr(consumer.psutil.Process, "kill", lambda self, *a, **k: signalled.append(self.pid), raising=False)

    report = owned.lookalikes()
    assert report["performed"] is True
    assert [(s["pid"], s["role"], s["signal_sent"]) for s in report["suspects"]] == [(4242, "debugger", False)]
    assert signalled == []
    assert 4242 not in {identity[0] for identity in owned.rows}
    # The unowned suspect, not the absence of a signal, is what stops acceptance.
    record = {"exit_code": 0, "stderr_closed": True, "forced_terminations": 0, "remaining": 0,
              "remaining_identities": [], "roles": ["server"], "observed": [{"role": "server"}],
              "observed_total": 1, "captured_before_exit": 1,
              "lookalike_scan": report, "unowned_suspects": len(report["suspects"])}
    assert not consumer.complete_cleanup(["candidate"], {
        "candidate/source": record,
        "candidate/jsonpath": {"cleanup": record, "restarts": []},
        "candidate/output": {**record, "roles": ["server", "debugger", "debuggee"],
                             "observed": [{"role": r} for r in ("server", "debugger", "debuggee")],
                             "observed_total": 3, "captured_before_exit": 3},
    })


def test_replacement_sessions_never_reuse_a_request_id_on_one_side() -> None:
    # The receipt reconciles a row that claims a reply against ``lateReplies`` by id.
    # ``Wire.next_id`` restarts at 1 for every session, so without a stride the second
    # session's reply 2 is indistinguishable from the first session's reply 2 and a
    # forged in-time reply is accepted. Ids must stay unique per side.
    stride = consumer.SESSION_ID_STRIDE
    assert stride > 0
    seen: set[int] = set()
    for restarts in range(3):
        first_id = 1 + stride * restarts
        session_ids = {first_id + step for step in range(stride)}
        assert not (session_ids & seen)
        seen |= session_ids
    # A realistic per-session call count stays well inside one stride.
    assert consumer.CALL_TIMEOUT > 0
    assert stride > 200


def test_the_jsonpath_route_also_exports_its_late_replies(monkeypatch, tmp_path):
    # The receipt reconciles a row that claims a reply against the replies the live
    # client recorded as late. Frames alone cannot separate an in-time reply from a
    # late one, so each route must export its own witness; the jsonpath route used to
    # drop it, leaving a claimed-in-time reply unrefusable.
    cases = [{"id": f"case{index}", "document": [17], "expression": "$[0]"} for index in range(2)]
    opens = []

    class FilePeer:
        tools = ["run_runtime_smoke"]
        def __init__(self, request_id):
            self.request_id = request_id
            self.frames = []
            self.late_replies = []
        async def load_tools(self): return self.tools
        def advertises(self, name): return name in self.tools
        async def call_raw(self, name, arguments):
            request = {"jsonrpc": "2.0", "id": self.request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
            self.frames.append({"direction": "sent", "text": json.dumps(request)})
            if self.request_id == 1:
                self.late_replies.append({"jsonrpc": "2.0", "id": 1, "result": {"late": True}})
                # ``asyncio.wait_for`` raises this exact class; on Python 3.10 the
                # builtin ``TimeoutError`` is a different type and the route's restart
                # branch would never see it.
                raise asyncio.TimeoutError()
            return {"request": request, "response": {"jsonrpc": "2.0", "id": self.request_id, "error": {"code": -32602, "message": "fixture refusal"}}}

    async def open_peer(*args, first_id=1):
        opens.append(first_id)
        return object(), object(), FilePeer(first_id), {"serverInfo": {}}
    async def close_peer(*args): return {"exit_code": 0}
    monkeypatch.setattr(consumer, "open_session", open_peer)
    monkeypatch.setattr(consumer, "close", close_peer)
    rows = asyncio.run(consumer.capture_jsonpath_cases(consumer.Side("candidate", Path("x"), []), tmp_path, Path("d"), Path("f"), cases))
    assert opens == [1, 1 + consumer.SESSION_ID_STRIDE]
    assert rows["case1"]["norm"]["outcome"] == "protocol_error"
    assert rows["case0"]["norm"]["outcome"] == "transport_error"
    assert rows["case0"]["late"] == [{"jsonrpc": "2.0", "id": 1, "result": {"late": True}}]
    assert rows["_late_replies"] == rows["case0"]["late"]
    # The witness is per side, so one side's late reply cannot excuse the other's.
    assert {reply["id"] for reply in rows["_late_replies"]} == {1}


def test_a_replaced_source_session_must_also_prove_its_shutdown() -> None:
    def closed(roles):
        return {"exit_code": 0, "stderr_closed": True, "forced_terminations": 0, "remaining": 0,
                "remaining_identities": [], "roles": roles, "observed": [{"role": r} for r in roles],
                "observed_total": len(roles), "captured_before_exit": len(roles),
                "lookalike_scan": {"performed": True, "error": None, "suspects": []}, "unowned_suspects": 0}
    reports = {
        "candidate/source": {**closed(["server"]), "restarts": []},
        "candidate/jsonpath": {"cleanup": closed(["server"]), "restarts": []},
        "candidate/output": closed(["server", "debugger", "debuggee"]),
    }
    assert consumer.complete_cleanup(["candidate"], reports)
    reports["candidate/source"]["restarts"] = [{"case": "plain", "cleanup": {**closed(["server"]), "remaining": 1}}]
    assert not consumer.complete_cleanup(["candidate"], reports)


def _capture_with_fakes(monkeypatch, scratch, plan):
    """Drive ``capture_regex_sources`` with fakes: the first call times out, the
    replacement session answers the rest. No process is created."""

    class FakePeer:
        def __init__(self, fail_first):
            self.fail_first = fail_first
            self.tools = ["search_source"]
            self.frames = []
            self.late_replies = []
            self.server_requests = []
            self.calls = 0

        def advertises(self, name):
            return name in self.tools

        async def load_tools(self):
            return self.tools

        async def begin(self, method, params):
            self.calls += 1
            return self.calls

        async def response(self, request_id):
            if self.fail_first and request_id == 1:
                self.late_replies.append({"jsonrpc": "2.0", "id": 1, "result": {"late": True}})
                raise asyncio.TimeoutError()
            return {"jsonrpc": "2.0", "id": request_id,
                    "result": {"structuredContent": {"results": [], "count": 0}}}

    created = []

    async def fake_open(*args, **kwargs):
        peer = FakePeer(fail_first=not created)
        created.append(peer)
        return object(), object(), peer, {"serverInfo": {"name": "fake"}}

    async def fake_close(process, owned):
        return {"exit_code": 0, "stderr_closed": True, "forced_terminations": 0, "remaining": 0,
                "remaining_identities": [], "roles": ["server"], "observed": [{"role": "server"}],
                "observed_total": 1, "captured_before_exit": 1,
                "lookalike_scan": {"performed": True, "error": None, "suspects": []}, "unowned_suspects": 0}

    monkeypatch.setattr(consumer, "open_session", fake_open)
    monkeypatch.setattr(consumer, "close", fake_close)
    return asyncio.run(
        consumer.capture_regex_sources(
            consumer.Side("candidate", Path("x"), []), scratch, Path("d"), Path("f"), plan
        )
    )


def test_a_timed_out_source_call_is_isolated_and_the_rest_continue(monkeypatch, tmp_path):
    plan = [{"id": f"case{index}", "pattern_sent": "x", "text": ""} for index in range(3)]
    (tmp_path / "project").mkdir()
    rows = _capture_with_fakes(monkeypatch, tmp_path, plan)
    # The timed-out case is recorded as a transport error, its late reply is kept,
    # and the two remaining cases still run in exactly one replacement session.
    assert rows["case0"]["norm"]["outcome"] == "transport_error"
    assert rows["case0"]["request"] is not None
    assert [rows[f"case{i}"]["norm"]["outcome"] for i in (1, 2)] == ["no_match", "no_match"]
    assert [restart["case"] for restart in rows["_restarts"]] == ["case0"]
    assert rows["_late_replies"] == [{"jsonrpc": "2.0", "id": 1, "result": {"late": True}}]


def test_written_evidence_keeps_surrogates_and_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "cases.json"
    payload = {"value": "\udfff", "matches": ["\ud800"]}
    consumer.write_json(path, payload)
    raw = path.read_bytes().decode("utf-8")
    assert "\\udfff" in raw
    assert json.loads(raw) == payload


def test_jsonl_rows_are_one_object_per_line(tmp_path: Path) -> None:
    path = tmp_path / "side.jsonl"
    consumer.write_jsonl(
        path,
        [
            {"side": "reference", "case": "plain", "request": {"pattern": "token"}},
            {"side": "reference", "case": "surrogate-literal", "response": "\ud800"},
        ],
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["response"] == "\ud800"


def test_differences_points_at_the_departing_field() -> None:
    expected = {"search_output": {"match_count": 2, "line_numbers": [1, 2]}}
    actual = {"search_output": {"match_count": 1, "line_numbers": [1, 2]}}
    assert consumer.differences(expected, actual) == ["/search_output/match_count"]
    assert consumer.differences(expected, expected) == []


# ------------------------------------------------- observation integrity of a run


def test_a_reopen_timeout_keeps_the_rows_already_observed(monkeypatch, tmp_path):
    """Python 3.10: ``asyncio.TimeoutError`` is not an ``OSError``.

    The first case is answered; the replacement peer's ``initialize`` then expires.
    That timeout must end the remaining cases, not the rows already captured. On 3.11+
    ``asyncio.TimeoutError`` is ``TimeoutError`` and therefore an ``OSError``, so the
    3.10 identity is modelled explicitly: the raised class is only reachable through
    the name the handler tuple has to include.
    """
    plan = [{"id": f"case{index}", "pattern_sent": "x", "text": ""} for index in range(3)]
    (tmp_path / "project").mkdir()
    opens = []

    class Python310TimeoutError(Exception):
        """Stands in for the 3.10 ``asyncio.TimeoutError``: not an ``OSError``."""
        opening: dict

    monkeypatch.setattr(consumer.asyncio, "TimeoutError", Python310TimeoutError)

    class TimeoutPeer:
        tools = ["search_source"]

        def __init__(self):
            self.calls = 0
            self.frames: list = []
            self.late_replies: list = []
            self.server_requests: list = []

        def advertises(self, name):
            return name in self.tools

        async def load_tools(self):
            return self.tools

        async def begin(self, method, params):
            self.calls += 1
            self.frames.append({"direction": "sent",
                                "text": json.dumps({"jsonrpc": "2.0", "id": self.calls, "method": method})})
            return self.calls

        async def response(self, request_id):
            if request_id == 1:
                return {"jsonrpc": "2.0", "id": request_id,
                        "result": {"structuredContent": {"results": [], "count": 0}}}
            raise Python310TimeoutError()

    async def fake_open(*args, **kwargs):
        opens.append(kwargs)
        if len(opens) == 2:
            error = Python310TimeoutError("initialize exceeded")
            error.opening = {"frames": [{"direction": "sent", "text": "{}"}],
                             "cleanup": {"exit_code": 0, "remaining": 0}}
            raise error
        return object(), object(), TimeoutPeer(), {"serverInfo": {}}

    async def fake_close(*args, **kwargs):
        return {"exit_code": 0, "remaining": 0}

    monkeypatch.setattr(consumer, "open_session", fake_open)
    monkeypatch.setattr(consumer, "close", fake_close)
    rows = asyncio.run(consumer.capture_regex_sources(
        consumer.Side("candidate", Path("x"), []), tmp_path, Path("d"), Path("f"), plan))

    # The answered case survives as an observation rather than being replaced.
    assert rows["case0"]["norm"]["outcome"] == "no_match"
    # The cases behind the failed reopen stay explicitly unobservable.
    assert [rows[f"case{i}"]["norm"]["outcome"] for i in (1, 2)] == ["transport_error", "transport_error"]
    # The first session's real frames and its shutdown report are archived.
    assert [frame["direction"] for frame in rows["_frames"]] == ["sent", "sent"]
    assert rows["_cleanup"]["exit_code"] == 0
    # The failed open's own frames and finished close are archived too, not dropped.
    assert rows["_failed_open"]["cleanup"]["exit_code"] == 0
    assert rows["_failed_open"]["frames"] == [{"direction": "sent", "text": "{}"}]


def test_a_successful_search_is_not_read_as_an_expired_deadline() -> None:
    """The diagnostic alone is not the outcome: ``success: true`` answers, it does not refuse."""
    for success in (True,):
        found = consumer.expired_budget({
            "success": success,
            "message": "search_source exceeded its cooperative timeout",
            "count": 0,
            "results": [],
        })
        assert found["classification"] == "reported_success"
        assert found["expired"] is False
    # A real refusal without partial results still reads as the expired deadline.
    refusal = consumer.expired_budget({
        "success": False,
        "error": "search_source exceeded its cooperative timeout",
        "count": 0,
        "results": [],
    })
    assert refusal["classification"] == "deadline_exceeded"
    assert refusal["expired"] is True and refusal["partial_results"] is False


def test_the_released_refusal_envelope_still_reads_as_an_expired_deadline() -> None:
    """No ``success`` field at all is the released shape; ``error`` carries the refusal."""
    found = consumer.expired_budget({"error": "search_source exceeded 0.00s timeout", "count": None})
    assert found["classification"] == "deadline_exceeded"
    assert found["expired"] is True


def test_a_timeout_shaped_message_without_a_refusal_is_not_a_deadline() -> None:
    found = consumer.expired_budget({"message": "search_source exceeded its cooperative timeout", "count": 0})
    assert found["classification"] == "refused"
    assert found["expired"] is False


def test_a_failed_output_open_keeps_its_frames_and_cleanup() -> None:
    error = asyncio.TimeoutError("initialize exceeded")
    setattr(error, "opening", {
        "frames": [{"direction": "sent", "text": "initialize"}, {"direction": "received", "text": "{}"}],
        "cleanup": {"exit_code": 0, "stderr_closed": True, "remaining": 0},
    })
    record = consumer.failed_journey_record(error)
    assert record["complete"] is False
    assert [frame["text"] for frame in record["frames"]] == ["initialize", "{}"]
    assert record["cleanup"] == {"exit_code": 0, "stderr_closed": True, "remaining": 0}
    assert record["error"] == repr(error)


def test_a_broken_journey_keeps_its_calls_and_does_not_claim_completion() -> None:
    error = RuntimeError("stop_debug never answered")
    setattr(error, "journey", {
        "launched": True,
        "output_ready": True,
        "calls": [{"request": {"id": 1}, "response": {"result": {}}}],
        "frames": [{"direction": "sent", "text": "{}"}],
    })
    record = consumer.failed_journey_record(error)
    assert record["complete"] is False
    assert len(record["calls"]) == 1
    assert record["frames"] == [{"direction": "sent", "text": "{}"}]


def test_an_omitted_platform_label_is_the_canonical_one() -> None:
    """``sys.platform`` reports ``win32``/``linux``; no cleanup check accepts those."""
    resolved = consumer.canonical_platform()
    assert resolved in {"windows-x64", "linux-x64"}
    assert resolved == consumer.PLATFORM_LABELS[(sys.platform, platform.machine())]


def test_an_unrecognised_explicit_platform_label_is_refused() -> None:
    for label in ("linux", "win32", "windows-x86", ""):
        with pytest.raises(ValueError, match="unknown platform label"):
            consumer.canonical_platform(label)


def test_an_explicit_label_for_another_host_is_refused() -> None:
    other = "linux-x64" if consumer.canonical_platform() == "windows-x64" else "windows-x64"
    with pytest.raises(ValueError, match="does not describe this host"):
        consumer.canonical_platform(other)
