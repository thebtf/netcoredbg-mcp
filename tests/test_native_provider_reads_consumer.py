"""Data-only checks for the two read tools' journey over the owned fixture.

Nothing here launches a peer, a fixture or a window. Each check builds the exact frame a
peer would have answered, hands it to the projection the journey uses, and asserts both
the accepted answer and the rejection — so a change that lets an arbitrary member or a
fabricated value through fails here rather than on the hosted runner.
"""

import json

import pytest

from .native_provider_reads_consumer import (
    ABSENT_AUTOMATION_ID,
    ACCEPTED_ACTIONS,
    ACCEPTED_PROPERTIES,
    BRIDGE_SOURCES,
    ERROR_SUFFIX,
    FALLBACK_SOURCES,
    RELEASED_ACTIONS,
    RELEASED_MESSAGES,
    SELECTOR_KEYS,
    SELECTOR_MISS_REASON,
    TEXT_AUTOMATION_ID,
    ObservationError,
    accepted_property,
    envelope_facts,
    is_text_property,
    marker_text,
    property_facts,
    released_envelope,
    require_envelope,
    require_text_from_fixture,
    require_uncertain_envelope,
    text_facts,
    text_profile,
)
from .native_window_discovery_consumer import Call


def test_frozen_reference_probe_cannot_start_on_a_workstation(monkeypatch):
    from .native_avalonia_reference_probe import main

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(ValueError, match="isolated GitHub-hosted Windows x64"):
        main()


@pytest.mark.parametrize("framework,side,fallback,assembled", [
    ("avalonia", "candidate", True, True),
    ("avalonia", "reference", False, True),
    ("wpf", "reference", True, True),
    ("avalonia", "reference", True, False),
])
def test_empty_read_diagnostic_cannot_truncate_another_journey(framework, side, fallback, assembled, tmp_path):
    import asyncio

    from .native_provider_reads_consumer import journey

    with pytest.raises(ObservationError, match="diagnostic-only"):
        asyncio.run(journey(None, tmp_path / "fixture.dll", tmp_path / "oracle", tmp_path / "decoy", framework, side, fallback=fallback,
                            assembled=assembled, reference_empty_probe=True))


def result(name, envelope, *, text_only=False):
    content = (
        {"content": [{"type": "text", "text": json.dumps(envelope)}]}
        if text_only
        else {"structuredContent": envelope}
    )
    request = {
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }
    return Call(name, {}, request, {"jsonrpc": "2.0", "id": 8, "result": content})


def error(name, message):
    request = {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }
    return Call(
        name,
        {},
        request,
        {"jsonrpc": "2.0", "id": 9, "result": {"structuredContent": {"error": message}}},
    )


def passed(**body):
    return result("ui_property", {"state": "stopped", "data": body})


def marker_observation(text="Main marker"):
    return {"markers": {"main": text, "modal": "Modal marker", "popup": "Popup marker"}}


# ── the released maps ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("fallback", [True, False])
@pytest.mark.parametrize("framework,automation_id", [("wpf", "PatternItem1"), ("winforms", "")])
def test_first_selected_row_must_identify_the_fixture_row_not_just_a_selected_index(fallback, framework, automation_id):
    from .native_pattern_actions_consumer import selected_row_evidence
    row = {"index": 1, "name": "Pattern item 1", "automationId": automation_id, "controlType": "ListItem"}
    if not fallback:
        row.update(selected=True, selected_count=2, method="SelectionPattern")
    assert selected_row_evidence(row, [1, 2], fallback, framework)["index"] == 1
    for change in ({"index": 2}, {"name": "Pattern item 2"}, {"automationId": "PatternItem2"}, {"controlType": "Text"}):
        with pytest.raises(ObservationError):
            selected_row_evidence({**row, **change}, [1, 2], fallback, framework)


def test_the_accepted_property_names_are_the_released_seven():
    assert ACCEPTED_PROPERTIES == [
        "AutomationId",
        "Name",
        "ControlType",
        "ClassName",
        "Text",
        "Value",
        "ValueText",
    ]
    for name in ACCEPTED_PROPERTIES:
        assert accepted_property(name)
        assert accepted_property(name.lower())
    for name in ("Left", "Rectangle", "IsEnabled", "patterns", ""):
        assert not accepted_property(name)


def test_only_the_three_text_aliases_route_through_the_text_reader():
    for name in ("Text", "value", "VALUETEXT"):
        assert is_text_property(name)
    for name in ("Name", "AutomationId", "ClassName", "Texts"):
        assert not is_text_property(name)


