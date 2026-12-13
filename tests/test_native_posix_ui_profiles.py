"""Offline controls for the POSIX UI request inventory and replay boundary."""

import base64
import builtins
import io
import json
from dataclasses import replace
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from .native_posix_behavior import wire_outcome
from .native_posix_ui_profiles import ActiveHistory, build_profiles, classify, inventory, phase_profiles

CATALOG = Path(__file__).parent / "fixtures" / "installed_python_0.23.17" / "catalog.json"
BOUND_EXAMPLES = {
    "x": 12, "y": 24, "from_x": 12, "from_y": 24, "to_x": 40, "to_y": 48,
    "from_automation_id": "Ncd047Source", "to_automation_id": "Ncd047Destination",
    "before": "capture-before", "after": "capture-after", "element_id": 1, "generation": 2,
    "monitor_id": "live-monitor", "buffer_id": "live-buffer", "after_cursor": 1,
    "expected_hwnd": 2048, "expected_physical_width": 640, "expected_physical_height": 480,
}


def inputs(tool, key="default"):
    profile, = (profile for profile in build_profiles(Path("/private/ncd047/open.txt"))
                if profile.tool == tool and profile.key == key)
    return profile


def exchange(profile, payload, *, bindings=None, text=False):
    content = {"content": [{"type": "text", "text": json.dumps(payload)}]} if text else (
        {"structuredContent": payload})
    return {
        "request": {"id": 7, "method": "tools/call",
                    "params": {"name": profile.tool, "arguments": profile.request(bindings or {})}},
        "response": {"id": 7, "result": content},
    }


def observe(profile, wire, *, phase="active", side="reference", pid=812):
    return classify(profile, wire, bindings={}, side=side, phase=phase, target_pid=pid)


def test_frozen_names_operands_types_and_omitted_defaults_are_addressed():
    tools = json.loads(CATALOG.read_text(encoding="utf-8"))["catalog"]["tools"]
    profiles = build_profiles(Path("/private/ncd047/open.txt"))
    assert inventory(profiles, tools) == {
        "missingTools": [], "missingOperands": [], "defaultsWithoutOmission": [],
    }
    for profile in profiles:
        bindings = {key: BOUND_EXAMPLES[key] for key in profile.bound_fields}
        validator = Draft202012Validator(tools[profile.tool]["inputSchema"])
        assert not list(validator.iter_errors(profile.request(bindings))), (profile.tool, profile.key)


def test_inventory_exposes_lost_option_and_omission_cases():
    tools = json.loads(CATALOG.read_text(encoding="utf-8"))["catalog"]["tools"]
    bounded = inputs("ui_get_window_tree", "bounded")
    assert inventory((bounded,), tools)["defaultsWithoutOmission"].count("ui_get_window_tree/max_depth") == 1
    assert "ui_get_window_tree/max_depth" in inventory((replace(bounded, arguments={}),), tools)["missingOperands"]
    assert "ui_query" in inventory((bounded,), tools)["missingTools"]


@pytest.mark.parametrize("text", [False, True])
def test_only_the_owned_pid_and_reference_phase_credit_missing_backend(text):
    profile = inputs("ui_get_window_tree")
    wire = exchange(profile, {"error": "Cannot connect to process 812: No module named 'pywinauto'"}, text=text)
    assert observe(profile, wire) == "REFERENCE_WINDOWS_BACKEND_MISSING"
    assert observe(profile, wire, pid=813) == "APPLICATION_FAILURE_UNCLASSIFIED"
    assert observe(profile, wire, phase="idle") == "APPLICATION_FAILURE_UNCLASSIFIED"
    assert observe(profile, wire, side="candidate") == "APPLICATION_FAILURE_UNCLASSIFIED"


def test_foreign_arguments_and_mcp_errors_never_establish_a_backend_refusal():
    profile = inputs("ui_get_window_tree")
    foreign = exchange(inputs("ui_get_window_tree", "bounded"),
                       {"error": "Cannot connect to process 812: No module named 'pywinauto'"})
    assert observe(profile, foreign) == "UNCORRELATED"
    foreign["request"]["params"]["arguments"] = {}
    foreign["response"]["result"]["isError"] = True
    assert observe(profile, foreign) == "PROTOCOL_OR_TOOL_ERROR"
    foreign["response"]["id"] = 8
    assert observe(profile, foreign) == "UNCORRELATED"


