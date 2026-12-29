import asyncio
import json
from subprocess import check_output
from zipfile import ZipFile, ZipInfo

import pytest

from . import native_smoke_windows_receipt as receipt


MARK = "runtime_smoke_mark_event_cursor"
ID = f"tool:{MARK}/include_trace_source"


def test_input_loss_stops_the_shared_desktop_before_another_observer(tmp_path):
    called = []

    async def lost():
        called.append("actions")
        raise receipt.capture.plans.InputReleaseUnconfirmed("left button remains down")

    async def foreign():
        pytest.fail("the next peer inherited held input")

    with pytest.raises(receipt.capture.plans.InputReleaseUnconfirmed):
        asyncio.run(receipt.run_observers("diagnostic", "smoke-installed-actions",
                                          {"actions": lost, "actions-reference": foreign}, tmp_path,
                                          lambda: pytest.fail("qualified incomplete input")))
    assert called == ["actions"]
    assert json.loads((tmp_path / "reservation-outcomes.json").read_text())["actions"]["error"] == "InputReleaseUnconfirmed"


@pytest.mark.parametrize(("mode", "scope"), [
    ("diagnostic", "smoke-installed-windows"), ("qualification", "smoke-installed-media"),
    ("diagnostic", "candidate-assembled"), ("qualification", "candidate-smoke"),
    ("auto", "smoke-installed-actions"), ("diagnostic", "smoke-installed-unknown"),
])
def test_unknown_dispatch_cannot_start_observers_or_qualify(mode, scope, tmp_path):
    with pytest.raises(ValueError, match="unsupported Windows smoke"):
        asyncio.run(receipt.run_observers(mode, scope, {}, tmp_path, lambda: pytest.fail("issued receipt")))
    assert not (tmp_path / "reservation-outcomes.json").exists()


@pytest.mark.parametrize(("suffix", "expected"), [
    ("custody", ["custody"]),
    ("grid-refresh", ["grid-refresh"]),
    ("attachment", ["attachment"]),
    ("media", ["media"]), ("profiles", ["installed-profiles"]), ("generated", ["generated"]),
    ("frameworks", ["frameworks"]), ("actions", ["actions", "actions-reference"]),
    ("windows", ["actions", "actions-reference", "frameworks", "generated", "media", "installed-profiles"]),
    ("candidate-assembled", ["actions", "actions-reference", "frameworks", "generated", "media", "installed-profiles"]),
])
def test_dispatch_only_starts_selected_observers_and_keeps_diagnostics_out_of_acceptance(
        suffix, expected, tmp_path, monkeypatch):
    from . import native_smoke_frozen_windows as frozen

    calls = []
    monkeypatch.setattr(frozen, "compare_ordinary", lambda *_: {"status": "COMPARED"})

    async def record(name):
        calls.append(name)
        if name == "installed-profiles":
            (tmp_path / name).mkdir()
            (tmp_path / name / "replayed.json").write_text(json.dumps({"gaps": {}}))
        if name == "frameworks":
            return {key: {side: {"status": "PASS"} for side in receipt.capture.SIDES} for key in receipt.FRAMEWORKS}
        return {"status": "OBSERVED"}

    mode = "qualification" if suffix in ("windows", "candidate-assembled") else "diagnostic"
    scope = suffix if suffix == "candidate-assembled" else f"smoke-installed-{suffix}"
    lanes = {key: lambda name=key: record(name) for key in expected}
    asyncio.run(receipt.run_observers(mode, scope, lanes, tmp_path, lambda: calls.append("qualify")))
    assert calls == expected + (["qualify"] if mode == "qualification" else [])
    assert (tmp_path / "ordinary-comparison.json").exists() == ("actions" in expected)


def test_partial_profile_is_not_a_successful_diagnostic(tmp_path):
    async def partial():
        directory = tmp_path / "installed-profiles"
        directory.mkdir()
        (directory / "replayed.json").write_text(json.dumps({"gaps": {"cursor": "no receipt"}}))

    with pytest.raises(ValueError, match="incomplete installed"):
        asyncio.run(receipt.run_observers("diagnostic", "smoke-installed-profiles", {"installed-profiles": partial},
                                          tmp_path, lambda: pytest.fail("partial receipt")))
    failure = receipt.load(tmp_path / "reservation-outcomes.json")["installed-profiles"]
    assert failure["stage"] == "validate" and failure["error"] == "ValueError"


