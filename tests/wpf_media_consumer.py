"""Installed-wheel MCP proof for opt-in same-media-instance correlation.

This consumer runs against the built wheel's console entry point. It drives the
real ``run_runtime_smoke`` tool through the fixture's owned handler, stopped
``debug.evaluate``, armed ``debug.tracepoint`` and a fresh application
diagnostics file, then proves the negative controls stay NOT_COMPARABLE.

Only digests leave the server; this consumer asserts that no raw media identity
appears anywhere in a tool response.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

CORRELATION_SCHEMA = "netcoredbg.runtime_smoke.correlation.v1"
RECEIPT_SEQUENCE = 1
# Real owned-UI readiness deadlines. These bound a deterministic condition wait,
# they do not paper over a race: the condition is the fixture window and the
# media target existing in the live UIA tree.
BRIDGE_READINESS_TIMEOUT_SECONDS = 45.0
READINESS_POLL_SECONDS = 0.25
READINESS_CALL_TIMEOUT_SECONDS = 5.0
# A pause only counts once the debugger reports STOPPED and the stopped frame
# actually yields the identity expressions.
PAUSE_SETTLE_TIMEOUT_SECONDS = 20.0
PAUSE_POLL_SECONDS = 0.2
# The launched fixture publishes its own artifacts. This bounds the wait for the
# startup pair, it does not paper over a race.
APP_ARTIFACT_TIMEOUT_SECONDS = 60.0


def _environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"missing required environment variable: {name}")
    return value


async def _await_owned_ui_ready(session: ClientSession) -> dict[str, Any]:
    """Wait for the owned WPF window and its media button to exist in UIA.

    The fixture writes no readiness flag. The real condition is that the live
    UIA tree contains the fixture root and the media play button, which is
    exactly what the later action needs.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + BRIDGE_READINESS_TIMEOUT_SECONDS
    attempts = 0
    last: dict[str, Any] | None = None
    while True:
        attempts += 1
        try:
            tree = await asyncio.wait_for(
                _call(session, "ui_get_window_tree", {"max_depth": 8, "max_children": 200}),
                timeout=READINESS_CALL_TIMEOUT_SECONDS,
            )
        except (asyncio.TimeoutError, AssertionError) as exc:
            last = {"error": type(exc).__name__}
        else:
            data = tree.get("data") if isinstance(tree.get("data"), dict) else {}
            last = {"count": data.get("count")}
            if _tree_has_automation_id(data, "mainWindow") and _tree_has_automation_id(
                data, "mediaPlayPause"
            ):
                return {"attempts": attempts, "window_count": data.get("count")}
        if loop.time() >= deadline:
            raise AssertionError(
                f"owned WPF UI did not become ready within "
                f"{BRIDGE_READINESS_TIMEOUT_SECONDS}s: {json.dumps(last, sort_keys=True)}"
            )
        await asyncio.sleep(READINESS_POLL_SECONDS)


def _tree_has_automation_id(value: Any, automation_id: str) -> bool:
    if isinstance(value, dict):
        if value.get("automationId") == automation_id:
            return True
        return any(_tree_has_automation_id(child, automation_id) for child in value.values())
    if isinstance(value, list):
        return any(_tree_has_automation_id(child, automation_id) for child in value)
    return False


