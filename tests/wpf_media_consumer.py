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

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

CORRELATION_SCHEMA = "netcoredbg.runtime_smoke.correlation.v1"
RECEIPT_SEQUENCE = 1


def _environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"missing required environment variable: {name}")
    return value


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


def _diagnostics_payload(*, engine: str, media: str) -> dict[str, Any]:
    return {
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
        "correlation": {
            "schema": CORRELATION_SCHEMA,
            "media_engine_id": engine,
            "media_instance_id": media,
        },
    }


def _plan(
    *,
    diagnostics_path: Path,
    diagnostics_timeout_ms: int,
    include_action: bool = True,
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
                "expression": "MediaState",
                "correlation_source": "engine-state",
                "identity": {
                    "engine_expression": "MediaEngineId",
                    "instance_expression": "MediaInstanceId",
                },
            },
            {
                "kind": "debug.tracepoint",
                "name": "play-handler",
                # "both" arms the tracepoint before the action and reads the
                # delivered log after it, so the hit is real rather than retroactive.
                "phase": "both",
                "file": TRACEPOINT_FILE,
                "line": TRACEPOINT_LINE,
                "expression": "MediaEngineId + \"|\" + MediaInstanceId",
                "expected_hit_count": 1,
                "correlation_source": "play-handler",
                "identity": {
                    "separator": "|",
                    "engine_expression": "MediaEngineId",
                    "instance_expression": "MediaInstanceId",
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
    if include_action:
        transition["action"] = {
            "id": "play-action",
            "kind": "ui.invoke",
            "selector": {"automation_id": "mediaPlayPause"},
            "correlation_source": "play-action",
            "receipt": {
                "selector": {"automation_id": "mediaReceipt"},
                "timeout_ms": 2000,
                "poll_interval_ms": 25,
            },
        }
    return {
        "schema": "netcoredbg.runtime_smoke.v2",
        "name": "installed media correlation",
        "cases": [{"id": "media-playback", "transitions": [transition]}],
    }


TRACEPOINT_FILE = "MainWindow.xaml.cs"
# Line 495 executes only inside MediaPlayPause_Click, so the armed tracepoint
# proves the owned handler ran rather than merely that the button was invoked.
TRACEPOINT_LINE = 495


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


async def _media_identity(session: ClientSession) -> tuple[str, str]:
    """Read media identity from the running debuggee.

    ``quick_evaluate`` is the running route (atomic pause-eval-resume), so this
    exercises the same adapter branch the runtime-smoke probes use while running.
    """
    evaluate_engine = _data(
        await _call(
            session,
            "quick_evaluate",
            {"expression": "MediaEngineId"},
        )
    )
    evaluate_media = _data(
        await _call(
            session,
            "quick_evaluate",
            {"expression": "MediaInstanceId"},
        )
    )
    engine = _result_value(evaluate_engine)
    media = _result_value(evaluate_media)
    return str(engine), str(media)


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
    evidence: dict[str, Any] = {"installed_cli": os.path.basename(consumer_cli)}

    params = StdioServerParameters(
        command=consumer_cli,
        args=["--project-from-cwd"],
        env=_server_environment(),
        cwd=wpf_root,
    )
    scratch = Path(tempfile.mkdtemp(prefix="ncd019-media-"))
    diagnostics_path = scratch / "app-diagnostics.json"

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
                        "program": "bin/Debug/net8.0-windows/WpfSmokeApp.dll",
                        "pre_build": False,
                    },
                )
            )
            assert launch.get("success") is True, launch

            engine, media = await _media_identity(session)
            raw_tokens = [engine, media]
            evidence["identity_observed"] = {
                "engine_chars": len(engine),
                "media_chars": len(media),
            }
            assert engine and media, "debuggee did not expose a media identity"

            # Positive: all four declared sources agree, read from product code.
            diagnostics_path.write_text(
                json.dumps(_diagnostics_payload(engine=engine, media=media)),
                encoding="utf-8",
            )
            positive = await _run_plan(
                session,
                _plan(diagnostics_path=diagnostics_path, diagnostics_timeout_ms=5000),
            )
            _assert_no_raw_identity(positive, raw_tokens)
            transition = _transition(positive)
            assert transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE", transition
            assert transition["correlation"]["status"] == "PASS", transition
            assert positive["correlations"][0]["comparison"] == "SAME_MEDIA_INSTANCE", positive
            assert (
                transition["probes"]["after"][0]["correlation"]["status"] == "OBSERVED"
            ), transition["probes"]["after"][0]
            assert (
                transition["probes"]["after"][1]["correlation"]["status"] == "OBSERVED"
            ), transition["probes"]["after"][1]
            assert (
                transition["probes"]["after"][2]["correlation"]["status"] == "OBSERVED"
            ), transition["probes"]["after"][2]
            assert transition["actions"][0]["correlation"]["status"] == "OBSERVED", transition[
                "actions"
            ][0]
            evidence["positive"] = {
                "comparison": transition["correlation"]["comparison"],
                "sources": transition["correlation"]["sources"],
                "identity_fields": sorted(transition["correlation"]["identity"]),
            }

            # Negative: different fresh identities must not compare.
            mismatched = scratch / "app-diagnostics-mismatch.json"
            mismatched.write_text(
                json.dumps(
                    _diagnostics_payload(
                        engine=f"{engine}-other",
                        media=f"{media}-other",
                    )
                ),
                encoding="utf-8",
            )
            negative_conflict = await _run_plan(
                session,
                _plan(diagnostics_path=mismatched, diagnostics_timeout_ms=5000),
            )
            _assert_no_raw_identity(negative_conflict, raw_tokens)
            conflict = _transition(negative_conflict)
            assert conflict["correlation"]["comparison"] == "NOT_COMPARABLE", conflict
            assert conflict["status"] == "BLOCKED", conflict
            evidence["conflicting_identity"] = conflict["correlation"]["comparison"]

            # Negative: an unbounded read of an existing file cannot certify a run.
            unbounded = await _run_plan(
                session,
                _plan(diagnostics_path=diagnostics_path, diagnostics_timeout_ms=0),
            )
            _assert_no_raw_identity(unbounded, raw_tokens)
            unbounded_transition = _transition(unbounded)
            assert (
                unbounded_transition["correlation"]["comparison"] == "NOT_COMPARABLE"
            ), unbounded_transition
            evidence["unbounded_file"] = unbounded_transition["correlation"]["comparison"]

            # Negative: a declared source with no observation must block.
            missing = _plan(diagnostics_path=diagnostics_path, diagnostics_timeout_ms=5000)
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

            # Control: the same journey without the option keeps its old shape.
            control = _plan(
                diagnostics_path=diagnostics_path,
                diagnostics_timeout_ms=5000,
                include_action=True,
            )
            del control["cases"][0]["transitions"][0]["correlation"]
            for probe in control["cases"][0]["transitions"][0]["probes"]:
                probe.pop("correlation_source", None)
                probe.pop("identity", None)
            control_result = await _run_plan(session, control)
            control_transition = _transition(control_result)
            assert "correlation" not in control_transition, control_transition
            assert "correlations" not in control_result, control_result
            evidence["no_opt_in_control"] = {
                "status": control_result.get("status"),
                "transition_has_correlation": False,
            }

            # Stopped route: pause the debuggee so identity reads go through the
            # stopped-frame `evaluate` path rather than `quick_evaluate`.
            paused = _data(await _call(session, "pause_execution", {}))
            evidence["pause_execution"] = paused.get("success", paused.get("status"))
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
                                        "expression": "MediaState",
                                        "correlation_source": "engine-state",
                                        "identity": {
                                            "engine_expression": "MediaEngineId",
                                            "instance_expression": "MediaInstanceId",
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
            stopped = await _run_plan(session, stopped_plan)
            _assert_no_raw_identity(stopped, raw_tokens)
            stopped_transition = _transition(stopped)
            assert (
                stopped_transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"
            ), stopped_transition
            assert (
                stopped_transition["probes"]["after"][0]["correlation"]["status"] == "OBSERVED"
            ), stopped_transition["probes"]["after"][0]
            evidence["stopped_evaluate"] = {
                "comparison": stopped_transition["correlation"]["comparison"],
                "identity_observed": True,
            }

            resumed = _data(await _call(session, "continue_execution", {}))
            evidence["continue_execution"] = resumed.get("success", resumed.get("status"))

            timeline = await _call(session, "debug_stop", {"mode": "graceful"})
            evidence["debug_stop"] = _data(timeline).get("status")

    print("WPF installed media correlation evidence:")
    print(json.dumps(evidence, indent=2, sort_keys=True))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except AssertionError as error:
        print(f"ASSERTION FAILED: {error}", file=sys.stderr)
        raise
