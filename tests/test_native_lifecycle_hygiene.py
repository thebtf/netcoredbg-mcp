"""Offline witness checks. No debugger or managed process is started."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from tests.native_lifecycle_hygiene import observe_explicit_hygiene
from tests.native_lifecycle_observations import HEARTBEAT_PREFIX

if TYPE_CHECKING:
    from tests.native_lifecycle_launch import Peer


class OfflinePeer:
    def __init__(
        self, cwd: Path, oracle: Path, generation: dict[str, Any], profile: str, defect: str
    ):
        self.source = cwd / "Program.cs"
        self.source.write_text(
            "throw(); // NCD037_HYGIENE_THROW\nbarrier(); // NCD037_HYGIENE_AFTER_CATCH\n"
            f'print("{HEARTBEAT_PREFIX}");\n',
            encoding="utf-8",
        )
        self.oracle = oracle
        self.generation = generation
        self.profile = profile
        self.defect = defect
        self.next_id = 3
        self.reason = None
        self.cleared = False
        self.continued = 0
        self.output_after_resume = 0
        self.trace_observed = False
        self.trace = {
            "tracepoint_id": "actual-trace",
            "file": str(self.source),
            "line": 3,
            "expression": "iteration",
            "value": "20",
        }

    def receipt(self, sequence: int) -> None:
        data = {key: self.generation[key] for key in ("generation", "pid", "startedUnixMs")}
        if sequence == 2 and self.defect == "recycled-pid":
            data["startedUnixMs"] += 1
        (self.oracle / f"sample-{sequence}.json").write_text(
            json.dumps({**data, "sequence": sequence}), encoding="utf-8"
        )

    async def call(self, tool: str, arguments: dict[str, Any]) -> tuple[bool, dict]:
        self.next_id += 1
        if tool == "get_debug_state":
            if self.continued == 0 and (self.oracle / "sample-1.request").exists():
                self.reason = "exception"
                if self.defect == "already-caught":
                    self.receipt(1)
            result = {
                "state": "stopped" if self.reason else "running",
                "stopReason": self.reason,
                "debuggeePid": self.generation["pid"],
            }
        elif tool == "configure_exceptions":
            if not self.trace_observed:
                return True, {"error": "caught exceptions perturbed the initial trace observation"}
            result = {"configured": True, "filters": arguments["filters"]}
        elif tool == "add_tracepoint":
            result = {"id": "actual-trace"}
        elif tool == "get_trace_log":
            entries = []
            if (
                not self.cleared
                or self.defect == "stale-log"
                or (self.defect == "late-trace" and self.continued == 2)
            ):
                entry = (
                    {**self.trace, "tracepoint_id": "foreign"}
                    if self.defect == "unrelated-trace"
                    else self.trace
                )
                entries = [entry]
                self.trace_observed = True
            result = {"entries": entries, "total": len(entries), "truncated": False}
        elif tool == "get_exception_info":
            result = {
                "breakMode": "always",
                "details": {
                    "fullTypeName": "System.InvalidOperationException",
                    "message": "NCD037_HYGIENE_CAUGHT_1",
                },
            }
        elif tool == "get_call_stack":
            name, line = ("RunHygieneEpisode", 1) if self.reason == "exception" else ("RunLoop", 2)
            if self.cleared and self.defect == "moved-frame":
                line += 1
            source = str(self.source)
            result = {
                "frames": [
                    {
                        "name": name,
                        "line": line,
                        "source": {"path": source} if self.profile == "native" else source,
                    }
                ]
            }
        elif tool == "add_breakpoint":
            result = {"line": arguments["line"]}
        elif tool == "continue_execution":
            self.continued += 1
            assert (self.oracle / f"sample-{self.continued}.request").is_file()
            if self.continued == 1:
                self.receipt(1)
                self.reason = "breakpoint"
            elif self.defect == "filter-survived":
                self.reason = "exception"
            else:
                if self.defect == "delayed-completion":
                    asyncio.get_running_loop().call_later(0.01, self.receipt, 2)
                else:
                    self.receipt(2)
                self.reason = None
            result = {"state": "stopped" if self.reason else "running", "reason": self.reason}
        elif tool == "list_breakpoints":
            entries = [{"line": 2}]
            if self.defect != "hidden-trace":
                entries.append({"line": self.trace["line"]})
            result = {} if self.cleared and self.defect != "left-breakpoint" else {str(self.source): entries}
        elif tool == "get_output":
            result = {"output": f"{HEARTBEAT_PREFIX}20\n"}
            if self.continued == 2:
                self.output_after_resume += 1
                suffix = "" if self.defect == "delayed-heartbeat" and self.output_after_resume == 1 else "\n"
                result["output"] += f"{HEARTBEAT_PREFIX}40{suffix}"
        elif tool == "debug_hygiene_preflight":
            assert arguments == {
                "file": str(self.source),
                "clear_breakpoints": True,
                "clear_trace_log": True,
                "clear_exception_filters": True,
            }
            self.cleared = True
            result = {
                "status": "PASS",
                "remaining_breakpoints": [],
                "cleanup_errors": [],
                "cleared": {"breakpoints": 1 if self.defect == "trace-not-counted" else 2,
                            "trace_log_entries": 1, "exception_filters": 1},
                "tracepoints_removed": 1,
            }
        else:
            raise AssertionError(f"Unexpected MCP tool: {tool}")
        if self.profile == "native" or tool != "continue_execution":
            result = {"state": "stopped" if self.reason else "running", "data": result}
        return False, result


def run_witness(root: Path, profile: str, defect: str = "") -> dict[str, Any]:
    oracle = root / "hygiene-oracle"
    oracle.mkdir()
    program = root / "NativePauseApp.dll"
    generation = {
        "generation": "first-owned",
        "pid": 12,
        "birth": 3001.0,
        "startedUnixMs": 3001000,
        "program": str(program),
        "cwd": str(root),
    }
    peer = cast("Peer", OfflinePeer(root, oracle, generation, profile, defect))
    report: dict[str, Any] = {}
    asyncio.run(observe_explicit_hygiene(peer, program, root, generation, report, oracle=oracle))
    return report


def test_running_does_not_imply_that_the_second_catch_has_published(tmp_path):
    assert run_witness(tmp_path, "wheel", "delayed-completion")["secondCompletion"]["sequence"] == 2


def test_post_clear_output_waits_for_a_complete_heartbeat_line(tmp_path):
    report = run_witness(tmp_path, "wheel", "delayed-heartbeat")
    assert len(report["requestIds"]["afterOutput"]) == 2


@pytest.mark.parametrize("profile", ["native", "wheel"])
def test_explicit_hygiene_preserves_original_stop_then_allows_same_lifetime_to_catch(
    profile, tmp_path
):
    report = run_witness(tmp_path, profile)
    assert (
        report["exceptionStop"]["stopReason"],
        report["beforeState"],
        report["secondCompletion"],
        report["finalTraceLog"]["entries"],
    ) == (
        "exception",
        report["afterState"],
        {"generation": "first-owned", "pid": 12, "startedUnixMs": 3001000, "sequence": 2},
        [],
    )


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("unrelated-trace", "does not belong"),
        ("already-caught", "did not stop before the first catch"),
        ("stale-log", "original trace log survived"),
        ("hidden-trace", "breakpoint and tracepoint"),
        ("trace-not-counted", "acknowledge all selected clears"),
        ("left-breakpoint", "targeted breakpoint survived"),
        ("moved-frame", "Unexpected fixture stop frame"),
        ("filter-survived", "second caught throw"),
        ("recycled-pid", "Wrong fixture completion"),
        ("late-trace", "cleared tracepoint fired again"),
    ],
)
def test_explicit_hygiene_rejects_missing_independent_evidence_despite_ack(
    defect, reason, tmp_path
):
    with pytest.raises(ValueError, match=reason):
        run_witness(tmp_path, "wheel", defect)
