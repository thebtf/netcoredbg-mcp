"""Observe installed native Linux ARM64 attach against the frozen NCD-010 reference."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from .installed_python_reference import DIGEST, RELEASE
from .native_install_runner import REPO, admit, prepare, require, save, sha256
from .native_lifecycle_driver import build_fixture
from .native_lifecycle_launch import Inputs, MUX_OWNER, mux_reply, observe, refusal_of, state_event, validate_attach_sample
from .native_linux_clr_attach import RUNTIME, pipe_names
from .native_posix_reference_attach import ATTACHED, conclude, stock

PLATFORM = "linux-arm64"
SCOPE = "linux-arm64-attach"
REFERENCE = {
    "artifactId": 15966476266,
    "archiveSha256": "7167644564339d8b62a893253ee346b34bb14c1e7b3b6a9fa44b071dd7f91568",
    "runId": 47599875093,
    "attempt": 1,
    "sourceSha": "82c130ad25a64bb2b86172d06a22e80da17b8e3a",
}
PLATFORM_REFUSAL = "Safe process-bound attach is unavailable on this platform."


def frozen_observation(archive: Path) -> dict:
    require(sha256(archive) == REFERENCE["archiveSha256"], "Frozen ARM64 archive digest mismatch")
    with zipfile.ZipFile(archive) as source:
        require(source.testzip() is None, "Frozen ARM64 archive fails CRC validation")
        record = json.loads(source.read("summary.json"))
        record["stockLog"] = source.read("stock.dap.log").decode("utf-8")
        record["stockDiagnostics"] = "\n".join(source.read(name).decode("utf-8", errors="replace")
                                               for name in ("stock.runtime.log", "stock.stderr"))
    expected = {
        "card": "NCD-010", "scope": "reference-attach", "platform": PLATFORM,
        "runnerArch": "ARM64", "wheelRelease": RELEASE, "wheelSha256": DIGEST, "runtimeVersion": RUNTIME,
        **{key: REFERENCE[key] for key in ("sourceSha", "runId", "attempt")},
    }
    require(all(record.get(key) == value for key, value in expected.items()), "Wrong frozen ARM64 observation identity")
    require(conclude(record)[0] == ATTACHED, "Frozen ARM64 raw frames did not prove live attach and passive detach")
    return record


def require_platform_refusal(cleanup: dict, frames: list[dict]) -> None:
    attach = cleanup["stages"]["attach"]
    pid = attach["target"]["pid"]
    (request,) = [frame for frame in frames if frame["direction"] == "sent" and frame.get("method") == "tools/call"
                  and frame["params"]["name"] == "attach_debug"]
    reply = mux_reply(frames, request["id"], "attach_debug", {"process_id": pid}, MUX_OWNER)
    require(attach["route"] == "refused" and reply[1] == attach["attachReply"] and refusal_of(*reply) == PLATFORM_REFUSAL,
            "Installed native attach failed outside the expected platform guard")
    identity = (pid, attach["target"]["birth"])
    for sequence, key in enumerate(("before", "afterRefusal"), 1):
        validate_attach_sample(attach[key], sequence, identity)
        require(attach[key]["debuggerAttached"] is False, "The refused attach changed the managed debugger state")
    require(state_event(attach["stateBefore"]) == state_event(attach["stateAfterRefusal"]) == "idle",
            "The refused attach changed the MCP session state")
    require(set(attach["originalFifos"]) == set(pipe_names(attach["target"]))
            and attach["afterRefusalFifos"] == attach["originalFifos"] and not attach["remainingAttachScratch"]
            and not attach["refusalNewDescendants"] and attach["targetExit"] == {"code": 0, "forcedByObserver": False},
            "The refused attach did not preserve the owned target and CLR endpoints")
    eof = cleanup["eof"]
    require(eof["exit_code"] == 0 and eof["stdout_eof"] and not eof["escalated"] and not eof["residual_stdout"].strip()
            and cleanup["remaining"] == cleanup["teardownErrors"] == [],
            "The refused attach did not finish with natural peer EOF and no owned survivors")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference_archive", type=Path)
    args = parser.parse_args()
    admit(PLATFORM)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and getattr(os, "getuid")() == getattr(os, "geteuid")() != 0,
            "An unprivileged explicit hosted dispatch is required")
    reference = frozen_observation(args.reference_archive)
    root, candidate = prepare(PLATFORM, fixture=None)
    output = root / "evidence"
    record = {"card": "NCD-010", "scope": SCOPE, "platform": PLATFORM, "sourceSha": os.environ["GITHUB_SHA"],
              "runId": int(os.environ["GITHUB_RUN_ID"]), "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
              "frozenReference": REFERENCE, "runtimeVersion": RUNTIME, "productStatus": "NOT_QUALIFIED",
              "verdict": "setup-or-inconclusive"}
    try:
        # The stock adapter binds its CLR diagnostic socket below work/tmp/netcoredbg-clr-<guid>.
        with TemporaryDirectory(prefix="", dir="/tmp") as scratch:
            work = Path(scratch).resolve(strict=True)
            debugger = stock(PLATFORM, work, output, record)
            keys = ("release", "name", "size", "digest", "sha256", "architecture")
            require(all(record["stock"][key] == reference["stock"][key] for key in keys),
                    "Candidate stock differs from the frozen ARM64 observation")
            program, sources = build_fixture(REPO, work / "f")
            require(sources == reference["fixtureSources"], "Candidate fixture sources differ from the frozen witness")
            record.update(fixtureSources=sources, fixtureSha256=sha256(program))
            capture = output / "candidate"
            capture.mkdir()
            installed = Path(candidate["host"])
            inputs = Inputs("native", PLATFORM, installed, ["--legacy-compat"], debugger, program,
                            work, capture, record["sourceSha"], "attach")
            try:
                asyncio.run(observe(inputs))
                record["verdict"] = ATTACHED
            except ValueError:
                cleanup = json.loads((capture / "cleanup.json").read_bytes())
                if cleanup["stages"].get("attach", {}).get("route") != "refused":
                    raise
                frames = json.loads((capture / "frames.json").read_bytes())
                require_platform_refusal(cleanup, frames)
                record["verdict"] = "observed-native-platform-refusal"
                raise
            finally:
                oracle = work / "attach-oracle"
                if oracle.is_dir():
                    shutil.copytree(oracle, capture / "attach-oracle")
    finally:
        save(output / "summary.json", record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
