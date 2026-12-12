import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from .native_smoke_media_pair import (
    DELTA,
    MARK,
    REDACTED,
    STOP,
    Capture,
    EvidenceError,
    MediaCase,
    MediaPeer,
    after_diagnostic_slot,
    assert_comparison,
    check_public_text,
    diagnostic_at,
    public_replies,
)

SCHEMA = "netcoredbg.runtime_smoke.correlation.v1"
IDENTITY = ("candidate-engine", "receiver-A")
CONFLICT = ("candidate-engine", "previous-receiver")
LABELS = ["play-action", "engine-state", "play-handler", "app-state"]


@pytest.mark.parametrize("error", [ValueError("invalid observer receipt"), TimeoutError("observer not responding")])
def test_publication_defect_is_local_but_transport_loss_aborts_capture(tmp_path, error):
    from .native_smoke_media_pair import Fixture

    capture = Capture(None, tmp_path, tmp_path)
    capture.case = "positive"

    async def finish():
        raise error

    async def observe():
        fixture = Fixture(capture, None, tmp_path, (3, 1.0), 4, {}, tmp_path, 2)
        await fixture.finish_publication(finish, {}, {})

    if isinstance(error, TimeoutError):
        with pytest.raises(TimeoutError, match="not responding"):
            asyncio.run(observe())
        assert not capture.gaps
    else:
        asyncio.run(observe())
        assert capture.gaps == ["positive/publication: ValueError"]
        assert json.loads((tmp_path / "positive-publication-error.json").read_text())["error"] == str(error)


@pytest.mark.parametrize("drift", [None, "receiver", "worker", "terminated"])
def test_worker_pair_is_read_inside_two_running_receiver_observations(tmp_path, drift):
    from unittest.mock import Mock

    from . import native_smoke_media_pair as observer

    source = tmp_path / "App.cs"
    source.write_text(observer.media.RENDEZVOUS_STATEMENT + "\n", encoding="utf-8")
    line = observer.media.rendezvous_line_for(source)
    observed = []
    phases = []

    class CaptureWindow(Capture):
        stopped = False

        async def call(self, tool, phase, **args):
            phases.append(phase)
            if tool == "add_breakpoint":
                self.stopped = True
                return {"line": line}
            if tool == observer.plans.STATE:
                return {"state": "stopped" if self.stopped else "running", "currentThreadId": 23}
            if tool == "get_call_stack":
                return {"frames": [{"name": observer.media.WORKER_FRAME_NAME, "id": 71,
                                    "line": line, "source": str(source)}]}
            if tool == "evaluate_expression":
                assert self.stopped and args["frame_id"] == 71
                observed.append("worker")
                return {"result": "|".join(CONFLICT if drift == "worker" else IDENTITY)}
            if tool == "remove_breakpoint":
                return {"success": True}
            if tool == "continue_execution":
                assert self.stopped and args["thread_id"] == 23
                self.stopped = False
                return {"state": "terminated" if drift == "terminated" else "running", "timed_out": True}
            raise AssertionError(tool)

    channel = CaptureWindow(Mock(), tmp_path, tmp_path)

    class Window(observer.Fixture):
        async def receipt(self, phase):
            phases.append(phase)
            assert not channel.stopped, "a suspended UI thread cannot answer an automation request"
            observed.append("receiver")
            return {"schema": SCHEMA, "media_engine_id": IDENTITY[0], "media_instance_id": IDENTITY[1],
                    "sequence": 2 if drift == "receiver" and len(observed) > 1 else 1, "state": "Playing"}

    window = Window(channel, Mock(), source, (5, 1.0), 42, {}, source, 1, seed=IDENTITY)
    if drift:
        with pytest.raises(EvidenceError, match="worker|receipt"):
            asyncio.run(window.rendezvous())
    else:
        asyncio.run(window.rendezvous())
    if drift == "terminated":
        assert observed == ["receiver", "worker"]
        return
    assert observed == ["receiver", "worker", "receiver"]
    assert phases.index("worker-before") < phases.index("worker-arm")
    assert phases.index("worker-resumed") < phases.index("worker-after")


