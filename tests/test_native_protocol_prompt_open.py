import asyncio
import base64
import hashlib
import json
import os
from io import BytesIO
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from . import native_protocol_prompt_open as literal_open
from .native_protocol_prompt_open import CELL, LEASE_IDENTITY, NONCE, ROUTE, TOOLS, replay, replay_archives, require_cleanup, require_literal_runner
from . import native_window_discovery_runner as runner
from .native_window_read_pair import candidate_reference_frameworks
from .native_window_discovery_consumer import MARKER_ID, MARKER_TYPE, MARKERS, ROOT_ID, TITLES, Oracle, state, wait_for_phase


@pytest.mark.parametrize("wrong_birth", [False, True])
def test_original_picker_reaches_selection_only_for_the_same_birth(tmp_path, wrong_birth):
    data = json.loads((Path(__file__).parent / "fixtures/ncd043-literal-open-47948753827.json").read_bytes())
    assert hashlib.sha256(data["witnesses"].encode()).hexdigest() == (
        "05cb8b53c0bd40afa725824e6835b88cade9211b2768fbc9f747a9678aa8e37d"
    )
    main, picker = map(json.loads, data["witnesses"].splitlines())
    original = iter(json.loads(frame["text"]) for frame in data["frames"])
    (tmp_path / "observation.json").write_text(json.dumps(main["observation"]), encoding="utf-8")
    selected = []

    class EndOfOriginalPrefix(Exception):
        pass

    class Wire:
        next_id = main["nextRequest"]

        async def begin(self, method, params):
            if self.next_id == picker["nextRequest"]:
                selected.append((method, params))
                raise EndOfOriginalPrefix
            request = next(original)
            assert (request["id"], request["method"], request["params"]) == (self.next_id, method, params)
            self.next_id += 1
            return request["id"]

        async def response(self, request_id):
            reply = next(original)
            assert reply["id"] == request_id
            return reply

        async def call(self, method, params):
            request_id = await self.begin(method, params)
            request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            return {"request": request, "response": await self.response(request_id)}

    async def sample(wire, action, phase, label):
        assert (wire.next_id, action, phase, label) == (picker["nextRequest"], "open-file-dialog", "open", picker["label"])
        observed = picker["observation"]
        return {**observed, "processStartTicks": str(int(observed["processStartTicks"]) + 1)} if wrong_birth else observed

    async def run():
        wire = Wire()
        bound = await wait_for_phase(Oracle(tmp_path), "main", required=("main",), next_request=wire.next_id)
        await literal_open.open_from_prompt(wire, SimpleNamespace(command=sample), bound, "unused before selection")

    if wrong_birth:
        with pytest.raises(ValueError, match="owned by the original fixture"):
            asyncio.run(run())
        assert selected == []
    else:
        with pytest.raises(EndOfOriginalPrefix):
            asyncio.run(run())
        assert selected == [("tools/call", {"name": "ui_switch_window", "arguments": {"name": literal_open.DIALOG_TITLE}})]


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
    nonce = "a0" * 16
    effect = f"ncd-043-literal-open:{nonce}"
    tool(2, "start_debug", {"program": "fixture.dll", "env": {NONCE: nonce}}, {"success": True})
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
              "kind": "open", "dialogVisible": True, "expectedPath": path, "fileOkCount": 0, "dialogResult": None,
              "literalFileIdentity": "12345678:0123456789abcdef"}
    closed = {**opened, "seq": 3, "phase": "closed", "dialogVisible": False, "dialogDestroyed": True, "dialogResult": True,
              "outcome": "accepted", "fileOkCount": 1, "acceptedPath": path, "returnedPath": path, "markerRead": effect,
              "literalReadSha256": hashlib.sha256(effect.encode()).hexdigest()}
    return frames, {"nextRequest": 7, "observation": opened}, {"nextRequest": 8, "observation": closed}, fixture


