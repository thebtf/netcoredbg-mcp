"""Offline wire evidence checks. These tests never open a transport or start a product."""
import asyncio
import copy
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests import native_protocol_negotiation as negotiation
from tests.native_protocol_negotiation import META, MODERN, capture, summary


def wire_frame(direction, number, **kv):
    msg = {"jsonrpc": "2.0", "id": number, **kv}
    return {"direction": direction, "text": json.dumps(msg) + "\n"}


def exchange(number, method, params, **outcome):
    return [wire_frame("sent", number, method=method, params=params), wire_frame("received", number, **outcome)]


def discovery(**outcome):
    return exchange(1, "server/discover", {"_meta": META}, **outcome)


def challenge(roots):
    frames = discovery(result={"resultType": "complete", "supportedVersions": [MODERN], "capabilities": {"tools": {}}})
    for seq, (root, line) in enumerate(roots):
        key = f"request-{seq}"
        context = {"name": "get_source_context", "arguments": {"file": "Marker.cs", "line": 1, "radius": 0},
                   "_meta": copy.deepcopy(META)}
        frames += exchange(len(frames) + 1, "tools/call", context,
                           result={"resultType": "input_required", "inputRequests": {key: {"method": "roots/list"}}})
        envelope = {"data": {"project_root": str(root), "lines": [{"line": 1, "text": line}]}}
        frames += exchange(len(frames) + 1, "tools/call", {**context, "inputResponses": {key: {"roots": [{"uri": root.as_uri()}]}}},
                           result={"resultType": "complete", "structuredContent": envelope,
                                   "content": [{"type": "text", "text": json.dumps(envelope)}]})
    return frames


def change(frames, idx, apply):
    msg = json.loads(frames[idx]["text"])
    apply(msg)
    frames[idx]["text"] = json.dumps(msg) + "\n"


def test_only_actual_returned_lines_confirm_both_roots(tmp_path):
    roots = [(tmp_path / "one", "class First {}"), (tmp_path / "two", "class Second {}")]
    frames = challenge(roots)
    assert summary(frames, roots)["observed"] == [True, True]
    def stale(msg):
        body = msg["result"]["structuredContent"]
        body["data"]["project_root"] = str(roots[0][0])
        msg["result"]["content"][0]["text"] = json.dumps(body)
    change(frames, -1, stale)
    result = summary(frames, roots)
    assert (result["outcome"], result["observed"]) == ("root_result_differs", [True, False])


@pytest.mark.parametrize(("idx", "apply", "reason"), [
    (-1, lambda m: m.update(id=True), "not correlated"),
    (2, lambda m: m["params"].pop("_meta"), "wrong initial context"),
    (4, lambda m: m["params"].update(inputResponses={"not-requested": {"roots": []}}), "supplied root"),
    (5, lambda m: m["result"]["content"][0].update(text='{"data": {}}'), "disagree"),
])
def test_altered_frames_cannot_confirm_the_exchange(tmp_path, idx, apply, reason):
    roots = [(tmp_path / "one", "first"), (tmp_path / "two", "second")]
    frames = challenge(roots)
    change(frames, idx, apply)
    with pytest.raises(ValueError, match=reason):
        summary(frames, roots)


def test_discovery_error_does_not_imply_observed_modern_support():
    failure = {"code": -32601, "message": "Method not found"}
    assert summary(discovery(error=failure), []) == {"outcome": "discovery_error", "error": failure}
    old = summary(discovery(result={"supportedVersions": ["2025-11-25"], "capabilities": {}}), [])
    assert old["outcome"] == "not_advertised"


