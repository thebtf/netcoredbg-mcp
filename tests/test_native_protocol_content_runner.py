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


def test_build_profile_keeps_tools_off_the_user_path(tmp_path, monkeypatch):
    monkeypatch.setenv("DOTNET_ADD_GLOBAL_TOOLS_TO_PATH", "1")
    env = runner.owned_build_environment(tmp_path)
    assert env["DOTNET_CLI_HOME"] == str(tmp_path)
    assert env["DOTNET_ADD_GLOBAL_TOOLS_TO_PATH"] == "false"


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


@pytest.mark.parametrize("gap", ["missing-read", "trailing-output", "forced-exit"])
def test_fallback_does_not_mask_a_missing_read_or_unclean_eof(gap):
    record = {
        "observation": {"empty": {"observedStartupCwd": True}, "silent": {"observedStartupCwd": True}},
        "afterClose": {"stdoutEof": True, "exitCode": 0, "bytes": 0},
        "forced": False,
    }
    if gap == "missing-read":
        del record["observation"]["silent"]
    elif gap == "trailing-output":
        record["afterClose"]["bytes"] = 1
    else:
        record["forced"] = True
    summary = runner.fallback_observation(record)
    assert summary["usedStartupCwd"] is (gap != "missing-read")
    assert summary["cleanEof"] is (gap == "missing-read")


