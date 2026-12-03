"""Offline checks for the installed content diagnostic runner.

No process, no build, no client and no product import: the frame records here are
hand-written in the same shape the installed peers produce, so the runner's own
verification and reporting are exercised without launching anything.
"""

from __future__ import annotations

import copy
import json

import pytest

from . import native_protocol_content_runner as runner

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "x"}}
INIT_RESULT = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25"}}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "prompts/list", "params": {}}
LIST_RESULT = {"jsonrpc": "2.0", "id": 2, "result": {"prompts": []}}
READY = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}


def frame(direction, message):
    return {"direction": direction, "text": json.dumps(message) + "\n"}


def side(exchanges=None, frames=None):
    pairs = exchanges if exchanges is not None else [(INIT, INIT_RESULT), (LIST, LIST_RESULT)]
    return {
        "exchanges": [{"request": request, "response": response} for request, response in pairs],
        "frames": frames
        if frames is not None
        else [
            frame("sent", INIT),
            frame("received", INIT_RESULT),
            frame("sent", READY),
            frame("sent", LIST),
            frame("received", LIST_RESULT),
        ],
    }


def test_frames_that_carry_the_stored_exchanges_are_accepted():
    summary = runner.verify_frames(side(), "candidate")
    assert summary["requests"] == 2 and summary["replies"] == 2
    assert summary["clientNotifications"] == ["notifications/initialized"]


def test_a_stored_reply_that_no_frame_carries_is_refused():
    """The frame text is the observation; a stored reply is only a claim about it."""
    edited = copy.deepcopy(side())
    edited["exchanges"][1]["response"]["result"]["prompts"] = [{"name": "invented"}]
    with pytest.raises(ValueError, match="is not the frame text the peer saw"):
        runner.verify_frames(edited, "candidate")


def test_a_reply_moved_to_another_request_id_is_refused():
    moved = copy.deepcopy(side())
    moved["exchanges"][1]["request"] = dict(LIST, id=1)
    with pytest.raises(ValueError, match="is not the frame text the peer saw"):
        runner.verify_frames(moved, "candidate")


def test_an_exchange_the_peer_never_answered_is_refused():
    """An id absent from the recorded frames cannot cite a reply."""
    invented = dict(LIST, id=999)
    invented_result = {"jsonrpc": "2.0", "id": 999, "result": {"prompts": []}}
    pairs = [(INIT, INIT_RESULT), (LIST, LIST_RESULT), (invented, invented_result)]
    with pytest.raises(ValueError, match="has no frame"):
        runner.verify_frames(side(exchanges=pairs), "candidate")


def test_a_missing_initialized_notification_is_refused():
    """Silence about initialized would hide a peer that never finished negotiation."""
    frames = [item for item in side()["frames"] if json.loads(item["text"]).get("method") != "notifications/initialized"]
    with pytest.raises(ValueError, match="exactly one initialized notification"):
        runner.verify_frames(side(frames=frames), "candidate")


def test_a_reply_with_both_outcomes_is_refused():
    broken = dict(LIST_RESULT, error={"code": -1, "message": "no"})
    frames = [
        frame("sent", INIT),
        frame("received", INIT_RESULT),
        frame("sent", READY),
        frame("sent", LIST),
        frame("received", broken),
    ]
    with pytest.raises(ValueError, match="no single outcome"):
        runner.verify_frames(side(frames=frames), "candidate")


def test_a_server_initiated_request_is_not_read_as_a_reply():
    """roots/list arrives with an id owned by the server, not by the client."""
    roots = {"jsonrpc": "2.0", "id": 9, "method": "roots/list"}
    frames = side()["frames"] + [frame("received", roots)]
    summary = runner.verify_frames(side(frames=frames), "reference")
    assert summary["serverRequests"] == ["roots/list"]
    assert summary["replies"] == 2


def test_a_frame_that_is_not_a_bounded_line_is_refused():
    frames = copy.deepcopy(side()["frames"])
    frames[0]["text"] = frames[0]["text"].rstrip("\n")
    with pytest.raises(ValueError, match="not a bounded line"):
        runner.verify_frames(side(frames=frames), "candidate")


def test_both_sided_refusals_are_named_apart_from_one_sided_ones():
    report = {
        "findings": [],
        "references": {
            "blocking": [],
            "released_unresolved": {},
            "candidate_regressions": {},
            "candidate_new_references": {},
            "candidate_only": {},
        },
        "notice": {"altered_prefix_lengths": []},
        "prompts": [],
        "resources": [
            {
                "uri": "debug://threads",
                "present": True,
                "error": {"reference": {"code": 0}, "candidate": {"code": 0}},
                "value_match": False,
            },
            {
                "uri": "debug://output",
                "present": True,
                "error": {"reference": None, "candidate": {"code": 0}},
                "value_match": False,
            },
        ],
    }
    found = runner.differences(report)
    assert set(found["resourcesRefusedBothSides"]) == {"debug://threads"}
    assert set(found["resourcesRefusedOneSide"]) == {"debug://output"}
    assert found["resourcesValueDiffering"] == [], "a refusal carries no value claim"


