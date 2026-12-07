"""Replay prompt list exchanges without starting either installed peer."""
import copy
import json

import pytest

from tests.installed_python_reference import REFERENCE
from tests.native_protocol_negotiation import MODERN, PROTOCOL, prompt_pagination_summary


CATALOG = json.loads((REFERENCE / "catalog.json").read_text(encoding="utf-8"))["catalog"]
NAMES = CATALOG["order"]["prompts"]
CURSOR = "some-bogus-cursor-value"
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "installed-negotiation", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


def recording(modern):
    if modern:
        frames = [
            frame("sent", id=1, method="server/discover", params={"_meta": META}),
            frame("received", id=1, result={"supportedVersions": [MODERN], "capabilities": {"prompts": {}}}),
        ]
    else:
        frames = [
            frame("sent", id=1, method="initialize", params={
                "protocolVersion": PROTOCOL, "clientInfo": {"name": "installed-negotiation", "version": "1"},
                "capabilities": {},
            }),
            frame("received", id=1, result={"protocolVersion": PROTOCOL, "capabilities": {"prompts": {}}}),
            frame("sent", method="notifications/initialized", params={}),
        ]
    for seq, cursor in enumerate(({}, {"cursor": CURSOR}), start=2):
        params = {"_meta": META, **cursor} if modern else cursor
        frames.extend([
            frame("sent", id=seq, method="prompts/list", params=params),
            frame("received", id=seq, result={"prompts": [CATALOG["prompts"][name] for name in NAMES]}),
        ])
    return {"frames": frames, "afterClose": {"stdoutEof": True, "exitCode": 0, "bytes": 0}, "forced": False}


def change(record, index, edit):
    row = record["frames"][index]
    message = json.loads(row["text"])
    edit(message)
    row["text"] = json.dumps(message) + "\n"


@pytest.mark.parametrize("modern", [False, True])
def test_replays_the_frozen_catalog_for_both_requests(modern):
    observation = prompt_pagination_summary(recording(modern), modern=modern)
    assert observation["names"] == NAMES
    assert observation["requestIds"] == [2, 3]
    assert observation["cleanEof"] is True
    assert observation["protocolVersion"] == (MODERN if modern else PROTOCOL)


@pytest.mark.parametrize(("index", "edit", "reason"), [
    (-1, lambda msg: msg["result"]["prompts"].pop(), "frozen prompt names"),
    (-1, lambda msg: msg["result"]["prompts"][0].pop("description"), "frozen prompt descriptor"),
    (-1, lambda msg: msg.update(id=2), "not correlated"),
    (-2, lambda msg: msg["params"].pop("cursor"), "prompt-list request"),
    (-1, lambda msg: msg["result"].update(nextCursor="invented"), "nextCursor"),
    (-1, lambda msg: msg["result"].update(nextCursor=None), "nextCursor"),
])
def test_rejects_a_false_pagination_observation(index, edit, reason):
    row = recording(False)
    change(row, index, edit)
    with pytest.raises(ValueError, match=reason):
        prompt_pagination_summary(row, modern=False)


def test_rejects_a_changed_wire_descriptor_even_when_frozen_fields_match():
    row = recording(False)
    change(row, -1, lambda msg: msg["result"]["prompts"][0].update(title="different"))
    with pytest.raises(ValueError, match="wire descriptors changed"):
        prompt_pagination_summary(row, modern=False)


def test_requires_identical_modern_metadata_and_its_own_clean_eof():
    row = recording(True)
    changed = copy.deepcopy(row)
    change(changed, -2, lambda msg: msg["params"]["_meta"].pop("io.modelcontextprotocol/clientInfo"))
    with pytest.raises(ValueError, match="prompt-list request"):
        prompt_pagination_summary(changed, modern=True)
    row["afterClose"]["exitCode"] = 1
    with pytest.raises(ValueError, match="clean EOF"):
        prompt_pagination_summary(row, modern=True)


def test_reports_a_modern_refusal_without_erasing_legacy_or_raw_evidence():
    from tests.native_protocol_content_runner import prompt_pagination_observation

    modern = {**recording(True), "peerPid": 3}
    modern["frames"][1] = frame("received", id=1, error={"code": -32601, "message": "not found"})
    records = {"reference": {"legacy": {**recording(False), "peerPid": 1}},
               "candidate": {"legacy": {**recording(False), "peerPid": 2}, "modern": modern}}
    original = copy.deepcopy(records)
    observed = prompt_pagination_observation(records)
    assert set(observed["reference"]) == {"legacy"}
    assert observed["reference"]["legacy"]["cleanEof"] is True
    assert observed["candidate"]["legacy"]["cleanEof"] is True
    assert "-32601" in observed["candidate"]["modern"]["error"]
    assert records == original