def test_generic_failures_and_unverified_returns_do_not_establish_platform_parity():
    profile = inputs("ui_get_window_tree")
    for error in ("Unsupported or invalid argument.", "The app has no window.", "dotnet CLI not found"):
        assert observe(profile, exchange(profile, {"error": error})) == "APPLICATION_FAILURE_UNCLASSIFIED"
    helper = exchange(profile, {"error": "The local discovery helper is unavailable."})
    assert observe(profile, helper, side="candidate") == "CANDIDATE_HELPER_UNAVAILABLE_CAUSE_UNPROVEN"
    data = exchange(profile, {"data": {"windows": [], "count": 0}})
    assert observe(profile, data) == "APPLICATION_REPLY_EFFECT_UNVERIFIED"


def test_win32_capture_and_annotation_are_different_routes():
    screenshot = inputs("ui_take_screenshot")
    annotated = inputs("ui_take_annotated_screenshot")
    missing_api = {"error": "module 'ctypes' has no attribute 'windll'"}
    assert observe(screenshot, exchange(screenshot, missing_api)) == "REFERENCE_WIN32_API_MISSING"
    assert observe(annotated, exchange(annotated, missing_api)) == "APPLICATION_FAILURE_UNCLASSIFIED"
    control = exchange(annotated, {"error": "No debug process."})
    assert observe(annotated, control, phase="afterStop", pid=None) == "NO_ACTIVE_TARGET_OBSERVED"
    click = inputs("ui_click_annotated", "no-capture")
    guard = exchange(click, {"error": "No annotation data. Call ui_take_annotated_screenshot first."})
    assert observe(click, guard) == "ANNOTATION_PREREQUISITE_OBSERVED"


def test_fresh_stores_require_actual_named_results_instead_of_generic_failure():
    diff = inputs("ui_diff", "missing")
    payload = {"status": "FAIL", "reason": "snapshot not found", "before": "ncd047-absent-before",
               "after": "ncd047-absent-after", "available_snapshots": []}
    assert observe(diff, exchange(diff, {"data": payload}), pid=None) == "EMPTY_SNAPSHOT_STORE_OBSERVED"
    payload["before"] = "another capture"
    assert observe(diff, exchange(diff, {"data": payload})) == "APPLICATION_FAILURE_UNCLASSIFIED"
    monitor = inputs("ui_monitor_wait", "missing")
    payload = {"status": "FAIL", "reason": "event buffer not found", "buffer_id": "ncd047-absent-monitor",
               "monitor_id": "ncd047-absent-monitor", "available_buffers": []}
    assert observe(monitor, exchange(monitor, {"data": payload}), pid=None) == "EMPTY_EVENT_STORE_OBSERVED"
    payload["available_buffers"] = ["some retained capture"]
    assert observe(monitor, exchange(monitor, {"data": payload})) == "APPLICATION_FAILURE_UNCLASSIFIED"


def test_prerequisite_dependent_case_cannot_materialize_with_a_guessed_default():
    drag = inputs("ui_drag", "owned-points")
    with pytest.raises(ValueError, match="incomplete or foreign fixture bindings"):
        drag.request({"from_x": 12})


def test_text_write_compatibility_delta_is_not_a_posix_refusal():
    profile = inputs("ui_text", "set")
    blocked = {"status": "BLOCKED", "reason": "replacement_mode_required", "effect_state": "not_started",
               "verified": False}
    assert observe(profile, exchange(profile, {"data": blocked}), side="candidate") == (
        "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT"
    )
    blocked["effect_state"] = "unknown"
    assert observe(profile, exchange(profile, {"data": blocked}), side="candidate") == (
        "APPLICATION_FAILURE_UNCLASSIFIED"
    )


def test_matching_profile_rejects_an_invalid_fixture_handle_or_identical_drag_points():
    strict = inputs("ui_take_screenshot", "strict-target")
    with pytest.raises(ValueError, match="invalid fixture binding expected_hwnd"):
        strict.request({"expected_hwnd": 0, "expected_physical_width": 640, "expected_physical_height": 480})
    drag = inputs("ui_drag", "owned-points")
    with pytest.raises(ValueError, match="fixture drag endpoints coincide"):
        drag.request({"from_x": 12, "from_y": 24, "to_x": 12, "to_y": 24})


def test_viewport_requires_the_released_backend_connect_envelope():
    viewport = inputs("ui_grid", "viewport")
    reason = "Cannot connect to process 812: No module named 'pywinauto'"
    blocked = {"status": "BLOCKED", "reason": reason, "operation": "ui backend connect"}
    assert observe(viewport, exchange(viewport, {"data": blocked})) == "REFERENCE_WINDOWS_BACKEND_MISSING"
    assert observe(viewport, exchange(viewport, {"error": reason})) == "APPLICATION_FAILURE_UNCLASSIFIED"
    blocked["operation"] = "read grid"
    assert observe(viewport, exchange(viewport, {"data": blocked})) == "APPLICATION_FAILURE_UNCLASSIFIED"