@pytest.mark.parametrize("edit_changed", [False, True])
def test_known_refusal_samples_the_untouched_picker_without_retry(staged_open, edit_changed):
    frames, before, _, fixture = staged_open
    error = "The session, process, main window, or the element resolved for this action changed before dispatch."
    messages = [json.loads(frame["text"]) for frame in frames]
    messages[11]["result"]["structuredContent"].update(
        error=error, data={"input_status": "not_dispatched", "application_outcome": "not_attempted"})
    requests = iter(zip(messages[2:12:2], messages[3:12:2], strict=True))
    samples = []
    original = {**before["observation"], "editStateHash": "a" * 64, "dialogDestroyed": False}

    class Wire:
        next_id = 3

        async def call(self, method, params):
            request, reply = next(requests)
            assert (request["id"], request["method"], request["params"]) == (self.next_id, method, params)
            self.next_id += 1
            return {"request": request, "response": reply}

        async def begin(self, method, params):
            self.reply = (await self.call(method, params))["response"]
            return self.reply["id"]

        async def response(self, request_id):
            assert request_id == self.reply["id"]
            return self.reply

    async def sample(wire, action, phase, label, **kwargs):
        samples.append((wire.next_id, action, label))
        assert "open" in phase
        edit_hash = "b" * 64 if edit_changed and label == "prompt-open:after" else original["editStateHash"]
        return {**original, "seq": len(samples), "editStateHash": edit_hash}

    wire = Wire()
    with pytest.raises(ValueError) as raised:
        asyncio.run(literal_open.open_from_prompt(wire, SimpleNamespace(command=sample),
                                                  state(fixture, required=("main",)), "a0" * 16))
    assert str(raised.value) == error
    details = literal_open.open_failure_artifact(raised.value).get("details", {})
    assert details == ({"untouchedPicker": "ValueError: the refused call changed or accepted a live dialog"} if edit_changed else {})
    assert samples == [(6, "open-file-dialog", "prompt-open:picker"),
                       (7, "sample-file-dialog", "prompt-open:before"),
                       (8, "sample-file-dialog", "prompt-open:after")]
    assert next(requests, None) is None


def replay_staged(frames, before, after, fixture):
    return replay(frames, before, after, state(fixture, required=("main",)))


@pytest.mark.parametrize("moved", ["start-reply", "stop-pair"])
def test_replay_rejects_misordered_owned_lifetime(staged_open, moved):
    frames = staged_open[0]
    if moved == "start-reply":
        reply = frames.pop(1)
        frames.insert(9, reply)
    else:
        frames[10:] = frames[12:] + frames[10:12]
    with pytest.raises(ValueError, match="Open lifecycle frame order"):
        replay_staged(*staged_open)


def test_binds_original_wire_and_fixture_read_separately(staged_open):
    fact = replay_staged(*staged_open)
    assert fact["promptRequestId"] == 3 and fact["toolRequestId"] == 7
    assert fact["literal"] == 'ui_file_dialog(path="C:/data/test.txt")'
    assert fact["receiverPath"] == r"C:\data\test.txt"
    assert fact["markerRead"] == "ncd-043-literal-open:" + "a0" * 16
    assert fact["applicationOutcome"] == "unconfirmed"
    assert fact["fileIdentity"] == "12345678:0123456789abcdef"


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
        replay_staged(*staged_open)


@pytest.mark.parametrize(("sample", "field", "change", "reason"), [
    (1, "ownerHandle", "9999", "owned by the original fixture"),
    (1, "expectedPath", r"D:\scratch\test.txt", "staged a different file path"),
    (2, "processStartTicks", "621355970000000001", "original Open receiver"),
    (2, "returnedPath", r"C:\data\elsewhere.txt", "read the independent marker"),
    (2, "markerRead", None, "read the independent marker"),
    (2, "markerRead", "ncd-034-open-input", "read the independent marker"),
    (2, "fileOkCount", 2, "exactly one acceptance"),
    (2, "literalFileIdentity", "12345678:0123456789abcdee", "file identity or receiver byte digest"),
    (2, "literalReadSha256", "0" * 64, "file identity or receiver byte digest"),
])
def test_rejects_absent_or_misdirected_receiver_effect(staged_open, sample, field, change, reason):
    staged_open[sample]["observation"][field] = change
    with pytest.raises(ValueError, match=reason):
        replay_staged(*staged_open)