def test_capture_does_not_publish_exception_payloads(tmp_path):
    async def failure():
        raise ValueError("private diagnostic text")

    with pytest.raises(ValueError, match="incomplete installed"):
        asyncio.run(receipt.run_observers("diagnostic", "smoke-installed-media", {"media": failure},
                                          tmp_path, lambda: pytest.fail("issued receipt")))
    assert receipt.load(tmp_path / "reservation-outcomes.json") == {
        "media": {"stage": "capture", "error": "ValueError"}
    }


@pytest.mark.parametrize("report", [{"status": "UNPROVEN"}, {"status": "OBSERVED", "issues": ["incomplete"]},
                                    {"status": "OBSERVED", "errors": {"case": "missing"}},
                                    {"status": "OBSERVED", "gaps": {"source": "missing"}}])
def test_failed_media_observer_never_qualifies(tmp_path, report):
    async def media():
        return report

    with pytest.raises(ValueError, match="incomplete installed"):
        asyncio.run(receipt.run_observers("diagnostic", "smoke-installed-media", {"media": media},
                                          tmp_path, lambda: pytest.fail("issued receipt")))


@pytest.mark.parametrize("substitution", ["deleted", "rewritten"])
def test_assembly_needs_the_plan_that_was_replayed(tmp_path, substitution):
    plan = tmp_path / "plan.yaml"
    plan.write_text("name: original")
    receipt.pair.save(tmp_path / "replayed.json", {"originalMembers": receipt.replay.members(tmp_path)})
    assert receipt.verify_profile_inputs(tmp_path)["originalMembers"]["plan.yaml"] == receipt.pair.sha256(plan)
    if substitution == "deleted":
        plan.unlink()
    else:
        plan.write_text("name: foreign")
    with pytest.raises(ValueError, match="profile originals changed"):
        receipt.verify_profile_inputs(tmp_path)


def test_worker_observation_binds_the_original_running_window_across_the_stop():
    owner = receipt.media
    identity = ("engine", "instance")
    observed = json.dumps({"schema": owner.media.CORRELATION_SCHEMA, "media_engine_id": identity[0],
                           "media_instance_id": identity[1], "sequence": 2, "state": "Playing"})
    target = {"action": "read", "automation_id": "mediaReceipt"}
    source = {"file": "App.cs", "line": 27}
    events = [
        ("worker-before", "ui_text", target, {"text": observed}),
        ("worker-arm", "add_breakpoint", source, {"line": 27}),
        ("worker-poll", receipt.capture.plans.STATE, {}, {"state": "stopped", "currentThreadId": 12}),
        ("worker-stack", "get_call_stack", {"levels": 32}, {"frames": [{"id": 71, "source": "App.cs", "line": 27,
                                                                     "name": owner.media.WORKER_FRAME_NAME}]}),
        ("worker-private-pair", "evaluate_expression", {"expression": owner.media.COMPOSITE_EXPRESSION, "frame_id": 71},
         {"result": "|".join(identity)}),
        ("worker-disarm", "remove_breakpoint", source, {"removed": True}),
        ("worker-resume", "continue_execution", {"thread_id": 12}, {"state": "running", "timed_out": True}),
        ("worker-resumed", receipt.capture.plans.STATE, {}, {"state": "running"}),
        ("worker-after", "ui_text", target, {"text": observed}),
    ]

    def matched(label, phase, tool):
        return [(args, result, {}, {"sent": 2 * i, "received": 2 * i + 1})
                for i, (name, method, args, result) in enumerate(events) if (name, method) == (phase, tool)]

    assert receipt.worker_observation(matched, "worker", identity)["threadId"] == 12
    events[6][3]["state"] = "terminated"
    with pytest.raises(ValueError, match="worker thread"):
        receipt.worker_observation(matched, "worker", identity)
    events[6][3]["state"] = "running"
    events[-1], events[-2] = events[-2], events[-1]
    with pytest.raises(ValueError, match="stopped interval"):
        receipt.worker_observation(matched, "worker", identity)


