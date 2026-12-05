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
    write_requests = [row["sequence"] for row in records if row.get("kind") == "request" and row.get("command") == "writeMemory"]
    require(write_requests == [row["sequence"] for row in writes] and len(set(write_requests)) == len(writes),
            "Buffer witnesses do not match distinct original write requests in order")
    return writes


class ValueMemory(ControlledInspection):
    def environment(self):
        return {
            "CONTROLLED_DAP_TRANSCRIPT": str(self.transcript),
            "CONTROLLED_DAP_NEXT_RESPONSE_RELEASE": str(self.release),
            "CONTROLLED_DAP_OPTIONS": ("--supports-configuration-done;--supports-terminate;--lifecycle-mode=all-stop;"
                                       "--stop-reason=entry;--next-response=hold"),
            "CONTROLLED_DAP_OUTPUT_SCRIPT": json.dumps({"acknowledgeLaunchBeforeConfiguration": True,
                "initialStopRelease": str(self.initial_stop_release), "syntheticValueBuffer": True}),
        }

    async def capture(self, wire, family, program):
        await self.start_peer(wire, family, program)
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
        require(len(default_code) == 64 and default_code[0]["symbol"] == "label-0", "Disassembly defaults did not expose actual symbols and rows")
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
        self.observed["write-effect-sequences"] = [row["sequence"] for row in exact_effects(self.records())]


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