def remember(history, profile, ident, payload):
    decision = history.decision(profile, {profile.tool})
    wire = exchange(profile, payload)
    wire["request"]["id"] = wire["response"]["id"] = ident
    status = observe(profile, wire, side=history.side, pid=history.pid)
    return history.remember(profile, decision, wire, status)


def test_retained_profiles_use_exact_names_and_real_cursor_in_same_history():
    history = ActiveHistory("reference", 812)
    diff = inputs("ui_diff", "captured")
    monitor = inputs("ui_monitor_wait", "retained-options")
    for key, ident in (("id", 11), ("limited", 12)):
        snapshot = inputs("ui_snapshot", key)
        remember(history, snapshot, ident, {"data": {"status": "PASS", "fields": ["focus"],
                                                      "snapshot": snapshot.arguments["snapshot"]}})
    assert history.decision(diff, {diff.tool}) == {
        "arguments": {"before": "ncd047-snapshot-id", "after": "ncd047-limited", "fields": ["focus"]},
        "sources": [11, 12],
    }
    start = inputs("ui_monitor_start", "defaults")
    name = start.arguments["monitor_id"]
    remember(history, start, 13, {"data": {"status": "PASS", "buffer_id": name, "monitor_id": name,
                                            "next_cursor": 4}})
    assert history.decision(monitor, {monitor.tool}) == {
        "arguments": {"monitor_id": name, "after_cursor": 4, "timeout_ms": 600, "poll_interval_ms": 50},
        "sources": [13],
    }
    other = ActiveHistory("candidate", 813)
    assert other.decision(diff, {diff.tool})["status"] == "UNMET_PREREQUISITES"


def test_failed_and_idle_replies_cannot_materialize_live_bindings():
    history = ActiveHistory("reference", 812)
    snapshot = inputs("ui_snapshot", "id")
    for status, state in (("BLOCKED", "running"), ("PASS", "idle")):
        remember(history, snapshot, 11, {"state": state, "data": {"status": status, "fields": ["focus"],
                                                                   "snapshot": snapshot.arguments["snapshot"]}})
    assert not history.snapshots
    guard = inputs("ui_query", "missing-name-field")
    payload = {"state": "idle", "data": {"status": "FAIL", "reason": "unknown UI fields",
                                          "invalid_fields": ["name"], "allowed_fields": [
                                              "focus", "selection", "value", "text", "enabled", "visible", "window"]}}
    assert observe(guard, exchange(guard, payload)) == "UNEXPECTED_TARGET_STATE"
    assert observe(guard, exchange(guard, payload), phase="idle") == "FIELD_VALIDATION_REFUSAL"


def test_live_tree_is_retained_without_dispatching_physical_input():
    history = ActiveHistory("candidate", 812)
    tree = inputs("ui_get_window_tree")
    def element(name, left):
        return {"automationId": name, "rect": {"left": left, "top": 0, "right": left + 10, "bottom": 10}}
    remember(history, tree, 15, {"data": {"windows": [{"children": [
        element("Ncd047DragSource", 0), element("Ncd047DragDestination", 20),
    ]}]}})
    assert history.facts["verified-tree-cache"]["requestIds"] == [15]
    drag = inputs("ui_drag", "cached-ids")
    assert history.decision(drag, {drag.tool}) == {
        "status": "UNMET_PREREQUISITES", "missing": ["isolated-display-and-owned-input-receiver"],
    }