def test_continue_consumes_the_long_reply_before_the_next_request(tmp_path):
    from unittest.mock import AsyncMock, Mock

    async def exchange():
        process = Mock()
        process.stdout = asyncio.StreamReader()
        process.stdin.drain = AsyncMock()
        peer = MediaPeer(process, tmp_path)
        peer.response_timeout = 0.01
        response = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"state": "running"}}).encode() + b"\n"
        asyncio.get_running_loop().call_later(0.04, process.stdout.feed_data, response)
        resumed = await peer.call_raw("continue_execution", {"thread_id": 23})
        assert resumed["response"]["result"]["state"] == "running"
        async with asyncio.timeout(1):
            with pytest.raises(TimeoutError):
                await peer.call_raw("get_debug_state", {})
        assert [json.loads(call.args[0])["params"]["name"] for call in process.stdin.write.call_args_list] == [
            "continue_execution", "get_debug_state"
        ]

    asyncio.run(exchange())


@pytest.mark.parametrize("reply", [None, {}, {"breakpoints": []}, {"other.cs": []},
                                   {"fixture.cs": [{"line": 12}]}, {"fixture.cs": [], "other.cs": []}])
def test_breakpoint_cleanup_requires_the_exact_empty_source(reply):
    from .native_smoke_media_pair import require_retired_trace

    require_retired_trace("fixture.cs", {"fixture.cs": []})
    with pytest.raises(EvidenceError, match="breakpoint"):
        require_retired_trace("fixture.cs", reply)


def test_retirement_requires_exact_original_history_before_explicit_clear():
    from .native_smoke_media_pair import require_trace_history

    hits = [{"tracepoint_id": "tp-1", "timestamp": 15}, {"tracepoint_id": "tp-2", "timestamp": 18}]
    history = {"entries": hits, "total": 2, "truncated": False}
    require_trace_history(history, hits)
    for edit in ({"entries": hits[::-1]}, {"entries": hits[:1]}, {"total": 3}, {"truncated": True}):
        with pytest.raises(EvidenceError):
            require_trace_history({**history, **edit}, hits)
    with pytest.raises(EvidenceError):
        require_trace_history(history, [])


def test_failed_handler_cannot_qualify_from_an_observed_correlation():
    case, body = emitted_comparison("positive")
    handler = body["cases"][0]["transitions"][0]["probes"]["after"][1]
    handler["status"] = "BLOCKED"
    with pytest.raises(EvidenceError, match="play-handler"):
        assert_comparison(body, case)


def test_debug_stop_retires_only_the_pinned_adapter_tree(tmp_path, monkeypatch):
    from .native_smoke_media_pair import MediaOwned

    server, console, adapter, window, child, helper = [(n, float(n)) for n in range(10, 16)]
    stock = tmp_path / "netcoredbg.exe"
    stock.write_bytes(b"stock")
    owned = MediaOwned(tmp_path / "host.exe", stock, tmp_path / "app.dll")
    owned.rows = {
        server: {"role": "server", "parent": owned.client, "executable": str(owned.executable)},
        console: {"role": "descendant", "parent": server, "executable": "conhost.exe"},
        adapter: {"role": "debugger", "parent": server, "executable": str(stock)},
        window: {"role": "debuggee", "parent": adapter, "executable": "dotnet.exe"},
        child: {"role": "descendant", "parent": window, "executable": "app-child.exe"},
        helper: {"role": "descendant", "parent": adapter, "executable": "conhost.exe"},
    }
    monkeypatch.setattr(owned, "live", lambda key: key)
    assert set(owned.debugger_resources(window)) == {adapter, window, child, helper}
    assert console in owned.rows
    owned.rows[window]["parent"] = (adapter[0], adapter[1] + 1)
    with pytest.raises(EvidenceError, match="adapter"):
        owned.debugger_resources(window)
    owned.rows[window]["parent"] = adapter
    owned.rows[(100, 20.0)] = dict(owned.rows[adapter])
    with pytest.raises(EvidenceError, match="adapter"):
        owned.debugger_resources(window)


def test_observation_defects_survive_a_later_success_without_hiding_cleanup_failure(tmp_path):
    capture = Capture(None, tmp_path, tmp_path)
    capture.case = "stale"
    with capture.proof("publication"):
        raise ValueError("private path")
    with capture.proof("trace"):
        raise EvidenceError("missing handler hit")
    capture.case = "fresh"
    with capture.proof("publication"):
        assert capture.active is None
    assert capture.gaps == ["stale/publication: ValueError", "stale/trace: missing handler hit"]
    assert "private path" in (tmp_path / "stale-publication-error.json").read_text()
    with pytest.raises(TimeoutError):
        with capture.proof("trace"):
            raise TimeoutError("transport")