async def _await_stopped_state(session: ClientSession) -> dict[str, Any]:
    """Wait until the debugger reports STOPPED after a pause request.

    A bare pause returns immediately; the deterministic condition is the session
    state becoming ``stopped``. Evaluating before that is the race this avoids.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PAUSE_SETTLE_TIMEOUT_SECONDS
    attempts = 0
    last_state: Any = None
    while True:
        attempts += 1
        state_payload = _data(await _call(session, "get_debug_state", {}))
        last_state = state_payload.get("state")
        if last_state == "stopped":
            return {"attempts": attempts, "state": last_state}
        if loop.time() >= deadline:
            raise AssertionError(
                f"debuggee did not reach a stopped state within "
                f"{PAUSE_SETTLE_TIMEOUT_SECONDS}s; last state={last_state!r}"
            )
        await asyncio.sleep(PAUSE_POLL_SECONDS)


def _payload(result: CallToolResult) -> dict[str, Any]:
    if result.isError:
        raise AssertionError(f"tool call failed: {result.content}")
    content = result.content[0] if result.content else None
    if content is None or not hasattr(content, "text"):
        raise AssertionError(f"tool response has no text content: {result}")
    return json.loads(content.text)


def _data(payload: dict[str, Any]) -> dict[str, Any]:
    if "error" in payload:
        raise AssertionError(f"tool response error: {payload}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise AssertionError(f"tool response has no object data: {payload}")
    return data


async def _call(session: ClientSession, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return _payload(await session.call_tool(name, arguments))


async def _wait_for_path(path: Path, *, timeout_seconds: float) -> None:
    """Wait for an application-produced artifact to appear."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        if path.is_file() and path.stat().st_size > 0:
            return
        if loop.time() >= deadline:
            raise AssertionError(f"application did not produce {path} in time")
        await asyncio.sleep(0.1)


def _plan(
    *,
    diagnostics_path: Path,
    diagnostics_timeout_ms: int,
    tracepoint_file: Path,
    tracepoint_line: int,
    worker_thread: int,
    receipt_timeout_ms: int = 2000,
) -> dict[str, Any]:
    transition: dict[str, Any] = {
        "id": "play",
        "settle": {"idle_ms": 50},
        "correlation": {
            "scope": "media_instance",
            "required_sources": ["play-action", "engine-state", "play-handler", "app-state"],
        },
        "probes": [
            {
                "kind": "debug.evaluate",
                "name": "engine-state",
                "phase": "after",
                "expression": COMPOSITE_EXPRESSION,
                "thread_id": worker_thread,
                "frame_name": WORKER_FRAME_NAME,
                "correlation_source": "engine-state",
                "identity": {
                    # One pause window for both ids: the adapter forbids splicing
                    # a running target's identity from two quick_evaluate calls.
                    "composite_expression": COMPOSITE_EXPRESSION,
                    "separator": "|",
                    "engine_expression": ENGINE_EXPRESSION,
                    "instance_expression": INSTANCE_EXPRESSION,
                },
            },
            {
                "kind": "debug.tracepoint",
                "name": "play-handler",
                # "both" arms the tracepoint before the action and reads the
                # delivered log after it, so the hit is real rather than retroactive.
                "phase": "both",
                "file": str(tracepoint_file),
                "line": tracepoint_line,
                "expression": TRACEPOINT_EXPRESSION,
                "expected_hit_count": 1,
                "correlation_source": "play-handler",
                "identity": {
                    "separator": "|",
                    "engine_expression": ENGINE_EXPRESSION,
                    "instance_expression": INSTANCE_EXPRESSION,
                },
            },
            {
                "kind": "app_diagnostics",
                "name": "app-state",
                "phase": "after",
                "schema": "netcoredbg.runtime_smoke.diagnostics.v1",
                "app": {"name": "WpfSmokeApp"},
                "status": "PASS",
                "observations": [{"kind": "media.playback", "status": "PASS"}],
                "redaction": {"omit_fields": []},
                "limits": {
                    "max_text_length": 240,
                    "max_list_items": 8,
                    "max_json_bytes": 32768,
                },
                "correlation_source": "app-state",
                "wait_json": {
                    "path": str(diagnostics_path),
                    "timeout_ms": diagnostics_timeout_ms,
                    "poll_interval_ms": 25,
                },
            },
        ],
    }
    transition["action"] = {
        "id": "play-action",
        "kind": "ui.invoke",
        "selector": {"automation_id": "mediaPlayPause"},
        "correlation_source": "play-action",
        "receipt": {
            "selector": {"automation_id": "mediaReceipt"},
            "timeout_ms": receipt_timeout_ms,
            "poll_interval_ms": 25,
        },
    }
    return {
        "schema": "netcoredbg.runtime_smoke.v2",
        "name": "installed media correlation",
        "cases": [{"id": "media-playback", "transitions": [transition]}],
    }