def test_the_summary_never_issues_a_product_receipt():
    stamp = {"platform": "linux-x64", "sourceSha": "a" * 40, "runnerImage": "img", "runId": 1, "attempt": 1}
    report = {
        "complete": False,
        "findings": ["resource debug://threads: read refused"],
        "prompts": [],
        "resources": [],
        "templates": {"empty": True},
        "notice": {"occurrences": 0, "absent": 0, "altered_prefix_lengths": []},
        "references": {
            "counts": {},
            "blocking": [],
            "unresolved_total": 0,
            "released_unresolved": {},
            "candidate_regressions": {},
            "candidate_new_references": {},
            "candidate_only": {},
        },
    }
    summary = runner.summarize(
        stamp,
        hashes={"sourceSha": stamp["sourceSha"]},
        counts={"reference": {}, "candidate": {}},
        report=report,
        frames={"reference": {}, "candidate": {}},
    )
    assert summary["receipt"] is None
    assert summary["productStatus"] == "NOT_QUALIFIED"
    assert "PRODUCT_WORKS" not in json.dumps(summary)
    assert summary["contentComplete"] is False


def test_admission_refuses_a_runner_that_is_not_isolated(monkeypatch, tmp_path):
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    with pytest.raises(ValueError, match="isolated GitHub-hosted runner"):
        runner.admission("linux-x64", tmp_path, "a" * 40)


def test_admission_refuses_the_wrong_platform(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("RUNNER_OS", "Windows")
    monkeypatch.setenv("RUNNER_ARCH", "X64")
    with pytest.raises(ValueError, match="the runner is not Linux"):
        runner.admission("linux-x64", tmp_path, "a" * 40)


def test_admission_refuses_a_checkout_that_is_not_the_run_source(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("RUNNER_OS", "Linux")
    monkeypatch.setenv("RUNNER_ARCH", "X64")
    monkeypatch.setattr(runner.sys, "platform", "linux")
    monkeypatch.setattr(runner.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **k: "b" * 40)
    with pytest.raises(ValueError, match="not the run source"):
        runner.admission("linux-x64", tmp_path, "a" * 40)


def test_the_peer_environment_carries_no_shared_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", "/shared")
    monkeypatch.setenv("APPDATA", "/shared/appdata")
    executable = tmp_path / "install" / "NetCoreDbg.Mcp.Stateless"
    executable.parent.mkdir()
    executable.write_bytes(b"")
    env = runner.environment(tmp_path / "workspace", executable, tmp_path / "debugger")
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
        assert env[name] == str(tmp_path / "workspace"), f"{name} leaked a shared location"
    assert env["PATH"].split(runner.os.pathsep)[0] == str(executable.parent)


def test_python_on_the_peer_path_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    executable = tmp_path / "install" / "host"
    executable.parent.mkdir()
    executable.write_bytes(b"")
    python = (executable.parent / ("python.exe" if runner.os.name == "nt" else "python"))
    python.write_bytes(b"")
    env = runner.environment(tmp_path / "workspace", executable, tmp_path / "debugger")
    with pytest.raises(ValueError, match="exposes Python"):
        runner.require_no_python(env)


def test_owned_paths_are_distinct_and_named_for_this_run(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    scratch = runner.scratch_root("linux-x64", 7, 2)
    evidence = runner.evidence_root("linux-x64", 7, 2)
    assert scratch != evidence
    assert scratch.name == "ncd-043-content-linux-x64-7-2"
    assert evidence.name == "ncd-043-evidence-linux-x64-7-2"
    assert scratch.parent == evidence.parent == tmp_path.resolve()


@pytest.mark.parametrize("occupied", ["scratch", "evidence"])
def test_preexisting_run_paths_are_never_claimed_or_removed(tmp_path, monkeypatch, occupied):
    from argparse import Namespace

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    args = Namespace(platform="linux-x64", run_id=21, attempt=1)
    root = (runner.scratch_root if occupied == "scratch" else runner.evidence_root)(args.platform, 21, 1)
    root.mkdir()
    (root / "keep").write_bytes(b"prior run")
    with pytest.raises(ValueError, match="already exists"):
        runner.run(args, tmp_path)
    assert (root / "keep").read_bytes() == b"prior run"


def test_a_run_that_stops_early_archives_the_gap_and_no_receipt():
    stamp = {"platform": "windows-x64", "sourceSha": "b" * 40, "runnerImage": "img", "runId": 3, "attempt": 1}
    summary = runner.gap_summary(
        stamp,
        {"sourceSha": stamp["sourceSha"]},
        ValueError("resources/templates/list failed: method not found"),
    )
    assert summary["contentComplete"] is False
    assert summary["productStatus"] == "NOT_QUALIFIED"
    assert summary["receipt"] is None
    assert summary["gap"]["error"].startswith("ValueError: resources/templates/list")
    assert "PRODUCT_WORKS" not in json.dumps(summary)
    assert summary["card"] == "NCD-043"


def test_a_saved_artifact_beyond_the_size_bound_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "MAX_ARTIFACT_BYTES", 16)
    with pytest.raises(ValueError, match="exceeds the artifact size bound"):
        runner.save(tmp_path / "big.json", {"padding": "x" * 64})


def test_a_failed_side_keeps_the_wire_it_already_recorded(tmp_path):
    """A refused list request must leave its own exchanges behind, not just a message."""
    stderr = tmp_path / "candidate.stderr"
    stderr.write_bytes(b"boom\n")

    class Owner:
        def is_running(self):
            return False

    wire = type("Wire", (), {"exchanges": [{"request": INIT, "response": INIT_RESULT}], "frames": [frame("sent", INIT)]})()
    record = runner.failure_record(
        "host", ValueError("resources/templates/list returned no resourceTemplates list"), wire, stderr, set(), Owner()
    )
    assert record["error"].startswith("ValueError: resources/templates/list")
    assert len(record["exchanges"]) == 1
    assert record["frames"] == [frame("sent", INIT)]
    assert record["streams"]["stderr"]["tail"] == "boom\n"
    assert record["eof"] == {"natural": False, "forced": None}
    assert record["observedProcesses"] == []