@pytest.mark.parametrize(("reused", "timing"), [(False, "early"), (False, "late"), (False, "silent"), (True, "early")])
def test_legacy_recovery_uses_a_new_callback_and_observes_eof_boundary(tmp_path, reused, timing):
    from types import SimpleNamespace
    from tests.native_protocol_negotiation import PROTOCOL, legacy
    from tests.native_protocol_subscriptions import NotificationWire

    class Sink:
        def write(self, _):
            pass

        async def drain(self):
            pass

    async def observe():
        stdout = asyncio.StreamReader()
        body = {"data": {"project_root": str(tmp_path), "lines": [{"text": "expected source"}]}}
        received = [
            (1, {"result": {"protocolVersion": PROTOCOL}}), (31, {"method": "roots/list"}),
            (31 if reused else 32, {"method": "roots/list"}),
            (3, {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}}),
            (33, {"method": "roots/list"}), (4, {"error": {"code": 0, "message": "No roots"}}),
            (34, {"method": "roots/list"}),
        ]
        if timing != "silent":
            received.insert(2 if timing == "early" else 5, (2, {"error": {"code": 0, "message": "Request cancelled"}}))
        for seq, fields in received:
            stdout.feed_data(wire_frame("received", seq, **fields)["text"].encode())
        stdout.feed_eof()
        wire = NotificationWire(SimpleNamespace(stdin=Sink(), stdout=stdout))
        result = await legacy(wire, [(tmp_path, "expected source")])
        assert wire.frames is not None
        sent = [json.loads(r["text"]) for r in wire.frames if r["direction"] == "sent"]
        assert [r["params"]["requestId"] for r in sent if r.get("method") == "notifications/cancelled"] == [2]
        assert [r["result"] for r in sent if r.get("id") == 33] == [{"roots": []}]
        assert not any(r.get("id") == 34 for r in sent)
        return result

    if reused:
        with pytest.raises(ValueError, match="stale"):
            asyncio.run(observe())
    else:
        result = asyncio.run(observe())
        assert result["matchedReleasedCancellation"] == (timing != "silent")
        assert result["reads"][0]["recovered"]
        assert result["unansweredOnClose"] == {"clientRequest": 5, "rootsRequest": 34}


def roots_fallback_frames(root):
    from tests.native_protocol_negotiation import LEGACY_ROOTS_INIT, PROTOCOL, ROOT_FALLBACK_CASES, fallback_lookup

    frames = exchange(1, "initialize", LEGACY_ROOTS_INIT, result={"protocolVersion": PROTOCOL})
    frames.append({"direction": "sent", "text": '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'})
    for number, (case, file, line) in enumerate(ROOT_FALLBACK_CASES, 2):
        callback = f"roots-{number}"
        frames += [wire_frame("sent", number, method="tools/call", params=fallback_lookup(file)),
                   wire_frame("received", callback, method="roots/list")]
        if case == "empty":
            frames.append(wire_frame("sent", callback, result={"roots": []}))
        body = {"data": {"project_root": str(root), "lines": [{"text": line}]}}
        frames.append(wire_frame("received", number, result={"isError": False,
                      "content": [{"type": "text", "text": json.dumps(body)}]}))
    return frames


def test_fallback_requires_real_source_from_the_startup_cwd(tmp_path):
    from tests.native_protocol_negotiation import roots_fallback_summary

    frames = roots_fallback_frames(tmp_path)
    assert all(row["observedStartupCwd"] for row in roots_fallback_summary(frames, tmp_path).values())
    def move_result(reply):
        block = reply["result"]["content"][0]
        body = json.loads(block["text"])
        body["data"]["project_root"] = str(tmp_path / "different-project")
        block["text"] = json.dumps(body)
    change(frames, -1, move_result)
    observed = roots_fallback_summary(frames, tmp_path)
    assert observed["empty"]["observedStartupCwd"] and not observed["silent"]["observedStartupCwd"]


def test_fallback_rejects_an_empty_result_sent_to_a_stale_callback(tmp_path):
    from tests.native_protocol_negotiation import roots_fallback_summary

    frames = roots_fallback_frames(tmp_path)
    change(frames, 5, lambda row: row.update(id="old-roots"))
    with pytest.raises(ValueError, match="exact callback"):
        roots_fallback_summary(frames, tmp_path)