def test_the_two_orders_differ_exactly_where_the_release_says():
    assert "TextPattern" in BRIDGE_SOURCES
    assert "TextPattern" not in FALLBACK_SOURCES
    assert "WindowText" in FALLBACK_SOURCES
    assert text_profile("TextPattern") == "bridge"
    assert text_profile("WindowText") == "fallback"
    # Evaluation is not part of a TextBlock's answer on either profile.
    assert text_profile("Name") is None
    assert text_profile("TextDescendants") is None
    with pytest.raises(ObservationError):
        text_profile("SelectionPattern")


# ── the positive read ────────────────────────────────────────────────────────────


def test_a_passed_property_read_keeps_the_value_and_selector():
    facts = property_facts(
        passed(
            status="PASS",
            property="Name",
            value="Main marker",
            selector={"automation_id": TEXT_AUTOMATION_ID},
        )
    )
    assert facts == {
        "status": "PASS",
        "property": "Name",
        "value": "Main marker",
        "selector": {"automation_id": TEXT_AUTOMATION_ID},
    }


def test_a_passed_property_read_keeps_the_released_bounded_row_and_its_source():
    facts = property_facts(
        passed(
            status="PASS",
            found=True,
            property="Text",
            value="Main marker",
            source="TextPattern",
            selector={"automation_id": TEXT_AUTOMATION_ID},
        )
    )
    assert facts["found"] is True
    assert facts["source"] == "TextPattern"
    assert facts["value"] == "Main marker"


def test_an_arbitrary_element_member_is_rejected_not_silently_kept():
    with pytest.raises(ObservationError) as caught:
        property_facts(
            passed(
                status="PASS",
                property="Name",
                value="Main marker",
                selector={"automation_id": TEXT_AUTOMATION_ID},
                boundingRectangle={"x": 1},
            )
        )
    assert "boundingRectangle" in str(caught.value)


def test_an_unbounded_tree_is_rejected_in_a_pass():
    with pytest.raises(ObservationError) as caught:
        property_facts(
            passed(
                status="PASS",
                property="Name",
                value="Main marker",
                selector={"automation_id": TEXT_AUTOMATION_ID},
                full_tree=[{"automationId": "x"}],
            )
        )
    assert "full_tree" in str(caught.value)


def test_a_text_read_publishes_exactly_text_and_source():
    assert text_facts(result("ui_read_text", {"text": "Main marker", "source": "Name"})) == {
        "refused": False,
        "text": "Main marker",
        "source": "Name",
    }


def test_a_text_read_with_extra_members_is_rejected():
    with pytest.raises(ObservationError) as caught:
        text_facts(
            result("ui_read_text", {"text": "Main marker", "source": "Name", "selector": {}})
        )
    assert "selector" in str(caught.value)


def test_empty_text_is_a_success_only_for_an_expected_empty_receiver():
    facts = text_facts(result("ui_read_text", {"text": "", "source": "None"}))
    assert require_text_from_fixture(facts, "") == "None"
    with pytest.raises(ObservationError, match="empty text"):
        require_text_from_fixture(facts, "Main marker")
    with pytest.raises(ObservationError, match="present empty receiver"):
        require_text_from_fixture({**facts, "source": "Name"}, "")
    # "None" reports no strategy at all, so it belongs to neither order.
    with pytest.raises(ObservationError):
        text_profile("None")


# ── the refusals ─────────────────────────────────────────────────────────────────


def test_the_unknown_action_payload_is_the_released_one():
    facts = property_facts(
        passed(
            status="FAIL",
            reason="unknown property action",
            action="write",
            accepted_actions=ACCEPTED_ACTIONS,
            next_step='Use ui_property(action="read") for read-only property evidence.',
        )
    )
    assert facts["status"] == "FAIL"
    assert facts["accepted_actions"] == ["read"]
    assert facts["action"] == "write"


def test_the_invalid_property_payload_names_every_accepted_name():
    facts = property_facts(
        passed(
            status="FAIL",
            reason="invalid property",
            accepted_properties=ACCEPTED_PROPERTIES,
            next_step="Provide property or property_name to read.",
        )
    )
    assert facts["accepted_properties"] == ACCEPTED_PROPERTIES


def test_the_invalid_selector_payload_carries_no_accepted_names():
    facts = property_facts(passed(status="FAIL", reason="invalid selector"))
    assert facts["reason"] == "invalid selector"
    assert facts["accepted_properties"] is None


