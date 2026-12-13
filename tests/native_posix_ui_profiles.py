"""Released 0.23.17 POSIX UI probe inputs and bounded wire observations.

The 0.23.17 wheel (sha256 84f2623d8b641247bb981a61c7458519330cd197390e37790ddf4eb218114cb2)
ships the same UI handlers on every platform. Its METADATA installs pywinauto
and Pillow only on win32. The packaged FlaUIBridge.csproj targets net8.0-windows,
win-x64 and WPF. tools/ui.py and tools/ui_evidence.py share that Windows backend
but also have Win32 capture and broker-local state paths. The frozen Windows
catalog supplies the request schema; observations.json has no active UI oracle.

Per-side input provenance is confined to the same installed stdio session and
owned target lifetime. A profile inventory records request shapes independently
of admission, observed refusals, and verified effects.
"""

from __future__ import annotations

import base64
import io
import json
from dataclasses import dataclass, replace
from pathlib import PurePath

from .native_expression_consumer import tool_envelope

IDLE_ERROR = "No debug session is active. Start debugging first."
ANNOTATION_MISSING = "No annotation data. Call ui_take_annotated_screenshot first."
REFUSAL_ENVELOPE_FIELDS = {"error", "state", "next_actions", "message"}
ACTIVE_STATES = ("running", "launch", "continued")
DESKTOP_UNAVAILABLE_CODE = "UI_DESKTOP_BACKEND_UNAVAILABLE"
DESKTOP_UNAVAILABLE_ERROR = "The desktop UI backend is available only on Windows."
FILE_DIALOG_PATH_ERROR = "path must be a full Windows file path, not a device or directory"
FILE_DIALOG_PATH_REFUSAL = "CANDIDATE_FILE_DIALOG_PATH_VALIDATION_REFUSAL"
FILE_DIALOG_NOT_DISPATCHED = {"input_status": "not_dispatched", "application_outcome": "not_attempted"}
PROVIDER_MODE_REQUIRED = {
    "status": "BLOCKED", "effect_state": "not_started", "verified": False,
    "reason": "replacement_mode_required",
}
TEXT_SET = "ui_text/set"
CONTROL = "Ncd047Control"
ABSENT = "Ncd047AbsentControl"
UI_FIELDS = ("focus", "selection", "value", "text", "enabled", "visible", "window")


@dataclass(frozen=True)
class Profile:
    tool: str
    key: str
    arguments: dict
    route: str = "backend"
    prerequisites: tuple[str, ...] = ()
    bound_fields: tuple[str, ...] = ()

    def request(self, bindings: dict) -> dict:
        if set(bindings) != set(self.bound_fields):
            raise ValueError(f"{self.tool}/{self.key}: incomplete or foreign fixture bindings")
        for name, value in bindings.items():
            if name in {"before", "after", "buffer_id", "monitor_id", "from_automation_id", "to_automation_id"}:
                valid = isinstance(value, str) and bool(value.strip())
            elif name in {"x", "y", "from_x", "from_y", "to_x", "to_y"}:
                valid = type(value) is int
            elif name == "after_cursor":
                valid = type(value) is int and value >= 0
            else:
                valid = type(value) is int and value > 0
            if not valid:
                raise ValueError(f"{self.tool}/{self.key}: invalid fixture binding {name}")
        if "from_x" in bindings and (bindings["from_x"], bindings["from_y"]) == (
                bindings["to_x"], bindings["to_y"]):
            raise ValueError(f"{self.tool}/{self.key}: fixture drag endpoints coincide")
        return self.arguments | bindings


