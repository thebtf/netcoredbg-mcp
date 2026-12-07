"""Exercise profile indexing without starting an installed peer."""

from __future__ import annotations

import json
from pathlib import Path

from tests import native_smoke_qualification_capture as capture


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})}


def test_profile_locator_separates_partial_and_failed_peer_exchanges(monkeypatch):
    evidence = Path("evidence")
    scenario = "probe-profiles"
    tool = "runtime_smoke_run_probe"
    cells = {side: {"evidence": f"scenarios/{scenario}/{side}"} for side in ("candidate", "reference")}
    candidate, reference = (evidence / cell["evidence"] / "frames.json" for cell in cells.values())
    wire = {
        candidate: [
            frame("sent", id=4, method="tools/call", params={"name": tool, "arguments": {"probe": {}, "name": "one"}}),
            frame("received", id=4, error={"code": -32602, "message": "refused"}),
            frame("sent", id=5, method="tools/call", params={"name": tool, "arguments": {"debug_preflight": True}}),
        ],
        reference: [
            frame("sent", id=4, method="tools/call", params={"name": tool, "arguments": {"probe": {}}}),
            frame("received", id=4, result={"content": []}),
        ],
    }
    original_load = capture.load
    monkeypatch.setattr(capture, "load", lambda path: wire[path] if path in wire else original_load(path))
    monkeypatch.setattr(Path, "is_file", lambda path: path in wire)
    failures = []

    indexed = capture.locate_profiles({scenario: {"sides": cells}}, evidence, failures)

    assert not failures
    assert len(indexed) == 25
    assert indexed[f"tool:{tool}/name"] == {
        "candidate": [{"scenario": scenario, "frames": candidate.relative_to(evidence).as_posix(),
                       "requestId": 4, "responseObserved": True}],
        "reference": [],
    }
    assert indexed[f"tool:{tool}/debug_preflight"]["candidate"][0]["responseObserved"] is False
    assert indexed[f"tool:{tool}/probe"]["reference"][0]["responseObserved"] is True