def frames(request_id, tool, arguments, reply_id):
    messages = (
        ("sent", {"id": request_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}),
        ("received", {"id": reply_id, "result": {"content": [{"type": "text", "text": '{"data":{"status":"PASS"}}'}]}}),
    )
    return [{"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})} for direction, message in messages]


@pytest.mark.parametrize("mutation", [None, "missing-operand", "wrong-tool", "wrong-reply", "missing-file", "foreign-label", "foreign-side"])
def test_profile_claim_requires_original_paired_wire(tmp_path, mutation):
    arguments = {"run_id": "original", "include_trace_source": False}
    sides = {}
    for side in ("actual", "reference"):
        arm = "candidate" if side == "actual" else "reference"
        name = f"sources/{arm}/frames.json"
        raw = frames(21, MARK, arguments, 21)
        if side == "actual" and mutation == "missing-operand":
            raw = frames(21, MARK, {"run_id": "original"}, 21)
        elif side == "actual" and mutation == "wrong-tool":
            raw = frames(21, "runtime_smoke_get_result", arguments, 21)
        elif side == "actual" and mutation == "wrong-reply":
            raw = frames(21, MARK, arguments, 22)
        receipt.pair.save(tmp_path / name, raw)
        sides[side] = {"wire": name, "wireSha256": receipt.pair.sha256(tmp_path / name), "requestId": 21}
    row = {"id": ID, "request": {"tool": MARK, "operand": "include_trace_source"}, **sides}
    if mutation == "missing-file":
        (tmp_path / "sources/candidate/frames.json").unlink()
    elif mutation == "foreign-label":
        row["id"] = f"tool:{MARK}/include_debug_output"
    elif mutation == "foreign-side":
        row["actual"] = row["reference"]

    if mutation is None:
        assert receipt.verify_profile_records(tmp_path, [row], receipt.profile_ids()) == {ID}
    else:
        with pytest.raises(ValueError):
            receipt.verify_profile_records(tmp_path, [row], receipt.profile_ids())


def test_held_plan_remains_private_and_is_bound_by_its_original_bytes(tmp_path):
    original = tmp_path / "held.plan.json"
    retained = tmp_path / "held.json"
    raw = b'{"cleanup":{"steps":[{"id":"fixture-identifier-from-private-receipt"}]}}'
    original.write_bytes(raw)
    retained.write_bytes(raw)
    proof = receipt.private_plan_reference(original, retained)
    assert proof == {"privateMember": "held.plan.json", "sha256": receipt.pair.sha256(retained)}
    assert "fixture-identifier" not in json.dumps(proof)
    retained.write_bytes(raw.replace(b"fixture-identifier", b"replaced-identifier"))
    with pytest.raises(ValueError, match="private plan changed"):
        receipt.private_plan_reference(original, retained)


@pytest.mark.parametrize("bridge_member", ["bridge/FlaUIBridge.exe", None, "other/FlaUIBridge.exe"])
def test_media_requires_the_provider_from_ordinary_installed_setup(tmp_path, bridge_member):
    candidate, stock = tmp_path / receipt.HOST, tmp_path / "netcoredbg.exe"
    candidate.touch()
    expected = tmp_path / "bridge" / "FlaUIBridge.exe"
    args = ["--legacy-compat", "--project-from-cwd"]
    env = {"NETCOREDBG_PATH": str(stock)}
    if bridge_member is not None:
        env["FLAUI_BRIDGE_PATH"] = str(tmp_path / bridge_member)
    config = {"mcpServers": {"netcoredbg": {"command": str(candidate), "args": args, "env": env}}}
    if bridge_member == "bridge/FlaUIBridge.exe":
        assert receipt.read_installed_entry(config, candidate, stock, expected) == ([str(candidate), *args], env)
    else:
        with pytest.raises(ValueError, match="selected the wrong bridge"):
            receipt.read_installed_entry(config, candidate, stock, expected)


@pytest.mark.parametrize("field", ["jobId", "hostSha256", "packageSha256", "observer", "platform"])
def test_smoke_rejects_a_peer_from_another_registered_candidate(field):
    from . import native_assembled_candidate as assembly

    producer = assembly.Origin("windows-x64", "b" * 40, 220, 1)
    consumer = assembly.Origin("windows-x64", "c" * 40, 221, 1)
    stamp = {**consumer.stamp(), "jobId": 987, "hostSha256": "d" * 64, "packageSha256": "e" * 64}
    issued = {**producer.stamp(), "observer": consumer.stamp(), "jobId": 987,
              "hostSha256": stamp["hostSha256"], "packageSha256": stamp["packageSha256"]}
    assembly.require_consumer(issued, stamp, "diagnostic")
    with pytest.raises(ValueError, match="reservation"):
        assembly.require_consumer({**issued, field: "different"}, stamp, "diagnostic")
    with pytest.raises(ValueError, match="foreign received installation"):
        assembly.require_consumer(issued, stamp, "qualification")


def write_smoke_package(root, install_dir, name):
    installed = root / install_dir
    installed.mkdir(parents=True)
    candidate = installed / receipt.HOST
    package = root / name
    expected_members = ("NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll", "coreclr.dll", "bridge/FlaUIBridge.exe")
    with ZipFile(package, "w") as archive:
        for name in (receipt.HOST, *expected_members):
            target = installed / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(f"original {name}".encode())
            member = ZipInfo(name)
            member.create_system, member.external_attr = 3, 0o100644 << 16
            archive.writestr(member, target.read_bytes())
    return package, candidate


def test_reservation_rejects_a_foreign_installed_host(tmp_path):
    package, candidate = write_smoke_package(tmp_path, "install", receipt.PACKAGE)
    reservation = {"card": "NCD-009", "platform": "windows-x64", "sourceSha": "a" * 40,
                   "runId": 1234, "attempt": 1, "jobId": 9876, "hostSha256": receipt.pair.sha256(candidate),
                   "packageSha256": receipt.pair.sha256(package)}

    _, members = receipt.reservation_identity(reservation, package, candidate)
    assert members["bridge/FlaUIBridge.exe"] == receipt.pair.sha256(candidate.parent / "bridge/FlaUIBridge.exe")
    candidate.write_bytes(b"a different installed host")
    with pytest.raises(ValueError):
        receipt.reservation_identity(reservation, package, candidate)


@pytest.mark.parametrize("defect", (None, "job", "producer-sha", "producer-run", "scope"))
def test_assembled_smoke_binds_the_windows_receiver(tmp_path, monkeypatch, defect):
    from . import native_assembled_candidate as assembly

    platform = "windows-x64"
    run, job = 220, 987
    source = check_output(["git", "rev-parse", "HEAD"], cwd=receipt.frozen.TESTS.parent, text=True).strip()
    origin = assembly.Origin(platform, source, run, 1)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {
        "card": "NCD-047", "mode": "qualification", "scope": "candidate-assembled", "install_platform": "all",
        "read_profile": "both", "ui_batch": "all", "candidate_run": "",
    }}), encoding="utf-8")
    env = {
        "GITHUB_ACTIONS": "true", "GITHUB_JOB": "smoke-installed-windows", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp", "GITHUB_REF": "refs/heads/task/NCD-047", "GITHUB_SHA": source,
        "GITHUB_WORKFLOW_SHA": source, "GITHUB_RUN_ID": str(run), "GITHUB_RUN_ATTEMPT": "1", "GITHUB_EVENT_PATH": str(event),
        "RUNNER_TEMP": str(tmp_path), "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "Windows",
        "RUNNER_ARCH": "X64", "ImageOS": "win25", "ImageVersion": "test", "SMOKE_CARD": "NCD-047",
        "NCD009_MODE": "qualification", "NCD009_SCOPE": "candidate-assembled", "NCD009_JOB_ID": str(job),
        "CANDIDATE_MODE": "qualification", "CANDIDATE_SCOPE": "candidate-assembled", "CANDIDATE_RUN": "",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(receipt.pair.sys, "platform", "win32")
    monkeypatch.setattr(receipt.pair.platform, "machine", lambda: "AMD64")
    root = receipt.pair.owned_scratch("009", platform, run, 1)
    evidence = receipt.pair.owned_evidence("009", platform, run, 1)
    evidence.mkdir()
    package, candidate = write_smoke_package(root, "installed", origin.package)
    registered = assembly.registration(origin, 123, 456, "b" * 64, package, candidate.parent)
    inputs = {**registered, "observer": origin.stamp(), "jobId": job, "host": str(candidate), "package": str(package),
              "server": str(candidate.parent / assembly.SERVER), "runnerImage": "win25:test"}
    stamp = {**origin.stamp(), "jobId": job, "runnerImage": "win25:test", "runnerOs": "Windows", "runnerArch": "X64",
             "ownedChildren": 0, "hostSha256": inputs["hostSha256"], "packageSha256": inputs["packageSha256"]}
    if defect == "job":
        monkeypatch.setenv("NCD009_JOB_ID", "988")
    elif defect == "producer-sha":
        inputs["sourceSha"] = "c" * 40
    elif defect == "producer-run":
        previous = assembly.Origin(platform, source, run - 1, 1)
        inputs.update(previous.stamp())
    elif defect == "scope":
        monkeypatch.setenv("NCD009_SCOPE", "smoke-installed-windows")
    receipt.pair.save(root / "received.json", inputs)
    if defect is None:
        receipt.reserve_smoke(root, evidence, stamp, package, candidate, inputs)
        assert receipt.load(evidence / "candidate.json")["producerJobId"] == 123
    else:
        with pytest.raises(ValueError):
            receipt.reserve_smoke(root, evidence, stamp, package, candidate, inputs)
        assert not (evidence / "candidate.json").exists()