def build_profiles(owned_file: PurePath) -> tuple[Profile, ...]:
    """Use a real private file for the file dialog; bind live handles only at capture."""
    profiles = []

    def add(tool, key="default", *, route="backend", needs=(), bind=(), **arguments):
        profiles.append(Profile(f"ui_{tool}", key, arguments, route, needs, bind))

    def selector(tool, *, target=CONTROL, kind="Button", **arguments):
        for key, criteria in (
            ("id", {"automation_id": target}),
            ("root-name-type", {"root_id": "Ncd047Root", "name": "Owned control", "control_type": kind}),
            ("xpath", {"xpath": f"//*[@AutomationId='{target}']"}),
        ):
            request = {**arguments, **criteria}
            for field in ("snapshot", "buffer_id", "monitor_id"):
                if field in request:
                    request[field] += f"-{key}"
            add(tool, key, **request)

    for tool in ("bring_to_front", "clipboard_read", "get_focused_element", "get_held_modifiers"):
        add(tool)
    add("clipboard_write", "unicode", text="NCD-047 Ω")
    for tool in ("click", "double_click", "find_element", "invoke", "right_click", "set_focus"):
        selector(tool)
    add("find_element", "missing-id", automation_id=ABSENT)
    selector("toggle", kind="CheckBox")
    selector("hover")
    add("hover", "timeout", automation_id=CONTROL, timeout_ms=1500)
    selector("wait_for")
    add("wait_for", "timeout", automation_id=CONTROL, timeout=1)
    add("switch_window", "id", automation_id="Ncd047Window")
    add("switch_window", "name", name="NCD-047 owned window")

    for tool in ("close_window", "maximize_window", "minimize_window", "restore_window",
                 "move_window", "resize_window"):
        arguments = {"x": 12, "y": 24} if tool == "move_window" else (
            {"width": 640, "height": 480} if tool == "resize_window" else {})
        add(tool, **arguments)
        add(tool, "named", **arguments, window_title="NCD-047 owned window")

    add("get_window_tree")
    add("get_window_tree", "bounded", max_depth=1, max_children=4)
    selector("query", fields=list(UI_FIELDS))
    add("query", "missing-name-field", route="invalid-fields", automation_id=ABSENT, fields=["name"], max_results=1)
    add("query", "missing-focus-field", automation_id=ABSENT, fields=["focus"], max_results=1)
    selector("snapshot", fields=["focus"], snapshot="ncd047-snapshot")
    add("snapshot", "limited", automation_id=CONTROL, fields=["focus"], max_results=1,
        snapshot="ncd047-limited")
    missing_snapshots = {"before": "ncd047-absent-before", "after": "ncd047-absent-after"}
    add("snapshot", "invalid-fields", route="invalid-fields", automation_id=CONTROL, fields=["name"],
        snapshot="ncd047-invalid-fields")
    add("diff", "missing", route="snapshot-missing", fields=["focus"], **missing_snapshots)
    add("diff", "invalid-fields", route="invalid-fields", fields=["name"], **missing_snapshots)
    add("diff", "captured", needs=("two-snapshots",), bind=("before", "after"), fields=["focus"])

    selector("events", action="start", buffer_id="ncd047-buffer", fields=["focus"])
    add("events", "start-defaults", action="start", buffer_id="ncd047-buffer-defaults",
        automation_id=CONTROL)
    add("events", "start-bounded", action="start", buffer_id="ncd047-buffer-bounded",
        automation_id=CONTROL, fields=["focus"], max_events=3)
    selector("monitor_start", monitor_id="ncd047-monitor", fields=["focus"])
    add("monitor_start", "defaults", monitor_id="ncd047-monitor-defaults", automation_id=CONTROL)
    add("monitor_start", "bounded", monitor_id="ncd047-monitor-bounded", automation_id=CONTROL,
        fields=["focus"], max_events=3)
    for action in ("read", "stop"):
        add("events", f"{action}-missing", route="event-missing", action=action,
            buffer_id="ncd047-absent-buffer")
        add("events", action, needs=("started-buffer",), bind=("buffer_id",), action=action)
    for tool in ("monitor_events", "monitor_poll", "monitor_wait"):
        add(tool, "missing", route="event-missing", monitor_id="ncd047-absent-monitor")
        add(tool, "retained-defaults", needs=("started-monitor",), bind=("monitor_id",))
        options = {"timeout_ms": 600, "poll_interval_ms": 50} if tool == "monitor_wait" else {}
        add(tool, "retained-options", needs=("started-monitor",), bind=("monitor_id", "after_cursor"),
            **options)

    selector("focus", action="assert")
    selector("property", action="read", property="name")
    add("property", "alias", action="read", automation_id=CONTROL, property_name="name")
    selector("text", kind="Edit", action="read")
    for action in ("get_state", "state"):
        add("text", action, action=action, automation_id=CONTROL)
    add("text", "assert-selection", action="assert_selection", automation_id=CONTROL,
        selection_start=0, selection_end=1)
    add("text", "set", action="set_text", automation_id=CONTROL, text="NCD-047 Ω")
    add("read_text", "id", automation_id=CONTROL)
    add("read_text", "root-name", root_id="Ncd047Root", name="Owned control")
    add("read_text", "xpath", xpath=f"//*[@AutomationId='{CONTROL}']")
    add("get_selected_item", "id", automation_id="Ncd047List")
    add("get_selected_item", "root", automation_id="Ncd047List", root_id="Ncd047Root")
    add("get_selected_item", "xpath", automation_id="Ncd047List",
        xpath="//*[@AutomationId='Ncd047List']")

    for tool in ("expand", "collapse"):
        add(tool, "id", automation_id=CONTROL)
    add("set_value", "number", automation_id=CONTROL, value=2.5)
    add("select_items", "replace-default", automation_id="Ncd047List", indices=[0])
    add("select_items", "add", automation_id="Ncd047List", indices=[1], mode="add")
    add("scroll", "down-default", automation_id=CONTROL)
    for direction in ("up", "left", "right"):
        add("scroll", direction, automation_id=CONTROL, direction=direction, amount=1)
    add("realize_virtualized_item", "name", container_automation_id="Ncd047List",
        prop_name="Name", value="Owned row 2")
    add("file_dialog", "default-accept", path=str(owned_file))
    add("file_dialog", "save-accept", path=str(owned_file), accept_button="Save")

    selector("key_sequence", modifiers=["shift"], keys=["tab"])
    selector("send_keys", kind="Edit", keys="N47")
    add("send_keys", "focused-default", keys="N47")
    add("send_keys_focused", "keys", keys="N47")
    add("send_keys_batch", "focused-defaults", keys=["N", "47"])
    add("send_keys_batch", "selected-paced", automation_id=CONTROL, keys=["N", "47"], delay_ms=25)
    add("hold_modifiers", "shift", modifiers=["shift"])
    add("release_modifiers", "all", modifiers="all")
    add("release_modifiers", "explicit", modifiers=["shift"])
    add("send_system_event", "theme-default", event="theme_change")
    for mode in ("light", "dark"):
        add("send_system_event", f"theme-{mode}", event="theme_change", mode=mode)
    add("click_at", "owned-point", needs=("owned-coordinates",), bind=("x", "y"))
    endpoints = ("from_x", "from_y", "to_x", "to_y")
    add("drag", "owned-points", needs=("owned-coordinates",), bind=endpoints)
    add("drag", "paced-points", needs=("owned-coordinates",), bind=endpoints,
        speed_ms=240, hold_modifiers=["shift"])
    add("drag", "cache-miss", route="drag-cache-missing",
        from_automation_id="Ncd047AbsentDragSource", to_automation_id="Ncd047AbsentDragDestination")
    add("drag", "cached-ids", needs=("verified-tree-cache",), bind=("from_automation_id", "to_automation_id"))

    add("take_screenshot", route="win32-capture")
    for format in ("png", "jpeg"):
        add("take_screenshot", f"format-{format}", route="win32-capture", format=format, max_width=640)
    add("take_screenshot", "evidence", route="win32-capture", evidence=True)
    add("take_screenshot", "crop", route="win32-capture", evidence=True,
        crop_x=0, crop_y=0, crop_width=1, crop_height=1)
    add("take_screenshot", "strict-target", route="backend", evidence=True,
        needs=("owned-physical-window",),
        bind=("expected_hwnd", "expected_physical_width", "expected_physical_height"))
    add("take_annotated_screenshot", route="annotation-capture")
    for format in ("png", "jpeg"):
        add("take_annotated_screenshot", f"expanded-{format}", route="annotation-capture", compact=False,
            format=format, interactive_only=False, max_depth=2, max_width=640)
    add("click_annotated", "no-capture", route="annotation-missing", element_id=1)
    add("click_annotated", "current", needs=("current-annotation",), bind=("element_id",))
    add("click_annotated", "generation", needs=("current-annotation",),
        bind=("element_id", "generation"))

    grid = {"automation_id": "Ncd047Grid"}
    column = {"columns": ["Name"]}
    row = {"row_index": 0}
    selector("grid", target="Ncd047Grid", kind="DataGrid", action="visible_rows")
    for action in ("rows", "snapshot", "cells", "cell_values", "selected_rows", "selected",
                   "selection", "get_state", "state"):
        add("grid", action, **grid, action=action)
    add("grid", "bounded-snapshot", **grid, action="snapshot", rows={"indices": [0]}, **column)
    add("grid", "viewport", route="grid-viewport", **grid, action="viewport",
        rows={"indices": [0]}, identity={"column": "Name"}, expect={"selected_payload_preserved": True},
        phase="before", probe_name="ncd047-grid")
    for action in ("select_range", "assert_range"):
        add("grid", action, **grid, action=action, start_index=0, end_index=1, **column)
    add("grid", "ensure_visible", **grid, **row, action="ensure_visible", max_scrolls=2,
        scroll_settle_ms=50, **column)
    add("grid", "select_row", **grid, action="select_row", row_key="Owned row 1", **column)
    for action in ("click_row", "right_click_row", "double_click_row"):
        add("grid", action, **grid, **row, action=action, column="Name", ensure_visible=True, **column)
    return tuple(sorted(profiles, key=active_order))


