"""Exercise advertised inspection capabilities with the installed peers and an owned console adapter."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from .native_install_runner import require, run

ADAPTER_PROJECT = (Path(__file__).parent.parent / "host/NetCoreDbg.Mcp.Stateless.Tests/Fixtures"
                   / "ControlledDapAdapter/ControlledDapAdapter.csproj")


def publish_adapter(root, inputs):
    published = root / "controlled-adapter"
    run(Path(inputs["buildSdk"]), "publish", ADAPTER_PROJECT, "-c", "Release", "-r", inputs["rid"],
        "--self-contained", "true", "-o", published, cwd=ADAPTER_PROJECT.parent)
    adapter = published / ("ControlledDapAdapter.exe" if inputs["rid"].startswith("win-") else "ControlledDapAdapter")
    require(adapter.is_file(), "The controlled adapter was not published")
    return adapter


class ControlledInspection:
    def __init__(self, adapter, directory):
        self.adapter = adapter
        self.transcript = directory / "controlled.jsonl"
        self.release = directory / "release-held-step"
        self.adapter_birth = None
        self.observed = {}

    def environment(self):
        return {
            "CONTROLLED_DAP_TRANSCRIPT": str(self.transcript),
            "CONTROLLED_DAP_NEXT_RESPONSE_RELEASE": str(self.release),
            "CONTROLLED_DAP_OPTIONS": ("--supports-configuration-done;--supports-terminate;--lifecycle-mode=all-stop;"
                                       "--stop-reason=entry;--supports-step-targets=true;--supports-loaded-sources=true;"
                                       "--next-response=hold"),
            "CONTROLLED_DAP_OUTPUT_SCRIPT": json.dumps({
                "breakpointCapabilities": {"supportsLocationsRequest": True},
                "launch": [{"event": "progressStart", "body": {"progressId": "inspection", "title": "Fixture work", "percentage": 20}}],
                "threads": [{"entries": [{"event": "progressUpdate", "body": {
                    "progressId": "inspection", "message": "Fixture second stage", "percentage": 75}}]}],
                "loadedSources": {"sources": [{"name": "ControlledMarker.cs", "path": "src/ControlledMarker.cs"}]},
            }),
        }

    def records(self):
        if not self.transcript.is_file():
            return []
        return [json.loads(row) for row in self.transcript.read_bytes().splitlines(keepends=True) if row.endswith(b"\n")]

    async def until(self, family, predicate):
        async with asyncio.timeout(10):
            while True:
                family.sample()
                rows = self.records()
                if predicate(rows):
                    return rows
                await asyncio.sleep(.035)

    async def capture(self, wire, family, program):
        started = await wire.tool("controlled-start", "start_debug", program=str(program), pre_build=False, stop_at_entry=True)
        require(started.get("data", {}).get("success") is True, "Controlled inspection did not start")
        rows = await self.until(family, lambda rows: any(row.get("kind") == "event" and row.get("event") == "stopped" for row in rows))
        startup, = (row for row in rows if row.get("kind") == "startup")
        self.adapter_birth, = family.current_adapters(str(self.adapter))
        pid, birth = self.adapter_birth
        require(pid == startup.get("processId") and abs(startup["processStartTimeUtcTicks"] / 10_000_000 - 62_135_596_800 - birth) < 1,
                "The controlled transcript did not come from the original adapter birth")
        require(not any(row.get("kind") == "descendant" for row in rows), "Expected a controlled adapter without a debuggee")

        for label, name, arguments in (
            ("controlled-progress-initial", "get_progress", {}), ("controlled-threads", "get_threads", {}),
            ("controlled-progress-updated", "get_progress", {}), ("controlled-sources", "get_loaded_sources", {}),
            ("controlled-stack", "get_call_stack", {"thread_id": 1, "levels": 1}),
            ("controlled-location", "get_locations", {"location_reference": 42}),
        ):
            self.observed[label] = await wire.tool(label, name, **arguments)
        data = self.observed["controlled-stack"].get("data", {})
        frame = data["frames"][0]["id"]
        self.observed["controlled-target-default"] = await wire.tool("controlled-target-default", "get_step_in_targets")
        self.observed["controlled-target"] = await wire.tool("controlled-target", "get_step_in_targets", frame_id=frame)

        pending = await wire.request_tool("controlled-step-into", "step_into", thread_id=1, target_id=42)
        try:
            await self.until(family, lambda rows: sum(row.get("kind") == "next-response-gated" for row in rows) == 1)
            self.release.touch(exist_ok=False)
            self.observed["controlled-step-into"] = await wire.take(pending)
        finally:
            self.release.unlink(missing_ok=True)
        self.observed["controlled-stale-target"] = await wire.tool("controlled-stale-target", "get_step_in_targets", frame_id=frame)
        stack = await wire.tool("controlled-fresh-stack", "get_call_stack", thread_id=1, levels=1)
        frame = stack.get("data", {})["frames"][0]["id"]
        pending = await wire.request_tool("controlled-cancel-step", "step_over", thread_id=1)
        try:
            await self.until(family, lambda rows: sum(row.get("kind") == "next-response-gated" for row in rows) == 2)
            await wire.send(method="notifications/cancelled", params={"requestId": pending})
            self.observed["controlled-cancel-step"] = await wire.take(pending)
        finally:
            self.release.touch(exist_ok=True)
        self.observed["controlled-stale-frame"] = await wire.tool("controlled-stale-frame", "get_scopes", frame_id=frame)
        self.observed["controlled-stop"] = await wire.tool("controlled-stop", "stop_debug")