@pytest.mark.parametrize("problem", [None, "missing-peer", "incomplete-read", "unclean-eof"])
def test_roots_fallback_command_exits_successfully_only_for_two_complete_peers(monkeypatch, problem):
    report = {}
    for peer in ("reference", "candidate"):
        if peer == "candidate" and problem == "missing-peer":
            continue
        record = {
            "observation": {"empty": {"observedStartupCwd": True}, "silent": {"observedStartupCwd": True}},
            "afterClose": {"stdoutEof": True, "exitCode": 0, "bytes": 0},
            "forced": False,
        }
        if peer == "candidate" and problem == "incomplete-read":
            del record["observation"]["silent"]
        if peer == "candidate" and problem == "unclean-eof":
            record["afterClose"]["bytes"] = 1
        report[peer] = runner.fallback_observation(record)
    source = "a" * 40
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_SHA", source)
    monkeypatch.setattr(runner.pair, "admission", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(runner, "run", lambda *_args: {"rootsFallback": report})
    monkeypatch.setattr("sys.argv", ["runner", "--journey", "roots-fallback", "--platform", "linux-x64",
                                    "--source-sha", source, "--run-id", "7", "--attempt", "1"])
    if problem is None:
        runner.main()
    else:
        with pytest.raises(ValueError, match="both startup-CWD markers and close naturally"):
            runner.main()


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


@pytest.mark.parametrize("termination, natural_eof, updates_after_drain, complete", [
    (True, True, 0, True),
    (False, True, 0, False),
    (True, False, 0, False),
    (True, True, 1, False),
])
def test_live_breakpoint_observation_requires_silence_and_owned_cleanup(
    termination, natural_eof, updates_after_drain, complete,
):
    live = {"active": {
        "binding": {"calls": 12},
        "cleanup": {"terminated": termination},
        "settled": {"state-idle-after": "state-idle-after-1"},
        "breakpoints": {
            "initiallyEmpty": True, "observedAdded": True, "observedCleared": True,
            "observedAfterUnsubscribe": True, "addDeliveries": 1, "clearDeliveries": 1,
            "deliveriesAfterDrain": updates_after_drain,
        },
    }, "eof": {"natural": natural_eof}}
    assert runner.breakpoint_observation(live)["complete"] is complete


@pytest.mark.parametrize("candidate_updates", [0, 1, 2, "unbound", "state-silent"])
def test_full_job_reports_the_breakpoint_wire_alongside_existing_resources(
    monkeypatch, tmp_path, capsys, candidate_updates,
):
    from .test_native_protocol_active import wire

    checkout = tmp_path / "checkout"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    output = tmp_path / "evidence"
    installed = {label: tmp_path / label / "server" for label in runner.SIDES}
    for peer in installed.values():
        peer.parent.mkdir()
        peer.touch()
    launches = []
    builds, installs = [], []

    def build(platform, source, work):
        builds.append(source)
        return work / "package"

    def install(target, wheel, requirements):
        installs.append(wheel)
        return installed["reference"], installed["reference"]

    def prepare(source, work):
        work.mkdir(parents=True)
        return {"source": str(work / "Program.cs"), "breakpointLine": 19, "sources": {}}

    def forbid_parent_observer():
        pytest.fail("the runner entered a kernel observer that would also own direct and mux peers")

    def negotiate(profile, peer, argv, workspace, adapter, retain, **kwargs):
        assert profile == "negotiation" and workspace == scratch / "work/negotiation" / peer.parent.name
        records = {"legacy": {}, "modern": {}}
        retain(records)
        return records

    async def capture(peer, argv, project, workspace, env, stderr, evidence, prepared, *, breakpoints_only, **kwargs):
        label = peer.parent.name
        assert peer == installed[label]
        launches.append((label, breakpoints_only, workspace, env["HOME"], prepared["source"], stderr, evidence))
        stage = {"source": prepared["source"]}
        record = side()
        if breakpoints_only:
            active = runner.active_stage
            uri = {"uri": active.BREAKPOINTS}
            point = {"file": prepared["source"], "line": prepared["breakpointLine"]}
            rows = {point["file"]: [{"line": point["line"]}]}

            def read(value):
                return ("resources/read", uri, {"result": {"contents": [{**uri, "text": json.dumps(value)}]}})

            calls = {
                "initialize": (INIT["method"], INIT["params"], {"result": INIT_RESULT["result"]}),
                "breakpoints-initial": read({}),
                "subscribe-breakpoints": ("resources/subscribe", uri, {"result": {}}),
                "breakpoint-added": ("tools/call", {"name": "add_breakpoint", "arguments": point}, {"result": {}}),
                "breakpoints-added": read(rows),
                "breakpoint-cleared": ("tools/call", {"name": "clear_breakpoints", "arguments": {"file": point["file"]}}, {"result": {}}),
                "breakpoints-cleared": read({}),
                "unsubscribe-breakpoints": ("resources/unsubscribe", uri, {"result": {}}),
                "drain": ("ping", {}, {"result": {}}),
                "breakpoint-silent": ("tools/call", {"name": "add_breakpoint", "arguments": point}, {"result": {}}),
                "breakpoints-after-unsubscribe": read(rows),
            }
            frames, exchanges, table = wire(calls, {
                "breakpoints-added": [active.BREAKPOINTS] * (candidate_updates if isinstance(candidate_updates, int)
                                                              and label == "candidate" else 1),
                "breakpoints-cleared": [active.BREAKPOINTS],
            })
            frames.insert(2, frame("sent", READY))
            record = {"frames": frames, "exchanges": exchanges}
            stage = {"prepared": prepared, "calls": table, "reads": {}, "cleanup": {"terminated": True},
                     "settled": {"state-idle-after": "state-idle-after-1"}}
            stage["binding"] = active.verify(stage, exchanges)
            stage["breakpoints"] = active.live_breakpoint_evidence(frames, table, prepared)
            if candidate_updates == "unbound" and label == "candidate":
                frames.pop()  # The claimed final read is not on the receiving wire.
        return {**record, "active": stage, "catalog": {family: {} for family in runner.FAMILIES},
                "subscriptions": {"idle": True}, "capture": {}, "eof": {"natural": True},
                "children": {"debuggerStarted": True}, "idleChildren": {"debuggerStarted": False}}

    report = {"complete": False, "findings": [], "prompts": [], "resources": [], "templates": {"empty": True},
              "notice": {"occurrences": 0, "absent": 0, "altered_prefix_lengths": []},
              "references": {"counts": {}, "blocking": [], "unresolved_total": 0, "released_unresolved": {},
                             "candidate_regressions": {}, "candidate_new_references": {}, "candidate_only": {}}}
    stamp = {"platform": "linux-x64", "sourceSha": "a" * 40, "runnerImage": "img", "runId": 1, "attempt": 1,
             "ownedChildren": 18}
    mux = {label: {"observedIsolation": True, "processCount": 5} for label in runner.SIDES}
    monkeypatch.setattr(runner.pair, "build", build)
    monkeypatch.setattr(runner.pair, "unpack", lambda *args: installed["candidate"])
    monkeypatch.setattr(runner.pair, "sha256", lambda path: runner.DIGEST)
    monkeypatch.setattr(runner.pair, "packaged_host_sha", lambda *args: runner.DIGEST)
    monkeypatch.setattr(runner.pair, "stock_adapter", lambda platform, work: work / "adapter")
    monkeypatch.setattr(runner.pair, "environment", lambda home, peer, _: {"HOME": str(home), "PATH": str(peer.parent)})
    monkeypatch.setattr(runner.pair, "tail_text", lambda path: {})
    monkeypatch.setattr(runner, "fetch_wheel", lambda work: work / "wheel")
    monkeypatch.setattr(runner, "release_dependencies", lambda work: [])
    monkeypatch.setattr(runner, "install_reference", install)
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *args, **kwargs: "3.12")
    monkeypatch.setattr(runner.active_stage, "prepare", prepare)
    monkeypatch.setattr(runner, "consumer_family", forbid_parent_observer, raising=False)
    monkeypatch.setattr(runner.negotiation, "capture_installed", negotiate, raising=False)
    monkeypatch.setattr(runner, "capture", capture)
    monkeypatch.setattr(runner, "capture_mux", lambda *args: {"staged": {}, "sides": mux})
    monkeypatch.setattr(runner.content, "compare", lambda *args: report)
    monkeypatch.setattr(runner, "release_counts", lambda catalog: {key: len(value) for key, value in catalog.items()})
    lifecycle_deliveries = {label: {"start": list(runner.active_stage.STAGE_URIS)} for label in runner.SIDES}
    if candidate_updates == "state-silent":
        lifecycle_deliveries["candidate"]["start"].remove(runner.active_stage.STATE)
    monkeypatch.setattr(runner.active_stage, "compare", lambda *args: {
        "complete": True, "launchFeedback": {}, "buildLogObserved": {}, "deliveries": lifecycle_deliveries,
        "state": {label: {"afterUnsubscribe": {}} for label in runner.SIDES},
    })
    monkeypatch.setattr(runner.pair, "admission", lambda *args, **kwargs: stamp)
    monkeypatch.setattr(runner, "run", lambda args, _: runner.run_owned(args, checkout, scratch, output))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_SHA", stamp["sourceSha"])
    monkeypatch.setattr("sys.argv", ["runner", "--journey", "full", "--platform", stamp["platform"],
                                    "--source-sha", stamp["sourceSha"], "--run-id", "1", "--attempt", "1"])

    if candidate_updates == "unbound":
        with pytest.raises(ValueError, match="frames pair no request"):
            runner.main()
    else:
        runner.main()

    summary = json.loads((output / "summary.json").read_bytes())
    assert summary["productStatus"] == "NOT_QUALIFIED" and summary["receipt"] is None
    if candidate_updates == "unbound":
        assert summary["combinedResources"]["complete"] is False
        assert summary["liveBreakpoints"] is None
        raw = json.loads((output / "raw" / "breakpoints" / "candidate.json").read_bytes())
        with pytest.raises(ValueError, match="frames pair no request"):
            runner.verify_frames(raw, "candidate")
        return
    diagnostic, archive = capsys.readouterr().out.splitlines()
    logged = json.loads(diagnostic.removeprefix("NCD-043 CONTENT DIAGNOSTIC "))
    assert logged["liveBreakpoints"] == summary["liveBreakpoints"]
    assert logged["combinedResources"] == summary["combinedResources"]
    assert archive.startswith("Archive: ")
    assert builds == [checkout] and len(installs) == 1
    assert {(label, live) for label, live, *_ in launches} == {(label, live) for label in runner.SIDES for live in (False, True)}
    assert len(launches) == len({launch[2] for launch in launches}) == 4
    assert all(str(workspace) == home for _, _, workspace, home, *_ in launches)
    for index in (4, 5, 6):
        assert len({launch[index] for launch in launches}) == 4
    assert summary["declaredOwnedChildren"] == summary["ownedChildren"] == 18
    assert summary["active"]["complete"] and summary["muxClients"] == mux
    assert summary["combinedResources"]["complete"] is (candidate_updates == 1)
    assert (summary["liveBreakpoints"]["error"] is None) is (candidate_updates in (1, "state-silent"))
    if candidate_updates == "state-silent":
        assert summary["combinedResources"]["gaps"] == ["candidate: no subscribed debug://state lifecycle update"]
    for label in runner.SIDES:
        assert json.loads((output / "raw" / f"{label}.json").read_bytes())["subscriptions"] == {"idle": True}
        raw = json.loads((output / "raw" / "breakpoints" / f"{label}.json").read_bytes())
        stage = raw["active"]
        assert runner.verify_frames(raw, label) == summary["liveBreakpoints"]["frames"][label]
        rebound = runner.active_stage.live_breakpoint_evidence(raw["frames"], stage["calls"], stage["prepared"])
        assert rebound == summary["liveBreakpoints"]["observations"][label]["resource"]