def inventory(profiles: tuple[Profile, ...], tools: dict) -> dict:
    """Report schema gaps independently of execution and distinguish omitted defaults."""
    expected = {name: tool["inputSchema"] for name, tool in tools.items() if name.startswith("ui_")}
    explicit = {name: set() for name in expected}
    omitted = {name: set() for name in expected}
    identities = set()
    for profile in profiles:
        identity = (profile.tool, profile.key)
        if identity in identities or profile.tool not in expected:
            raise ValueError(f"duplicate or foreign UI profile: {identity}")
        identities.add(identity)
        schema = expected[profile.tool]
        keys = profile.arguments.keys() | set(profile.bound_fields)
        if keys - schema["properties"].keys() or set(schema.get("required", [])) - keys:
            raise ValueError(f"invalid argument names for {identity}")
        explicit[profile.tool].update(keys)
        omitted[profile.tool].update(key for key, prop in schema["properties"].items()
                                     if "default" in prop and key not in keys)
    return {
        "missingTools": sorted(expected.keys() - {name for name, _ in identities}),
        "missingOperands": sorted(f"{name}/{key}" for name, s in expected.items()
                                  for key in s["properties"].keys() - explicit[name]),
        "defaultsWithoutOmission": sorted(f"{name}/{key}" for name, s in expected.items()
                                          for key, prop in s["properties"].items()
                                          if "default" in prop and key not in omitted[name]),
    }


def identity(profile: Profile) -> str:
    return f"{profile.tool}/{profile.key}"


LIFETIME_CONTROLS = {
    "ui_get_window_tree/default", "ui_get_window_tree/bounded", "ui_find_element/missing-id",
    "ui_query/missing-name-field", "ui_query/missing-focus-field",
}
FRESH_CONTROLS = {"invalid-fields", "snapshot-missing", "event-missing", "annotation-missing", "drag-cache-missing"}
PHYSICAL_PREREQUISITES = {"owned-coordinates", "verified-tree-cache", "current-annotation"}
DISPLAY_ACTIONS = {
    "ui_bring_to_front", "ui_clipboard_read", "ui_clipboard_write", "ui_hold_modifiers",
    "ui_release_modifiers", "ui_send_system_event", "ui_send_keys_focused", "ui_send_keys_batch",
}
PHYSICAL_INPUT_TOOLS = DISPLAY_ACTIONS | {
    "ui_click", "ui_click_at", "ui_click_annotated", "ui_double_click", "ui_drag", "ui_file_dialog",
    "ui_hover", "ui_invoke", "ui_key_sequence", "ui_right_click", "ui_scroll", "ui_select_items", "ui_send_keys",
    "ui_set_focus",
}
READS = {
    "ui_clipboard_read", "ui_diff", "ui_find_element", "ui_focus", "ui_get_focused_element",
    "ui_get_held_modifiers", "ui_get_selected_item", "ui_get_window_tree", "ui_monitor_events",
    "ui_monitor_poll", "ui_monitor_start", "ui_monitor_wait", "ui_property", "ui_query",
    "ui_read_text", "ui_snapshot", "ui_take_screenshot", "ui_take_annotated_screenshot", "ui_wait_for",
}


def mutation(profile: Profile) -> bool:
    if profile.tool == "ui_text":
        return profile.arguments["action"] == "set_text"
    if profile.tool == "ui_grid":
        return profile.arguments["action"] in {
            "select_range", "select_row", "ensure_visible", "click_row", "right_click_row", "double_click_row",
        }
    return profile.tool not in READS and profile.tool != "ui_events" and profile.route not in FRESH_CONTROLS


def requires_input_receiver(profile: Profile) -> bool:
    if profile.route in FRESH_CONTROLS:
        return False
    return (profile.tool in PHYSICAL_INPUT_TOOLS
            or profile.tool == "ui_grid" and profile.arguments["action"] in {
                "click_row", "right_click_row", "double_click_row",
            })


def active_order(profile: Profile) -> int:
    if profile.route in FRESH_CONTROLS:
        return 0
    if profile.tool == "ui_get_window_tree":
        return 1
    if profile.prerequisites:
        return 4 if profile.tool == "ui_events" and profile.arguments["action"] == "stop" else 3
    if profile.tool in DISPLAY_ACTIONS:
        return 6
    return 5 if mutation(profile) else 2


def phase_profiles(profiles: tuple[Profile, ...], phase: str, *, headless: bool = False,
                   offscreen: bool = False):
    if phase == "active":
        if headless and offscreen:
            return tuple(Profile(p.tool, p.key, dict(OFFSCREEN_ARGUMENTS[identity(p)]), "offscreen-refusal")
                         if identity(p) in OFFSCREEN_ARGUMENTS else p for p in profiles)
        return profiles
    return tuple(profile for profile in profiles if identity(profile) in LIFETIME_CONTROLS or (
        (phase == "idle" or headless) and profile.route in FRESH_CONTROLS - {"annotation-missing", "drag-cache-missing"}
    ))


def _same_json(left, right) -> bool:
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def reply_payload(result: dict, *, images: bool = False) -> dict | None:
    if result.keys() - {"content", "isError", "structuredContent"}:
        return None
    structured = result.get("structuredContent")
    if "structuredContent" in result and not isinstance(structured, dict):
        return None
    if "content" not in result:
        return structured
    content = result["content"]
    if not isinstance(content, list) or not content:
        return None
    if len(content) == 2 and images:
        image = content[0]
        if (not isinstance(image, dict) or image.get("type") != "image"
                or not isinstance(image.get("data"), str) or not image["data"]
                or not isinstance(image.get("mimeType"), str) or not image["mimeType"].startswith("image/")):
            return None
    elif len(content) != 1:
        return None
    text = content[-1]
    if (not isinstance(text, dict) or text.keys() != {"type", "text"} or text["type"] != "text"
            or not isinstance(text["text"], str)):
        return None

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate application reply key")
        return obj

    try:
        payload = json.loads(text["text"], object_pairs_hook=unique)
    except ValueError:
        return None
    if not isinstance(payload, dict) or structured is not None and not _same_json(payload, structured):
        return None
    return payload


