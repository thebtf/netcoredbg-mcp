"""Exercise memory tools against an artificial buffer, never a real process address."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
from pathlib import Path

from .native_inspection_adapter import ControlledInspection, publish_adapter
from .native_inspection_runner import data, observe
from .native_install_journey import private_env
from .native_install_runner import prepare, require, save, sha256
from .native_value_runner import FIXTURE, PLATFORMS

BEFORE = bytes.fromhex("10 20 30 40 50 60 70 80")
AFTER_FULL = bytes.fromhex("10 20 aa bb 50 60 70 80")
AFTER_PARTIAL = bytes.fromhex("10 20 aa bb 50 cc 70 80")


def encoded(data):
    return base64.b64encode(data).decode("ascii")


def exact_effects(records):
    writes = [row for row in records if row.get("kind") == "synthetic-buffer" and row.get("command") == "writeMemory"]
    effects = [(row["success"], row["before"], row["after"]) for row in writes]
    require(effects == [(True, encoded(BEFORE), encoded(AFTER_FULL)),
                        (False, encoded(AFTER_FULL), encoded(AFTER_FULL)),
                        (False, encoded(AFTER_FULL), encoded(AFTER_FULL)),
                        (True, encoded(AFTER_FULL), encoded(AFTER_PARTIAL))],
            "Synthetic adapter buffer changed outside the two admitted write ranges")
    requests = [row for row in records if row.get("kind") == "request" and row.get("command") == "writeMemory"]
    sequences = [row["sequence"] for row in requests]
    require(sequences == [row["sequence"] for row in writes] and len(set(sequences)) == len(writes),
            "Buffer witnesses do not match distinct original write requests in order")
    expected = [("fixture-data-0", 0, "qrs=", False), ("fixture-readonly-0", 0, "eHk=", False),
                ("fixture-data-0", 3, "eHk=", False), ("fixture-data-0", 3, "zN0=", True)]
    fields = ("memoryReference", "offset", "data", "allowPartial")
    require([tuple(json.loads(row["arguments"])[key] for key in fields) for row in requests] == expected,
            "Artificial write request token, range, data or partial policy differs")
    return writes


def require_current_after_step(records):
    movement, = (r["sequence"] for r in records if r.get("kind") == "request" and r.get("command") == "next")
    ack, = (i for i, r in enumerate(records) if r.get("kind") == "held-next-ack" and r.get("sequence") == movement)
    step = next((i for i in range(ack + 1, len(records)) if records[i].get("kind") == "event"
                 and records[i].get("event") == "stopped"), None)
    if step is None:
        raise ValueError("Missing stop after the acknowledged synthetic step")
    reads = [row for row in records[step + 1:] if row.get("kind") == "request" and row.get("command") == "readMemory"]
    effects = [row for row in records[step + 1:] if row.get("kind") == "synthetic-buffer" and row.get("command") == "readMemory"]
    require([json.loads(r["arguments"]) for r in reads] == [
        {"memoryReference": "fixture-data-0", "offset": 0, "count": 1},
        {"memoryReference": "fixture-data-1", "offset": -2, "count": 8},
    ] and [(r["sequence"], r["success"]) for r in effects] == [(reads[0]["sequence"], False), (reads[1]["sequence"], True)],
            "The retired and current replies do not match the two adapter reads after the stop")


class ValueMemory(ControlledInspection):
    def environment(self):
        return {
            "CONTROLLED_DAP_TRANSCRIPT": str(self.transcript),
            "CONTROLLED_DAP_NEXT_RESPONSE_RELEASE": str(self.release),
            "CONTROLLED_DAP_OPTIONS": ("--supports-configuration-done;--supports-terminate;--lifecycle-mode=all-stop;"
                                       "--stop-reason=entry;--next-response=hold;--variables-response=paging"),
            "CONTROLLED_DAP_OUTPUT_SCRIPT": json.dumps({"acknowledgeLaunchBeforeConfiguration": True,
                "initialStopRelease": str(self.initial_stop_release), "syntheticValueBuffer": True}),
        }

    async def capture(self, wire, family, program):
        await self.start_peer(wire, family, program)
        frames = data(await wire.tool("paging-stack", "get_call_stack", levels=1), state="stopped")["frames"]
        scopes = data(await wire.tool("paging-scopes", "get_scopes", frame_id=frames[0]["id"]), state="stopped")
        locals_ref, = (scope["variablesReference"] for scope in scopes if scope["name"] == "Locals")
        for label, args, expected in (
            ("paging-default", {}, ["Title", "Count", "[0]", "[1]", "[2]", "[3]"]),
            ("paging-named", {"filter": "named"}, ["Title", "Count"]),
            ("paging-indexed", {"filter": "indexed"}, ["[0]", "[1]", "[2]", "[3]"]),
            ("paging-start", {"filter": "indexed", "start": 1}, ["[1]", "[2]", "[3]"]),
            ("paging-count", {"filter": "indexed", "start": 1, "count": 2}, ["[1]", "[2]"]),
            ("paging-explicit-null", {"filter": None, "start": None, "count": None}, ["Title", "Count", "[0]", "[1]", "[2]", "[3]"]),
        ):
            reply = await wire.tool(label, "get_variables", variables_reference=locals_ref, **args)
            self.observed[label] = reply
            require([row["name"] for row in data(reply, state="stopped")] == expected, f"Wrong filtered or paged subset: {label}")

        async def sample(label, tool, reference, **arguments):
            result = await wire.tool(label, tool, memory_reference=reference, **arguments)
            self.observed[label] = result
            return result

        # These opaque names come from the test adapter's fixed contract. This is not a
        # claim that released stack/variable projections discover a new DAP reference.
        writable = "fixture-data-0"
        readonly = "fixture-readonly-0"
        instructions = "fixture-code-0"
        read = "read_memory"
        write = "write_memory"
        default = data(await sample("read-default-zero", read, writable), state="stopped")
        require(default == {"address": "", "unreadable_bytes": 0, "data": ""}, "Omitted count did not remain a no-read")
        original = data(await sample("read-before", read, writable, offset=-2, count=8), state="stopped")
        require(original == {"address": "0x1000", "unreadable_bytes": 0, "data": encoded(BEFORE)}, "Wrong original artificial bytes")
        short = data(await sample("read-positive-offset", read, readonly, offset=4, count=4), state="stopped")
        require(short == {"address": "0x1006", "unreadable_bytes": 2, "data": encoded(BEFORE[-2:])}, "Wrong partial read range")
        read_refused = await sample("read-other-token", read, "unrecognised-test-token", count=1)
        require(isinstance(read_refused.get("error"), str) and "data" not in read_refused, "Unexpected bytes for an unrecognised token")
        full = data(await sample("write-default-offset", write, writable, data=encoded(bytes.fromhex("aa bb"))), state="stopped")
        require((full["bytes_written"], full["offset"]) == (2, 0), "Wrong default write range")
        for label, token, arguments in (
            ("write-readonly", readonly, {"data": encoded(b"xy")}),
            ("write-overrun", writable, {"data": encoded(b"xy"), "offset": 3, "allow_partial": False}),
        ):
            reply = await sample(label, write, token, **arguments)
            require(isinstance(reply.get("error"), str) and "data" not in reply, "An unadmitted synthetic write claimed success")
        partial = data(await sample("write-partial", write, writable, data=encoded(bytes.fromhex("cc dd")), offset=3, allow_partial=True), state="stopped")
        require((partial["bytes_written"], partial["offset"]) == (1, 3), "Allowed partial write did not respect guard bytes")
        full_read = data(await sample("read-after", read, writable, offset=-2, count=8), state="stopped")
        require(full_read["data"] == encoded(AFTER_PARTIAL), "Guard bytes or written bytes were not independently observed as expected")
        default_code = data(await sample("disassemble-default", "disassemble", instructions), state="stopped")["instructions"]
        operations = ["fixture first", "fixture second", "fixture third", "fixture fourth"]
        require([(row["address"], row["instruction"], row["symbol"]) for row in default_code] ==
                [(f"0x{0x1000 + i:04x}", operations[i] if i < len(operations) else "fixture remainder", f"label-{i}")
                 for i in range(64)], "Disassembly defaults did not expose the expected symbol and row sequence")
        selection = data(await sample("disassemble-window", "disassemble", instructions, offset=2, instruction_offset=-1,
                                      instruction_count=2, resolve_symbols=False), state="stopped")["instructions"]
        require([(row["address"], row["instruction"], row.get("symbol")) for row in selection] ==
                [("0x1001", "fixture second", None), ("0x1002", "fixture third", None)], "Wrong bounded instruction window")
        moved = await self.held_movement(wire, family, "move-to-new-buffer-epoch", "step_over", 1, thread_id=1)
        require(moved.get("reason") == "step" and moved.get("state") == "stopped", "No later confirmed stopped epoch")
        stale = await sample("read-retired-buffer", read, writable, count=1)
        require(isinstance(stale.get("error"), str) and "data" not in stale, "Old synthetic reference disclosed bytes")
        current = data(await sample("read-current-buffer", read, "fixture-data-1", offset=-2, count=8), state="stopped")
        require(current["data"] == encoded(AFTER_PARTIAL), "The current reference did not retain the owned buffer")
        self.observed["controlled-stop"] = await wire.tool("controlled-stop", "stop_debug")
        records = self.records()
        require_current_after_step(records)
        self.observed["write-effect-sequences"] = [row["sequence"] for row in exact_effects(records)]


async def capture(platform):
    root, inputs = prepare(platform, FIXTURE)
    evidence = root / "evidence"
    native, wheel, project, sdk = (Path(inputs[key]) for key in ("host", "reference", "project", "buildSdk"))
    program = project.parent / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
    adapter = publish_adapter(root, inputs)
    save(evidence / "identity.json", {**inputs, "controlledAdapterSha256": sha256(adapter),
         "referenceOrigin": "fixed strings in the independent synthetic console adapter contract; not public discovery"})
    failures = []
    for side, entry in (("candidate", native), ("reference", wheel)):
        directory = root / side
        directory.mkdir()
        fixture = ValueMemory(adapter, directory)
        env = private_env(directory, platform, sdk, entry, side == "candidate")
        try:
            await observe(side, entry, adapter, {**env, **fixture.environment()}, directory, evidence / side,
                          program, project.with_name("Program.cs"), {}, controlled=fixture)
        except ValueError as exc:
            failures.append(str(exc))
    save(evidence / "summary.json", {"card": "NCD-040", "diagnostic": "synthetic-values-buffer", "failures": failures, "receipt": None})
    require(not failures, "; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    asyncio.run(capture(parser.parse_args().platform))