def test_a_blocked_read_carries_the_requested_selector_and_a_bounded_result():
    facts = property_facts(
        passed(
            status="BLOCKED",
            reason=SELECTOR_MISS_REASON,
            requested={"selector": {"automation_id": ABSENT_AUTOMATION_ID}},
            accepted={"selector_keys": SELECTOR_KEYS},
            next_step="Inspect the fixture UI tree and update the selector.",
            result={"status": "BLOCKED", "reason": "Element not found. Search: automationId='x'"},
        )
    )
    assert facts["requested"] == {"automation_id": ABSENT_AUTOMATION_ID}
    assert facts["result"]["status"] == "BLOCKED"
    assert "value" not in facts


def test_a_blocked_read_that_publishes_a_tree_is_rejected():
    with pytest.raises(ObservationError) as caught:
        property_facts(
            passed(
                status="BLOCKED",
                reason=SELECTOR_MISS_REASON,
                requested={"selector": {"automation_id": "x"}},
                accepted={"selector_keys": SELECTOR_KEYS},
                result={"status": "BLOCKED", "ui_tree": [1]},
            )
        )
    assert "ui_tree" in str(caught.value)


def test_a_blocked_read_without_the_released_selector_keys_is_rejected():
    with pytest.raises(ObservationError) as caught:
        property_facts(
            passed(
                status="BLOCKED",
                reason=SELECTOR_MISS_REASON,
                requested={"selector": {"automation_id": "x"}},
                accepted={"selector_keys": ["automation_id"]},
                result={"status": "BLOCKED"},
            )
        )
    assert "automation_id" in str(caught.value)


# ── the distinction between an empty answer and a refusal ───────────────────────


def test_a_refused_text_read_is_not_reported_as_text():
    facts = text_facts(
        error("ui_read_text", "FlaUI bridge error: Element not found. Search: (no criteria)")
    )
    assert facts["refused"] is True
    assert facts["reason"].startswith("FlaUI bridge error:")
    assert "text" not in facts


def test_a_missing_element_answer_has_no_value_in_either_shape():
    blocked = property_facts(
        passed(
            status="BLOCKED",
            reason=SELECTOR_MISS_REASON,
            requested={"selector": {"automation_id": ABSENT_AUTOMATION_ID}},
            accepted={"selector_keys": SELECTOR_KEYS},
            result={
                "status": "BLOCKED",
                "reason": "Element not found with criteria {'auto_id': 'x'}: timed out",
            },
        )
    )
    assert blocked.get("value") is None
    # The bridge reports a miss with found=false and no status, which the release keeps as
    # a PASS whose value is null rather than dropping the row.
    absent = property_facts(
        passed(
            status="PASS",
            found=False,
            property="Name",
            value=None,
            selector={"automation_id": ABSENT_AUTOMATION_ID},
        )
    )
    assert absent["value"] is None
    assert absent["found"] is False


def test_a_text_transport_error_is_still_the_released_envelope():
    refused = result(
        "ui_read_text", {"error": "Element not found within 5.0s.", "state": "stopped"}
    )
    assert text_facts(refused)["refused"] is True


# ── the fixture's own data is what a read is compared to ────────────────────────


def test_the_marker_text_is_read_from_the_fixture_observation():
    assert marker_text(marker_observation(), "main") == "Main marker"
    assert marker_text({"markers": {"main": "Other text"}}, "main") == "Other text"


def test_a_fixture_without_the_role_marker_text_is_rejected():
    for observation in (
        {},
        {"markers": {}},
        {"markers": {"main": ""}},
        {"markers": {"main": None}},
    ):
        with pytest.raises(ObservationError):
            marker_text(observation, "main")


# ── the released public envelope ────────────────────────────────────────────────


def envelope_frame(name, body, ident=21):
    request = {
        "jsonrpc": "2.0",
        "id": ident,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }
    return Call(
        name, {}, request, {"jsonrpc": "2.0", "id": ident, "result": {"structuredContent": body}}
    )


def running(**overrides):
    body = {
        "state": "running",
        "next_actions": list(RELEASED_ACTIONS["running"]),
        "message": RELEASED_MESSAGES["running"],
    }
    body.update(overrides)
    return body


