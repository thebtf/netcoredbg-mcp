import asyncio
import hashlib
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

from . import native_protocol_qualification as qualification
from .native_installed_pair import save
from .native_replacement_verify import target_path
from .test_native_protocol_content import NOTICE, capture_now


@pytest.fixture
def staged(tmp_path):
    job = qualification.HostedJob("a" * 40, "windows-x64", 777, 2, 888)
    bundle = tmp_path / "netcoredbg-mcp-native-windows-x64.zip"
    install = tmp_path / "install"
    host = install / "NetCoreDbg.Mcp.Stateless.exe"
    names = (host.name, *qualification.package_members(job.platform), "bridge/FlaUIBridge.dll")
    with ZipFile(bundle, "x") as archive:
        for name in names:
            path = install / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
            archive.write(path, name)
    candidate = qualification.CandidateInstall.observe(job, bundle, host)
    reference = qualification.ReleasedWheel(tmp_path / "reference.whl", tmp_path / "reference/env/Scripts/netcoredbg-mcp.exe")
    output = tmp_path / "evidence"
    return candidate, reference, output


def test_formal_drag_launch_admits_a_separate_pointer_witness(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from . import native_protocol_prompt_grid_capture as grid_capture
    from . import native_protocol_qualification_desktop as desktop
    from . import native_window_discovery_runner as discovery

    class DecoyLaunchObservedError(Exception):
        pass

    decoy_started = False

    checkout = tmp_path / "source"
    work = tmp_path / "work"
    output = tmp_path / "output"
    work.mkdir()
    output.mkdir()
    candidate = SimpleNamespace(job=SimpleNamespace(platform="windows-x64", source="a" * 40),
                                executable=tmp_path / "install" / "NetCoreDbg.Mcp.Stateless.exe", header={})

    def build_fixture(command, **_kwargs):
        dest = command[command.index("-o") + 1]
        dest.mkdir()
        (dest / "ProviderAttachFixture.dll").write_bytes(b"fixture")

    @asynccontextmanager
    async def managed(command, workspace, env, *_args, **_kwargs):
        nonlocal decoy_started
        if command[0] == candidate.executable:
            assert decoy_started, "candidate launched without the independent pointer witness"
            raise DecoyLaunchObservedError
        assert workspace == work / "ui" / desktop.DRAG
        assert command[0].name == "ProviderAttachFixture.exe"
        assert env["NATIVE_DISCOVERY_ROLE"] == "decoy"
        assert env["NATIVE_DISCOVERY_ORACLE_DIR"] == str(workspace / "decoy")
        assert env["NATIVE_DISCOVERY_PROMPT_DRAG"] == "1"
        assert env.get("NATIVE_DISCOVERY_PHYSICAL_CLICK_WITNESS") == "1"
        decoy_started = True
        yield None, None

    monkeypatch.delenv("PARITY_POINTER_CASE", raising=False)
    monkeypatch.setattr(desktop.pair, "dotnet_host", lambda: "dotnet")
    monkeypatch.setattr(desktop.subprocess, "run", build_fixture)
    monkeypatch.setattr(discovery, "fixture_runtime", lambda _dotnet, root: root)
    monkeypatch.setattr(discovery, "private_environment", lambda *_args: {"PATH": ""})
    monkeypatch.setattr(discovery.shutil, "which", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(discovery, "installed_entry", lambda host, env, *_args: ([host], env))
    monkeypatch.setattr(discovery, "managed", managed)
    monkeypatch.setattr(grid_capture, "capture_grid", AsyncMock())

    async def capture_open(_source, _paths, _work, dest, _proof):
        (dest / "wpf-candidate-fixture-witnesses.jsonl").write_bytes(b"")

    monkeypatch.setattr(desktop.literal_open, "capture_open", capture_open)
    monkeypatch.setattr(desktop, "window_wire", lambda *_args: {})
    monkeypatch.setattr(desktop, "load", lambda _path: {})
    with pytest.raises(DecoyLaunchObservedError):
        desktop.capture(checkout, work, output, candidate, None, tmp_path / "adapter", lambda *_args: None)


def test_receipt_rejects_missing_runtime_producers(staged):
    candidate, reference, output = staged
    with pytest.raises(ValueError, match="debug-gui/file-picker.*debug-gui/persistent-modifiers"):
        qualification.prepare_receipt(output, candidate, reference, {}, store=True)
    assert not output.exists()


@pytest.mark.parametrize("key", (*qualification.PROTOCOL, "resource:debug://breakpoints"))
def test_receipt_does_not_accept_replacement_for_builtin_observer(staged, key):
    candidate, reference, output = staged
    with pytest.raises(ValueError, match="Cannot replace a formal protocol observer"):
        qualification.prepare_receipt(output, candidate, reference, {key: True}, store=True)


def test_receipt_rejects_changed_installed_managed_bytes(staged):
    candidate, _, _ = staged
    candidate.executable.with_suffix(".dll").write_bytes(b"different managed host")
    with pytest.raises(ValueError, match="Installed member differs from package: NetCoreDbg.Mcp.Stateless.dll"):
        candidate.verify()


@pytest.mark.parametrize("extra", (False, True))
def test_receipt_binds_files_outside_the_public_package_subset(staged, extra):
    candidate, _, _ = staged
    published = qualification.package_members(candidate.job.platform)
    assert set(candidate.header["packageMembers"]) == set(published)
    member = "bridge/Unexpected.dll" if extra else "bridge/FlaUIBridge.dll"
    (candidate.executable.parent / member).write_bytes(b"substituted runtime payload")
    with pytest.raises(ValueError, match="Installed member differs|Unexpected installed member"):
        candidate.verify()


def pinned_reference(reference, monkeypatch, launcher=b"original entry"):
    member = "netcoredbg_mcp/__init__.py"
    installed = reference.executable.parent.parent / "Lib/site-packages" / member
    installed.parent.mkdir(parents=True)
    installed.write_bytes(b"pinned package bytes")
    with ZipFile(reference.wheel, "x") as archive:
        archive.write(installed, member)
    reference.executable.parent.mkdir(parents=True)
    reference.executable.write_bytes(launcher)
    monkeypatch.setattr(qualification, "WHEEL", reference.wheel.name)
    monkeypatch.setattr(qualification, "DIGEST", qualification.pair.sha256(reference.wheel))
    return installed, {"entrySha256": hashlib.sha256(launcher).hexdigest(),
                       "packageFiles": {member: qualification.pair.sha256(installed)}}


@pytest.mark.parametrize("changed", ("entry", "package"))
def test_receipt_rejects_reference_install_changed_after_capture(staged, monkeypatch, changed):
    candidate, reference, output = staged
    installed, evidence = pinned_reference(reference, monkeypatch)
    save(output / "origin.json", qualification.qualification_origin(candidate, reference))
    qualification.retain_original(output, "raw/reference-install.json", qualification.qualification_origin(candidate, reference),
                                  evidence)
    path = reference.executable if changed == "entry" else installed
    path.write_bytes(b"substituted installed bytes")
    fixed = qualification.console_observers()
    _, profiles = qualification.profile_catalog()
    observers = dict.fromkeys(
        qualification.runtime_requirements(candidate.job.platform, profiles) - fixed.keys(),
    )
    with pytest.raises(ValueError, match=f"reference {changed} changed"):
        qualification.prepare_receipt(output, candidate, reference, observers, store=False)


def test_receipt_rejects_case_aliased_package_member(staged):
    candidate, _, _ = staged
    with ZipFile(candidate.package, "a") as archive:
        archive.writestr(candidate.executable.name.lower(), b"other apphost")
    with pytest.raises(ValueError, match="ambiguous archive member"):
        candidate.verify()


@pytest.mark.parametrize("field", ("sourceSha", "platform", "runId", "attempt", "jobId", "packageSha256", "candidateEntry"))
def test_original_cannot_be_replayed_from_a_different_job_or_install(staged, field):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    save(output / "raw/candidate.json", {"origin": {**origin, field: "different"}, "capture": {}})
    archive = qualification.Originals(output, qualification.qualification_origin(candidate, reference))
    with pytest.raises(ValueError, match="Foreign original member"):
        archive.read("raw/candidate.json")


def test_original_diagnostic_cannot_stand_in_for_fresh_capture(staged):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    save(output / "raw/candidate.json", {"origin": {**origin, "scope": "console-qualification"}, "capture": {}})
    with pytest.raises(ValueError, match="Foreign original member"):
        qualification.Originals(output, qualification.qualification_origin(candidate, reference)).read("raw/candidate.json")


def test_writer_refuses_original_modified_during_replay(staged):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    name = "raw/candidate.json"
    save(output / name, {"origin": origin, "capture": {"frames": []}})
    archive = qualification.Originals(output, qualification.qualification_origin(candidate, reference))
    archive.read(name)
    with (output / name).open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="Original member changed"):
        archive.read(name)


def test_archived_success_flag_is_not_runtime_evidence(staged):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    names = ("raw/reference.json", "raw/candidate.json")
    for name in names:
        save(output / name, {"origin": origin, "capture": {"legacy": {"passed": True}}})
    with pytest.raises(ValueError, match="used a different install"):
        qualification.Originals(output, qualification.qualification_origin(candidate, reference)).paired_protocol(names, qualification.replay_roots_fallback)


@pytest.mark.parametrize("member", (None, b'{"different":true}\n', b'{"original":true}\n'))
def test_uploaded_zip_needs_the_original_member_even_with_matching_outer_digest(tmp_path, member):
    path = tmp_path / "hosted.zip"
    name = "raw/candidate.json"
    with ZipFile(path, "x") as archive:
        if member is not None:
            archive.writestr(name, member)
    archive_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    original_digest = hashlib.sha256(b'{"original":true}\n').hexdigest()
    if member == b'{"original":true}\n':
        qualification.check_uploaded_members(path, archive_digest, {name: original_digest})
    else:
        with pytest.raises(ValueError, match="archive member|member differs"):
            qualification.check_uploaded_members(path, archive_digest, {name: original_digest})


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


def test_paired_render_extracts_original_default_and_omitted_arguments(staged):
    candidate, reference, _ = staged

    def paired_render(entry, **options):
        capture, wire = capture_now(**options)
        exchanges = wire.exchanges
        frames = [frame("sent", method="notifications/initialized")]
        for exchange in exchanges:
            frames.extend((frame("sent", **exchange["request"]), frame("received", **exchange["response"])))
        return {"command": [str(entry)], "exchanges": exchanges, "frames": frames, "capture": capture,
                "eof": {"natural": True, "forced": False, "exit_code": 0, "remaining_observed_processes": 0,
                        "stdout_residue": ""}, "children": {"unnamedPids": []}}

    profile = "prompt:investigate/app_type"
    paired, _ = qualification.renders(
        paired_render(reference.executable), paired_render(candidate.executable, prefix=NOTICE),
        {"reference": str(reference.executable), "candidate": str(candidate.executable)},
        {profile: ("investigate", "app_type")},
    )
    rows = paired[profile]
    assert rows["candidate"].keys() == rows["reference"].keys()
    requests = [row["request"]["params"] for row in rows["candidate"].values()]
    assert {"app_type" in (request.get("arguments") or {}) for request in requests} == {False, True}


def roots_connection(*, released, startup_cwd="/owned"):
    root = target_path(startup_cwd) / "First"
    init = qualification.negotiation.LEGACY_ROOTS_INIT
    lookup = qualification.negotiation.fallback_lookup("Marker.cs")
    frames = [frame("sent", id=1, method="initialize", params=init),
              frame("received", id=1, result={"protocolVersion": qualification.negotiation.PROTOCOL}),
              frame("sent", method="notifications/initialized", params={})]
    for request, callback in ((2, 11), (3, 12), (4, 13), (5, 14)):
        frames.append(frame("sent", id=request, method="tools/call", params=lookup))
        frames.append(frame("received", id=callback, method="roots/list"))
        if request == 2:
            frames.append(frame("sent", method="notifications/cancelled", params={
                "requestId": 2, "reason": "owned roots lookup",
            }))
        if request in (3, 4):
            roots = [{"uri": root.as_uri()}] if request == 3 else []
            value = ({"data": {"project_root": str(root), "lines": [{"text": "public class FirstOwnedRoot {}"}]}}
                     if request == 3 else {"error": "Source file basename is ambiguous: Marker.cs"})
            frames.append(frame("sent", id=callback, result={"roots": roots}))
            frames.append(frame("received", id=request, result={"structuredContent": value}))
    if released:
        frames.insert(7, frame("received", id=2, error={"code": 0, "message": "Request cancelled"}))
    return {"frames": frames, "startupCwd": startup_cwd, "forced": False,
            "afterClose": {"exitCode": int(released), "bytes": 0, "text": "", "truncated": False, "stdoutEof": True}}


@pytest.mark.parametrize("defect", (None, "already-answered", "wrong-callback", "forced", "unobserved-eof", "recovery-refused"))
def test_roots_eof_requires_the_original_pending_lookup_and_natural_exit(defect):
    released = roots_connection(released=True)
    candidate = roots_connection(released=False)
    if defect == "already-answered":
        candidate["frames"].append(frame("sent", id=14, result={"roots": []}))
    if defect == "wrong-callback":
        candidate["frames"][-1] = frame("received", id=13, method="roots/list")
    if defect == "forced":
        candidate["forced"] = True
    if defect == "unobserved-eof":
        candidate["afterClose"]["stdoutEof"] = False
    if defect == "recovery-refused":
        for row in candidate["frames"]:
            msg = json.loads(row["text"])
            if row["direction"] == "received" and msg.get("id") == 3:
                msg["result"]["isError"] = True
                row["text"] = json.dumps(msg) + "\n"
    if defect is not None:
        with pytest.raises(ValueError, match="pending roots|reused roots|did not exit naturally|Recovered roots lookup was refused"):
            qualification.replay.roots_eof({"legacy": released}, {"legacy": candidate})
        return
    request, baseline, actual = qualification.replay.roots_eof({"legacy": released}, {"legacy": candidate})
    assert request["candidate"]["pending"]["id"] == 5
    assert actual["pendingCallback"]["id"] == 14
    assert (baseline["close"]["exitCode"], actual["close"]["exitCode"]) == (1, 0)


@pytest.mark.parametrize("terminal", ("cancelled", "success", "duplicate"))
def test_native_roots_replay_keeps_only_a_correlated_cancellation_error(terminal):
    released = roots_connection(released=True)
    native = roots_connection(released=False)
    reply = (frame("received", id=2, result={}) if terminal == "success" else
             frame("received", id=2, error={"code": 0, "message": "Request cancelled"}))
    native["frames"][7:7] = [frame("received", method="notifications/cancelled", params={"requestId": 11}), reply]
    if terminal == "duplicate":
        native["frames"].insert(9, reply)
    if terminal == "cancelled":
        _, _, actual = qualification.replay.roots_eof({"legacy": released}, {"legacy": native})
        assert json.loads(reply["text"]) in actual["received"]
    else:
        with pytest.raises(ValueError):
            qualification.replay.roots_eof({"legacy": released}, {"legacy": native})


@pytest.mark.parametrize("family_defect", (None, "old-snapshot", "late-survivor", "wrong-platform", "unwitnessed-empty",
                                    "peer-as-observer", "other-peer", "other-profile", "other-dialect", "foreign-wire",
                                    "foreign-workspace", "exited-handle", "unstable-job", "live-job-member"))
def test_console_replay_requires_terminal_family_even_when_peer_closes_cleanly(staged, family_defect):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    for side, entry in (("reference", reference.executable), ("candidate", candidate.executable)):
        released = side == "reference"
        work = candidate.executable.parents[1]
        startup = (work / "negotiation" / side if not released and family_defect == "foreign-workspace"
                   else work / "run" / f"{side}-negotiation")
        capture = roots_connection(released=released, startup_cwd=str(startup))
        capture.update(command=[str(entry)] if released else [str(entry), "--legacy-compat"],
                       peerPid=81 if released else 82, peerBirth=100.1, remainingChildren=[])
        capture["processFamily"] = {"kind": "private-self-job", "observerPid": 80, "activeProcesses": 1,
                                    "totalProcesses": 2 if released else 3,
                                    "profile": "negotiation", "dialect": "legacy",
                                    "connectionSha256": qualification.negotiation.connection_digest(capture)}
        if not released:
            if family_defect == "old-snapshot":
                del capture["processFamily"]
            elif family_defect == "late-survivor":
                capture["processFamily"]["activeProcesses"] = 2
            elif family_defect in ("exited-handle", "unstable-job", "live-job-member"):
                capture["processFamily"].update(activeProcesses=2, jobLiveness={
                    "stable": family_defect != "unstable-job",
                    "members": [{"pid": 80, "state": "running"},
                                {"pid": 82, "state": "running" if family_defect == "live-job-member" else "exited"}],
                })
            elif family_defect == "wrong-platform":
                capture["processFamily"] = {"kind": "child-subreaper", "observerPid": 80, "waitStatus": "ECHILD"}
            elif family_defect == "unwitnessed-empty":
                capture["processFamily"] = {"empty": True, "observerPid": 80}
            elif family_defect == "peer-as-observer":
                capture["processFamily"]["observerPid"] = capture["peerPid"]
            elif family_defect == "other-peer":
                capture["peerBirth"] = 90.5
            elif family_defect == "other-profile":
                capture["processFamily"]["profile"] = "encoding"
            elif family_defect == "other-dialect":
                capture["processFamily"]["dialect"] = "modern"
            elif family_defect == "foreign-wire":
                capture["frames"][0] = frame("sent", id=30, method="ping")
        qualification.retain_original(output, f"raw/{side}-negotiation.json", qualification.qualification_origin(candidate, reference), {"legacy": capture})

    replayed = qualification.replay_console(qualification.Originals(output, qualification.qualification_origin(candidate, reference)))
    if family_defect not in (None, "exited-handle"):
        assert "roots-eof" not in replayed["observations"]
        if family_defect == "foreign-workspace":
            expected = "different installed registration or workspace"
        elif family_defect in {"other-peer", "other-profile", "other-dialect", "foreign-wire"}:
            expected = "different connection or profile"
        else:
            expected = "original owned lifetime"
        assert expected in replayed["gaps"]["roots-eof"]
    else:
        assert replayed["observations"]["roots-eof"]["actual"]["pendingCallback"]["id"] == 14
    assert "negotiation" in replayed["gaps"]
    assert "annotations-encoding" in replayed["gaps"]
    assert not (output / "qualification.json").exists()


@pytest.mark.parametrize("index", (150, 151))
def test_prompt_use_requires_the_literal_receiver_selector(staged, index):
    candidate, reference, output = staged
    profile = "prompt:debug-gui"
    tool = "ui_click"
    literal = 'ui_click(automation_id="CueDataGrid_Row_150")'
    render = {"messages": [{"role": "user", "content": {"type": "text", "text": literal}}]}
    origin = qualification.qualification_origin(candidate, reference)
    name = "raw/grid.json"
    save(output / "origin.json", origin)
    save(output / name, {"origin": origin, "capture": {
        "command": [str(candidate.executable)], "exchanges": [], "frames": [
            frame("sent", method="notifications/initialized"),
            frame("sent", id=3, method="prompts/get", params={"name": "debug-gui"}),
            frame("received", id=3, result=render),
            frame("sent", id=6, method="tools/call", params={"name": tool, "arguments": {
                "automation_id": f"CueDataGrid_Row_{index}",
            }}),
            frame("received", id=6, result={"structuredContent": {"invoked": True}, "isError": False}),
        ],
    }})
    archive = qualification.Originals(output, qualification.qualification_origin(candidate, reference))
    catalog = {"tools": {tool: {}}, "prompts": {}, "resources": {}}
    fresh = {"3": {"response": {"result": render}}}
    runtime = {"originals": {name: None}, "actual": {"promptUses": [
        {"member": name, "renderId": 3, "callId": 6, "literal": literal, "messageIndex": 0, "line": 1},
    ]}}
    if index == 150:
        qualification.bind_prompt_uses(archive, profile, fresh, runtime, catalog)
    else:
        with pytest.raises(ValueError, match="Wrong literal argument automation_id"):
            qualification.bind_prompt_uses(archive, profile, fresh, runtime, catalog)


@pytest.mark.parametrize("fault", (None, "wrong-occurrence", "omitted-stale", "stale-reported-success", "wrong-handle", "refused-origin"))
def test_repeated_prompt_call_uses_original_context_and_real_handle(staged, fault):
    candidate, reference, output = staged
    literal = "get_variables(variables_reference=42)"
    text = f"Read current variables.\n{literal}\nAfter continue, the old handle must be refused.\n{literal}"
    render = {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
    origin = qualification.qualification_origin(candidate, reference)
    name = "raw/mistakes.json"
    save(output / "origin.json", origin)

    def call(number, method, params, reply):
        return [frame("sent", id=number, method=method, params=params), frame("received", id=number, result=reply)]

    def tool(number, name, args, body):
        return call(number, "tools/call", {"name": name, "arguments": args}, {"structuredContent": body})

    refusal = {"error": "Stale variables reference"} if fault != "stale-reported-success" else {"data": []}
    saved_handle = 83
    scopes: dict[str, object] = {"data": [{"variablesReference": saved_handle}]}
    if fault == "refused-origin":
        scopes["error"] = "Scopes unavailable"
    frames = [frame("sent", method="notifications/initialized"),
              *call(1, "prompts/get", {"name": "debug-mistakes"}, render),
              *tool(2, "get_scopes", {}, scopes),
              *tool(3, "get_variables", {"variables_reference": saved_handle}, {"data": ["current"]}),
              *tool(4, "continue_execution", {}, {"state": "stopped"}),
              *tool(5, "get_variables", {"variables_reference": 84 if fault == "wrong-handle" else saved_handle}, refusal)]
    save(output / name, {"origin": origin, "capture": {"command": [str(candidate.executable)],
                                                      "exchanges": [], "frames": frames}})
    common = {"member": name, "renderId": 1, "literal": literal, "messageIndex": 0,
              "operandSources": {"variables_reference": {
                  "replyId": 2, "path": ["structuredContent", "data", 0, "variablesReference"],
              }}}
    first = {**common, "callId": 3, "line": 2}
    second = {**common, "callId": 5, "line": 2 if fault == "wrong-occurrence" else 4,
              "refusal": "Stale variables reference"}
    runtime = {"originals": {name: None}, "actual": {"promptUses": [first, second]}}
    if fault == "omitted-stale":
        runtime["actual"]["promptUses"].pop()
    fresh = {"1": {"response": {"result": render}}}
    catalog = {"tools": {"get_variables": {}}, "prompts": {}, "resources": {}}
    archive = qualification.Originals(output, qualification.qualification_origin(candidate, reference))
    if fault is None:
        uses = qualification.bind_prompt_uses(archive, "prompt:debug-mistakes", fresh, runtime, catalog)
        assert [(use["line"], use["arguments"]["variables_reference"], use["refusal"]) for use in uses] == [
            (2, saved_handle, None), (4, saved_handle, "Stale variables reference"),
        ]
    elif fault == "omitted-stale":
        uses = qualification.bind_prompt_uses(archive, "prompt:debug-mistakes", fresh, runtime, catalog)
        with pytest.raises(ValueError, match="current/stale pair"):
            qualification.require_stale_uses(uses)
    else:
        expected = {"wrong-occurrence": "Repeated prompt occurrence", "stale-reported-success": "refusal differs",
                    "wrong-handle": "Wrong literal argument variables_reference",
                    "refused-origin": "operand source tool refused"}
        with pytest.raises(ValueError, match=expected[fault]):
            qualification.bind_prompt_uses(archive, "prompt:debug-mistakes", fresh, runtime, catalog)


def test_inventory_distinguishes_two_identical_calls_on_one_line():
    literal = "get_debug_state()"
    text = f"{literal} and {literal}"
    render = {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
    entry = {"request": {"id": 4}, "response": {"result": render}}
    catalog = {"tools": {"get_debug_state": {}}, "prompts": {}, "resources": {}}
    use = {"renderSha256": qualification.content.digest(render), "messageIndex": 0, "line": 1,
           "column": len(literal) + 6, "literal": literal, "refusal": None, "member": "raw/runtime.json",
           "renderId": 8, "callId": 9}
    first, second = qualification.prompt_occurrences([entry], catalog, [use], platform="windows-x64")
    assert first["column"] == 1 and first["disposition"] == "illustrative" and "uses" not in first
    assert second["column"] == len(literal) + 6 and second["disposition"] == "runtime-use"
    assert second["uses"] == [{"member": "raw/runtime.json", "renderId": 8, "callId": 9}]


@pytest.mark.parametrize("conflict", (False, True))
def test_occurrences_keep_each_original_call_once(conflict):
    literal = "get_debug_state()"
    render = {"messages": [{"role": "user", "content": {"type": "text", "text": literal}}]}
    entry = {"request": {"id": 4}, "response": {"result": render}}
    catalog = {"tools": {"get_debug_state": {}}, "prompts": {}, "resources": {}}
    use = {"renderSha256": qualification.content.digest(render), "messageIndex": 0, "line": 1,
           "column": 1, "literal": literal, "refusal": None, "member": "raw/runtime.json",
           "renderId": 8, "callId": 9}
    duplicate = {**use, "refusal": "unexpected refusal" if conflict else None}
    uses = [use, duplicate, {**use, "callId": 10}]
    if conflict:
        with pytest.raises(ValueError, match="Conflicting.*provenance"):
            qualification.prompt_occurrences([entry], catalog, uses, platform="windows-x64")
    else:
        row, = qualification.prompt_occurrences([entry], catalog, uses, platform="windows-x64")
        assert row["uses"] == [{"member": "raw/runtime.json", "renderId": 8, "callId": key} for key in (9, 10)]


def test_original_null_example_is_unresolved_and_superseded_in_each_formal_occurrence():
    content = qualification.content
    catalog = {"tools": {"set_variable": {"properties": ["name", "value", "variables_reference"]},
                         "restart_debug": {"properties": ["rebuild"]}, "continue_execution": {"properties": []}},
               "prompts": {}, "resources": {}}
    prefix = content.INVESTIGATE_NULL_HEADING + "\n"
    original = prefix + content.INVESTIGATE_NULL_OLD.replace("variables_reference=", "ref=")
    revised = prefix + content.INVESTIGATE_NULL_NEW
    variants = ("required-only", "supplied:app_type")

    def capture(text):
        return {"prompts": [
            {"label": f"investigate/{variant}", "key": f"prompt:investigate?{variant}", "name": "investigate",
             "error": None, "messages": [{"body": text}]}
            for variant in variants]}

    comparison = content.compare_references(capture(original), capture(revised), catalog, catalog)
    entries = [{"request": {"id": number}, "response": {"result": {"messages": [
        {"role": "user", "content": {"type": "text", "text": original}}]}}} for number in (41, 42)]
    rows = qualification.prompt_occurrences(entries, catalog, (), platform="linux-x64",
                                            released_unresolved=comparison["released_unresolved"])
    retired = [row for row in rows if row["literal"].startswith("set_variable(")]
    assert [(row["renderId"], row["disposition"], row["missingArguments"], row["supersededBy"]) for row in retired] == [
        (41, "released-unresolved", ["ref"], "investigate-null-source-repair"),
        (42, "released-unresolved", ["ref"], "investigate-null-source-repair"),
    ]
    assert all("uses" not in row for row in retired)
    assert [row["disposition"] for row in rows if row["literal"] == "continue_execution()"] == ["illustrative"] * 2


@pytest.mark.parametrize("tool, reply, refused", (
    ("ui_file_dialog", {"error": "No active debug session"}, True),
    ("ui_file_dialog", {"success": True}, False),
    ("ui_take_annotated_screenshot", {"error": "No debug process."}, True),
    ("ui_take_annotated_screenshot", {"error": "An owned local launch is required."}, True),
    ("ui_drag", {"error": "Element 'src' not in cache. Call ui_get_window_tree first."}, True),
    ("ui_drag", {"error": "Element 'other' not in cache. Call ui_get_window_tree first."}, False),
))
@pytest.mark.parametrize("ownership_defect", (None, "peerPid", "peerBirth", "ownershipError"))
def test_linux_refusal_is_not_a_windows_effect(tool, reply, refused, ownership_defect):
    from .native_protocol_qualification_desktop import WINDOWS_PROBES, platform_refusal

    frames = []

    def exchange(ident, method, params, result):
        frames.extend([frame("sent", id=ident, method=method, params=params), frame("received", id=ident, result=result)])

    exchange(1, "initialize", {}, {"protocolVersion": qualification.runner.PROTOCOL})
    frames.append(frame("sent", method="notifications/initialized", params={}))
    exchange(2, "tools/list", {}, {"tools": [{"name": tool}]})
    state = {"name": "get_debug_state", "arguments": {}}
    idle = {"structuredContent": {"state": "idle", "data": {"debuggeePid": None}}}
    exchange(3, "tools/call", state, idle)
    exchange(4, "tools/call", {"name": tool, "arguments": WINDOWS_PROBES[tool]}, {"structuredContent": reply})
    exchange(5, "tools/call", state, idle)
    record = {"frames": frames, "forced": False, "peerPid": 19, "peerBirth": 400.0,
              "processFamily": {"kind": "child-subreaper", "observerPid": 18, "waitStatus": "ECHILD"},
              "afterClose": {"bytes": 0, "exitCode": 0, "stdoutEof": True}}
    if ownership_defect:
        if ownership_defect == "ownershipError":
            record[ownership_defect] = "AccessDenied"
        else:
            del record[ownership_defect]
        with pytest.raises(ValueError, match="original owned lifetime"):
            platform_refusal(record)
    elif not refused:
        with pytest.raises(ValueError, match="did not explicitly refuse"):
            platform_refusal(record)
    else:
        dispositions = platform_refusal(record)["dispositions"]
        assert dispositions[tool] == {"outcome": "refused-without-target", "requestId": 4, "reason": reply["error"]}
        assert dispositions["ui_hold_modifiers"] == {"outcome": "not-advertised"}


@pytest.mark.parametrize("defect", (None, "opening-error", "closing-error", "debuggeePid", "processId", "changed",
                                    "empty-cursor", "incomplete-empty-cursor"))
def test_linux_refusal_replays_two_successful_target_free_states(defect):
    from .native_protocol_qualification_desktop import platform_refusal

    state = {"name": "get_debug_state", "arguments": {}}
    data = {"debuggeePid": None, "processId": None}
    if defect in data:
        data[defect] = 123
    before = {"structuredContent": {"state": "idle", "data": data}}
    after = {"structuredContent": {"state": "idle", "data": dict(data)}}
    if defect == "opening-error":
        before["isError"] = True
    elif defect == "closing-error":
        after["isError"] = True
    elif defect == "changed":
        after["structuredContent"]["data"]["threads"] = []
    record = {"frames": [
        frame("sent", id=1, method="initialize", params={}),
        frame("received", id=1, result={"protocolVersion": qualification.runner.PROTOCOL}),
        frame("sent", method="notifications/initialized", params={}),
        frame("sent", id=2, method="tools/list", params={}),
        frame("received", id=2, result={"tools": []}),
        frame("sent", id=3, method="tools/call", params=state),
        frame("received", id=3, result=before),
        frame("sent", id=4, method="tools/call", params=state),
        frame("received", id=4, result=after),
    ], "forced": False, "peerPid": 19, "peerBirth": 400.0,
        "processFamily": {"kind": "child-subreaper", "observerPid": 18, "waitStatus": "ECHILD"},
        "afterClose": {"bytes": 0, "exitCode": 0, "stdoutEof": True}}
    if defect in ("empty-cursor", "incomplete-empty-cursor"):
        record["frames"][4] = frame("received", id=2, result={"tools": [], "nextCursor": ""})
        if defect == "empty-cursor":
            for row in record["frames"][5:]:
                msg = json.loads(row["text"])
                msg["id"] += 1
                row["text"] = json.dumps(msg) + "\n"
            record["frames"][5:5] = [frame("sent", id=3, method="tools/list", params={"cursor": ""}),
                                      frame("received", id=3, result={"tools": []})]
        else:
            with pytest.raises(ValueError, match="Incomplete Linux UI inventory"):
                platform_refusal(record)
            return
    if defect and defect != "empty-cursor":
        with pytest.raises(ValueError, match="UI platform checks"):
            platform_refusal(record)
    else:
        observed = platform_refusal(record)
        assert observed["stateBefore"]["response"]["result"] == before
        assert observed["stateAfter"]["response"]["result"] == after


@pytest.mark.skipif(sys.version_info < (3, 11), reason="Hosted negotiation capture uses asyncio.timeout")
@pytest.mark.parametrize("shutdown", ("clean", "late-survivor", "stdout-timeout"))
def test_linux_prompt_capture_can_bind_actual_render_and_call(tmp_path, monkeypatch, shutdown):
    from . import native_protocol_qualification_desktop as desktop

    env = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
           "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp", "GITHUB_RUN_ID": "77",
           "GITHUB_RUN_ATTEMPT": "1", "RUNNER_OS": "Linux", "RUNNER_TEMP": str(tmp_path)}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    work = tmp_path.resolve() / "ncd-043-content-linux-x64-77-1/work"
    peer = work / "install/NetCoreDbg.Mcp.Stateless"
    peer.parent.mkdir(parents=True)
    peer.touch()

    state = {"closed": False, "waited": False, "survivor": False}

    def observe_family():
        assert state["closed"] and state["waited"]
        return {"kind": "child-subreaper", "observerPid": 18,
                "waitStatus": "child-live" if state["survivor"] else "ECHILD"}

    async def spawn(*args, **kwargs):
        stdout = asyncio.StreamReader()
        text = {"type": "text", "text": "get_debug_state()"}
        prompt = {"messages": [{"role": "user", "content": text}]}
        idle = {"structuredContent": {"state": "idle", "data": {}}}
        results = ({"protocolVersion": qualification.runner.PROTOCOL},
                   prompt, prompt, {"tools": []}, idle, idle)
        for ident, result in enumerate(results, 1):
            stdout.feed_data(frame("received", id=ident, result=result)["text"].encode())

        def close():
            state.update(closed=True, survivor=shutdown == "late-survivor")
            if shutdown == "stdout-timeout":
                stdout.read = AsyncMock(side_effect=TimeoutError)
            else:
                stdout.feed_eof()

        async def wait():
            state["waited"] = True
            return 0

        stdin = SimpleNamespace(write=lambda _: None, drain=AsyncMock(), close=close)
        return SimpleNamespace(pid=19, stdout=stdout, stdin=stdin, wait=wait, returncode=0)

    monkeypatch.setattr(qualification.negotiation.asyncio, "create_subprocess_exec", spawn)
    owner = SimpleNamespace(create_time=lambda: 400.0)
    monkeypatch.setattr(qualification.negotiation.psutil, "Process", lambda _: owner)
    capture = asyncio.run(qualification.negotiation.capture(
        peer, ["--legacy-compat"], work / "ui", {}, observe_family=observe_family,
        profile=qualification.negotiation.PLATFORM_REFUSAL,
    ))["legacy"]
    if shutdown == "stdout-timeout":
        assert capture["closeTimedOut"] is True and capture["forced"] is False
        assert "processFamily" not in capture
        with pytest.raises(ValueError, match="timed out closing its original stdio"):
            desktop.linux_replay(capture, capture, profile=desktop.GUI)
        return
    assert capture["afterClose"]["stdoutEof"] is True and capture["afterClose"]["exitCode"] == 0
    if shutdown == "late-survivor":
        assert capture["processFamily"]["waitStatus"] == "child-live"
        with pytest.raises(ValueError, match="original owned lifetime"):
            desktop.linux_replay(capture, capture, profile=desktop.GUI)
        return
    _, _, evidence = desktop.linux_replay(capture, capture, profile=desktop.GUI)
    qualification.runner.verify_frames(capture, desktop.GUI)
    use, = evidence["promptUses"]
    for key, ident in (("renderId", 2), ("callId", 5)):
        assert use[key] == ident
        exchange, = [row for row in capture["exchanges"] if row["request"]["id"] == ident]
        assert exchange["response"]["result"]


def active_resource_record(uri, defect):
    from . import native_protocol_active as active

    frames, calls = [], {}
    prepared = {"program": "/fixture/bin/NativePauseApp.dll", "buildProject": "/fixture/App.csproj",
                "source": "/fixture/Program.cs", "breakpointLine": 2}
    pid = 501

    def ask(label, method, params, outcome):
        ident = len(calls) + 1
        sent = frame("sent", id=ident, method=method, params=params)
        reply = frame("received", id=ident, **outcome)
        frames.extend((sent, reply))
        calls[label] = {"request": json.loads(sent["text"]), "response": json.loads(reply["text"])}

    def tool(label, name, arguments):
        ask(label, "tools/call", {"name": name, "arguments": arguments},
            {"result": {"structuredContent": {"success": True}}})

    def read(label, resource, value):
        if value is None:
            outcome = {"error": qualification.replay.mux.IDLE_THREADS_ERROR}
        else:
            text = value if isinstance(value, str) else json.dumps(value)
            outcome = {"result": {"contents": [{"uri": resource, "text": text}]}}
        ask(label, "resources/read", {"uri": resource}, outcome)

    idle = {"state": "idle", "debuggeePid": None}
    read("state-idle", active.STATE, idle)
    read("threads-idle", active.THREADS, None)
    read("output-idle", active.OUTPUT, "")
    slug = uri.split("//")[1]
    ask(f"subscribe-{slug}", "resources/subscribe", {"uri": uri}, {"result": {}})
    ask(f"subscribe-{slug}-again", "resources/subscribe", {"uri": uri},
        {"result": {"differentAck": True} if defect == "ack" else {}})
    tool("start", "start_debug", {"program": prepared["program"], "cwd": "/fixture",
                                  "pre_build": True, "build_project": prepared["buildProject"],
                                  "build_configuration": "Debug"})
    params = {"uri": uri, **({"unexpected": True} if defect == "params" else {})}
    notice = frame("received", method="notifications/resources/updated", params=params)
    frames.extend([notice] * (2 if defect == "count" else 1))
    read("state-running", active.STATE, {"state": "running", "debuggeePid": pid})
    read("output-ready", active.OUTPUT, active.READY)
    tool("breakpoint", "add_breakpoint",
         {"file": prepared["source"], "line": prepared["breakpointLine"]})
    read("state-breakpoint", active.STATE,
         {"state": "stopped", "stopReason": "breakpoint", "debuggeePid": pid, "currentThreadId": 7})
    threads = [{"id": 7, "name": "Main Thread"}]
    read("threads-live", active.THREADS, threads)
    read("output-live", active.OUTPUT, f"{active.HEARTBEAT}20")
    tool("continue", "continue_execution", {})
    read("output-heartbeat", active.OUTPUT, f"{active.HEARTBEAT}40")
    read("threads-heartbeat", active.THREADS, threads)
    ask(f"unsubscribe-{slug}", "resources/unsubscribe", {"uri": uri}, {"result": {}})
    ask("drain", "ping", {}, {"result": {}})
    tool("stop", "stop_debug", {})
    read("state-idle-after", active.STATE, idle)
    read("threads-idle-after", active.THREADS, None)
    read("output-idle-after", active.OUTPUT, "")
    ask("barrier", "ping", {}, {"result": {}})
    eof = {"natural": True, "forced": False, "exit_code": 0,
           "remaining_observed_processes": 0, "stdout_residue": ""}
    settled = {label: label for label in ("state-running", "state-breakpoint", "state-idle-after",
                                          "output-ready", "output-heartbeat")}
    return {"frames": frames, "eof": eof, "children": {"unnamedPids": []},
            "active": {"prepared": prepared, "settled": settled, "calls": calls,
                       "identity": {"pid": pid, "createTime": 40.0},
                       "cleanup": {"pid": pid, "terminated": True}}}


@pytest.mark.parametrize("uri", ("debug://state", "debug://output", "debug://threads"))
@pytest.mark.parametrize("defect", ("ack", "params", "count"))
def test_subscribed_resource_requires_same_wire_contract_not_delivery_count(uri, defect):
    reference, candidate = active_resource_record(uri, None), active_resource_record(uri, defect)
    if defect == "count":
        _, left, right = qualification.replay.active_resource(reference, candidate, uri=uri)
        assert len(left["notifications"]) == 1 and len(right["notifications"]) == 2
    else:
        with pytest.raises(ValueError, match="diverged from the wheel"):
            qualification.replay.active_resource(reference, candidate, uri=uri)


@pytest.mark.parametrize("over_budget", (False, True))
def test_receipt_budgets_total_referenced_trace_bytes_before_writing(
    staged, monkeypatch, over_budget,
):
    candidate, reference, output = staged
    _, reference_identity = pinned_reference(reference, monkeypatch)
    digest = qualification.pair.sha256(reference.wheel)
    save(output / "origin.json", qualification.qualification_origin(candidate, reference))
    rendered, _ = capture_now()
    raw = {"reference-install": reference_identity, "reference": {"capture": rendered},
           "candidate": {"capture": rendered},
           "admission": {**candidate.header,
                         "ownedChildren": qualification.console_child_count() + 1},
           "stock-input": {"adapter": str(reference.wheel), "sha256": digest}}
    for name, value in raw.items():
        qualification.retain_original(output, f"raw/{name}.json", qualification.qualification_origin(candidate, reference), value)

    profile = "resource:debug://state"
    required = {*qualification.PROTOCOL, "prompt:debug-mistakes", profile}
    monkeypatch.setattr(qualification, "profile_catalog", lambda: ({}, {profile: None}))
    monkeypatch.setattr(qualification, "runtime_requirements", lambda *_: required)
    monkeypatch.setattr(qualification, "console_observers", lambda: {})
    monkeypatch.setattr(qualification, "renders",
                        lambda *_: ({profile: {"reference": {}, "candidate": {}}}, {}))
    monkeypatch.setattr(qualification, "require_stale_uses", lambda _: None)

    def replay(*_):
        return {"request": {"method": "ping"}, "reference": {"reply": {}},
                "actual": {"reply": {}, "promptUses": []}, "originals": {}}

    monkeypatch.setattr(qualification.Originals, "replay", replay)
    observers = dict.fromkeys(required, ())
    writes = {}

    def save_derived(path, value):
        writes[path.relative_to(output).as_posix()] = qualification.encoded(value) + b"\n"

    monkeypatch.setattr(qualification.pair, "save", save_derived)
    receipt, members = qualification.prepare_receipt(
        output, candidate, reference, observers, store=True,
    )
    profiles = json.loads(writes["profiles.json"])["rows"]
    trace_names = {row["source"] for row in (*profiles, *receipt["cases"])}
    assert all(members[name] == hashlib.sha256(writes[name]).hexdigest() for name in trace_names)
    trace_bytes = sum(len(writes[name]) for name in trace_names)
    assert max(map(len, writes.values())) < trace_bytes < sum(map(len, writes.values()))
    writes.clear()
    monkeypatch.setattr(qualification, "TRACE_TOTAL_LIMIT", trace_bytes - int(over_budget))
    if over_budget:
        with pytest.raises(ValueError, match="Total qualification traces exceed verifier limit"):
            qualification.prepare_receipt(output, candidate, reference, observers, store=True)
        assert writes == {}
    else:
        qualification.prepare_receipt(output, candidate, reference, observers, store=True)
        assert trace_names <= writes.keys()