def fixture_digests(identity):
    return dict(
        zip(
            ("media_engine_sha256", "media_instance_sha256"),
            [hashlib.sha256(value.encode()).hexdigest() for value in identity],
            strict=True,
        )
    )


def emitted_comparison(name):
    case = MediaCase(
        name, "run-19", 321, IDENTITY, 12, "session-3", CONFLICT if name == "conflict" else None
    )
    source_rows = []
    for label in LABELS:
        identity = CONFLICT if label == "app-state" and name == "conflict" else IDENTITY
        source = {
            "correlation_source": label,
            "status": "PASS",
            "correlation": {
                "schema": SCHEMA,
                "status": "OBSERVED",
                "media_identity": fixture_digests(identity),
                "provenance": {
                    "session_id": "session-3",
                    "debuggee": {"pid": 321, "generation": "original"},
                    "run": {
                        "id": "run-19",
                        "case_id": name,
                        "transition_id": "play",
                        "transition_index": 0,
                        "action": {"id": "play-action", "kind": "ui.invoke"},
                    },
                    "thread_id": 12,
                    "frame_id": 42,
                },
            },
        }
        source_rows.append(source)
    summary = {
        "schema": SCHEMA,
        "scope": "media_instance",
        "status": "PASS",
        "comparison": "SAME_MEDIA_INSTANCE",
        "identity": fixture_digests(IDENTITY),
        "sources": LABELS.copy(),
    }
    status = "PASS"
    if name in {"missing", "stale", "conflict"}:
        status = "BLOCKED"
        summary.update(status="BLOCKED", comparison="NOT_COMPARABLE", identity=None)
        if name == "missing":
            summary["sources"].append("absent-source")
            summary["missing_sources"] = ["absent-source"]
        elif name == "stale":
            summary["invalid_sources"] = ["app-state"]
            source_rows[-1]["correlation"].update(status="NOT_COMPARABLE", media_identity=None)
        else:
            summary["reason"] = "correlation tuples are unequal"
    elif name == "ordinary-fail":
        status = "FAIL"
        source_rows.append({"name": "ordinary-false", "status": "FAIL"})
    transition = {
        "id": "play",
        "status": status,
        "correlation": summary,
        "actions": source_rows[:1],
        "probes": {"after": source_rows[1:]},
    }
    return case, {
        "run_id": "run-19",
        "status": status,
        "cases": [{"id": name, "transitions": [transition]}],
        "correlations": [dict(summary, case_id=name, transition_id="play", transition_index=0)],
    }


@pytest.mark.parametrize("name", ["positive", "stale", "missing", "conflict", "ordinary-fail"])
def test_comparison_distinguishes_public_verdicts_from_missing_or_foreign_evidence(name):
    case, body = emitted_comparison(name)
    assert_comparison(body, case)
    probes = body["cases"][0]["transitions"][0]["probes"]["after"]
    probes[0]["correlation"]["provenance"]["run"]["id"] = "old-run"
    with pytest.raises(EvidenceError, match="foreign run"):
        assert_comparison(body, case)


def test_stale_diagnostic_does_not_explain_losing_the_second_handler_after_quick_evaluation():
    case, result = emitted_comparison("stale")
    transition = result["cases"][0]["transitions"][0]
    handler = next(row for row in transition["probes"]["after"] if row["correlation_source"] == "play-handler")
    handler.update(status="BLOCKED", value={"hit_count": 0, "logs": []})
    handler["correlation"].update(status="NOT_COMPARABLE", media_identity=None)
    with pytest.raises(EvidenceError, match="play-handler"):
        assert_comparison(result, case)


def test_agreement_needs_every_observation_and_the_independent_digest():
    case, body = emitted_comparison("positive")
    probes = body["cases"][0]["transitions"][0]["probes"]["after"]
    probes[0]["correlation"]["media_identity"] = fixture_digests(CONFLICT)
    with pytest.raises(EvidenceError, match="wrong identity"):
        assert_comparison(body, case)
    probes.pop(0)
    with pytest.raises(EvidenceError, match="missing, reordered or duplicate"):
        assert_comparison(body, case)