@pytest.mark.parametrize(("key", "value"), [
    ("RUNNER_ENVIRONMENT", "self-hosted"), ("GITHUB_EVENT_NAME", "push"), ("GITHUB_JOB", "another-job"),
    ("PARITY_INSTALL_PLATFORM", "all"), ("PARITY_READ_PROFILE", "both"), ("PARITY_MODE", "qualification"),
    ("PARITY_CARD", "NCD-034"), ("GITHUB_ACTIONS", "false"), ("PARITY_POINTER_CASE", "decoy-exit"),
])
def test_literal_open_refuses_nearby_hosted_scopes(monkeypatch, key, value):
    for name, expected in {**ROUTE, "RUNNER_OS": "Windows", "GITHUB_SHA": "a" * 40}.items():
        monkeypatch.setenv(name, expected)
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="isolated GitHub-hosted|exact public hosted"):
        require_literal_runner("a" * 40)


def test_literal_open_cannot_select_a_reference_or_fallback_peer():
    assert candidate_reference_frameworks("NCD-043", TOOLS, ("primary",), ("wpf",), CELL, None) == ()
    for profiles, references in ((("fallback",), None), (("primary",), ("wpf",))):
        with pytest.raises(ValueError):
            candidate_reference_frameworks("NCD-043", TOOLS, profiles, ("wpf",), CELL, references)


@pytest.mark.skipif(os.name != "nt", reason="exercises native Windows file sharing")
def test_live_literal_lease_allows_ordinary_readers_and_retires_its_input(tmp_path):
    target = tmp_path / "owned" / "test.txt"
    marker = b"independent Open fixture bytes"
    lease = literal_open.LiteralOpenLease(target)
    receipt = {"parentBefore": None}
    try:
        lease.provision(marker, receipt)
        assert target.read_bytes() == marker
        assert list(target.parent.iterdir()) == [target]
    finally:
        lease.retire(literal_open.path_status, receipt)
    require_cleanup(receipt, {"fileIdentity": receipt["fileIdentity"]})
    assert not target.parent.exists()


@pytest.mark.skipif(os.name != "nt", reason="exercises native Windows file sharing")
def test_retirement_refuses_unverified_object_identity(tmp_path):
    target = tmp_path / "owned" / "test.txt"
    marker = b"preserve this exact file"
    lease = literal_open.LiteralOpenLease(target)
    receipt = {"parentBefore": None}
    lease.provision(marker, receipt)
    receipt["fileIdentity"] = receipt["parentIdentity"]
    lease.retire(literal_open.path_status, receipt)
    assert target.read_bytes() == marker
    assert "different identity" in receipt["readbackError"]
    assert "file" not in receipt["closeOrder"]


def test_open_retires_only_its_own_input_and_parent():
    previous = {"volume": 1, "fileId": 52, "attributes": 16}
    file = "12345678:0123456789abcdef"
    created = {"parentIdentity": "12345678:0123456789abcdee", "fileIdentity": file,
               "parentBefore": None, "parentAfter": None, "fileAfter": None, "closeOrder": ["file", "parent"]}
    require_cleanup(created, {"fileIdentity": file})
    for changes in ({"fileIdentity": "12345678:0123456789abcdec"}, {"parentIdentity": None},
                    {"parentBefore": previous}, {"fileAfter": {"fileId": 67}}, {"parentAfter": previous},
                    {"closeOrder": ["parent", "file"]}, {"readbackError": "foreign parent"}):
        with pytest.raises(ValueError, match="retire only its own"):
            require_cleanup({**created, **changes}, {"fileIdentity": file})


@pytest.fixture
def local_capture(monkeypatch, tmp_path):
    monkeypatch.setattr(literal_open, "require_literal_runner", lambda _sha: ROUTE)
    for name, value in {**ROUTE, "RUNNER_OS": "Windows", "GITHUB_SHA": "a" * 40,
                        "RUNNER_TEMP": str(tmp_path), "GITHUB_RUN_ID": "41", "GITHUB_RUN_ATTEMPT": "2"}.items():
        monkeypatch.setenv(name, value)
    root = tmp_path / "native-replacement-41-2"
    output = root / "output"
    output.mkdir(parents=True)
    paths = tuple(root / name for name in ("fixture.dll", "host.exe", "bridge.exe", "debugger.exe", "runtime.exe"))
    for path in paths:
        path.touch()
    target = tmp_path / "data" / "test.txt"
    monkeypatch.setattr(literal_open, "LITERAL_PATH", str(target))
    monkeypatch.setattr(literal_open, "path_status", lambda path: {"attributes": 16} if path.exists() else None)
    return target, output, ("a" * 40, paths, root / "workspace", output, {})