@pytest.mark.parametrize(("tool", "profile_key", "fact"), [
    ("ui_take_annotated_screenshot", "expanded-jpeg", "current-annotation"),
    ("ui_take_screenshot", "evidence", "owned-physical-window"),
])
@pytest.mark.parametrize("image_case", ["valid-jpeg", "valid-png", "valid-webp", "garbage", "wrong-format", "truncated", "no-decoder"])
def test_only_decoded_images_establish_capture_evidence(tool, profile_key, fact, image_case, monkeypatch):
    history = ActiveHistory("candidate", 812)
    capture = inputs(tool, profile_key)
    format = image_case.removeprefix("valid-").upper() if image_case.startswith("valid-") else "JPEG"
    mime = f"image/{format.lower()}"
    raw = b"sample"
    if image_case != "garbage":
        image_module = pytest.importorskip("PIL.Image")
        with io.BytesIO() as encoded:
            image_module.new("RGB", (8, 12)).save(encoded, format="PNG" if image_case == "wrong-format" else format)
            raw = encoded.getvalue()
        if image_case == "truncated":
            raw = raw[:len(raw) // 2]
    if image_case == "no-decoder":
        original_import = builtins.__import__

        def import_without_pillow(name, *args, **kwargs):
            if name == "PIL":
                raise ImportError("Pillow is unavailable")
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", import_without_pillow)
    metadata = {"generation": 3, "process_id": 812, "elements": [{"id": 7, "automationId": "Ncd047Control"}],
                "hwnd": 2048, "capture_metadata": {"physical_width": 8, "physical_height": 12}}
    wire = exchange(capture, {})
    wire["response"]["result"] = {"content": [
        {"type": "image", "data": base64.b64encode(raw).decode("ascii"), "mimeType": mime},
        {"type": "text", "text": json.dumps(metadata)},
    ]}
    decision = history.decision(capture, {capture.tool})
    history.remember(capture, decision, wire, observe(capture, wire, side=history.side, pid=history.pid))
    if not image_case.startswith("valid-"):
        assert fact not in history.facts
        assert wire_outcome(wire)["kind"] == "UNRECOGNIZED_RESULT"
    elif fact == "current-annotation":
        assert history.facts[fact] == {"requestIds": [7], "values": {"element_id": 7, "generation": 3}}
        click = inputs("ui_click_annotated", "current")
        assert history.decision(click, {click.tool})["missing"] == ["isolated-display-and-owned-input-receiver"]
        remember(history, capture, 17, {"error": "capture unavailable"})
        assert history.decision(click, {click.tool})["missing"][0] == fact
    else:
        assert history.facts[fact] == {"requestIds": [7], "values": {
            "expected_hwnd": 2048, "expected_physical_width": 8, "expected_physical_height": 12,
        }}



def test_uncertain_mutation_stops_shared_history_without_a_retry():
    history = ActiveHistory("candidate", 812)
    action = inputs("ui_toggle", "id")
    remember(history, action, 23, {"error": "The toggle could not be confirmed; do not automatically retry."})
    assert history.decision(action, {action.tool}) == {
        "status": "NOT_SENT_AFTER_UNCERTAIN_ACTION", "requestId": 23,
    }


@pytest.mark.parametrize("side, diagnostic", [
    ("reference", "Cannot connect to process 812: No module named 'pywinauto'"),
    ("candidate", "The local discovery helper is unavailable."),
])
def test_tree_diagnostics_cannot_authorize_physical_input(side, diagnostic):
    history = ActiveHistory(side, 812)
    remember(history, inputs("ui_get_window_tree"), 23, {"error": diagnostic})
    for tool, key in (("ui_hold_modifiers", "shift"), ("ui_send_keys", "focused-default"),
                      ("ui_click", "id"), ("ui_hover", "id"), ("ui_file_dialog", "default-accept"),
                      ("ui_grid", "click_row"), ("ui_clipboard_write", "unicode")):
        action = inputs(tool, key)
        assert history.decision(action, {tool}) == {
            "status": "UNMET_PREREQUISITES", "missing": ["isolated-display-and-owned-input-receiver"],
        }


def test_cached_invoke_refusal_requires_the_prior_failed_find_in_this_history():
    action = inputs("ui_invoke", "id")
    find = inputs("ui_find_element", "missing-id")
    error = "The previous find did not establish a current invokable element."
    history = ActiveHistory("candidate", 812)
    unavailable = {"error": "The local discovery helper is unavailable."}
    assert history.decision(action, {action.tool}) == {
        "status": "UNMET_PREREQUISITES", "missing": ["isolated-display-and-owned-input-receiver"],
    }
    remember(history, find, 24, unavailable)
    assert history.decision(action, {action.tool}) == {"arguments": action.arguments, "sources": [24]}
    xpath = inputs("ui_invoke", "xpath")
    assert history.decision(xpath, {xpath.tool})["status"] == "UNMET_PREREQUISITES"
    assert remember(history, action, 25, {"error": error}) == "CANDIDATE_INVOKE_CACHE_PRECONDITION"
    assert history.stop_after is None
    assert history.failed_find_request_id == 24

    remember(history, find, 26, {"data": {"found": True, "automationId": "Ncd047Control"}})
    assert history.decision(action, {action.tool})["status"] == "UNMET_PREREQUISITES"
    assert history.failed_find_request_id is None

    remember(history, find, 27, unavailable)
    assert remember(history, action, 28, {"error": error, "effect_state": "unknown"}) == (
        "APPLICATION_FAILURE_UNCLASSIFIED"
    )
    assert history.stop_after == 28


def test_invoke_cache_message_on_another_tool_does_not_authorize_continuation():
    history = ActiveHistory("candidate", 812)
    remember(history, inputs("ui_find_element", "id"), 23,
             {"error": "The local discovery helper is unavailable."})
    action = inputs("ui_toggle", "id")
    remember(history, action, 24, {"error": "The previous find did not establish a current invokable element."})
    assert history.stop_after == 24


def test_empty_candidate_modifier_ledger_is_a_distinct_observation():
    profile = inputs("ui_get_held_modifiers")
    wire = exchange(profile, {"data": {"modifiers": []}})
    assert observe(profile, wire, side="candidate") == "CANDIDATE_EMPTY_MODIFIER_LEDGER"
    assert observe(profile, wire) == "APPLICATION_REPLY_EFFECT_UNVERIFIED"
    wire["response"]["result"]["isError"] = True
    assert observe(profile, wire, side="candidate") == "PROTOCOL_OR_TOOL_ERROR"


def test_idle_controls_do_not_repeat_the_whole_active_input_inventory():
    profiles = build_profiles(Path("/private/ncd047/open.txt"))
    idle = phase_profiles(profiles, "idle")
    assert inputs("ui_diff", "missing") in idle
    assert inputs("ui_get_window_tree") in idle
    assert inputs("ui_events", "read") not in idle
    assert inputs("ui_click", "id") not in idle


def test_a_proven_pre_dispatch_refusal_does_not_poison_later_profiles():
    history = ActiveHistory("candidate", 812)
    action = inputs("ui_switch_window", "id")
    remember(history, action, 23, {"error": "The local discovery helper is unavailable."})
    assert history.decision(action, {action.tool}) == {"arguments": action.arguments, "sources": []}

@pytest.mark.parametrize(("tool", "key", "sent"), [
    ("ui_click", "id", True), ("ui_set_focus", "xpath", True),
    ("ui_send_keys", "id", True), ("ui_invoke", "id", True),
    ("ui_send_keys", "focused-default", False), ("ui_hold_modifiers", "shift", False),
    ("ui_clipboard_write", "unicode", False), ("ui_click_at", "owned-point", False),
    ("ui_drag", "cached-ids", False), ("ui_click_annotated", "current", False),
])
def test_headless_history_probes_only_target_scoped_requests(tool, key, sent):
    profile = inputs(tool, key)
    history = ActiveHistory("reference", 812, headless=True)
    if sent:
        assert "arguments" not in history.decision(profile, {tool})
    tree = inputs("ui_get_window_tree")
    remember(history, tree, 32, {"state": "running", "error": "Cannot connect to process 812: No module named 'pywinauto'"})
    decision = history.decision(profile, {tool})
    assert ("arguments" in decision) is sent
    if sent:
        assert decision["sources"] == [32]
        remember(history, tree, 33, {"state": "running", "data": {"windows": []}})
        assert "arguments" not in history.decision(profile, {tool})


def test_delivered_pattern_predispatch_refusal_does_not_stop_the_headless_pair():
    toggle = inputs("ui_toggle", "id")
    action = inputs("ui_toggle", "root-name-type")
    history = ActiveHistory("candidate", 812, headless=True)
    error = "The local UI helper is unavailable before dispatch."
    remember(history, inputs("ui_get_window_tree"), 105,
             {"error": "The local discovery helper is unavailable.", "state": "running"})
    remember(history, toggle, 106, {"error": error, "state": "running"})
    assert history.decision(action, {action.tool}) == {"arguments": action.arguments, "sources": []}


@pytest.mark.parametrize("error", ["The local UI helper is unavailable before dispatch.",
                                   "The bound debuggee window is unavailable."])
def test_same_predispatch_text_from_an_unrelated_tool_does_not_clear_uncertainty(error):
    action = inputs("ui_maximize_window")
    history = ActiveHistory("candidate", 812, headless=True)
    remember(history, inputs("ui_get_window_tree"), 105,
             {"error": "The local discovery helper is unavailable.", "state": "running"})
    remember(history, action, 106, {"error": error, "state": "running"})
    assert history.decision(action, {action.tool}) == {
        "status": "NOT_SENT_AFTER_UNCERTAIN_ACTION", "requestId": 106,
    }


@pytest.mark.parametrize("shape", ["extra-text", "conflicting-structured", "duplicate-json-key", "image-and-error"])
def test_ambiguous_selected_batch_cannot_claim_a_denial_or_admit_the_next_call(shape):
    from .native_posix_ui_profiles import platform_refusal

    profile = inputs("ui_send_keys_batch", "selected-paced")
    history = ActiveHistory("reference", 812, headless=True, receiver_refusals=True)
    tree = inputs("ui_get_window_tree", "bounded")
    denied = {"error": "Cannot connect to process 812: No module named 'pywinauto'", "state": "running"}
    remember(history, tree, 5, denied)
    decision = history.decision(profile, {profile.tool})
    assert decision["sources"] == [5]
    wire = exchange(profile, denied, text=True)
    result = wire["response"]["result"]
    if shape == "extra-text":
        result["content"].append({"type": "text", "text": '{"success":true}'})
    elif shape == "conflicting-structured":
        result["structuredContent"] = {"success": True}
    elif shape == "duplicate-json-key":
        result["content"][0]["text"] = '{"error":"a different diagnostic",' + result["content"][0]["text"][1:]
    else:
        result["content"].append({"type": "image", "data": "c2FtcGxl", "mimeType": "image/png"})
    outcome = observe(profile, wire)
    assert platform_refusal(profile, wire, "reference", outcome) is None
    history.remember(profile, decision, wire, outcome)
    assert history.decision(profile, {profile.tool}) == {
        "status": "NOT_SENT_AFTER_UNCERTAIN_ACTION", "requestId": 7,
    }


def test_matching_text_and_structured_refusal_is_one_application_response():
    from .native_posix_ui_profiles import platform_refusal

    profile = inputs("ui_send_keys_batch", "selected-paced")
    denied = {"error": "Cannot connect to process 812: No module named 'pywinauto'", "state": "running"}
    wire = exchange(profile, denied, text=True)
    wire["response"]["result"]["structuredContent"] = denied
    assert platform_refusal(profile, wire, "reference", observe(profile, wire)) == "windows-backend"


def test_platform_route_requires_a_correlated_running_application_refusal():
    from .native_posix_ui_profiles import platform_refusal

    profile = inputs("ui_get_window_tree")
    history = ActiveHistory("candidate", 812, headless=True)
    payload = {"error": "The local discovery helper is unavailable.", "state": "running"}
    for key, value in (("state", "idle"), ("data", {"effect_state": "unknown"})):
        wire = exchange(profile, payload | {key: value})
        status = observe(profile, wire, side=history.side)
        assert platform_refusal(profile, wire, history.side, status) is None
    wire = exchange(profile, payload)
    status = observe(profile, wire, side=history.side)
    assert platform_refusal(profile, wire, history.side, status) == "windows-discovery"
    wire["response"]["id"] = 8
    assert platform_refusal(profile, wire, history.side, observe(profile, wire, side=history.side)) is None


def test_file_dialog_requires_original_explicit_no_dispatch_receipt():
    from .native_posix_ui_profiles import platform_refusal

    profile = inputs("ui_file_dialog", "default-accept")
    payload = {"error": "The packaged provider is required for an owned file dialog.", "state": "running"}
    wire = exchange(profile, payload)
    assert platform_refusal(profile, wire, "candidate", observe(profile, wire, side="candidate")) is None
    payload["data"] = {"input_status": "not_dispatched", "application_outcome": "not_attempted"}
    wire = exchange(profile, payload)
    assert platform_refusal(profile, wire, "candidate", observe(profile, wire, side="candidate")) == "windows-file-dialog"
    payload["data"] = {"status": "BLOCKED", "effect_state": "unknown"}
    wire = exchange(profile, payload)
    assert platform_refusal(profile, wire, "candidate", observe(profile, wire, side="candidate")) is None


@pytest.mark.parametrize(("diagnostic", "receipt", "expected"), [
    ("path must be a full Windows file path, not a device or directory",
     {"input_status": "not_dispatched", "application_outcome": "not_attempted"},
     "CANDIDATE_FILE_DIALOG_PATH_VALIDATION_REFUSAL"),
    ("path must be a full Windows file path, not a device or directory",
     {"input_status": "unknown", "application_outcome": "unconfirmed"},
     "APPLICATION_FAILURE_UNCLASSIFIED"),
    ("A different failure", {"input_status": "not_dispatched", "application_outcome": "not_attempted"},
     "APPLICATION_FAILURE_UNCLASSIFIED"),
])
def test_owned_dialog_path_refusal_only_clears_an_observed_predispatch_guard(diagnostic, receipt, expected):
    history = ActiveHistory("candidate", 812, headless=True)
    remember(history, inputs("ui_get_window_tree"), 23,
             {"state": "running", "error": "The local discovery helper is unavailable."})
    dialog = inputs("ui_file_dialog", "default-accept")
    dialog = replace(dialog, arguments={"path": "/private/ncd047/open.txt"})
    result = remember(history, dialog, 24, {"state": "running", "error": diagnostic, "data": receipt})
    assert result == expected
    assert history.stop_after == (None if expected.endswith("VALIDATION_REFUSAL") else 24)
    later = inputs("ui_file_dialog", "save-accept")
    assert ("arguments" in history.decision(later, {later.tool})) is (history.stop_after is None)


@pytest.mark.parametrize(("path", "state"), [("C:/owned/input.txt", "running"),
                                             ("//server/share/file.txt", "running"),
                                             ("/owned/input.txt", "unknown")])
def test_dialog_guard_cannot_be_inferred_on_other_paths_or_lifetimes(path, state):
    dialog = replace(inputs("ui_file_dialog", "default-accept"), arguments={"path": path})
    payload = {"state": state, "error": "path must be a full Windows file path, not a device or directory",
               "data": {"input_status": "not_dispatched", "application_outcome": "not_attempted"}}
    assert observe(dialog, exchange(dialog, payload), side="candidate") == "APPLICATION_FAILURE_UNCLASSIFIED"


def test_headless_mutation_requires_a_correlated_backend_denial_even_without_physical_input():
    history = ActiveHistory("candidate", 812, headless=True)
    toggle = inputs("ui_toggle", "id")
    tree = inputs("ui_get_window_tree")
    remember(history, tree, 32, {"state": "running", "error": "The app has no window."})
    assert "arguments" not in history.decision(toggle, {toggle.tool})
    remember(history, tree, 33, {"state": "running", "error": "The local discovery helper is unavailable."})
    assert "arguments" in history.decision(toggle, {toggle.tool})


@pytest.mark.parametrize(("tool", "key", "data", "expected"), [
    ("ui_get_held_modifiers", "default", None, "CANDIDATE_WINDOWS_BACKEND_UNAVAILABLE"),
    ("ui_invoke", "xpath", None, "CANDIDATE_WINDOWS_BACKEND_UNAVAILABLE"),
    ("ui_file_dialog", "default-accept", {"input_status": "not_dispatched", "application_outcome": "not_attempted"},
     "CANDIDATE_WINDOWS_BACKEND_UNAVAILABLE"),
    ("ui_file_dialog", "default-accept", None, "APPLICATION_FAILURE_UNCLASSIFIED"),
    ("ui_file_dialog", "default-accept", {"input_status": "unknown", "application_outcome": "unconfirmed"},
     "APPLICATION_FAILURE_UNCLASSIFIED"),
    ("ui_monitor_wait", "missing", None, "APPLICATION_FAILURE_UNCLASSIFIED"),
])
def test_stable_backend_refusal_requires_the_right_profile_and_receipt(tool, key, data, expected):
    profile = inputs(tool, key)
    payload = {"error": "The desktop UI backend is available only on Windows.", "state": "running"}
    if data is not None:
        payload["data"] = data
    assert observe(profile, exchange(profile, payload), side="candidate") == "APPLICATION_FAILURE_UNCLASSIFIED"
    payload["code"] = "UI_DESKTOP_BACKEND_UNAVAILABLE"
    assert observe(profile, exchange(profile, payload), side="candidate") == expected


def test_provider_value_refusal_cannot_override_replacement_mode_validation():
    profile = inputs("ui_text", "set")
    explicit = replace(profile, arguments=profile.arguments | {"replacement_mode": "provider_value"})
    payload = {"error": "The desktop UI backend is available only on Windows.", "state": "running",
               "code": "UI_DESKTOP_BACKEND_UNAVAILABLE", "data": {
                   "status": "BLOCKED", "effect_state": "not_started", "verified": False,
                   "reason": "desktop_ui_backend_unavailable",
               }}
    assert observe(profile, exchange(profile, payload), side="candidate") == "APPLICATION_FAILURE_UNCLASSIFIED"
    assert observe(explicit, exchange(explicit, payload), side="candidate") == "CANDIDATE_WINDOWS_BACKEND_UNAVAILABLE"
    payload["data"]["verified"] = True
    assert observe(explicit, exchange(explicit, payload), side="candidate") == "APPLICATION_FAILURE_UNCLASSIFIED"


@pytest.mark.parametrize(("key", "expected"), [
    ("ui_diff/captured", {"before": "ncd047-snapshot-id", "after": "ncd047-limited"}),
    ("ui_events/read", {"buffer_id": "ncd047-buffer-bounded"}),
    ("ui_events/stop", {"buffer_id": "ncd047-buffer-bounded"}),
    ("ui_monitor_events/retained-defaults", {"monitor_id": "ncd047-monitor-bounded"}),
    ("ui_monitor_events/retained-options", {"monitor_id": "ncd047-monitor-bounded", "after_cursor": 0}),
    ("ui_monitor_poll/retained-defaults", {"monitor_id": "ncd047-monitor-bounded"}),
    ("ui_monitor_poll/retained-options", {"monitor_id": "ncd047-monitor-bounded", "after_cursor": 0}),
    ("ui_monitor_wait/retained-defaults", {"monitor_id": "ncd047-monitor-bounded"}),
    ("ui_monitor_wait/retained-options", {"monitor_id": "ncd047-monitor-bounded", "after_cursor": 0}),
])
def test_failed_console_producer_allows_only_a_private_missing_lookup(key, expected):
    profile = inputs(*key.split("/"))
    history = ActiveHistory("reference", 812, headless=True)
    decision = history.decision(profile, {profile.tool})
    assert history.console_control(profile, decision, None, None) is None
    wrong_pid = {"error": "Cannot connect to process 813: No module named 'pywinauto'", "state": "running"}
    denied = {"error": "Cannot connect to process 812: No module named 'pywinauto'", "state": "running"}
    for key in ("ui_snapshot/id", "ui_snapshot/limited", "ui_events/start-bounded", "ui_monitor_start/bounded"):
        remember(history, inputs(*key.split("/")), 10, wrong_pid)
    assert history.console_control(profile, decision, None, None) is None
    for ident, key in enumerate(("ui_snapshot/id", "ui_snapshot/limited", "ui_events/start-bounded",
                                 "ui_monitor_start/bounded"), 11):
        remember(history, inputs(*key.split("/")), ident, denied)
    control, sources = history.console_control(profile, decision, None, None)
    assert control.request({}) == profile.arguments | expected
    assert sources == ([11, 12] if profile.tool == "ui_diff" else [13] if profile.tool == "ui_events" else [14])
    assert history.decision(profile, {profile.tool}) == decision
    assert not history.facts


@pytest.mark.parametrize("key", [
    "ui_click_annotated/current", "ui_click_annotated/generation", "ui_click_at/owned-point",
    "ui_drag/cached-ids", "ui_drag/owned-points", "ui_drag/paced-points", "ui_take_screenshot/strict-target",
    "ui_clipboard_read/default", "ui_clipboard_write/unicode", "ui_hold_modifiers/shift",
    "ui_release_modifiers/all", "ui_release_modifiers/explicit", "ui_send_keys/focused-default",
    "ui_send_keys_batch/focused-defaults", "ui_send_keys_focused/keys", "ui_send_system_event/theme-default",
    "ui_send_system_event/theme-light", "ui_send_system_event/theme-dark",
])
def test_missing_desktop_resources_never_materialize_coordinates_or_global_calls(key):
    profile = inputs(*key.split("/"))
    for side in ("candidate", "reference"):
        history = ActiveHistory(side, 812, headless=True)
        denied = {"state": "running", "error": "Cannot connect to process 812: No module named 'pywinauto'"}
        if side == "candidate":
            denied |= {"error": "The desktop UI backend is available only on Windows.",
                       "code": "UI_DESKTOP_BACKEND_UNAVAILABLE"}
        for ident, producer in enumerate(("ui_get_window_tree/bounded", "ui_take_screenshot/evidence",
                                          "ui_take_annotated_screenshot/default"), 10):
            remember(history, inputs(*producer.split("/")), ident, denied)
        decision = history.decision(profile, {profile.tool})
        assert decision["status"] == "UNMET_PREREQUISITES"
        assert history.console_control(profile, decision, None, None) is None


@pytest.mark.parametrize(("side", "tree_code", "mode_data", "allowed"), [
    ("candidate", "UI_DESKTOP_BACKEND_UNAVAILABLE", {}, True),
    ("candidate", None, {}, False),
    ("candidate", "UI_DESKTOP_BACKEND_UNAVAILABLE", {"extra": "unknown effect"}, False),
    ("candidate", "UI_DESKTOP_BACKEND_UNAVAILABLE", {"verified": 0}, False),
    ("reference", None, {}, False),
])
def test_explicit_provider_value_requires_exact_prior_refusal(side, tree_code, mode_data, allowed):
    profile = inputs("ui_text", "set")
    history = ActiveHistory(side, 812, headless=True)
    tree = {"state": "running", "error": "The local discovery helper is unavailable."}
    if tree_code:
        tree |= {"error": "The desktop UI backend is available only on Windows.", "code": tree_code}
    remember(history, inputs("ui_get_window_tree", "bounded"), 50, tree)
    data = {"status": "BLOCKED", "reason": "replacement_mode_required", "effect_state": "not_started",
            "verified": False} | mode_data
    wire = exchange(profile, {"state": "running", "data": data})
    wire["request"]["id"] = wire["response"]["id"] = 51
    decision = {"arguments": profile.arguments, "sources": []}
    control = history.console_control(profile, decision, wire, observe(profile, wire, side=side))
    assert (control is not None) is allowed
    if control:
        selected, sources = control
        assert selected.request({}) == profile.arguments | {"replacement_mode": "provider_value"}
        assert sources == [50, 51]