def test_two_deliveries_for_one_observed_update_are_not_released_parity():
    reference = {"complete": True, "resource": {"addDeliveries": 1, "clearDeliveries": 1}}
    candidate = {"complete": True, "resource": {"addDeliveries": 2, "clearDeliveries": 1}}
    with pytest.raises(ValueError, match="addDeliveries: wheel delivered 1, native delivered 2"):
        runner.require_matching_breakpoint_updates({"reference": reference, "candidate": candidate})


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


def test_this_run_uses_the_labels_the_workflow_and_negotiation_stage_name(monkeypatch, tmp_path):
    """The workflow uploads these exact paths and the negotiation stage re-derives the
    scratch from them, so a rename here breaks a hosted run and nothing on a workstation."""
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    scratch = runner.scratch_root("linux-x64", 7, 2)
    evidence = runner.evidence_root("linux-x64", 7, 2)
    assert scratch != evidence
    assert scratch.name == "ncd-043-content-linux-x64-7-2"
    assert evidence.name == "ncd-043-evidence-linux-x64-7-2"
    assert scratch.parent == evidence.parent == tmp_path.resolve()
    assert runner.SCRATCH_LABEL == "043-content"
    assert runner.EVIDENCE_LABEL == "043"


def test_formal_capture_reports_original_execution_start_failure(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    sides = {side: (tmp_path / side / "mcp", [], work / side) for side in runner.SIDES}

    async def capture(*args, **kwargs):
        return {}

    async def execution(*args):
        return {"reference": {"target": [22, 1000.0]}, "candidate": {"error": "OSError: could not spawn"}}

    monkeypatch.setattr(runner, "capture_negotiation", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner.pair, "environment", lambda *args: {})
    monkeypatch.setattr(runner.pair, "require_no_python", lambda env: None)
    monkeypatch.setattr(runner.active_stage, "prepare", lambda *args: {})
    monkeypatch.setattr(runner, "capture", capture)
    monkeypatch.setattr(runner.execution, "capture", execution)
    with pytest.raises(ValueError, match="candidate: OSError: could not spawn"):
        runner.capture_console_observers("linux-x64", sides, tmp_path / "adapter", tmp_path, work,
                                         tmp_path / "diagnostics", lambda *args: None)


def test_the_admitted_child_bound_is_the_number_of_peers_this_run_starts():
    """Admission admits an observed scope; a stage that starts more must move the number."""
    assert runner.OWNED_CHILDREN == len(runner.SIDES) * (
        2 * runner.CAPTURE_PROCESSES + runner.NEGOTIATION_DIALECTS + sum(runner.mux.OWNED_PER_SIDE.values())
    )


def test_equal_resource_values_do_not_substitute_for_two_observed_mux_owners():
    report = {
        "journey": {"observedIsolation": True},
        "owners": {k: {"attested": True, "status": "ok", "endpoint": k} for k in ("a", "b")},
        "processes": [{"pid": i, "birth": 20.0, "role": "upstream"} for i in (10, 11)],
        "cleanup": {"confirmed": True},
    }
    assert runner.mux_result(report)["observedIsolation"]
    report["owners"]["b"]["endpoint"] = "a"
    result = runner.mux_result(report)
    assert result["receivedOwnChanges"] and not result["observedIsolation"]
    report["owners"]["b"]["endpoint"] = "b"
    report["processes"][1]["birth"] = None
    assert not runner.mux_result(report)["observedIsolation"]


def test_mux_namespace_uses_the_hosted_account_and_not_the_long_shared_workspace(tmp_path):
    env = {"RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp",
           "LOCALAPPDATA": str(tmp_path / "private"), "HOME": str(tmp_path / "home"),
           "RUNNER_TEMP": str(tmp_path / "workspace")}
    assert runner.mux_scratch_parent("windows-x64", env) == tmp_path / "private"
    assert runner.mux_scratch_parent("linux-x64", env) == tmp_path / "home"
    with pytest.raises(ValueError, match="disposable"):
        runner.mux_scratch_parent("windows-x64", {**env, "RUNNER_ENVIRONMENT": "self-hosted"})
    assert runner.mux.namespace("linux-x64", "/home/runner/n43-12345678/r/p/t")["control"].endswith(".ctl.sock")


class AdmissionHandedOffError(Exception):
    """Raised by the fake run so this test stops before any peer could start."""


@pytest.mark.parametrize("journey", ["full", "mux", "encoding"])
def test_main_hands_admission_this_card_and_the_declared_child_bound(monkeypatch, journey):
    """The runner no longer repeats the hosted checks; it hands them to the shared admission."""
    admitted = {}

    def fake_admission(card, platform_key, checkout, source_sha, **kwargs):
        admitted.update(card=card, platform_key=platform_key, source_sha=source_sha, **kwargs)
        raise AdmissionHandedOffError

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setattr(runner.pair, "admission", fake_admission)
    monkeypatch.setattr(
        "sys.argv",
        [
            "runner",
            "--journey", journey,
            "--platform",
            "linux-x64",
            "--source-sha",
            "a" * 40,
            "--run-id",
            "7",
            "--attempt",
            "2",
        ],
    )
    with pytest.raises(AdmissionHandedOffError):
        runner.main()
    assert admitted["card"] == "NCD-043"
    assert admitted["platform_key"] == "linux-x64"
    assert admitted["run_id"] == 7 and admitted["attempt"] == 2
    assert admitted["owned_children"] == {"full": 18, "mux": 10, "encoding": 4}[journey]


@pytest.mark.parametrize("occupied", ["scratch", "evidence"])
def test_preexisting_run_paths_are_never_claimed_or_removed(tmp_path, monkeypatch, occupied):
    from argparse import Namespace

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    args = Namespace(platform="linux-x64", run_id=21, attempt=1, journey="full")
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


def test_a_failed_side_keeps_the_wire_it_already_recorded(tmp_path):
    """A refused list request must leave its own exchanges behind, not just a message."""
    stderr = tmp_path / "candidate.stderr"
    stderr.write_bytes(b"boom\n")

    wire = type("Wire", (), {"exchanges": [{"request": INIT, "response": INIT_RESULT}], "frames": [frame("sent", INIT)]})()
    record = runner.failure_record(
        "host", ValueError("resources/templates/list returned no resourceTemplates list"), wire, stderr, set(), 123
    )
    assert record["error"].startswith("ValueError: resources/templates/list")
    assert len(record["exchanges"]) == 1
    assert record["frames"] == [frame("sent", INIT)]
    assert record["streams"]["stderr"]["tail"] == "boom\n"
    assert record["eof"] == {"natural": False, "forced": None}
    assert record["observedProcesses"] == [123]


def test_the_summary_reports_the_observed_child_count_not_the_declared_bound():
    """The old archive claimed two children whatever ran; negotiation starts more."""
    stamp = {
        "platform": "linux-x64",
        "sourceSha": "a" * 40,
        "runnerImage": "img",
        "runId": 1,
        "attempt": 1,
        "ownedChildren": 6,
    }
    report = {
        "complete": True,
        "findings": [],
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
        peer_processes={"reference": 3, "candidate": 3},
    )
    assert summary["declaredOwnedChildren"] == 6
    assert summary["peerProcesses"] == {"reference": 3, "candidate": 3}
    assert summary["ownedChildren"] == 6


def test_a_summary_without_observed_processes_claims_no_child_count():
    stamp = {
        "platform": "linux-x64",
        "sourceSha": "a" * 40,
        "runnerImage": "img",
        "runId": 1,
        "attempt": 1,
    }
    summary = runner.summarize(
        stamp,
        hashes={"sourceSha": stamp["sourceSha"]},
        counts={},
        report={
            "complete": False,
            "findings": [],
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
        },
        frames={},
    )
    assert summary["ownedChildren"] is None
    assert summary["peerProcesses"] == {}
    assert summary["declaredOwnedChildren"] is None


def test_a_gap_records_no_observed_child_count():
    stamp = {
        "platform": "windows-x64",
        "sourceSha": "b" * 40,
        "runnerImage": "img",
        "runId": 3,
        "attempt": 1,
    }
    summary = runner.gap_summary(
        stamp, {"sourceSha": stamp["sourceSha"]}, ValueError("boom")
    )
    assert summary["ownedChildren"] is None
    assert summary["peerProcesses"] == {}
