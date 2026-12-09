import hashlib
import json
from zipfile import ZipFile

import pytest

from . import native_protocol_qualification as qualification
from .native_installed_pair import save
from .test_native_protocol_content import NOTICE, capture_now


@pytest.fixture
def staged(tmp_path):
    job = qualification.HostedJob("a" * 40, "windows-x64", 777, 2, 888)
    bundle = tmp_path / "netcoredbg-mcp-native-windows-x64.zip"
    install = tmp_path / "install"
    host = install / "NetCoreDbg.Mcp.Stateless.exe"
    with ZipFile(bundle, "x") as archive:
        for name in (host.name, *qualification.package_members(job.platform)):
            path = install / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
            archive.write(path, name)
    candidate = qualification.CandidateInstall.observe(job, bundle, host)
    reference = qualification.ReleasedWheel(tmp_path / "reference.whl", tmp_path / "reference" / "mcp")
    output = tmp_path / "evidence"
    return candidate, reference, output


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
    archive = qualification.Originals(output, candidate, reference)
    with pytest.raises(ValueError, match="Foreign original member"):
        archive.read("raw/candidate.json")


def test_original_diagnostic_cannot_stand_in_for_fresh_capture(staged):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    save(output / "raw/candidate.json", {"origin": {**origin, "scope": "console-qualification"}, "capture": {}})
    with pytest.raises(ValueError, match="Foreign original member"):
        qualification.Originals(output, candidate, reference).read("raw/candidate.json")


def test_writer_refuses_original_modified_during_replay(staged):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    name = "raw/candidate.json"
    save(output / name, {"origin": origin, "capture": {"frames": []}})
    archive = qualification.Originals(output, candidate, reference)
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
        qualification.Originals(output, candidate, reference).paired_protocol(names, qualification.replay_roots_fallback)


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
    rows = qualification.renders(
        paired_render(reference.executable), paired_render(candidate.executable, prefix=NOTICE),
        {"reference": str(reference.executable), "candidate": str(candidate.executable)},
        {profile: ("investigate", "app_type")},
    )[profile]
    assert rows["candidate"].keys() == rows["reference"].keys()
    requests = [row["request"]["params"] for row in rows["candidate"].values()]
    assert {"app_type" in (request.get("arguments") or {}) for request in requests} == {False, True}


def roots_connection(*, released):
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
            roots = [{"uri": "file:///owned/First"}] if request == 3 else []
            value = ({"data": {"project_root": "/owned/First", "lines": [{"text": "public class FirstOwnedRoot {}"}]}}
                     if request == 3 else {"error": "Source file basename is ambiguous: Marker.cs"})
            frames.append(frame("sent", id=callback, result={"roots": roots}))
            frames.append(frame("received", id=request, result={"structuredContent": value}))
    if released:
        frames.insert(7, frame("received", id=2, error={"code": 0, "message": "Request cancelled"}))
    return {"frames": frames, "startupCwd": "/owned", "forced": False,
            "afterClose": {"exitCode": int(released), "bytes": 0, "text": "", "truncated": False, "stdoutEof": True}}


@pytest.mark.parametrize("defect", (None, "already-answered", "wrong-callback", "forced", "unobserved-eof"))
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
    if defect is not None:
        with pytest.raises(ValueError, match="pending roots|reused roots|did not exit naturally"):
            qualification.replay.roots_eof({"legacy": released}, {"legacy": candidate})
        return
    request, baseline, actual = qualification.replay.roots_eof({"legacy": released}, {"legacy": candidate})
    assert request["candidate"]["pending"]["id"] == 5
    assert actual["pendingCallback"]["id"] == 14
    assert (baseline["close"]["exitCode"], actual["close"]["exitCode"]) == (1, 0)


def test_console_replay_keeps_verified_eof_when_other_originals_are_unavailable(staged):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    for side, entry in (("reference", reference.executable), ("candidate", candidate.executable)):
        released = side == "reference"
        capture = roots_connection(released=released)
        capture.update(command=[str(entry)] if released else [str(entry), "--legacy-compat"],
                       peerPid=81 if released else 82, peerBirth=100.1, remainingChildren=[])
        qualification.retain_original(output, f"raw/{side}-negotiation.json", candidate, reference, {"legacy": capture})

    replayed = qualification.replay_console(qualification.Originals(output, candidate, reference))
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
    archive = qualification.Originals(output, candidate, reference)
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
    archive = qualification.Originals(output, candidate, reference)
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


@pytest.mark.parametrize("success", (False, True))
def test_linux_refusal_is_not_a_windows_effect(success):
    from .native_protocol_qualification_desktop import WINDOWS_PROBES, platform_refusal

    frames = []

    def exchange(ident, method, params, result):
        frames.extend([frame("sent", id=ident, method=method, params=params), frame("received", id=ident, result=result)])

    tool = "ui_file_dialog"
    exchange(1, "initialize", {}, {"protocolVersion": qualification.runner.PROTOCOL})
    frames.append(frame("sent", method="notifications/initialized", params={}))
    exchange(2, "tools/list", {}, {"tools": [{"name": tool}]})
    state = {"name": "get_debug_state", "arguments": {}}
    idle = {"structuredContent": {"state": "idle", "data": {"debuggeePid": None}}}
    exchange(3, "tools/call", state, idle)
    exchange(4, "tools/call", {"name": tool, "arguments": WINDOWS_PROBES[tool]}, {"structuredContent": {
        "success": True} if success else {"error": "No active debug session"}})
    exchange(5, "tools/call", state, idle)
    record = {"frames": frames, "remainingChildren": [], "forced": False,
              "afterClose": {"bytes": 0, "exitCode": 0, "stdoutEof": True}}
    if success:
        with pytest.raises(ValueError, match="did not explicitly refuse"):
            platform_refusal(record)
    else:
        dispositions = platform_refusal(record)["dispositions"]
        assert dispositions[tool] == {"outcome": "refused-without-target", "requestId": 4, "reason": "No active debug session"}
        assert dispositions["ui_drag"] == {"outcome": "not-advertised"}