def test_redacted_transition_without_its_public_envelope_is_not_observed():
    case, body = emitted_comparison("positive")
    del body["cases"][0]["transitions"][0]["correlation"]
    with pytest.raises(EvidenceError, match="missing transition correlation envelope"):
        assert_comparison(body, case)


def smoke_frame(direction, message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


def test_public_replies_preserve_clean_originals_and_reject_missing_or_wrong_run():
    calls = {11: {"tool": DELTA, "phase": "live", "case": "held", "runId": "original"}}
    request = {
        "id": 11,
        "method": "tools/call",
        "params": {"name": DELTA, "arguments": {"cursor": {"run_id": "original"}}},
    }
    response = {
        "id": 11,
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "data": {
                                "run_id": "original",
                                "status": "PASS",
                                "media_identity": fixture_digests(IDENTITY),
                                "evidence_refs": {"redacted#1": "first", "redacted#2": "second"},
                            }
                        }
                    ),
                }
            ]
        },
    }
    pair = [smoke_frame("sent", request), smoke_frame("received", response)]
    [kept] = public_replies(pair, calls, set(IDENTITY))
    assert (
        kept["text"] == pair[1]["text"] and kept["runId"] == "original" and kept["phase"] == "live"
    )
    with pytest.raises(EvidenceError, match="missing expected"):
        public_replies(pair[:1], calls, set(IDENTITY))
    request["params"]["arguments"]["cursor"]["run_id"] = "replacement"
    with pytest.raises(EvidenceError, match="run binding"):
        public_replies([smoke_frame("sent", request), pair[1]], calls, set(IDENTITY))


@pytest.mark.parametrize(
    "payload",
    [
        '{"message":"failure mentions receiver-A"}',
        '{"label-candidate-engine":"stale"}',
        r'{"message":"receiver\u002dA"}',
        r'{"content":[{"text":"{\"receiver\\u002dA\":\"trace\"}"}]}',
        r'{"content":[{"text":"{\"media\\u005finstance_id\": null}"}]}',
        r'{"message":"escaped composite: \"candidate\\u002dengine|receiver\\u002dA\""}',
        '{"evidence_refs":{"redacted":"first","redacted":"second"}}',
        r'{"content":[{"text":"{\"redacted\":1,\"redacted\":2}"}]}',
    ],
)
def test_public_wire_refuses_literal_escaped_raw_fields_and_ambiguous_keys(payload):
    with pytest.raises(EvidenceError):
        check_public_text(payload, set(IDENTITY))


def test_public_wire_scans_earlier_rows_against_the_later_conflicting_identity():
    early = '{"content":[{"text":"diagnostics before comparison: previous-receiver"}]}'
    check_public_text(early, set(IDENTITY))
    with pytest.raises(EvidenceError, match="raw identity"):
        check_public_text(early, {*IDENTITY, CONFLICT[1]})


