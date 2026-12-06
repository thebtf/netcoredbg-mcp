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
        "--self-contained", "true", "--disable-build-servers", "-o", published, cwd=ADAPTER_PROJECT.parent)
    adapter = published / ("ControlledDapAdapter.exe" if inputs["rid"].startswith("win-") else "ControlledDapAdapter")
    require(adapter.is_file(), "The controlled adapter was not published")
    return adapter


class ControlledInspection:
    def __init__(self, adapter, directory, *, prompt_step=False):
        self.prompt_step = prompt_step
        self.adapter = adapter
        self.transcript = directory / "controlled.jsonl"
        self.release = directory / "release-held-step"
        self.initial_stop_release = directory / "release-initial-stop"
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
                "acknowledgeLaunchBeforeConfiguration": True,
                "initialStopRelease": str(self.initial_stop_release),
                "stepLocationReferences": True,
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

    async def issue_location(self, wire, family, frame, stage, previous=None):
        scopes = await wire.tool(f"controlled-{stage}-scopes", "get_scopes", frame_id=frame)
        local, = (row["variablesReference"] for row in scopes.get("data", []) if row["name"] == "Locals")
        variables = await wire.tool(f"controlled-{stage}-variables", "get_variables", variables_reference=local)
        require(any(row.get("name") == "linked" for row in variables.get("data", [])), "Variable location was not issued")
        # The released MCP variables projection omits DAP valueLocationReference. Bind the input to
        # the issued field in the independent test adapter transcript rather than guessing an integer.
        issued = lambda rows: [row["reference"] for row in rows if row.get("kind") == "inspection-location-issued"]
        rows = await self.until(family, lambda rows: len(issued(rows)) == (1 if previous is None else 2))
        reference = issued(rows)[-1]
        require(type(reference) is int and reference > 0 and reference != previous, "Location reference did not change at a new stop")
        return reference

    async def held_movement(self, wire, family, label, name, ordinal, *, cancel=False, **arguments):
        pending = await wire.request_tool(label, name, **arguments)
        try:
            rows = await self.until(family, lambda rows: sum(row.get("kind") == "next-response-gated" for row in rows) == ordinal)
            gate = [row for row in rows if row.get("kind") == "next-response-gated"][-1]
            if cancel:
                await wire.send(method="notifications/cancelled", params={"requestId": pending})
                result = await wire.take(pending)
                before_release = self.records()
                require(not self.release.exists() and not any(row.get("kind") == "held-next-ack"
                            and row.get("sequence") == gate["sequence"] for row in before_release),
                        "Cancellation reply arrived after DAP acknowledgement")
                self.observed["heldCancellation"] = {"mcpRequest": pending, "dapSequence": gate["sequence"],
                                                       "beforeReleaseRecordCount": len(before_release)}
            else:
                self.release.touch(exist_ok=False)
                result = await wire.take(pending)
            return result
        finally:
            if cancel:
                self.release.touch(exist_ok=True)
            else:
                self.release.unlink(missing_ok=True)

    async def start_peer(self, wire, family, program):
        started = await wire.tool("controlled-start", "start_debug", program=str(program), pre_build=False, stop_at_entry=True)
        require(started.get("data", {}).get("success") is True, "Controlled inspection did not start")
        await self.until(family, lambda rows: any(row.get("kind") == "initial-stop-gated" for row in rows))
        self.initial_stop_release.touch(exist_ok=False)
        rows = await self.until(family, lambda rows: any(row.get("kind") == "event" and row.get("event") == "stopped" for row in rows))
        # The DAP journal proves transmission; MCP state independently proves consumption.
        async with asyncio.timeout(10):
            ordinal = 0
            while True:
                ordinal += 1
                entry = await wire.tool(f"controlled-entry-{ordinal}", "get_debug_state")
                if entry.get("state") == "stopped":
                    require(entry.get("data", {}).get("stopReason") == "entry", "Wrong controlled entry stop")
                    break
                require(entry.get("state") == "running", f"Unexpected controlled entry state: {entry}")
                await asyncio.sleep(.035)
        startup, = (row for row in rows if row.get("kind") == "startup")
        self.adapter_birth, = family.current_adapters(str(self.adapter))
        pid, birth = self.adapter_birth
        require(pid == startup.get("processId") and abs(startup["processStartTimeUtcTicks"] / 10_000_000 - 62_135_596_800 - birth) < 1,
                "The controlled transcript did not come from the original adapter birth")
        require(not any(row.get("kind") == "descendant" for row in rows), "Expected a controlled adapter without a debuggee")

    async def capture_prompt_step(self, wire, family, program):
        from .native_protocol_prompt_examples import PROMPT, examples

        prompt_id = await wire.begin("prompts/get", PROMPT)
        rendered = examples({"request": {"method": "prompts/get", "params": PROMPT, "id": prompt_id},
                             "response": await wire.response(prompt_id)}, target_only=True)
        await self.start_peer(wire, family, program)
        stack = await wire.tool("prompt-stack", "get_call_stack", levels=1)
        frame = stack["data"]["frames"][0]["id"]
        targets = rendered["targets"]["params"]
        offered = await wire.tool("prompt-targets", targets["name"], **targets["arguments"])
        require(offered.get("state") == "stopped", "Target list did not come from the stopped adapter")
        target, = offered["data"]["targets"]
        target_id = target["id"]
        require(type(target_id) is int and target_id > 0 and target["label"] == "Call", "Wrong adapter-issued target")

        step = rendered["step"]
        moved = await self.held_movement(wire, family, "prompt-step", step["params"]["name"], 1,
                                         target_id=target_id)
        require(moved.get("state") == "stopped" and moved.get("reason") == "step", "Selected step did not reach a new stop")
        rows = await self.until(family, lambda rows: sum(r.get("event") == "stopped" for r in rows) >= 2)
        lookup, = (r for r in rows if r.get("kind") == "request" and r.get("command") == "stepInTargets")
        received, = (r for r in rows if r.get("kind") == "request" and r.get("command") == "stepIn")
        completed, = (r for r in rows if r.get("kind") == "response" and r.get("command") == "stepIn")
        reply = json.loads(completed["rawPayload"])
        require(json.loads(lookup["arguments"])["frameId"] == frame and lookup["sequence"] < received["sequence"]
                and json.loads(received["arguments"])["targetId"] == target_id
                and reply["request_seq"] == received["sequence"] and reply["success"] is True,
                "The adapter did not accept the target returned for the selected frame")
        async with family.monitor_shutdown():
            stopped = await wire.tool("prompt-stop", "stop_debug")
        require(stopped.get("state") == "idle", "Could not stop the original adapter")
        self.observed.update({"prompt": rendered, "targets": offered, "step": moved, "stop": stopped})

    async def capture(self, wire, family, program):
        if self.prompt_step:
            await self.capture_prompt_step(wire, family, program)
            return
        await self.start_peer(wire, family, program)

        for label, name, arguments in (
            ("controlled-progress-initial", "get_progress", {}), ("controlled-threads", "get_threads", {}),
            ("controlled-progress-updated", "get_progress", {}), ("controlled-sources", "get_loaded_sources", {}),
            ("controlled-stack", "get_call_stack", {"thread_id": 1, "levels": 1}),
        ):
            self.observed[label] = await wire.tool(label, name, **arguments)
        data = self.observed["controlled-stack"].get("data", {})
        frame = data["frames"][0]["id"]
        location = await self.issue_location(wire, family, frame, "entry")
        self.observed["controlled-location"] = await wire.tool("controlled-location", "get_locations", location_reference=location)
        self.observed["controlled-target-default"] = await wire.tool("controlled-target-default", "get_step_in_targets")
        self.observed["controlled-target"] = await wire.tool("controlled-target", "get_step_in_targets", frame_id=frame)

        self.observed["controlled-step-into"] = await self.held_movement(
            wire, family, "controlled-step-into", "step_into", 1, thread_id=1, target_id=42)
        self.observed["controlled-stale-target"] = await wire.tool("controlled-stale-target", "get_step_in_targets", frame_id=frame)
        stack = await wire.tool("controlled-fresh-stack", "get_call_stack", thread_id=1, levels=1)
        frame = stack.get("data", {})["frames"][0]["id"]
        current = await self.issue_location(wire, family, frame, "fresh", previous=location)
        self.observed["controlled-old-location"] = await wire.tool("controlled-old-location", "get_locations", location_reference=location)
        self.observed["controlled-new-location"] = await wire.tool("controlled-new-location", "get_locations", location_reference=current)
        self.observed["controlled-step-out-explicit"] = await self.held_movement(
            wire, family, "controlled-step-out-explicit", "step_out", 2, thread_id=1)
        stack = await wire.tool("controlled-before-cancel-stack", "get_call_stack", thread_id=1, levels=1)
        frame = stack.get("data", {})["frames"][0]["id"]
        self.observed["controlled-cancel-step"] = await self.held_movement(
            wire, family, "controlled-cancel-step", "step_over", 3, cancel=True, thread_id=1)
        self.observed["controlled-stale-frame"] = await wire.tool("controlled-stale-frame", "get_scopes", frame_id=frame)
        async with family.monitor_shutdown():
            self.observed["controlled-stop"] = await wire.tool("controlled-stop", "stop_debug")