def test_fallback_refuses_to_call_a_replied_callback_silent(tmp_path):
    from tests.native_protocol_negotiation import roots_fallback_summary

    frames = roots_fallback_frames(tmp_path)
    frames.insert(-1, wire_frame("sent", "roots-3", result={"roots": []}))
    with pytest.raises(ValueError, match="correlated root fallback frames"):
        roots_fallback_summary(frames, tmp_path)


def test_encoding_uses_the_wire_channel_not_an_application_error_key():
    from tests.native_protocol_encoding import outcome
    req = {"id": 10, "jsonrpc": "2.0", "method": "tools/call", "params": {"name": "get_source_context"}}
    def see(**reply):
        return outcome({"request": req, "response": {"id": 10, "jsonrpc": "2.0", **reply}})
    body = {"state": "idle", "error": "missing file"}
    content = [{"type": "text", "text": json.dumps(body)}]
    typed = see(result={"content": content, "structuredContent": body, "isError": False})
    assert typed["channel"] == "tool-result" and typed["decoded"] == body
    assert see(result={"content": [{"type": "text", "text": "No such tool"}], "isError": True})["channel"] == "tool-error"
    assert see(error={"code": -32601, "message": "unknown method"})["channel"] == "protocol-error"
    with pytest.raises(ValueError, match="differs from text"):
        see(result={"content": content, "structuredContent": None, "isError": False})


@pytest.mark.parametrize("modern", [False, True])
def test_bad_prompt_requests_keep_their_dialect_error_shape(modern):
    from tests.native_protocol_encoding import META, invalid_prompt_error

    params = {'name': 'investigate', 'arguments': {'symptom': 5}}
    if modern:
        params['_meta'] = META
    error = {'code': -32602, 'message': 'Invalid request parameters'}
    expected = error if modern else {**error, 'data': ''}

    def observe(data):
        call = {'request': {'id': 10, 'method': 'prompts/get', 'params': params},
                'response': {'jsonrpc': '2.0', 'id': 10, 'error': data}}
        return invalid_prompt_error(call, modern)

    assert observe(expected) == expected
    with pytest.raises(ValueError, match="malformed prompt refusal differs"):
        observe({**error, 'data': ''} if modern else error)


def test_prompt_container_refusal_cannot_be_proved_with_a_value_refusal():
    from tests.native_protocol_encoding import PROMPT_CONTAINER_PROBE, invalid_prompt_error

    call = {
        'request': {'id': 10, 'method': 'prompts/get', 'params': {'name': 'investigate', 'arguments': {'symptom': 5}}},
        'response': {'jsonrpc': '2.0', 'id': 10,
                     'error': {'code': -32602, 'message': 'Invalid request parameters', 'data': ''}},
    }
    with pytest.raises(ValueError, match='different request'):
        invalid_prompt_error(call, False, PROMPT_CONTAINER_PROBE)


def test_list_replay_follows_the_returned_cursor_and_preserves_absent_hints():
    from tests.native_protocol_encoding import listed_annotations
    frames = exchange(1, 'tools/list', {}, result={'tools': [{'name': 'read', 'annotations': {'readOnlyHint': True}}], 'nextCursor': 'opaque'})
    frames += exchange(2, 'tools/list', {'cursor': 'opaque'}, result={'tools': [{'name': 'no-hints'}, {'name': 'empty', 'annotations': {}}]})
    def replay(rows):
        messages = {(row['direction'], json.loads(row['text'])['id']): json.loads(row['text']) for row in rows}
        return listed_annotations(messages, False)
    assert replay(frames) == {'read': {'readOnlyHint': True}, 'no-hints': None, 'empty': {}}
    with pytest.raises(ValueError, match='incomplete'):
        replay(frames[:2])
    change(frames, 2, lambda m: m['params'].update(cursor='stale'))
    with pytest.raises(ValueError, match='cursor'):
        replay(frames)