# The fixture's source file name, resolved against the fixture root by the caller.
TRACEPOINT_FILE_NAME = "MainWindow.xaml.cs"
# The click handler body line that performs the media action. It is resolved from
# the fixture source so the armed tracepoint cannot drift onto the startup seed,
# which runs from the constructor rather than from a UI invocation.
TRACEPOINT_HANDLER = "private void MediaPlayPause_Click"
TRACEPOINT_STATEMENT = "PerformMediaAction();"
# The app-owned worker rendezvous: a line the debugger can stop on where the
# paused frame belongs to the fixture assembly, so identity resolves there.
RENDEZVOUS_STATEMENT = "_ = MainViewModel.MediaEngineId.Length;"
WORKER_FRAME_NAME = "WpfSmokeApp.MainWindow.MediaIdentityRendezvous()"
RENDEZVOUS_TIMEOUT_SECONDS = 45.0
RENDEZVOUS_POLL_SECONDS = 0.2
# Type-qualified static members resolve in any paused frame, unlike instance
# properties on an arbitrary frame's `this`.
VM = "WpfSmokeApp.MainViewModel"
ENGINE_EXPRESSION = f"{VM}.MediaEngineId"
INSTANCE_EXPRESSION = f"{VM}.MediaInstanceId"
# One composite expression: a single pause window yields both ids, exactly the
# adapter's composite contract. The separator never appears inside either id.
COMPOSITE_EXPRESSION = f"{VM}.MediaIdentityPair"
TRACEPOINT_EXPRESSION = COMPOSITE_EXPRESSION