@pytest.mark.parametrize("attributes", [0x10, 0x410])
def test_preexisting_parent_is_untouched_without_launch(local_capture, monkeypatch, attributes):
    target, output, args = local_capture
    target.parent.mkdir()
    sentinel = target.parent / "existing.txt"
    sentinel.write_bytes(b"keep this")
    original = target.parent.stat()

    async def unexpected_launch(*args, **kwargs):
        pytest.fail("started an MCP peer despite the preexisting parent")

    def inspect_parent(path):
        assert path == target.parent and path.is_dir()
        return {"attributes": attributes}

    monkeypatch.setattr(literal_open, "path_status", inspect_parent)
    monkeypatch.setattr(literal_open, "capture_side", unexpected_launch)
    with pytest.raises(ValueError, match="refuses a preexisting parent"):
        asyncio.run(literal_open.capture_open(*args))
    assert list(target.parent.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"keep this"
    assert target.parent.stat().st_mtime_ns == original.st_mtime_ns
    assert not (output / "literal-open-cleanup.json").exists()


@pytest.mark.parametrize("parent_removed", [True, False])
@pytest.mark.parametrize("failure_type", [ValueError, literal_open.LiteralOpenRefusal, literal_open.LiteralOpenUnconfirmed])
@pytest.mark.parametrize("cleanup_write_fails", [False, True])
def test_failed_open_retains_post_retirement_readback(local_capture, monkeypatch, parent_removed, failure_type,
                                                      cleanup_write_fails):
    target, output, args = local_capture
    refusal = failure_type("No Open receiver acceptance")
    events = []
    file_identity = "12345678:0123456789abcdef"

    class Lease(literal_open.LiteralOpenLease):
        def __init__(self, path):
            self.path, self.root, self.parent, self.file = path, None, None, None

        def provision(self, marker, receipt):
            self.parent, self.file = "original-parent", "original-file"
            receipt.update(parentIdentity="12345678:0123456789abcdee", fileIdentity=file_identity)
            events.append(("provision", marker))

        def _retire_owned(self, _root, _path, handle, _identity, *, directory):
            events.append(handle)

    async def launched(_wire, tool, launch):
        assert tool == "start_debug"
        assert events == [("provision", f"ncd-043-literal-open:{launch['env'][NONCE]}".encode())]
        assert launch["env"][LEASE_IDENTITY] == file_identity
        return SimpleNamespace(error=None, body={"success": True})

    async def ready(*args, **kwargs):
        return {"pid": 21, "started": "1234", "windows": {"main": {"hwnd": "22"}}}

    async def refused(*args):
        raise refusal

    receiver = SimpleNamespace(is_running=lambda: False)

    async def capture(_side, _framework, paths, workspace, output, _proof, *, journey, after_stop, **_kwargs):
        wire = SimpleNamespace(next_id=1, frames=[], process=SimpleNamespace(
            returncode=None, stdin=SimpleNamespace(is_closing=lambda: False)))
        try:
            owned = await journey(wire, paths[0], workspace / "fixture", None, "wpf", "candidate")
            assert owned is receiver
            wire.frames.append({"direction": "received", "text": "stop_debug response"})
            await after_stop(wire, owned)
        finally:
            (output / "wpf-candidate-wire.json").write_text("[]", encoding="utf-8")
            events.append("peer retired")

    parent_readbacks = 0

    def inspect(path):
        nonlocal parent_readbacks
        if not events:
            assert path == target.parent
            return None
        if path == target:
            assert events[-2:] == ["peer retired", "original-file"]
            return None
        assert path == target.parent and events[-2:] == ["original-file", "original-parent"]
        parent_readbacks += 1
        return {"attributes": 0x410, "fileId": 72} if not parent_removed and parent_readbacks == 1 else None

    monkeypatch.setattr(literal_open, "path_status", inspect)
    monkeypatch.setattr(literal_open, "LiteralOpenLease", Lease)
    monkeypatch.setattr(literal_open, "capture_side", capture)
    monkeypatch.setattr(literal_open, "call", launched)
    monkeypatch.setattr(literal_open, "wait_for_phase", ready)
    monkeypatch.setattr(literal_open, "open_from_prompt", refused)
    monkeypatch.setattr(literal_open.psutil, "Process", lambda pid: receiver if pid == 21 else pytest.fail("wrong receiver"))
    receipt = output / "literal-open-cleanup.json"
    if cleanup_write_fails:
        def fail_write(path, _receipt):
            assert path == receipt
            raise OSError("cleanup receipt is unwritable")

        monkeypatch.setattr(literal_open, "save", fail_write)
    with pytest.raises(ValueError) as raised:
        asyncio.run(literal_open.capture_open(*args))
    assert raised.value is refusal
    assert events[-3:] == ["peer retired", "original-file", "original-parent"]
    assert parent_readbacks == 1
    failure = literal_open.open_failure_artifact(raised.value)
    assert failure["error"] == f"{failure_type.__name__}: No Open receiver acceptance"
    if cleanup_write_fails:
        assert failure["details"] == {"cleanupReceiptWrite": "OSError: cleanup receipt is unwritable"}
        assert not receipt.exists()
        return
    assert "details" not in failure
    cleanup = json.loads(receipt.read_text(encoding="utf-8"))
    assert cleanup["fileAfter"] is None and cleanup["closeOrder"] == ["file", "parent"]
    if parent_removed:
        require_cleanup(cleanup, {"fileIdentity": file_identity})
    else:
        assert cleanup["parentAfter"]["fileId"] == 72
        assert "parent still exists" in cleanup["readbackError"]
        with pytest.raises(ValueError, match="retire only its own"):
            require_cleanup(cleanup, {"fileIdentity": file_identity})
    assert cleanup["pid"] == 21
    assert cleanup["stopResponseFrameCount"] == (None if failure_type is ValueError else 1)
    assert (output / "wpf-candidate-wire.json").is_file()
    assert not (output / "literal-open-replay.json").exists()


def test_partial_lease_retires_original_parent_without_launch(local_capture, monkeypatch):
    target, output, args = local_capture
    closed = []

    class PartialLease(literal_open.LiteralOpenLease):
        def __init__(self, path):
            self.path, self.root, self.parent, self.file = path, None, None, None

        def provision(self, marker, receipt):
            self.parent = "original-parent"
            receipt["parentIdentity"] = "12345678:0123456789abcdee"
            raise OSError("exclusive child creation failed")

        def _retire_owned(self, _root, _path, handle, _identity, *, directory):
            closed.append(handle)

    def inspect(path):
        assert path == target.parent
        return None

    async def unexpected_launch(*args, **kwargs):
        pytest.fail("started the peer without a fully provisioned lease")

    monkeypatch.setattr(literal_open, "path_status", inspect)
    monkeypatch.setattr(literal_open, "LiteralOpenLease", PartialLease)
    monkeypatch.setattr(literal_open, "capture_side", unexpected_launch)
    with pytest.raises(OSError, match="exclusive child creation failed"):
        asyncio.run(literal_open.capture_open(*args))
    assert closed == ["original-parent"]
    cleanup = json.loads((output / "literal-open-cleanup.json").read_bytes())
    assert cleanup["closeOrder"] == ["parent"] and cleanup["parentAfter"] is None
    assert "fileAfter" not in cleanup and cleanup["pid"] is None


def test_process_retirement_keeps_the_journey_failure(monkeypatch, tmp_path):
    refusal = ValueError("Open submission unconfirmed")
    proof = {}

    class Peer:
        pid = 21
        returncode: int | None = None
        stdin = None

        async def communicate(self):
            raise RuntimeError("EOF failed")

        async def wait(self):
            return self.returncode

    class Owner:
        pid = 21

        def is_running(self):
            return peer.returncode is None

        def children(self, *, recursive):
            return []

        def exe(self):
            return "peer.exe"

        def create_time(self):
            return 123

        def ppid(self):
            return 1

        def kill(self):
            peer.returncode = 1

    peer = Peer()

    async def spawn(*args, **kwargs):
        return peer

    monkeypatch.setattr(runner.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(runner.psutil, "Process", lambda pid: Owner())
    monkeypatch.setattr(runner.psutil, "wait_procs", lambda processes, timeout: (processes, []))
    monkeypatch.setattr(runner, "_confirm_windows_wait", lambda remaining, _inventory: (remaining, []))

    async def capture():
        async with runner.managed(["peer.exe"], tmp_path, {}, None, proof):
            raise refusal

    with pytest.raises(ValueError) as raised:
        asyncio.run(capture())
    assert raised.value is refusal
    assert proof["journeyFailure"] == "ValueError: Open submission unconfirmed"
    assert proof["retirementFailure"] == "RuntimeError: EOF failed"
    assert proof["forced"] and proof["remaining_observed_processes"] == 0


def test_archived_open_binds_package_attempt_and_original_receiver(staged_open, tmp_path):
    frames, before, after, receiver = staged_open
    root = PureWindowsPath(r"D:\a\_temp\native-replacement-41-2")
    fixture_path = "ProviderAttachFixture/ProviderAttachFixture.dll"
    adapter_path = "stock/netcoredbg/netcoredbg.exe"
    native_host = root / "installed-read/candidate/NetCoreDbg.Mcp.Stateless.exe"
    bridge = native_host.parent / "bridge/FlaUIBridge.exe"
    runtime = root / "installed-read/fixture-runtime/dotnet.exe"
    debugger = root / adapter_path
    initial = json.loads(frames[0]["text"])
    launch = initial["params"]["arguments"]
    launch.update(program=str(root / fixture_path), cwd=str((root / fixture_path).parent), pre_build=False, stop_at_entry=False)
    launch["env"].update(ROUTE, NATIVE_DISCOVERY_FILE_DIALOGS="1", RUNNER_TEMP=str(root.parent), GITHUB_RUN_ID="41",
                         GITHUB_RUN_ATTEMPT="2", NATIVE_DISCOVERY_ORACLE_DIR=str(root / "installed-read/primary-wpf-candidate/fixture"))
    launch["env"][LEASE_IDENTITY] = before["observation"]["literalFileIdentity"]
    frames[0]["text"] = json.dumps(initial)
    witnesses = [{"label": "main", "observation": receiver},
                 {"label": "prompt-open:picker", "observation": {**before["observation"], "seq": 1}},
                 {**before, "label": "prompt-open:before"}, {**after, "label": "prompt-open:after"}]
    cleanup = {"pid": 21, "stopResponseFrameCount": len(frames), "parentBefore": None, "parentAfter": None, "fileAfter": None,
               "closeOrder": ["file", "parent"], "fileIdentity": launch["env"][LEASE_IDENTITY],
               "parentIdentity": "12345678:0123456789abcdee"}
    exit_ = {"exit_code": 0, "forced": False, "remaining_observed_processes": 0}
    processes = {"decoy": {**exit_, "pid": 22}, "peer": {**exit_, "pid": 11,
        "images": list(map(str, (native_host, bridge, runtime, debugger))), "inventory": [
            {"pid": 11, "parent": 1, "birth": 1, "imagePath": str(native_host)},
            {"pid": 13, "parent": 11, "birth": 1, "imagePath": str(debugger)},
            {"pid": 21, "parent": 13, "birth": 200, "imagePath": str(runtime)},
        ]}}
    package = BytesIO()
    with ZipFile(package, "w") as native:
        native.writestr("NetCoreDbg.Mcp.Stateless.exe", b"apphost")
        native.writestr("bridge/FlaUIBridge.exe", b"bridge")
    package_artifact = tmp_path / "package.zip"
    with ZipFile(package_artifact, "w") as uploaded:
        uploaded.writestr("netcoredbg-mcp-native-windows-x64.zip", package.getvalue())

    def digest(raw):
        return hashlib.sha256(raw).hexdigest()

    fixture_digest = digest(b"fixture")
    stamp = {"sourceSha": "a" * 40, "runId": 41, "attempt": 2, "jobId": 8, "packageSha256": digest(package.getvalue()),
             "hostSha256": digest(b"apphost"), "candidateBridgeSha256": digest(b"bridge"), "fixtureSha256": fixture_digest,
             "stockDebuggerSha256": digest(b"adapter"), "card": "NCD-043", "scope": CELL, "platform": "windows-x64",
             "requestedProfiles": ["primary"], "requestedReferenceFrameworks": [], "productStatus": "NOT_QUALIFIED"}
    setup = {"mcpServers": {"netcoredbg": {"command": str(native_host), "args": ["--legacy-compat", "--project-from-cwd"],
                                         "env": {"NETCOREDBG_PATH": str(debugger), "FLAUI_BRIDGE_PATH": str(bridge)}}}}
    replayed = {**replay_staged(frames, before, after, receiver), "receiverPid": 21, "stopRequestId": 8, "fixtureSha256": fixture_digest}
    diagnostic = tmp_path / "diagnostic.zip"

    def write_diagnostic():
        with ZipFile(diagnostic, "w") as uploaded:
            uploaded.writestr(fixture_path, b"fixture")
            uploaded.writestr(adapter_path, b"adapter")
            for name, member in {"identity": stamp, "wpf-candidate-wire": frames, "wpf-candidate-processes": processes,
                                 "wpf-candidate-setup": setup, "literal-open-cleanup": cleanup, "literal-open-replay": replayed}.items():
                uploaded.writestr(f"read-diagnostic/{name}.json", json.dumps(member))
            uploaded.writestr("read-diagnostic/wpf-candidate-fixture-witnesses.jsonl", "\n".join(map(json.dumps, witnesses)))

    def verify(**override):
        context = {"diagnostic_sha256": digest(diagnostic.read_bytes()), "package_archive_sha256": digest(package_artifact.read_bytes()),
                   "source_sha": "a" * 40, "run_id": 41, "attempt": 2, "job_id": 8}
        return replay_archives(diagnostic, package_artifact, **(context | override))

    write_diagnostic()
    assert verify() == replayed

    from . import native_protocol_qualification_desktop as desktop
    from .native_protocol_qualification_job import ROUTE as JOB_ROUTE

    formal_request = json.loads(frames[0]["text"])
    formal_env = formal_request["params"]["arguments"]["env"]
    formal_env.update(JOB_ROUTE, NCD043_PLATFORM="windows-x64",
                      GITHUB_SHA=stamp["sourceSha"], NCD043_JOB_ID="8")
    formal_frames = [{**frames[0], "text": json.dumps(formal_request)}, *frames[1:]]
    formal_stamp = {**stamp, "scope": "qualification"}
    original = {"program": launch["program"],
                "dllBase64": base64.b64encode(b"fixture").decode("ascii")}
    witness = {
        "samples": witnesses, "processes": processes, "cleanup": cleanup, "stamp": formal_stamp,
        "images": {"host": str(native_host), "bridge": str(bridge),
                   "debugger": str(debugger), "runtime": str(runtime)},
    }
    names, observe = desktop.observers("windows-x64")[f"debug-gui/{desktop.OPEN}"]
    captures = {
        desktop.wire_member(desktop.OPEN): {"frames": formal_frames},
        desktop.receiver_member(desktop.OPEN): witness,
        "raw/windows-receiver.json": original,
    }
    _, _, actual = observe(*(captures[name] for name in names))
    assert actual["receiver"]["fixtureSha256"] == fixture_digest
    formal_stamp["fixtureSha256"] = digest(b"substitute")
    with pytest.raises(ValueError, match="different installed cell"):
        observe(*(captures[name] for name in names))

    with pytest.raises(ValueError, match="GitHub digest"):
        verify(diagnostic_sha256="0" * 64)
    with pytest.raises(ValueError, match="different sources or attempts"):
        verify(attempt=1)
    launch["env"][LEASE_IDENTITY] = "12345678:0123456789abcdec"
    frames[0]["text"] = json.dumps(initial)
    write_diagnostic()
    with pytest.raises(ValueError, match="exact file provisioned before launch"):
        verify()
    launch["env"][LEASE_IDENTITY] = cleanup["fileIdentity"]
    frames[0]["text"] = json.dumps(initial)
    processes["peer"]["inventory"][-1]["parent"] = 11
    write_diagnostic()
    with pytest.raises(ValueError, match="stock adapter"):
        verify()
