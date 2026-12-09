"""Observe the native MCP host attaching and detaching the original stock CLR on hosted macOS."""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from .native_install_runner import REPO, admit, prepare, require, save, sha256
from .native_lifecycle_driver import build_fixture
from .native_lifecycle_launch import Inputs, observe
from .native_posix_reference_attach import ATTACHED, stock

SCOPE = "darwin-stock-attach"
PLATFORMS = ("macos-x64", "macos-arm64")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    platform = parser.parse_args().platform
    admit(platform)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and os.getuid() == os.geteuid() != 0,
            "An unprivileged explicit hosted dispatch is required")
    root, candidate = prepare(platform, fixture=None)
    output = root / "evidence"
    record = {"card": "NCD-010", "scope": SCOPE, "platform": platform, "sourceSha": os.environ["GITHUB_SHA"],
              "runId": int(os.environ["GITHUB_RUN_ID"]), "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
              "productStatus": "NOT_QUALIFIED", "verdict": "setup-or-inconclusive"}
    try:
        with TemporaryDirectory(prefix="ncd-", dir="/private/tmp") as scratch:
            work = Path(scratch).resolve(strict=True)
            debugger = stock(platform, work, output, record)
            program, sources = build_fixture(REPO, work / "f")
            host = Path(candidate["host"])
            record.update(hostSha256=sha256(host), fixtureSources=sources, fixtureSha256=sha256(program))
            capture = output / "candidate"
            capture.mkdir()
            try:
                asyncio.run(observe(Inputs("native", platform, host, ["--legacy-compat"], debugger, program,
                                           work, capture, record["sourceSha"], "attach")))
                record["verdict"] = ATTACHED
            finally:
                oracle = work / "attach-oracle"
                if oracle.is_dir():
                    shutil.copytree(oracle, capture / "attach-oracle")
    finally:
        save(output / "summary.json", record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
