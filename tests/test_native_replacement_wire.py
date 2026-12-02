import copy
import json

import pytest

from .native_replacement_probe import LISTS
from .native_replacement_verify import verify_wire


def side():
    rows = []
    frames = []

    def exchange(method, result):
        key = len(rows) + 1
        request = {"jsonrpc": "2.0", "id": key, "method": method, "params": {}}
        response = {"jsonrpc": "2.0", "id": key, "result": result}
        rows.append({"request": request, "response": response})
        for direction, message in (("sent", request), ("received", response)):
            frames.append({"direction": direction, "text": json.dumps(message) + "\r\n"})

    exchange("initialize", {})
    notification = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
    frames.append({"direction": "sent", "text": json.dumps(notification) + "\n"})
    catalog = {"initialize": {}, "order": {}, "pages": {}}
    for method, family, _ in LISTS:
        exchange(method, {family: []})
        catalog[family] = {}
        catalog["order"][family] = []
        catalog["pages"][family] = [0]
    exchange("tools/call", {"value": 1})
    return {
        "wire": rows,
        "frames": frames,
        "calls": {"some": copy.deepcopy(rows[-1])},
        "catalog": catalog,
    }


def test_stripped_initialized_notification_is_detected():
    captured = side()
    verify_wire(captured)
    del captured["frames"][2]
    with pytest.raises(ValueError, match="stdio frames"):
        verify_wire(captured)


def test_boolean_response_id_cannot_correlate_to_integer_request():
    captured = side()
    captured["wire"][0]["response"]["id"] = True
    with pytest.raises(ValueError, match="uncorrelated wire record"):
        verify_wire(captured)


def test_modified_call_copy_cannot_borrow_a_real_wire_response():
    captured = side()
    captured["calls"]["some"]["response"]["result"]["value"] = True
    with pytest.raises(ValueError, match="missing from raw wire"):
        verify_wire(captured)
