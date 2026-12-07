import json

import pytest

from .native_protocol_prompt_open import replay
from .native_window_discovery_consumer import MARKER_ID, MARKER_TYPE, MARKERS, ROOT_ID, TITLES


@pytest.fixture
def staged_open():
    frames = []

    def exchange(request_id, method, params, result):
        for direction, body in (("sent", {"method": method, "params": params}), ("received", {"result": result})):
            frames.append({"direction": direction, "text": json.dumps({"jsonrpc": "2.0", "id": request_id, **body})})

    def tool(request_id, name, arguments, data, state="running"):
        exchange(request_id, "tools/call", {"name": name, "arguments": arguments},
                 {"structuredContent": {"state": state, "data": data}})

    text = ('# Debugging WPF / Avalonia / WinForms Apps\n\n'
            '| Complete file dialog | ui_file_dialog(path="C:/data/test.txt") — enters path and clicks Open |')
    tool(2, "start_debug", {"program": "fixture.dll"}, {"success": True})
    exchange(3, "prompts/get", {"name": "debug-gui"},
             {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]})
    tool(4, "get_debug_state", {}, {"debuggeePid": 21})
    tool(5, "ui_get_window_tree", {"max_depth": 0},
         {"count": 1, "windows": [{"name": TITLES["main"], "rect": {"width": 100, "height": 100}}]})
    tool(6, "ui_switch_window", {"name": "Discovery File Dialog"}, {"switched": True, "title": "Discovery File Dialog"})
    tool(7, "ui_file_dialog", {"path": "C:/data/test.txt"}, {"completed": True, "path": "C:/data/test.txt",
         "input_status": "acknowledged", "application_outcome": "unconfirmed",
         "editMethod": "set_value(edit within id=1148)", "buttonMethod": "invoke(id=1)"})
    tool(8, "stop_debug", {}, {"success": True}, state="idle")

    birth, path = "621355970000000000", r"C:\data\test.txt"
    marker = {"automationId": MARKER_ID, "name": MARKERS["main"], "controlType": MARKER_TYPE}
    main = {"role": "main", "title": TITLES["main"], "visible": True, "identityKind": "hwnd", "handle": "1001",
            "automationId": "owned-main", "root": {"automationId": ROOT_ID}, "marker": marker}
    fixture = {"schemaVersion": 1, "seq": 0, "phase": "main", "pid": 21, "processStartTicks": birth,
               "exitRequested": False, "rootAutomationId": ROOT_ID, "markerAutomationId": MARKER_ID,
               "markerNames": MARKERS, "windows": [main], "markers": [{**marker, "windowRole": "main"}]}
    opened = {"schemaVersion": 1, "pid": 21, "processStartTicks": birth, "ownerHandle": "1001", "dialogHandle": "1002",
              "generation": 1, "openSeq": 1, "seq": 2, "phase": "open", "title": "Discovery File Dialog", "role": "main",
              "kind": "open", "dialogVisible": True, "expectedPath": path, "fileOkCount": 0, "dialogResult": None}
    closed = {**opened, "seq": 3, "phase": "closed", "dialogVisible": False, "dialogDestroyed": True, "dialogResult": True,
              "outcome": "accepted", "fileOkCount": 1, "acceptedPath": path, "returnedPath": path, "markerRead": "ncd-034-open-input"}
    return frames, {"nextRequest": 7, "observation": opened}, {"nextRequest": 8, "observation": closed}, fixture


def test_binds_original_wire_and_fixture_read_separately(staged_open):
    fact = replay(*staged_open)
    assert fact["promptRequestId"] == 3 and fact["toolRequestId"] == 7
    assert fact["literal"] == 'ui_file_dialog(path="C:/data/test.txt")'
    assert fact["receiverPath"] == r"C:\data\test.txt"
    assert fact["markerRead"] == "ncd-034-open-input" and fact["applicationOutcome"] == "unconfirmed"


@pytest.mark.parametrize(("frame", "change", "reason"), [
    (3, lambda m: m["result"]["messages"][0]["content"].update(text=m["result"]["messages"][0]["content"]["text"].replace("test.txt", "other.txt")), "changed its literal Open"),
    (5, lambda m: m["result"]["structuredContent"]["data"].update(debuggeePid=23), "names a different receiver"),
    (9, lambda m: m["result"]["structuredContent"]["data"].update(switched=False), "did not select the owned Open picker"),
    (10, lambda m: m["params"]["arguments"].update(path=r"C:\data\test.txt"), "exact rendered path"),
    (10, lambda m: m["params"]["arguments"].update(path="C:/data/elsewhere.txt"), "exact rendered path"),
    (11, lambda m: m["result"]["structuredContent"]["data"].update(application_outcome="accepted"), "only the requested Open input"),
])
def test_rejects_changed_public_render_or_action(staged_open, frame, change, reason):
    raw = staged_open[0][frame]
    message = json.loads(raw["text"])
    change(message)
    raw["text"] = json.dumps(message)
    with pytest.raises(ValueError, match=reason):
        replay(*staged_open)


@pytest.mark.parametrize(("sample", "field", "change", "reason"), [
    (1, "ownerHandle", "9999", "owned by the original fixture"),
    (1, "expectedPath", r"D:\scratch\test.txt", "staged a different file path"),
    (2, "processStartTicks", "621355970000000001", "original Open receiver"),
    (2, "returnedPath", r"C:\data\elsewhere.txt", "read the independent marker"),
    (2, "markerRead", None, "read the independent marker"),
])
def test_rejects_absent_or_misdirected_receiver_effect(staged_open, sample, field, change, reason):
    staged_open[sample]["observation"][field] = change
    with pytest.raises(ValueError, match=reason):
        replay(*staged_open)