def test_the_released_running_hints_are_the_full_ordered_list():
    # The three hints the pre-fix host omitted are ordinary reads the release already
    # advertises while a program runs.
    assert RELEASED_ACTIONS["running"] == [
        "pause_execution",
        "get_output",
        "get_output_tail",
        "search_output",
        "get_debug_state",
        "debuggee_activity",
        "get_progress",
        "stop_debug",
        "add_breakpoint",
        "add_function_breakpoint",
        "get_loaded_sources",
    ]
    assert "get_loaded_sources" in RELEASED_ACTIONS["terminated"]
    assert RELEASED_ACTIONS["idle"] == ["start_debug", "attach_debug", "get_progress"]


def test_a_running_answer_matches_the_released_envelope():
    facts = require_envelope(envelope_frame("ui_property", running()), "running")
    assert facts["state"] == "running"
    assert facts["error"] is None
    assert facts["next_actions"] == RELEASED_ACTIONS["running"]


def test_a_truncated_hint_list_is_rejected():
    short = running(next_actions=RELEASED_ACTIONS["running"][:8])
    with pytest.raises(ObservationError) as caught:
        require_envelope(envelope_frame("ui_read_text", short), "running")
    assert "get_loaded_sources" in str(caught.value)


def test_a_reordered_hint_list_is_rejected_because_the_release_is_ordered():
    shuffled = list(reversed(RELEASED_ACTIONS["running"]))
    with pytest.raises(ObservationError):
        require_envelope(envelope_frame("ui_read_text", running(next_actions=shuffled)), "running")


def test_an_ordinary_error_carries_the_released_recovery_sentence():
    message = "Element not found. Search: automationId='x'"
    body = running(error=message, message=f"Error: {message}{ERROR_SUFFIX}")
    facts = require_envelope(envelope_frame("ui_read_text", body), "running", error=message)
    assert facts["error"] == message
    assert facts["message"].endswith(ERROR_SUFFIX)


def test_an_ordinary_error_without_the_recovery_sentence_is_rejected():
    message = "Element not found. Search: automationId='x'"
    body = running(error=message, message=f"Error: {message}")
    with pytest.raises(ObservationError) as caught:
        require_envelope(envelope_frame("ui_read_text", body), "running", error=message)
    assert "released error form" in str(caught.value)


def test_an_uncertain_outcome_keeps_its_bare_message_and_is_never_told_to_retry():
    message = "Evaluation outcome is unknown; it may have executed. Do not retry automatically."
    body = running(error=message, message=f"Error: {message}")
    facts = require_uncertain_envelope(envelope_frame("evaluate_expression", body), "running")
    assert facts["message"] == f"Error: {message}"
    assert not facts["message"].endswith(ERROR_SUFFIX)


def test_an_uncertain_outcome_that_gained_the_retry_sentence_is_rejected():
    message = "Step outcome is unknown; it may have executed. Do not retry automatically."
    body = running(error=message, message=f"Error: {message}{ERROR_SUFFIX}")
    with pytest.raises(ObservationError) as caught:
        require_uncertain_envelope(envelope_frame("step_over", body), "running")
    # Either check may fire first; both mean the appended recovery sentence was refused.
    assert "appended guidance" in str(caught.value) or "invited a retry" in str(caught.value)


def test_the_envelope_projection_does_not_depend_on_request_ids():
    first = require_envelope(envelope_frame("ui_property", running(), ident=4), "running")
    second = require_envelope(envelope_frame("ui_property", running(), ident=99), "running")
    assert first == second


def test_a_missing_state_or_message_is_rejected_rather_than_defaulted():
    for body in (
        {
            "next_actions": list(RELEASED_ACTIONS["running"]),
            "message": RELEASED_MESSAGES["running"],
        },
        {"state": "running", "message": RELEASED_MESSAGES["running"]},
        {"state": "running", "next_actions": list(RELEASED_ACTIONS["running"])},
        {"state": "", "next_actions": [], "message": ""},
    ):
        with pytest.raises(ObservationError):
            envelope_facts(envelope_frame("ui_property", body))


def test_the_released_envelope_builder_matches_the_projection():
    plain = released_envelope("running")
    assert plain["message"] == RELEASED_MESSAGES["running"]
    assert plain["next_actions"] == RELEASED_ACTIONS["running"]
    error = "boom"
    with_error = released_envelope("running", error=error)
    assert with_error["message"] == f"Error: {error}{ERROR_SUFFIX}"
    assert with_error["error"] == error
    # An explicit message wins only when there is no error to shape.
    assert released_envelope("running", message="custom")["message"] == "custom"