def rendezvous_line_for(source: Path) -> int:
    """Resolve the unique app-owned worker line used as a debugger rendezvous."""
    lines = source.read_text(encoding="utf-8").splitlines()
    matches = [
        index for index, line in enumerate(lines, start=1) if line.strip() == RENDEZVOUS_STATEMENT
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected exactly one rendezvous statement, found {len(matches)}")
    return matches[0]


def tracepoint_line_for(source: Path) -> int:
    """Resolve the unique handler-body line that the tracepoint targets.

    Only a real UI invocation reaches ``MediaPlayPause_Click``, so this line
    proves the measured action entered the app handler. The startup seed calls
    the shared producer directly and never passes through it.
    """
    lines = source.read_text(encoding="utf-8").splitlines()
    start = next(index for index, line in enumerate(lines, start=1) if TRACEPOINT_HANDLER in line)
    end = next(
        index for index in range(start + 1, len(lines) + 1) if lines[index - 1].strip() == "}"
    )
    matches = [
        index for index in range(start + 1, end) if lines[index - 1].strip() == TRACEPOINT_STATEMENT
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"expected exactly one {TRACEPOINT_STATEMENT!r} in {TRACEPOINT_HANDLER}, "
            f"found {len(matches)}"
        )
    return matches[0]


def _server_environment() -> dict[str, str]:
    return {
        "FLAUI_BRIDGE_PATH": _environment("FLAUI_BRIDGE_PATH"),
        "NETCOREDBG_PATH": _environment("NETCOREDBG_PATH"),
    }


def _assert_no_raw_identity(payload: Any, tokens: list[str]) -> None:
    text = json.dumps(payload, sort_keys=True)
    for token in tokens:
        if token and token in text:
            raise AssertionError(f"raw media identity leaked into a tool response: {token}")


def _transition(result: dict[str, Any]) -> dict[str, Any]:
    return result["cases"][0]["transitions"][0]


async def _run_plan(session: ClientSession, plan: dict[str, Any]) -> dict[str, Any]:
    return _data(await _call(session, "run_runtime_smoke", {"plan": plan}))


async def _read_media_receipt(session: ClientSession) -> tuple[str, str, int]:
    """Read identity and sequence from the app's own handler receipt.

    This is the cheap independent expectation: the fixture writes its identity
    into the receipt control, so a read-only UIA text read needs no pause at all.
    The receipt content is application output, not a plan-supplied value.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + APP_ARTIFACT_TIMEOUT_SECONDS
    text = ""
    while True:
        payload = _data(
            await _call(
                session,
                "ui_text",
                {"action": "read", "automation_id": "mediaReceipt"},
            )
        )
        text = str(payload.get("text") or "")
        if text:
            break
        if loop.time() >= deadline:
            raise AssertionError(
                "the application never published a media receipt after its startup seed"
            )
        await asyncio.sleep(READINESS_POLL_SECONDS)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict):
        raise AssertionError(f"media receipt is not JSON: {text[:120]!r}")
    engine = parsed.get("media_engine_id")
    media = parsed.get("media_instance_id")
    sequence = parsed.get("sequence")
    if not engine or not media or type(sequence) is not int:
        raise AssertionError("media receipt lacks identity or an integer sequence")
    return str(engine), str(media), sequence


async def _await_stopped_thread(
    session: ClientSession,
    *,
    source: Path,
) -> dict[str, Any]:
    """Drive the app-owned worker rendezvous and return the stopped thread.

    The breakpoint is a real debugger stop in the fixture's own assembly, so the
    paused frame can resolve the media identity. The breakpoint is removed before
    the caller continues, so the worker loop is not re-trapped mid-plan.
    """
    loop = asyncio.get_running_loop()
    line = rendezvous_line_for(source)
    added = _data(
        await _call(
            session,
            "add_breakpoint",
            {"file": str(source), "line": line},
        )
    )
    evidence: dict[str, Any] = {
        "file": source.name,
        "line": line,
        "verified": added.get("verified"),
    }
    try:
        deadline = loop.time() + RENDEZVOUS_TIMEOUT_SECONDS
        attempts = 0
        while True:
            attempts += 1
            state = _data(await _call(session, "get_debug_state", {}))
            if state.get("state") == "stopped":
                evidence["attempts"] = attempts
                evidence["thread_id"] = state.get("currentThreadId")
                evidence["frame_id"] = state.get("currentFrameId")
                break
            if loop.time() >= deadline:
                raise AssertionError(
                    "the app-owned worker never reached its debugger rendezvous; "
                    f"last state={state.get('state')!r}"
                )
            await asyncio.sleep(RENDEZVOUS_POLL_SECONDS)
    finally:
        # Always disarm: the worker loops forever, so a live breakpoint would
        # stop it again during the measured plan.
        await _call(session, "remove_breakpoint", {"file": str(source), "line": line})
    if evidence["thread_id"] is None:
        raise AssertionError(f"rendezvous stopped without a current thread: {evidence}")
    return evidence


async def _prove_identity_resolves_at_rendezvous(
    session: ClientSession,
    *,
    expected: tuple[str, str],
) -> dict[str, Any]:
    """Prove the paused rendezvous frame can evaluate the composite identity."""
    stack = _data(await _call(session, "get_call_stack", {"levels": 32}))
    matches = [
        frame for frame in stack.get("frames", []) if frame.get("name") == WORKER_FRAME_NAME
    ]
    assert len(matches) == 1, "the worker stack does not have a unique rendezvous frame"
    top = matches[0]
    evaluated = _data(
        await _call(
            session,
            "evaluate_expression",
            {"expression": COMPOSITE_EXPRESSION, "frame_id": top["id"]},
        )
    )
    raw = str(_result_value(evaluated) or "")
    decoded = _decode_string_scalar(raw)
    engine, found, media = decoded.partition("|")
    assert found and (engine, media) == expected, (
        "the rendezvous frame did not report the identity in the application receipt"
    )
    return {
        "frame_name": top.get("name"),
        "frame_source": Path(str(top.get("source") or "")).name,
        "frame_line": top.get("line"),
        "identity_resolved": True,
    }


async def _await_running_state(session: ClientSession) -> dict[str, Any]:
    """Wait until the debugger reports RUNNING after a continue."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + RENDEZVOUS_TIMEOUT_SECONDS
    while True:
        state = _data(await _call(session, "get_debug_state", {}))
        if state.get("state") == "running":
            return state
        if loop.time() >= deadline:
            raise AssertionError(
                f"debuggee did not resume after the rendezvous; state={state.get('state')!r}"
            )
        await asyncio.sleep(RENDEZVOUS_POLL_SECONDS)


def _require_fixture_frame_identity(
    transition: dict[str, Any],
    evidence: dict[str, Any],
) -> None:
    """Fail with the observed frame when the running identity cannot resolve.

    A paused frame outside the fixture assembly cannot see ``WpfSmokeApp`` types,
    so the identity probe blocks. Report the frame instead of a bare comparison
    mismatch, because that distinction decides the design rather than the code.
    """
    probe = next(
        (
            item
            for item in transition.get("probes", {}).get("after", [])
            if item.get("name") == "engine-state"
        ),
        None,
    )
    if probe is None or probe.get("correlation", {}).get("status") == "OBSERVED":
        return
    provenance = probe.get("correlation", {}).get("provenance") or {}
    raise AssertionError(
        "the running identity probe could not read the app frame: "
        f"reason={probe.get('reason')!r} "
        f"probe_thread_id={provenance.get('thread_id')!r} "
        f"probe_frame_id={provenance.get('frame_id')!r} "
        f"worker_thread={evidence.get('worker_thread')!r} "
        f"rendezvous={evidence.get('rendezvous_identity')!r}"
    )


def _decode_string_scalar(value: str) -> str:
    """Decode one DAP string scalar, which may arrive JSON-quoted."""
    text = value
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            return text
        if isinstance(decoded, str):
            return decoded
    return text


def _result_value(payload: dict[str, Any]) -> Any:
    nested = payload.get("data")
    if isinstance(nested, dict):
        for key in ("result", "value"):
            if key in nested:
                return nested[key]
    for key in ("result", "value"):
        if key in payload:
            return payload[key]
    return None


async def main() -> None:
    consumer_cli = _environment("NETCOREDBG_MCP_CONSUMER_CLI")
    wpf_root = _environment("NETCOREDBG_MCP_WPF_ROOT")
    tracepoint_file = Path(wpf_root) / TRACEPOINT_FILE_NAME
    tracepoint_line = tracepoint_line_for(tracepoint_file)
    evidence: dict[str, Any] = {"installed_cli": os.path.basename(consumer_cli)}

    params = StdioServerParameters(
        command=consumer_cli,
        args=["--project-from-cwd"],
        env=_server_environment(),
        cwd=wpf_root,
    )
    scratch = Path(tempfile.mkdtemp(prefix="ncd019-media-"))
    diagnostics_path = scratch / "app-diagnostics.json"
    conflict_path = scratch / "app-diagnostics-conflict.json"
    baseline_path = scratch / "app-diagnostics-baseline.json"
    program = Path(wpf_root) / "bin/Debug/net8.0-windows/WpfSmokeApp.dll"

    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            for required in ("run_runtime_smoke", "quick_evaluate", "evaluate_expression"):
                assert required in names, f"installed server missing required tool: {required}"

            launch = _data(
                await _call(
                    session,
                    "start_debug",
                    {
                        "program": str(program),
                        "pre_build": False,
                        # The launched fixture owns these paths, so every byte of
                        # app evidence is written by the application under test.
                        "env": {
                            "WPF_SMOKE_MEDIA_DIAGNOSTICS": str(diagnostics_path),
                            "WPF_SMOKE_MEDIA_CONFLICT": str(conflict_path),
                            "WPF_SMOKE_MEDIA_BASELINE": str(baseline_path),
                            "WPF_SMOKE_MEDIA_SEED": "1",
                            # An app-owned worker gives the debugger a frame that
                            # belongs to this assembly, so identity resolves there.
                            "WPF_SMOKE_MEDIA_WORKER": "1",
                        },
                    },
                )
            )
            assert launch.get("success") is True, launch

            # Deterministic readiness: wait for the owned WPF window and media
            # button to exist in the live UIA tree before touching debug state.
            evidence["ui_readiness"] = await _await_owned_ui_ready(session)

            # The startup seed ran the real handler once outside any measured
            # transition, so the app had already published its own identity and
            # a baseline artifact before the first measurement began.
            await _wait_for_path(baseline_path, timeout_seconds=APP_ARTIFACT_TIMEOUT_SECONDS)
            engine, media, _ = await _read_media_receipt(session)
            raw_tokens = [engine, media]
            evidence["identity_observed"] = {
                "engine_chars": len(engine),
                "media_chars": len(media),
                "source": "handler_receipt",
            }
            assert engine and media, "debuggee did not expose a media identity"

            # Real breakpoint rendezvous: stop the app-owned worker, prove the
            # paused frame resolves the composite identity, then resume. This is
            # a real debugger stop in fixture code, not a faked evaluation.
            evidence["rendezvous"] = await _await_stopped_thread(
                session,
                source=tracepoint_file,
            )
            evidence["rendezvous_identity"] = await _prove_identity_resolves_at_rendezvous(
                session,
                expected=(engine, media),
            )
            worker_thread = evidence["rendezvous"].pop("thread_id")
            await _call(
                session,
                "continue_execution",
                {"thread_id": worker_thread},
            )
            evidence["worker_thread"] = worker_thread
            evidence["resumed"] = (await _await_running_state(session)).get("state")

            # Positive: the measured action rewrites the app's own diagnostics
            # file, so the file read after the action was written after the
            # captured boundary. All four declared sources then agree.
            positive = await _run_plan(
                session,
                _plan(
                    diagnostics_path=diagnostics_path,
                    diagnostics_timeout_ms=5000,
                    tracepoint_file=tracepoint_file,
                    tracepoint_line=tracepoint_line,
                    worker_thread=worker_thread,
                ),
            )
            _assert_no_raw_identity(positive, raw_tokens)
            transition = _transition(positive)
            _require_fixture_frame_identity(transition, evidence)
            assert transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE", transition
            assert transition["correlation"]["status"] == "PASS", transition
            assert positive["correlations"][0]["comparison"] == "SAME_MEDIA_INSTANCE", positive
            for probe in transition["probes"]["after"]:
                assert probe["correlation"]["status"] == "OBSERVED", probe
            assert transition["actions"][0]["correlation"]["status"] == "OBSERVED", transition[
                "actions"
            ][0]
            evidence["positive"] = {
                "comparison": transition["correlation"]["comparison"],
                "sources": transition["correlation"]["sources"],
                "identity_fields": sorted(transition["correlation"]["identity"]),
            }

            # Conflict: the app also writes a contradictory report for this same
            # action, claiming a different media instance. It is fresh and
            # app-produced, so only the identity comparison can reject it.
            negative_conflict = await _run_plan(
                session,
                _plan(
                    diagnostics_path=conflict_path,
                    diagnostics_timeout_ms=5000,
                    tracepoint_file=tracepoint_file,
                    tracepoint_line=tracepoint_line,
                    worker_thread=worker_thread,
                ),
            )
            conflict_report = json.loads(conflict_path.read_text(encoding="utf-8"))
            conflict_id = conflict_report["correlation"]["media_instance_id"]
            assert isinstance(conflict_id, str) and conflict_id and conflict_id != media
            _assert_no_raw_identity(negative_conflict, [*raw_tokens, conflict_id])
            conflict = _transition(negative_conflict)
            assert conflict["correlation"]["comparison"] == "NOT_COMPARABLE", conflict
            assert conflict["status"] == "BLOCKED", conflict
            conflict_reason = conflict["correlation"].get("reason")
            assert conflict_reason == "correlation tuples are unequal", conflict
            evidence["conflicting_identity"] = conflict["correlation"]["comparison"]

            # Stale: the app wrote this artifact once at startup, before every
            # measured transition, so a fresh boundary must reject it. A positive
            # poll timeout is a wait, not freshness, so the verdict must not move.
            verdicts = []
            for timeout_ms in (0, 2000, 5000):
                stale = await _run_plan(
                    session,
                    _plan(
                        diagnostics_path=baseline_path,
                        diagnostics_timeout_ms=timeout_ms,
                        tracepoint_file=tracepoint_file,
                        tracepoint_line=tracepoint_line,
                        worker_thread=worker_thread,
                    ),
                )
                _assert_no_raw_identity(stale, raw_tokens)
                stale_transition = _transition(stale)
                assert stale_transition["correlation"]["comparison"] == "NOT_COMPARABLE", (
                    stale_transition
                )
                assert stale_transition["probes"]["after"][-1]["correlation"]["status"] == (
                    "NOT_COMPARABLE"
                ), stale_transition["probes"]["after"][-1]
                verdicts.append(stale_transition["correlation"]["comparison"])
            evidence["stale_app_file"] = {
                "verdicts": verdicts,
                "freshness_only": True,
            }

            # Negative: a declared source with no observation must block.
            missing = _plan(
                diagnostics_path=diagnostics_path,
                diagnostics_timeout_ms=5000,
                tracepoint_file=tracepoint_file,
                tracepoint_line=tracepoint_line,
                worker_thread=worker_thread,
            )
            missing["cases"][0]["transitions"][0]["correlation"]["required_sources"].append(
                "absent-source"
            )
            missing_result = await _run_plan(session, missing)
            _assert_no_raw_identity(missing_result, raw_tokens)
            missing_transition = _transition(missing_result)
            assert missing_transition["correlation"]["comparison"] == "NOT_COMPARABLE", (
                missing_transition
            )
            assert missing_transition["correlation"]["missing_sources"] == ["absent-source"], (
                missing_transition
            )
            evidence["missing_source"] = missing_transition["correlation"]["missing_sources"]

            # Plain legacy invoke: the same app action must still run exactly
            # once without any correlation-only plan fields or evidence.
            _, _, sequence_before = await _read_media_receipt(session)
            control_result = await _run_plan(
                session,
                {
                    "schema": "netcoredbg.runtime_smoke.v2",
                    "name": "installed legacy media invoke",
                    "cases": [{
                        "id": "plain",
                        "transitions": [{
                            "id": "play",
                            "action": {
                                "kind": "ui.invoke",
                                "selector": {"automation_id": "mediaPlayPause"},
                            },
                        }],
                    }],
                },
            )
            control_transition = _transition(control_result)
            assert control_result["status"] == "PASS", control_result.get("reason")
            assert control_transition["status"] == "PASS", control_transition.get("reason")
            assert control_transition["actions"][0]["status"] == "PASS"
            assert "correlation" not in control_transition
            assert "correlation" not in control_transition["actions"][0]
            assert "correlations" not in control_result
            _, _, sequence_after = await _read_media_receipt(session)
            assert sequence_after - sequence_before == 1
            evidence["no_opt_in_control"] = {
                "status": control_result["status"],
                "handler_sequence_delta": sequence_after - sequence_before,
                "transition_has_correlation": False,
            }

            # Stopped route: pause the debuggee so identity reads go through the
            # stopped-frame `evaluate` path rather than `quick_evaluate`.
            # A bare pause returns immediately, so wait for the real STOPPED
            # state before scheduling any evaluate probe.
            paused = _data(await _call(session, "pause_execution", {"thread_id": worker_thread}))
            assert paused.get("success") is True, paused
            evidence["pause_execution"] = paused.get("success", paused.get("status"))
            evidence["stopped_state"] = await _await_stopped_state(session)
            stopped_state = _data(await _call(session, "get_debug_state", {}))
            assert stopped_state.get("currentThreadId") == worker_thread, stopped_state
            evidence["stopped_worker_thread"] = worker_thread
            stopped_plan = {
                "schema": "netcoredbg.runtime_smoke.v2",
                "name": "installed media correlation stopped evaluate",
                "cases": [
                    {
                        "id": "stopped-evaluate",
                        "transitions": [
                            {
                                "id": "stopped",
                                "settle": {"idle_ms": 0},
                                "correlation": {
                                    "scope": "media_instance",
                                    "required_sources": ["engine-state"],
                                },
                                "action": {
                                    "id": "stopped-window",
                                    "kind": "ui.noop",
                                    "correlation_source": "stopped-window",
                                },
                                "probes": [
                                    {
                                        "kind": "debug.evaluate",
                                        "name": "engine-state",
                                        "phase": "after",
                                        "expression": COMPOSITE_EXPRESSION,
                                        "thread_id": worker_thread,
                                        "frame_name": WORKER_FRAME_NAME,
                                        "correlation_source": "engine-state",
                                        "identity": {
                                            "composite_expression": COMPOSITE_EXPRESSION,
                                            "separator": "|",
                                            "engine_expression": ENGINE_EXPRESSION,
                                            "instance_expression": INSTANCE_EXPRESSION,
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
            # Independent corroboration: the real stopped frame must report the
            # same media instance the handler receipt reported.
            evidence["stopped_frame_identity"] = await _prove_identity_resolves_at_rendezvous(
                session, expected=(engine, media)
            )
            stopped = await _run_plan(session, stopped_plan)
            _assert_no_raw_identity(stopped, raw_tokens)
            stopped_transition = _transition(stopped)
            assert stopped_transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE", (
                stopped_transition
            )
            assert (
                stopped_transition["probes"]["after"][0]["correlation"]["status"] == "OBSERVED"
            ), stopped_transition["probes"]["after"][0]
            evidence["stopped_evaluate"] = {
                "comparison": stopped_transition["correlation"]["comparison"],
                "identity_observed": True,
            }

            # The debuggee is deliberately left stopped: stopping the debug session
            # next would otherwise race a blocking `continue_execution` wait that a
            # long-lived WPF app never satisfies.
            status = _data(await _call(session, "cleanup_processes", {"force": False}))
            owned = {
                process["role"]: psutil.Process(process["pid"])
                for process in status.get("processes", [])
                if process.get("alive") is True
                and process.get("role") in {"debuggee", "netcoredbg", "flaui_bridge"}
            }
            assert set(owned) == {"debuggee", "netcoredbg", "flaui_bridge"}, status
            await _call(session, "stop_debug", {})
            state = _data(await _call(session, "get_debug_state", {}))
            assert state.get("state") == "idle", state
            cleanup = _data(await _call(session, "cleanup_processes", {"force": True}))
            _, alive = await asyncio.to_thread(psutil.wait_procs, owned.values(), timeout=5)
            alive_pids = {process.pid for process in alive}
            assert not alive_pids, {
                role: process.pid for role, process in owned.items() if process.pid in alive_pids
            }
            evidence["debug_stop"] = {
                "state": "idle",
                "remaining_owned_processes": 0,
                "checked_roles": sorted(owned),
                "cleanup_terminated": cleanup.get("terminated"),
            }

    print("WPF installed media correlation evidence:")
    print(json.dumps(evidence, indent=2, sort_keys=True))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except AssertionError as error:
        print(f"ASSERTION FAILED: {error}", file=sys.stderr)
        raise