def test_selected_live_and_stopped_wire_never_echo_later_identity(tmp_path):
    host = (
        Path(__file__).resolve().parents[1]
        / "host"
        / "NetCoreDbg.Mcp.Stateless"
        / "bin"
        / "Debug"
        / "net8.0"
        / ("NetCoreDbg.Mcp.Stateless.exe" if os.name == "nt" else "NetCoreDbg.Mcp.Stateless")
    )
    if not host.is_file():
        pytest.skip("requires a built Debug native host")

    identity = f"receiver-{uuid4().hex}"
    early_name = f"early-{identity}"
    case_id = f"cleanup-{identity}"
    early, selected, pending = (tmp_path / f"{name}.json" for name in ("early", "selected", "held"))
    payload = {
        "schema": "netcoredbg.runtime_smoke.diagnostics.v1",
        "app": {"name": f"fixture-{identity}"},
        "status": "PASS",
        "observations": [],
    }

    def diagnostic(name, path, source=None):
        probe = {
            **payload,
            "kind": "app_diagnostics",
            "phase": "after",
            "name": name,
            "redaction": {"omit_fields": []},
            "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32768},
            "wait_json": {"path": str(path), "timeout_ms": 8000, "poll_interval_ms": 25},
        }
        if source is not None:
            probe["correlation_source"] = source
        return probe

    plan = {
        "schema": "netcoredbg.runtime_smoke.v2",
        "name": f"headless {identity}",
        "cases": [
            {
                "id": case_id,
                "cleanup": [{"kind": "process.registry.assert_empty"}],
                "transitions": [
                    {
                        "id": "before-source",
                        "action": {"kind": "wait", "idle_ms": 600},
                        "settle": {"idle_ms": 0},
                        "probes": [diagnostic(early_name, early)],
                    },
                    {
                        "id": "learn-then-hold",
                        "action": {"kind": "noop"},
                        "settle": {"idle_ms": 0},
                        "correlation": {
                            "scope": "media_instance", "required_sources": ["original"]
                        },
                        "probes": [
                            diagnostic("selected", selected, "original"),
                            diagnostic("held", pending),
                        ],
                    },
                ],
            }
        ],
    }

    async def exercise():
        process = await asyncio.create_subprocess_exec(
            str(host),
            "--legacy-compat",
            "--project",
            str(tmp_path),
            cwd=tmp_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        capture = Capture(MediaPeer(process, tmp_path), tmp_path, tmp_path)
        try:
            await capture.peer.initialize()
            capture.case = "headless-redaction"
            args, source = await capture.validate(plan)
            run = await capture.start(args, source)
            cursor = (await capture.read(MARK, run, "live", agent_mode=True))["cursor"]
            assert cursor["sources"]["app_diagnostics"]["entry_count"] == 0
            foreign = {"generation": 1, "session_id": identity}
            fake_sources = {
                "debug_output": {"session": foreign, "after_sequence": 0, "trimmed_before": 0},
                "trace_source": {
                    "session": foreign, "after_sequence": 0, "tracepoint_id": identity
                },
            }
            stale = await capture.read(
                DELTA, run, "forged-source-cursors", cursor=dict(cursor, sources=fake_sources)
            )
            stale_pages = stale["source_deltas"]
            assert set(stale_pages) == {"debug_output", "trace_source"}
            assert all(
                page["stale_cursor"] and not page["entries"] for page in stale_pages.values()
            )

            unread = []

            async def through(predicate):
                nonlocal cursor
                async with asyncio.timeout(5):
                    while True:
                        while unread:
                            row = unread.pop(0)
                            if predicate(row):
                                return row
                        delta = await capture.read(DELTA, run, "live", cursor=cursor, event_limit=8)
                        cursor = delta["cursor"]
                        diagnostics = delta["source_deltas"]["app_diagnostics"]
                        assert delta["final"] is False and diagnostics["stale_cursor"] is False
                        unread.extend(diagnostics["entries"])
                        if not unread:
                            await asyncio.sleep(0.025)

            first = await through(lambda row: row["status"] == "RUNNING")
            early.write_text(json.dumps(payload), encoding="utf-8")
            await through(lambda row: row["transition_index"] == 1 and row["status"] == "RUNNING")
            correlation = {
                "schema": SCHEMA, "media_engine_id": "fixture-engine", "media_instance_id": identity
            }
            selected.write_text(
                json.dumps(dict(payload, correlation=correlation)), encoding="utf-8"
            )
            completed = await through(
                lambda row: row["transition_index"] == 1 and row["status"] == "PASS"
            )
            await through(lambda row: row["transition_index"] == 1 and row["status"] == "RUNNING")
            stopped = await capture.read(STOP, run, "stop")
            assert stopped == await capture.read(STOP, run, "stop-repeat")
            assert stopped == await capture.final(run, stopped=True)
            assert stopped["cleanup"]["status"] == "PASS"
            leaks = {
                name
                for name, result in (
                    ("early diagnostic", first),
                    ("stopped cleanup", stopped),
                    ("foreign cursor", stale),
                )
                if identity in json.dumps(result)
            }
            assert not leaks
            assert stopped["cleanup"]["attempted"] == [
                f"case:cleanup-{REDACTED}:process.registry.assert_empty"
            ]
            public_replies(capture.peer.frames, capture.calls, {identity, "fixture-engine"})
            early_slot = after_diagnostic_slot(plan, case_id, "before-source", early_name)
            selected_slot = after_diagnostic_slot(plan, case_id, "learn-then-hold", "selected")
            assert diagnostic_at(first, early_slot, "RUNNING")
            assert diagnostic_at(completed, selected_slot, "PASS")
        finally:
            assert process.stdin is not None
            process.stdin.close()
            try:
                async with asyncio.timeout(5):
                    await process.wait()
            except TimeoutError:
                process.kill()
                await process.wait()

    asyncio.run(exercise())