def classify(profile: Profile, exchange: dict, *, bindings: dict, side: str,
             phase: str, target_pid: int | None) -> str:
    """Classify one phase-pinned reply, without inferring an effect or claiming parity."""
    arguments = profile.request(bindings)
    request, response = exchange.get("request"), exchange.get("response")
    if (not isinstance(request, dict) or type(request.get("id")) is not int
            or request.get("method") != "tools/call"
            or not _same_json(request.get("params"), {"name": profile.tool, "arguments": arguments})
            or not isinstance(response, dict) or type(response.get("id")) is not int
            or response["id"] != request["id"]):
        return "UNCORRELATED"
    result = response.get("result")
    if "error" in response or not isinstance(result, dict) or result.get("isError", False) is not False:
        return "PROTOCOL_OR_TOOL_ERROR"
    screenshot = profile.tool in ("ui_take_screenshot", "ui_take_annotated_screenshot")
    envelope = reply_payload(result, images=screenshot)
    if envelope is None:
        return "AMBIGUOUS_APPLICATION_REPLY"
    data = envelope.get("data")
    if not isinstance(data, dict):
        data = envelope
    error = envelope.get("error") or data.get("error")
    reported_state = envelope.get("state")
    if isinstance(reported_state, dict):
        reported_state = reported_state.get("event")
    if phase == "active" and reported_state in ("idle", "terminated", "stopped"):
        return "UNEXPECTED_TARGET_STATE"
    if len(result.get("content", ())) == 2:
        return "AMBIGUOUS_APPLICATION_REPLY" if error else "APPLICATION_REPLY_EFFECT_UNVERIFIED"
    if profile.route == "invalid-fields" and not error and data == {
        "status": "FAIL", "reason": "unknown UI fields", "invalid_fields": ["name"],
        "allowed_fields": list(UI_FIELDS),
    }:
        return "FIELD_VALIDATION_REFUSAL"
    if profile.route == "snapshot-missing" and not error and data.get("status") == "FAIL" and (
            data.get("reason"), data.get("before"), data.get("after"), data.get("available_snapshots")) == (
            "snapshot not found", arguments["before"], arguments["after"], []):
        return "EMPTY_SNAPSHOT_STORE_OBSERVED"
    if profile.route == "event-missing" and not error and data.get("status") == "FAIL":
        event_control = profile.tool == "ui_events"
        name = arguments["buffer_id" if event_control else "monitor_id"]
        if (data.get("reason") == "event buffer not found" and data.get("buffer_id") == name
                and data.get("available_buffers") == []
                and ("monitor_id" not in data if event_control else data.get("monitor_id") == name)):
            return "EMPTY_EVENT_STORE_OBSERVED"
    if profile.route == "annotation-missing" and error == ANNOTATION_MISSING:
        return "ANNOTATION_PREREQUISITE_OBSERVED"
    if profile.route == "drag-cache-missing" and error == (
        f"Element '{arguments['from_automation_id']}' not in cache. Call ui_get_window_tree first."
        if side == "reference" else
        "Drag endpoints are not verified. For AutomationIds, refresh the selected window tree first."
    ):
        return "DRAG_CACHE_PREREQUISITE_OBSERVED"
    if phase == "active" and side == "candidate" and reported_state in ACTIVE_STATES and (
            type(target_pid) is int and target_pid > 0):
        if (envelope.get("code") == DESKTOP_UNAVAILABLE_CODE
                and envelope.get("error") == DESKTOP_UNAVAILABLE_ERROR
                and profile.route not in FRESH_CONTROLS
                and profile.tool not in STORE_READS
                and not (profile.tool == "ui_events" and arguments["action"] != "start")):
            if profile.tool == "ui_file_dialog":
                receipt_matches = data == FILE_DIALOG_NOT_DISPATCHED
            elif profile.tool == "ui_text" and arguments["action"] == "set_text":
                receipt_matches = (arguments.get("replacement_mode") == "provider_value"
                                   and data.get("verified") is False and data == {
                                       "status": "BLOCKED", "effect_state": "not_started", "verified": False,
                                       "reason": "desktop_ui_backend_unavailable",
                                   })
            else:
                receipt_matches = "data" not in envelope
            if receipt_matches and envelope.keys() <= REFUSAL_ENVELOPE_FIELDS | {"code", "data"}:
                return "CANDIDATE_WINDOWS_BACKEND_UNAVAILABLE"
        if (profile.tool == "ui_file_dialog" and envelope.get("error") == FILE_DIALOG_PATH_ERROR
                and data == FILE_DIALOG_NOT_DISPATCHED and envelope.keys() <= REFUSAL_ENVELOPE_FIELDS | {"data"}):
            path = arguments["path"].replace("\\", "/")
            if path.startswith("/") and not path.startswith("//"):
                return FILE_DIALOG_PATH_REFUSAL
    backend_error = error
    if (side == "reference" and profile.route == "grid-viewport" and not error
            and data.get("status") == "BLOCKED" and data.get("operation") == "ui backend connect"):
        backend_error = data.get("reason")
    if phase in ("idle", "afterStop"):
        idle_errors = {IDLE_ERROR}
        if side == "candidate":
            idle_errors.add("An owned local launch is required.")
        if side == "reference" and profile.tool == "ui_take_screenshot":
            idle_errors.add("No debug process. Start debugging first.")
        if side == "reference" and profile.tool == "ui_take_annotated_screenshot":
            idle_errors.add("No debug process.")
        if isinstance(backend_error, str) and backend_error in idle_errors:
            return "NO_ACTIVE_TARGET_OBSERVED"
    if backend_error in (IDLE_ERROR, "An owned local launch is required.", "No debug process.",
                         "No debug process. Start debugging first."):
        return "UNEXPECTED_NO_ACTIVE_TARGET"
    if phase == "active" and type(target_pid) is int and target_pid > 0:
        if (side == "reference" and profile.route in ("backend", "offscreen-refusal", "annotation-capture",
                                                       "grid-viewport", "win32-capture")
                and backend_error == f"Cannot connect to process {target_pid}: No module named 'pywinauto'"
                and (profile.route != "grid-viewport" or not error)):
            return "REFERENCE_WINDOWS_BACKEND_MISSING"
        if (side == "reference" and profile.route == "win32-capture"
                and error == "module 'ctypes' has no attribute 'windll'"):
            return "REFERENCE_WIN32_API_MISSING"
        if (side == "candidate" and envelope.get("error") == "The local discovery helper is unavailable."
                and envelope.keys() <= REFUSAL_ENVELOPE_FIELDS):
            return "CANDIDATE_HELPER_UNAVAILABLE_CAUSE_UNPROVEN"
        if side == "candidate" and profile.tool == "ui_get_held_modifiers" and not error and data == {"modifiers": []}:
            return "CANDIDATE_EMPTY_MODIFIER_LEDGER"
        if (side == "candidate" and profile.tool in ("ui_clipboard_read", "ui_clipboard_write")
                and error == "FlaUI bridge required for Clipboard (STA threading)"):
            return "CANDIDATE_CLIPBOARD_BRIDGE_REQUIRED"
    if (side == "candidate" and profile.tool == "ui_text" and arguments["action"] == "set_text"
            and data.get("status") == "BLOCKED" and data.get("reason") == "replacement_mode_required"
            and data.get("effect_state") == "not_started" and data.get("verified") is False):
        return "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT"
    if error or data.get("status") in ("FAIL", "BLOCKED", "ERROR", "INVALID_SETUP", "UNSUPPORTED") or data.get("success") is False:
        return "APPLICATION_FAILURE_UNCLASSIFIED"
    if data:
        return "APPLICATION_REPLY_EFFECT_UNVERIFIED"
    return "UNCLASSIFIED_REPLY"


ACTIVE_GUARDS = {
    "FIELD_VALIDATION_REFUSAL", "EMPTY_SNAPSHOT_STORE_OBSERVED", "EMPTY_EVENT_STORE_OBSERVED",
    "ANNOTATION_PREREQUISITE_OBSERVED", "DRAG_CACHE_PREREQUISITE_OBSERVED",
}
BACKEND_OBSERVATIONS = {
    "REFERENCE_WINDOWS_BACKEND_MISSING", "REFERENCE_WIN32_API_MISSING",
    "CANDIDATE_HELPER_UNAVAILABLE_CAUSE_UNPROVEN", "CANDIDATE_CLIPBOARD_BRIDGE_REQUIRED",
    "CANDIDATE_WINDOWS_BACKEND_UNAVAILABLE",
}