def test_effective_annotations_do_not_hide_safety_or_display_changes():
    from tests.native_protocol_encoding import effective_annotations as effective
    assert effective(None) == effective({'openWorldHint': True, 'destructiveHint': True,
                                        'readOnlyHint': False, 'idempotentHint': False})
    assert effective({'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True}) == effective({'readOnlyHint': True})
    for field, value in [('openWorldHint', False), ('destructiveHint', False), ('readOnlyHint', True),
                         ('idempotentHint', True), ('title', 'Client label')]:
        assert effective(None) != effective({field: value})


def test_state_change_check_refuses_to_recommend_repeating_evaluation_or_clearing_output_as_additive():
    from tests.native_protocol_encoding import state_change_differences
    descriptors = {'remove_breakpoint': {'openWorldHint': False, 'idempotentHint': True},
                   'get_output': {'openWorldHint': False, 'destructiveHint': False},
                   'quick_evaluate': {'idempotentHint': True}, 'evaluate_expression': {'readOnlyHint': True},
                   'continue_execution': {'openWorldHint': False}, 'step_into': {'openWorldHint': False},
                   'step_over': {'openWorldHint': False, 'idempotentHint': True}, 'step_out': None}
    bad = set(state_change_differences(descriptors))
    assert {'remove_breakpoint', 'continue_execution', 'step_into'}.isdisjoint(bad)
    assert {'get_output', 'quick_evaluate', 'evaluate_expression', 'remove_function_breakpoint',
            'step_over', 'step_out', 'instrumentation_group_create'} <= bad
    descriptors['instrumentation_group_create'] = {'openWorldHint': False}
    assert 'instrumentation_group_create' not in state_change_differences(descriptors)


def test_breakpoint_configuration_is_bounded_but_not_promised_repeatable():
    from tests.native_protocol_encoding import state_change_differences

    names = {'add_breakpoint', 'add_function_breakpoint', 'add_tracepoint'}
    for bad_hint in (None, {'openWorldHint': False, 'idempotentHint': True}):
        assert names <= set(state_change_differences(dict.fromkeys(names, bad_hint)))
    assert names.isdisjoint(state_change_differences(dict.fromkeys(names, {'openWorldHint': False})))


@pytest.mark.parametrize('change', (None, 'missing-screenshot-change', 'unexpected-open-world', 'unreviewed-tool'))
def test_effective_annotation_contract_retains_only_reviewed_tool_differences(change):
    from tests.native_protocol_encoding import annotation_findings

    reference = {
        'ui_take_screenshot': {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False},
        'add_breakpoint': {'idempotentHint': True, 'openWorldHint': False},
        'get_progress': {'readOnlyHint': True},
    }
    candidate = {**reference, 'ui_take_screenshot': {'readOnlyHint': False, 'openWorldHint': False},
                 'add_breakpoint': {'openWorldHint': False}}
    defect = None
    if change == 'missing-screenshot-change':
        defect = 'ui_take_screenshot'
        candidate[defect] = reference[defect]
    elif change == 'unexpected-open-world':
        defect = 'ui_take_screenshot'
        candidate[defect]['openWorldHint'] = True
    elif change == 'unreviewed-tool':
        defect = 'get_progress'
        candidate[defect] = {'readOnlyHint': False}

    findings = annotation_findings(reference, candidate)
    assert set(findings['annotationContractDifferences']) == ({defect} if defect else set())
    if not defect:
        assert findings['effectiveAnnotationDifferences'] == ['add_breakpoint', 'ui_take_screenshot']
        assert findings['annotationDifferences']['ui_take_screenshot'] == {
            'reference': reference['ui_take_screenshot'], 'candidate': candidate['ui_take_screenshot'],
        }


def test_workstation_cannot_start_negotiation(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    target = tmp_path / "never-created"
    with pytest.raises(ValueError, match="hosted project runner required"):
        asyncio.run(capture(tmp_path / "not-executed", [], target, {}, observe_family=lambda: None))
    assert not target.exists()


@pytest.mark.parametrize(("samples", "deadline"), [((1,), False), ((2, 1), False), ((2, 1), True), ((2,), True), ((2, None), False)])
def test_installed_negotiation_requires_a_drained_job_between_dialects(monkeypatch, tmp_path, samples, deadline):
    from tests import native_expression_family as family

    work = tmp_path.resolve()
    peer = work / "reference/env/Scripts/netcoredbg-mcp.exe"
    peer.parent.mkdir(parents=True)
    peer.touch()
    monkeypatch.setattr(negotiation, "hosted_work", lambda: ("windows-x64", work))
    monkeypatch.setattr(negotiation.psutil, "Process", lambda pid: SimpleNamespace(create_time=lambda: 123.0))
    ticks = iter((0.0, 0.0, 5.0 if deadline else 0.1, 5.1))
    monkeypatch.setattr(family, "monotonic", lambda: next(ticks), raising=False)
    reaped = set()
    opened = []
    refusal = {"code": -32602, "data": "", "message": "Invalid request parameters"}

    async def start(*args, **kwargs):
        pid = 40 + len(opened)
        opened.append(pid)
        stdout = asyncio.StreamReader()
        if pid == 40:
            stdout.feed_data(wire_frame("received", 1, error=refusal)["text"].encode())
        stdout.feed_eof()

        async def drain():
            pass

        async def wait():
            reaped.add(pid)
            return 0

        stdin = SimpleNamespace(write=lambda _: None, drain=drain, close=lambda: None)
        return SimpleNamespace(pid=pid, stdin=stdin, stdout=stdout, wait=wait)

    async def observe_legacy(wire, markers):
        return {"scope": "known-good control"}

    monkeypatch.setattr(negotiation.asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(negotiation, "legacy", observe_legacy)
    current = iter(samples)

    def observe():
        assert opened[-1] in reaped
        active = next(current, samples[-1])
        if active is None:
            raise OSError("kernel accounting interrupted")
        return {"kind": "private-self-job", "observerPid": 24, "activeProcesses": active, "totalProcesses": 5}

    records = asyncio.run(capture(peer, [], work / "reference-negotiation", {}, observe_family=observe))
    modern = records["modern"]
    assert modern["observation"] == {"outcome": "discovery_error", "error": refusal}
    negotiation.require_clean_pagination_eof(modern)
    if samples[0] == 2:
        assert modern["processFamilyBeforeDrain"]["activeProcesses"] == 2
    else:
        assert "processFamilyBeforeDrain" not in modern
    if samples[-1] != 1:
        assert list(records) == ["modern"] and opened == [40]
        if samples[-1] is None:
            assert "kernel accounting interrupted" in modern["ownershipError"]
            assert "processFamily" not in modern
        with pytest.raises(ValueError, match="original owned lifetime drained"):
            negotiation.require_owned_lifetime(modern, "reference", "windows-x64")
    else:
        assert list(records) == ["modern", "legacy"]
        negotiation.require_owned_lifetime(modern, "reference", "windows-x64",
                                           profile=negotiation.NEGOTIATION, dialect="modern")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows kernel job accounting")
def test_job_liveness_distinguishes_a_retained_process_handle_from_a_running_child():
    import ctypes
    from ctypes import wintypes as w
    from tests.native_expression_family import windows_job_liveness

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes, api.CreateJobObjectW.restype = (w.LPVOID, w.LPCWSTR), w.HANDLE
    api.AssignProcessToJobObject.argtypes, api.AssignProcessToJobObject.restype = (w.HANDLE, w.HANDLE), w.BOOL
    api.CloseHandle.argtypes, api.CloseHandle.restype = (w.HANDLE,), w.BOOL
    query = api.QueryInformationJobObject
    query.argtypes, query.restype = (w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID), w.BOOL
    job = api.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        cmd = os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe")
        with subprocess.Popen([cmd, "/d", "/q", "/c", "set /p reply="],
                              stdin=subprocess.PIPE, creationflags=subprocess.DETACHED_PROCESS) as child:
            if not api.AssignProcessToJobObject(job, child._handle):
                raise ctypes.WinError(ctypes.get_last_error())
            assert windows_job_liveness(job, query) == {
                "stable": True, "members": [{"pid": child.pid, "state": "running"}],
            }
            child.communicate(input=b"done\r\n", timeout=5)
            assert child.returncode == 0
            drained = windows_job_liveness(job, query)
            assert drained["stable"] and all(row["state"] == "exited" for row in drained["members"])
    finally:
        api.CloseHandle(job)


@pytest.mark.parametrize("outcome", ("clean", "late-child", "startup-error", "foreign-workspace"))
def test_hosted_worker_preserves_terminal_failure_but_not_transport_failure(monkeypatch, tmp_path, outcome):
    env = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
           "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp", "GITHUB_RUN_ID": "77",
           "GITHUB_RUN_ATTEMPT": "1", "RUNNER_OS": "Linux", "RUNNER_TEMP": str(tmp_path),
           "GH_TOKEN": "must-not-cross-the-boundary"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    work = tmp_path.resolve() / "ncd-043-content-linux-x64-77-1/work"
    peer = work / "install/NetCoreDbg.Mcp.Stateless"
    peer.parent.mkdir(parents=True)
    peer.touch()
    workspace = work / "run/candidate-roots-fallback"
    adapter = work / "not-provisioned-debugger"
    record = {"command": [str(peer), "--legacy-compat"], "startupCwd": str(workspace),
              "peerPid": 25, "peerBirth": 112.5, "frames": [], "exchanges": [], "forced": False,
              "afterClose": {"stdoutEof": True, "exitCode": 0, "bytes": 0}}
    if outcome == "foreign-workspace":
        record["startupCwd"] = str(work / "run/other")
    record["processFamily"] = {
        "kind": "child-subreaper", "observerPid": 24, "profile": negotiation.ROOTS_FALLBACK,
        "dialect": "legacy", "waitStatus": "child-live" if outcome == "late-child" else "ECHILD",
        "connectionSha256": negotiation.connection_digest(record),
    }

    def worker(command, *, env, **kwargs):
        assert command[2:] == ["-m", negotiation.MODULE, negotiation.ROOTS_FALLBACK, str(workspace),
                               str(peer), str(adapter), "--", "--legacy-compat"]
        assert "GH_TOKEN" not in env
        if outcome == "startup-error":
            raise subprocess.CalledProcessError(1, command)
        return SimpleNamespace(stdout=json.dumps({"legacy": record}).encode())

    monkeypatch.setattr(negotiation.subprocess, "run", worker)
    retained = []
    args = (negotiation.ROOTS_FALLBACK, peer, ["--legacy-compat"], workspace, adapter, retained.append)
    if outcome in ("startup-error", "foreign-workspace"):
        with pytest.raises(RuntimeError, match="Negotiation worker failed"):
            negotiation.capture_installed(*args)
        assert retained == []
    elif outcome == "late-child":
        with pytest.raises(ValueError, match="child-live"):
            negotiation.capture_installed(*args)
        assert retained == [{"legacy": record}]
    else:
        assert negotiation.capture_installed(*args) == {"legacy": record}
        assert retained == [{"legacy": record}]


@pytest.fixture(params=("windows-x64", "linux-x64"))
def qualification_route(request, monkeypatch, tmp_path):
    platform = request.param
    windows = platform == "windows-x64"
    source = subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=negotiation.TESTS.parent, text=True
    ).strip()
    common = {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp", "GITHUB_SHA": source,
        "GITHUB_RUN_ID": "77", "GITHUB_RUN_ATTEMPT": "2", "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Windows" if windows else "Linux", "RUNNER_ARCH": "X64",
        "ImageOS": "test-image", "ImageVersion": "test-version", "RUNNER_TEMP": str(tmp_path),
        "PROCESSOR_ARCHITECTURE": "AMD64" if windows else "x86_64",
        "GH_TOKEN": "must-not-cross-the-boundary",
    }
    event = tmp_path / "assembly-dispatch.json"
    event.write_text(json.dumps({"inputs": {
        "card": "NCD-047", "scope": "candidate-assembled", "mode": "qualification",
        "install_platform": "all", "read_profile": "both", "ui_batch": "all", "candidate_run": "",
    }}), encoding="utf-8")
    routes = {
        "NCD-047": {"GITHUB_JOB": "candidate-debugger"},
        "NCD-047-assembly": {
            "GITHUB_JOB": "candidate-debugger", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_EVENT_PATH": str(event), "GITHUB_REF": "refs/heads/task/NCD-047", "GITHUB_WORKFLOW_SHA": source,
            "CANDIDATE_SCOPE": "candidate-assembled", "CANDIDATE_MODE": "qualification", "CANDIDATE_RUN": "",
            "INSTALL_PLATFORM": platform,
        },
        "NCD-007": {
            "GITHUB_JOB": "debugger-qualification", "NCD007_CARD": "NCD-007",
            "NCD007_SCOPE": "qualification", "NCD007_MODE": "qualification",
            "NCD007_INSTALL_PLATFORM": "all", "NCD007_PLATFORM": platform, "NCD007_JOB_ID": "123",
        },
        "NCD-043": {
            "GITHUB_JOB": "mcp-qualification", "NCD043_CARD": "NCD-043",
            "NCD043_SCOPE": "qualification", "NCD043_PLATFORM": platform, "NCD043_JOB_ID": "456",
        },
    }
    marker_keys = set().union(*routes.values())

    def unexpected_launch(*_, **__):
        pytest.fail("invalid route reached a process boundary")

    monkeypatch.setattr(negotiation, "subprocess", SimpleNamespace(
        run=unexpected_launch, PIPE=subprocess.PIPE, SubprocessError=subprocess.SubprocessError
    ))
    monkeypatch.setattr(negotiation, "consumer_family", unexpected_launch)
    monkeypatch.setattr(negotiation.asyncio, "create_subprocess_exec", unexpected_launch)
    machine = "AMD64" if windows else "x86_64"
    monkeypatch.setattr(negotiation.pair.platform, "system", lambda: "Windows" if windows else "Linux")
    monkeypatch.setattr(negotiation.pair.platform, "machine", lambda: machine)
    monkeypatch.setattr(sys, "platform", "win32" if windows else "linux")

    def prepare(card, side):
        for key in marker_keys:
            monkeypatch.delenv(key, raising=False)
        env = common | routes[card]
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        assembled = card.startswith("NCD-047")
        root = f"install-77-{env['GITHUB_RUN_ATTEMPT']}" if assembled else {
            "NCD-007": f"ncd-007-qual-{platform}-77-2", "NCD-043": f"ncd-043-content-{platform}-77-2/work",
        }[card]
        work = tmp_path.resolve() / root
        if side == "candidate":
            folder = "installed" if assembled else "install"
            entry = folder + "/NetCoreDbg.Mcp.Stateless" + (".exe" if windows else "")
            arguments = ["--legacy-compat"]
        else:
            script = "Scripts/netcoredbg-mcp.exe" if windows else "bin/netcoredbg-mcp"
            entry = f"reference/env/{script}"
            arguments = []
        peer = work / entry
        adapter = work / "stock" / ("netcoredbg.exe" if windows else "netcoredbg")
        for path in (peer, adapter):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        return work, peer, arguments, adapter

    return prepare


@pytest.mark.parametrize("card", ("NCD-007", "NCD-043", "NCD-047", "NCD-047-assembly"))
@pytest.mark.parametrize("side", ("candidate", "reference"))
def test_qualification_route_reaches_peer_boundary(qualification_route, card, side, monkeypatch):
    work, peer, arguments, adapter = qualification_route(card, side)
    profile = negotiation.ROOTS_FALLBACK
    workspace = work / "run" / f"{side}-{profile}"
    launches = []

    class PeerBoundaryReachedError(Exception):
        pass

    async def no_launch(executable, *args, cwd, env, **_):
        launches.append((executable, args, cwd, env))
        raise PeerBoundaryReachedError

    def worker(command, *, env, **_):
        assert command[2:] == [
            "-m", negotiation.MODULE, profile, str(workspace), str(peer), str(adapter),
            "--", *arguments,
        ]
        assert "GH_TOKEN" not in env
        if card == "NCD-047-assembly":
            assert all(env[key] == os.environ[key] for key in (
                "GITHUB_EVENT_PATH", "GITHUB_REF", "GITHUB_WORKFLOW_SHA", "CANDIDATE_MODE", "CANDIDATE_RUN",
            ))
        assert env["PROCESSOR_ARCHITECTURE"] == os.environ["PROCESSOR_ARCHITECTURE"]
        with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", command[3:]):
            negotiation.main()

    monkeypatch.setattr(negotiation.asyncio, "create_subprocess_exec", no_launch)
    monkeypatch.setattr(negotiation, "consumer_family", lambda **_: nullcontext())
    peer_env = {"PATH": str(adapter.parent)}
    monkeypatch.setattr(negotiation.pair, "environment", lambda *_: peer_env)
    monkeypatch.setattr(negotiation, "subprocess", SimpleNamespace(
        run=worker, PIPE=subprocess.PIPE, SubprocessError=subprocess.SubprocessError,
        CREATE_NO_WINDOW=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ))
    with pytest.raises(PeerBoundaryReachedError):
        negotiation.capture_installed(profile, peer, arguments, workspace, adapter, pytest.fail)
    assert launches == [(str(peer), tuple(arguments), workspace, peer_env)]


@pytest.mark.parametrize(("key", "value"), (
    ("GITHUB_JOB", "mcp-qualification"), ("GITHUB_EVENT_NAME", "push"), ("NCD007_CARD", "NCD-043"),
    ("NCD007_SCOPE", "preflight"), ("NCD007_MODE", "diagnostic"),
    ("NCD007_INSTALL_PLATFORM", "linux-x64"),
    ("NCD007_PLATFORM", "other"), ("NCD007_JOB_ID", "0"), ("RUNNER_ARCH", "ARM64"),
    ("GITHUB_RUN_ID", "78"),
    ("GITHUB_RUN_ATTEMPT", "3"), ("GITHUB_SHA", "f" * 40), ("NCD043_CARD", "NCD-043"),
))
def test_qualification_route_refuses_conflicts(qualification_route, key, value, monkeypatch):
    work, peer, arguments, adapter = qualification_route("NCD-007", "candidate")
    monkeypatch.setenv(key, value)
    profile = negotiation.ROOTS_FALLBACK
    workspace = work / "run/candidate-roots-fallback"
    with pytest.raises(ValueError):
        negotiation.capture_installed(profile, peer, arguments, workspace, adapter, pytest.fail)
    with pytest.raises(ValueError):
        negotiation.observe_worker(profile, workspace, peer, adapter, arguments, None)
    assert not workspace.exists()


@pytest.mark.parametrize("card", ("NCD-007", "NCD-043"))
@pytest.mark.parametrize("defect", ("cross-card", "outside", "wrong-entry", "args"))
def test_qualification_route_refuses_foreign_entry(qualification_route, card, defect):
    other = "NCD-043" if card == "NCD-007" else "NCD-007"
    _, foreign, _, _ = qualification_route(other, "candidate")
    work, peer, arguments, adapter = qualification_route(card, "candidate")
    if defect == "cross-card":
        peer = foreign
    elif defect == "outside":
        peer = work.parent / peer.name
        peer.touch()
    elif defect == "wrong-entry":
        peer = peer.with_name("other-entry")
        peer.touch()
    else:
        arguments = []
    profile = negotiation.ROOTS_FALLBACK
    workspace = work / "run/candidate-roots-fallback"
    with pytest.raises(ValueError, match="installed MCP registration entries"):
        negotiation.capture_installed(profile, peer, arguments, workspace, adapter, pytest.fail)
    with pytest.raises(ValueError, match="installed MCP registration entries"):
        negotiation.observe_worker(profile, workspace, peer, adapter, arguments, None)
    assert not workspace.exists()