def positive_application(exchange: dict) -> dict:
    response = exchange["response"]
    if not isinstance(response, dict) or "error" in response:
        return {}
    result = response.get("result")
    if not isinstance(result, dict) or result.get("isError", False) is not False:
        return {}
    envelope = reply_payload(result, images=True)
    if envelope is None:
        return {}
    data = envelope.get("data")
    if not isinstance(data, dict):
        data = envelope
    if not (data.get("error") or envelope.get("error")) and data.get("status") in (None, "PASS") and (
            data.get("success") is not False and data.get("effect_state") not in ("unknown", "not_started")):
        return data
    return {}


def image_reply(exchange: dict) -> bool:
    content = exchange["response"]["result"].get("content")
    if not isinstance(content, list) or not content:
        return False
    item = content[0]
    if not isinstance(item, dict) or item.get("type") != "image" or not isinstance(item.get("data"), str):
        return False
    mime = item.get("mimeType")
    if mime not in ("image/jpeg", "image/png", "image/webp"):
        return False
    try:
        from PIL import Image
    except ImportError:
        return False
    try:
        with Image.open(io.BytesIO(base64.b64decode(item["data"], validate=True))) as image:
            if image.format != mime.removeprefix("image/").upper():
                return False
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return False
    return True


def tree_points(data: dict) -> dict:
    # Use distinct IDs and known rectangular elements from the returned tree only.
    pending = [data]
    seen, points = set(), {}
    while pending:
        node = pending.pop()
        if not isinstance(node, dict):
            continue
        children = node.get("children")
        if isinstance(children, list):
            pending.extend(children)
        name = node.get("automationId", node.get("automation_id"))
        if not isinstance(name, str) or not name:
            continue
        if name in seen:
            points.pop(name, None)
            continue
        seen.add(name)
        edges = node.get("rect")
        if not isinstance(edges, dict):
            continue
        left, top, right, bottom = (edges.get(key) for key in ("left", "top", "right", "bottom"))
        if all(type(edge) is int for edge in (left, top, right, bottom)) and left < right and top < bottom:
            points[name] = [(left + right) // 2, (top + bottom) // 2]
    return points



# These refusal probes bind a selector or a private file to the owned console
# lifetime. No global, focused-default, coordinate, or generated input runs here.
HEADLESS_RECEIVER_PROBES = {
    "ui_bring_to_front", "ui_click", "ui_double_click", "ui_file_dialog", "ui_hover", "ui_invoke",
    "ui_key_sequence", "ui_right_click", "ui_scroll", "ui_select_items", "ui_set_focus",
}
DISCOVERY_TOOLS = {
    "ui_find_element", "ui_focus", "ui_get_focused_element", "ui_get_selected_item", "ui_get_window_tree",
    "ui_monitor_start", "ui_property", "ui_query", "ui_read_text", "ui_snapshot", "ui_switch_window",
    "ui_text", "ui_wait_for",
}
PATTERN_TOOLS = {"ui_toggle", "ui_expand", "ui_collapse", "ui_set_value", "ui_select_items", "ui_invoke"}
WINDOW_TOOLS = {
    "ui_close_window", "ui_maximize_window", "ui_minimize_window", "ui_move_window", "ui_resize_window",
    "ui_restore_window",
}
WINDOW_INPUT_TOOLS = {
    "ui_bring_to_front", "ui_double_click", "ui_right_click", "ui_scroll", "ui_send_keys", "ui_set_focus",
    "ui_send_keys_batch",
}


STORE_READS = {"ui_diff", "ui_monitor_events", "ui_monitor_poll", "ui_monitor_wait"}
POINTER_TOOLS = {
    "ui_click", "ui_click_at", "ui_click_annotated", "ui_double_click", "ui_drag", "ui_hover", "ui_right_click",
}
KEYBOARD_TOOLS = {"ui_key_sequence", "ui_send_keys", "ui_send_keys_batch", "ui_send_keys_focused"}


def windows_requirements(profile: Profile) -> tuple[str, ...]:
    """Resources a positive effect or readback would need, separate from refusal probes."""
    tool, args = profile.tool, profile.arguments
    if profile.route in FRESH_CONTROLS or tool == "ui_get_held_modifiers":
        return ()
    requirements = profile.prerequisites
    if tool in STORE_READS or tool == "ui_events" and args["action"] != "start":
        return requirements
    if tool in POINTER_TOOLS or tool == "ui_grid" and requires_input_receiver(profile):
        return (*requirements, "owned-pointer-target")
    if tool in KEYBOARD_TOOLS | {"ui_hold_modifiers", "ui_release_modifiers"}:
        return (*requirements, "active-input-receiver")
    if tool in {"ui_clipboard_read", "ui_clipboard_write"}:
        return (*requirements, "isolated-windows-clipboard")
    if tool in {"ui_bring_to_front", "ui_send_system_event"}:
        return (*requirements, "owned-ui-window", "isolated-windows-desktop")
    if tool == "ui_file_dialog":
        return (*requirements, "owned-file-dialog")
    return requirements or ("owned-ui-window",)


def headless_receiver_probe(profile: Profile) -> bool:
    if profile.tool in HEADLESS_RECEIVER_PROBES:
        return True
    if profile.tool in {"ui_send_keys", "ui_send_keys_batch"}:
        return bool({"automation_id", "name", "xpath"} & profile.arguments.keys())
    return profile.tool == "ui_grid" and requires_input_receiver(profile)


def headless_mutation_probe(profile: Profile) -> bool:
    return (headless_receiver_probe(profile)
            or profile.tool in WINDOW_TOOLS | PATTERN_TOOLS | {"ui_realize_virtualized_item", "ui_switch_window"}
            or profile.tool in {"ui_grid", "ui_text"} and bool(profile.arguments.get("automation_id")))


def platform_refusal(profile: Profile, exchange: dict, side: str, outcome: str) -> str | None:
    """Identify a known Windows provider branch after correlation and POSIX admission."""
    if outcome not in BACKEND_OBSERVATIONS | {"APPLICATION_FAILURE_UNCLASSIFIED"}:
        return None
    data, envelope = tool_envelope(exchange["response"]["result"])
    state = envelope.get("state")
    if isinstance(state, dict):
        state = state.get("event")
    if state not in ACTIVE_STATES:
        return None
    if outcome == "CANDIDATE_WINDOWS_BACKEND_UNAVAILABLE":
        return "windows-desktop-unavailable"
    tool, args = profile.tool, profile.arguments
    error = envelope.get("error")
    bare_error = envelope.keys() <= REFUSAL_ENVELOPE_FIELDS
    if side == "reference":
        if outcome == "REFERENCE_WIN32_API_MISSING" and bare_error:
            return "win32-capture"
        if outcome == "REFERENCE_WINDOWS_BACKEND_MISSING" and (
            bare_error or profile.route == "grid-viewport" and
            data.get("requested_action") == data.get("canonical_action") == "viewport"
        ):
            return "windows-backend"
        return None
    if not bare_error:
        if (tool == "ui_file_dialog" and error == "The packaged provider is required for an owned file dialog."
                and data == FILE_DIALOG_NOT_DISPATCHED
                and envelope.keys() <= REFUSAL_ENVELOPE_FIELDS | {"data"}):
            return "windows-file-dialog"
        if tool == "ui_hover" and not error and data.get("status") == "BLOCKED" and (
                data.get("backend"), data.get("capability"), data.get("reason")) == (
                "pywinauto", "selector-scoped pointer hover",
                "selector-scoped pointer hover requires the FlaUI bridge backend"):
            return "windows-hover"
        if tool == "ui_key_sequence" and not error and data == {
            "status": "BLOCKED", "unsupported": True, "backend": "pywinauto",
            "reason": "FlaUI bridge required for scoped key sequence. The pywinauto backend cannot prove held modifiers across keys.",
        }:
            return "windows-keys"
        return None
    if outcome == "CANDIDATE_HELPER_UNAVAILABLE_CAUSE_UNPROVEN" and (
        tool in DISCOVERY_TOOLS and not (tool == "ui_text" and args.get("action") == "set_text")
        or tool == "ui_events" and args["action"] == "start"
    ):
        return "windows-discovery"
    if tool in PATTERN_TOOLS and error == "The local UI helper is unavailable before dispatch.":
        return "windows-pattern"
    if tool == "ui_grid" and error == "The owned Grid read requires a configured provider.":
        return "windows-grid"
    if tool == "ui_take_screenshot" and error == "No PNG is available for the originally observed window.":
        return "win32-capture"
    if tool == "ui_take_annotated_screenshot" and error == (
            "No usable nonactivating raster and stable marks are available for the originally observed window."):
        return "windows-annotation"
    if outcome == "CANDIDATE_CLIPBOARD_BRIDGE_REQUIRED":
        return "windows-clipboard"
    if tool in WINDOW_TOOLS and error == "The debug session is unavailable or retired.":
        return "windows-window-state"
    if tool in WINDOW_INPUT_TOOLS and error == "The bound debuggee window is unavailable.":
        return "windows-window-input"
    if tool == "ui_click" and error == "The original window could not be verified for the click.":
        return "windows-window-input"
    if tool == "ui_click" and "xpath" in args and error == (
        "XPath click requires the FlaUI bridge. Use an exact AutomationId, name, control type, or root instead."
    ):
        return "windows-selector"
    if tool == "ui_toggle" and "xpath" in args and error == (
        "XPath search requires FlaUI backend. Use automationId/name/controlType for toggle on pywinauto."
    ):
        return "windows-pattern"
    if tool == "ui_invoke" and "xpath" in args and error == (
        "XPath search requires FlaUI backend. Use automationId/name/controlType for invoke on pywinauto."
    ):
        return "windows-selector"
    if tool == "ui_realize_virtualized_item" and error == "FlaUI bridge required for VirtualizedItemPattern":
        return "windows-pattern"
    return None


# These are the producers this profile plan can use, not evidence that they ran.
CONSOLE_RESOURCE_PROBES = {
    "two-snapshots": (("ui_snapshot/id", "ui_snapshot/limited"), "ui_diff/missing"),
    "started-buffer": (tuple(f"ui_events/{variant}" for variant in (
        "id", "root-name-type", "xpath", "start-defaults", "start-bounded",
    )), None),
    "started-monitor": (tuple(f"ui_monitor_start/{variant}" for variant in (
        "id", "root-name-type", "xpath", "defaults", "bounded",
    )), None),
    "current-annotation": (("ui_take_annotated_screenshot/default", "ui_take_annotated_screenshot/expanded-png",
                             "ui_take_annotated_screenshot/expanded-jpeg"), "ui_click_annotated/no-capture"),
    "verified-tree-cache": (("ui_get_window_tree/default", "ui_get_window_tree/bounded"), "ui_drag/cache-miss"),
    "owned-physical-window": (("ui_take_screenshot/evidence",), None),
}

CONSOLE_PRODUCERS = frozenset(producer for producers, _ in CONSOLE_RESOURCE_PROBES.values()
                              for producer in producers)

CONSOLE_GUARD_OUTCOMES = {
    "two-snapshots": "EMPTY_SNAPSHOT_STORE_OBSERVED",
    "started-buffer": "EMPTY_EVENT_STORE_OBSERVED",
    "started-monitor": "EMPTY_EVENT_STORE_OBSERVED",
    "current-annotation": "ANNOTATION_PREREQUISITE_OBSERVED",
    "verified-tree-cache": "DRAG_CACHE_PREREQUISITE_OBSERVED",
}

CONSOLE_RELATED_PROBES = {
    "ui_send_keys": "ui_send_keys/id",
    "ui_send_keys_batch": "ui_send_keys_batch/selected-paced",
    "ui_hold_modifiers": "ui_get_held_modifiers/default",
    "ui_release_modifiers": "ui_get_held_modifiers/default",
    "ui_click_at": "ui_click/id",
    "ui_drag": "ui_drag/cache-miss",
}

EXACT_WINDOWS_REFUSALS = {
    "reference": frozenset(("windows-backend", "win32-capture")),
    "candidate": frozenset(("windows-desktop-unavailable",)),
}

# A route whose cause was never established identifies no platform branch. It stays a
# diagnostic observation on its own row and never credits a paired platform refusal.
UNPROVEN_WINDOWS_REFUSALS = frozenset(("windows-discovery",))

# Every route platform_refusal can name for the candidate's own native dispatch. The
# reference-only branches are not creditable on the candidate side, and neither is a route
# whose cause was never established.
CREDITED_WINDOWS_REFUSALS = {
    "reference": EXACT_WINDOWS_REFUSALS["reference"],
    "candidate": frozenset((
        "windows-desktop-unavailable", "windows-file-dialog", "windows-hover", "windows-keys",
        "windows-pattern", "windows-grid", "win32-capture", "windows-annotation", "windows-clipboard",
        "windows-window-state", "windows-window-input", "windows-selector",
    )),
}


def credited_platform_refusal(side, row):
    """Whether this side's own route proves a Windows platform branch rather than a diagnostic."""
    route = row.get("platformRefusal")
    return (isinstance(route, str) and route in CREDITED_WINDOWS_REFUSALS.get(side, frozenset())
            and route not in UNPROVEN_WINDOWS_REFUSALS)


# The wheel connects before these operations, and the native POSIX dispatch refuses
# before provider acquisition. Keys are literal text, never an input command sequence.
# Only the reserved POSIX receiver may probe numeric dispatch. These signed
# boundaries lie outside the desktop and never establish an owned target.
OFFSCREEN = -(2 ** 31)
OFFSCREEN_DRAG = {"from_x": OFFSCREEN, "from_y": OFFSCREEN, "to_x": OFFSCREEN + 1, "to_y": OFFSCREEN + 1}
OFFSCREEN_ARGUMENTS = {
    "ui_click_at/owned-point": {"x": OFFSCREEN, "y": OFFSCREEN},
    "ui_drag/owned-points": OFFSCREEN_DRAG,
    "ui_drag/paced-points": {**OFFSCREEN_DRAG, "speed_ms": 240, "hold_modifiers": ["shift"]},
}
HEADLESS_RECEIVER_ARGUMENTS = {
    "ui_clipboard_read/default": {},
    "ui_clipboard_write/unicode": {"text": "NCD-047 Ω"},
    "ui_hold_modifiers/shift": {"modifiers": ["shift"]},
    "ui_release_modifiers/all": {"modifiers": "all"},
    "ui_release_modifiers/explicit": {"modifiers": ["shift"]},
    "ui_send_keys/focused-default": {"keys": "N47"},
    "ui_send_keys_batch/focused-defaults": {"keys": ["N", "47"]},
    "ui_send_keys_focused/keys": {"keys": "N47"},
    "ui_send_system_event/theme-default": {"event": "theme_change"},
    "ui_send_system_event/theme-light": {"event": "theme_change", "mode": "light"},
    "ui_send_system_event/theme-dark": {"event": "theme_change", "mode": "dark"},
}
HEADLESS_TREE = "ui_get_window_tree/bounded"


def exact_headless_refusal(profile, exchange, side, outcome):
    expected = "windows-backend" if side == "reference" else "windows-desktop-unavailable"
    return platform_refusal(profile, exchange, side, outcome) == expected


def active_state(state):
    return (state.get("event") if isinstance(state, dict) else state) in ACTIVE_STATES


def exact_provider_mode_refusal(exchange):
    data, envelope = tool_envelope(exchange["response"]["result"])
    return (data == PROVIDER_MODE_REQUIRED and data.get("verified") is False
            and active_state(envelope.get("state")) and "error" not in envelope
            and envelope.keys() <= REFUSAL_ENVELOPE_FIELDS | {"data"})


def console_resource(profile):
    return next((need for need in profile.prerequisites if need in CONSOLE_RESOURCE_PROBES), None)


def console_resource_probes(profile, need):
    producers, guard = CONSOLE_RESOURCE_PROBES[need]
    if need == "started-buffer":
        guard = f"ui_events/{profile.arguments['action']}-missing"
    elif need == "started-monitor":
        guard = f"{profile.tool}/missing"
    return producers, guard


class ActiveHistory:
    def __init__(self, side: str, pid: int, *, headless: bool = False, receiver_refusals: bool = False):
        self.side = side
        self.pid = pid
        self.headless = headless
        self.receiver_refusals = receiver_refusals
        self.headless_tree_refusal = None
        self.facts = {}
        self.snapshots = {}
        self.console_refusals = {}
        self.failed_find_request_id = None
        self.stop_after = None

    def decision(self, profile: Profile, advertised: set[str]) -> dict:
        if self.stop_after is not None:
            return {"status": "NOT_SENT_AFTER_UNCERTAIN_ACTION", "requestId": self.stop_after}
        if profile.tool not in advertised:
            return {"status": "NOT_ADVERTISED"}
        key = identity(profile)
        offscreen = profile.route == "offscreen-refusal"
        if offscreen or (self.receiver_refusals and key in HEADLESS_RECEIVER_ARGUMENTS):
            allowed = OFFSCREEN_ARGUMENTS if offscreen else HEADLESS_RECEIVER_ARGUMENTS
            if (not self.headless or not self.receiver_refusals or self.headless_tree_refusal is None
                    or profile.prerequisites or profile.bound_fields or key not in allowed
                    or not _same_json(profile.arguments, allowed[key])):
                return {"status": "UNMET_PREREQUISITES", "missing": ["exact-headless-receiver-admission"]}
            return {"arguments": profile.request({}), "sources": [self.headless_tree_refusal]}
        missing = [need for need in profile.prerequisites if need not in self.facts]
        # A failed find invalidates the candidate's invocation cache. The reference
        # has no corresponding cache precondition and must get its own request.
        cache_refusal = (self.failed_find_request_id if self.side == "candidate" and profile.tool == "ui_invoke"
                         and (self.headless or profile.key == "id") else None)
        receiver_source = self.headless_tree_refusal if self.headless and headless_receiver_probe(profile) else None
        if PHYSICAL_PREREQUISITES.intersection(profile.prerequisites) or (
                requires_input_receiver(profile) and cache_refusal is None and receiver_source is None):
            missing.append("isolated-display-and-owned-input-receiver")
        if not missing and self.headless and mutation(profile) and (
                self.headless_tree_refusal is None or not headless_mutation_probe(profile)):
            missing.append("scoped-windows-backend-refusal-probe")
        if missing:
            return {"status": "UNMET_PREREQUISITES", "missing": missing}
        sources = {need: self.facts[need] for need in profile.prerequisites}
        bindings = {key: value for fact in sources.values() for key, value in fact["values"].items()
                    if key in profile.bound_fields}
        source_ids = {ident for fact in sources.values() for ident in fact["requestIds"]}
        if receiver_source is not None:
            source_ids.add(receiver_source)
        if cache_refusal is not None:
            source_ids.add(cache_refusal)
        return {"arguments": profile.request(bindings), "sources": sorted(source_ids)}

    def console_control(self, profile, decision, exchange, outcome):
        if not self.headless or self.stop_after is not None:
            return None
        if (self.side == "candidate" and identity(profile) == TEXT_SET
                and outcome == "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT"
                and exact_provider_mode_refusal(exchange)):
            tree = self.console_refusals.get("ui_get_window_tree/bounded")
            if tree is not None and tree[0] == self.headless_tree_refusal:
                args = decision["arguments"] | {"replacement_mode": "provider_value"}
                return replace(profile, arguments=args), [tree[0], exchange["request"]["id"]]
        if decision.get("status") != "UNMET_PREREQUISITES":
            return None
        need = console_resource(profile)
        if set(decision["missing"]) != {need}:
            return None
        if need == "two-snapshots":
            pairs = (self.console_refusals.get("ui_snapshot/id"), self.console_refusals.get("ui_snapshot/limited"))
            if all(pairs):
                before, after = pairs
                args = profile.arguments | {"before": before[1]["snapshot"], "after": after[1]["snapshot"]}
                return replace(profile, arguments=args, route="snapshot-missing", prerequisites=(),
                               bound_fields=()), [before[0], after[0]]
        if need in ("started-buffer", "started-monitor"):
            producer = "ui_events/start-bounded" if need == "started-buffer" else "ui_monitor_start/bounded"
            refused = self.console_refusals.get(producer)
            if refused is not None:
                ident, sent = refused
                name = "buffer_id" if need == "started-buffer" else "monitor_id"
                args = profile.arguments | {name: sent[name]}
                if "after_cursor" in profile.bound_fields:
                    args["after_cursor"] = 0
                return replace(profile, arguments=args, route="event-missing", prerequisites=(),
                               bound_fields=()), [ident]
        return None

    def remember(self, profile: Profile, decision: dict, exchange: dict, outcome: str):
        ident = exchange["request"]["id"]
        args = decision["arguments"]
        tool = profile.tool
        data = positive_application(exchange) if outcome == "APPLICATION_REPLY_EFFECT_UNVERIFIED" else {}
        key = identity(profile)
        if self.receiver_refusals and (key in HEADLESS_RECEIVER_ARGUMENTS or key in OFFSCREEN_ARGUMENTS
                                       or tool == "ui_get_window_tree"):
            if not exact_headless_refusal(profile, exchange, self.side, outcome):
                self.stop_after = ident
                return "UNEXPECTED_HEADLESS_RECEIVER_REPLY"
            if key == HEADLESS_TREE:
                self.headless_tree_refusal = ident
        if self.headless and key in CONSOLE_PRODUCERS:
            refusal = platform_refusal(profile, exchange, self.side, outcome)
            if refusal in EXACT_WINDOWS_REFUSALS[self.side]:
                self.console_refusals[key] = (ident, args)
            else:
                self.console_refusals.pop(key, None)
        if tool in ("ui_find_element", "ui_switch_window"):
            self.failed_find_request_id = ident if (
                tool == "ui_find_element" and outcome == "CANDIDATE_HELPER_UNAVAILABLE_CAUSE_UNPROVEN"
            ) else None
        if (tool == "ui_invoke" and self.failed_find_request_id is not None and self.failed_find_request_id < ident
                and outcome == "APPLICATION_FAILURE_UNCLASSIFIED"):
            _, envelope = tool_envelope(exchange["response"]["result"])
            if (envelope.get("error") == "The previous find did not establish a current invokable element."
                    and envelope.keys() <= REFUSAL_ENVELOPE_FIELDS):
                outcome = "CANDIDATE_INVOKE_CACHE_PRECONDITION"

        def retain(name, values, *ids):
            self.facts[name] = {"values": values, "requestIds": list(ids or (ident,))}

        if tool == "ui_get_window_tree":
            if self.headless and not self.receiver_refusals:
                self.headless_tree_refusal = (ident if platform_refusal(profile, exchange, self.side, outcome) else None)
            self.facts.pop("verified-tree-cache", None)
            windows = data.get("windows")
            roots = windows if isinstance(windows, list) else [data]
            points = tree_points(roots[0]) if len(roots) == 1 and isinstance(roots[0], dict) else {}
            if points:
                source = next(iter(points))
                destination = next((name for name, point in points.items() if point != points[source]), None)
                if destination is not None:
                    retain("verified-tree-cache", {"from_automation_id": source, "to_automation_id": destination,
                           "from_x": points[source][0], "from_y": points[source][1], "to_x": points[destination][0],
                           "to_y": points[destination][1]})
        elif tool == "ui_snapshot" and profile.key in ("id", "limited") and data.get("status") == "PASS" and (
                data.get("snapshot") == args["snapshot"] and data.get("fields") == args["fields"]):
            self.snapshots[args["snapshot"]] = ident
            if len(self.snapshots) == 2:
                before, after = self.snapshots
                retain("two-snapshots", {"before": before, "after": after}, *self.snapshots.values())
        elif tool == "ui_events" and args["action"] == "start" and data.get("status") == "PASS" and (
                data.get("buffer_id") == args["buffer_id"] and "started-buffer" not in self.facts):
            retain("started-buffer", {"buffer_id": data["buffer_id"]})
        elif tool == "ui_monitor_start" and data.get("status") == "PASS" and (
                data.get("monitor_id") == data.get("buffer_id") == args["monitor_id"]):
            cursor = data.get("next_cursor")
            if type(cursor) is int and cursor >= 0 and "started-monitor" not in self.facts:
                retain("started-monitor", {"monitor_id": data["monitor_id"], "after_cursor": cursor})
        elif tool == "ui_take_annotated_screenshot":
            self.facts.pop("current-annotation", None)
            elements, generation = data.get("elements"), data.get("generation")
            if (isinstance(elements, list) and type(generation) is int and generation > 0
                    and data.get("process_id", self.pid) == self.pid
                    and image_reply(exchange)):
                marks = [item.get("id") for item in elements if isinstance(item, dict)
                         and item.get("automationId") == CONTROL and type(item.get("id")) is int and item["id"] > 0]
                if len(marks) == 1:
                    retain("current-annotation", {"element_id": marks[0], "generation": generation})
        elif tool == "ui_take_screenshot" and profile.key == "evidence":
            capture = data.get("capture_metadata")
            if (isinstance(capture, dict) and data.get("process_id", capture.get("process_id")) == self.pid
                    and image_reply(exchange)):
                values = {"expected_hwnd": data.get("hwnd", capture.get("hwnd")),
                          "expected_physical_width": capture.get("physical_width"),
                          "expected_physical_height": capture.get("physical_height")}
                if all(type(value) is int and value > 0 for value in values.values()):
                    retain("owned-physical-window", values)
        if self.receiver_refusals:
            route = platform_refusal(profile, exchange, self.side, outcome)
            if not (outcome in ACTIVE_GUARDS | {FILE_DIALOG_PATH_REFUSAL}
                    or route in EXACT_WINDOWS_REFUSALS[self.side]
                    or (key == TEXT_SET and outcome == "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT"
                        and exact_provider_mode_refusal(exchange))):
                self.stop_after = ident
        elif mutation(profile) or requires_input_receiver(profile):
            if self.headless:
                continued = outcome in ACTIVE_GUARDS | {
                    "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT", "CANDIDATE_INVOKE_CACHE_PRECONDITION",
                    FILE_DIALOG_PATH_REFUSAL,
                } or platform_refusal(profile, exchange, self.side, outcome) is not None
            else:
                continued = not self.action_uncertain(profile, outcome, exchange)
            if not continued:
                self.stop_after = ident
        return outcome

    @staticmethod
    def action_uncertain(profile: Profile, outcome: str, exchange: dict) -> bool:
        if outcome == "CANDIDATE_HELPER_UNAVAILABLE_CAUSE_UNPROVEN":
            return profile.tool != "ui_switch_window"
        if outcome in ACTIVE_GUARDS | BACKEND_OBSERVATIONS | {
                "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT", "CANDIDATE_INVOKE_CACHE_PRECONDITION", FILE_DIALOG_PATH_REFUSAL,
        }:
            return False
        if outcome != "APPLICATION_FAILURE_UNCLASSIFIED":
            return True
        data, envelope = tool_envelope(exchange["response"]["result"])
        error = envelope.get("error") or data.get("error")
        if (data.get("effect_state") == "not_started" and data.get("verified") is False) or (
            data.get("status") == "BLOCKED" and (
                data.get("pointerMutationState") == "not_started" or (
                    data.get("backend") == "pywinauto" and data.get("capability") == "selector-scoped pointer hover"
                    and data.get("reason") == "selector-scoped pointer hover requires the FlaUI bridge backend"
                )
            )
        ):
            return False
        return error not in (
            "The original window could not be verified for the click.",
            "XPath click requires the FlaUI bridge. Use an exact AutomationId, name, control type, or root instead.",
            "The bound debuggee window is unavailable.",
            "The local invoke helper is unavailable before dispatch.",
            "switch_window requires the FlaUI bridge backend. The pywinauto backend does not support multi-window retargeting.",
        )
