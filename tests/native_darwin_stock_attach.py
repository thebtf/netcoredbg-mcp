"""Observe the native MCP host attaching and detaching the original stock CLR on hosted macOS."""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from .native_install_runner import REPO, admit, prepare_native_package, require, save, sha256
from .native_lifecycle_driver import build_fixture
from .native_lifecycle_launch import Inputs, observe
from .native_posix_reference_attach import ATTACHED, stock

SCOPE = "darwin-stock-attach"
PLATFORMS = ("macos-x64", "macos-arm64")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    platform = parser.parse_args().platform
    root = admit(platform)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and os.getuid() == os.geteuid() != 0,
            "An unprivileged explicit hosted dispatch is required")
    output = root / "evidence"
    output.mkdir(parents=True)
    record = {"card": "NCD-010", "scope": SCOPE, "platform": platform, "sourceSha": os.environ["GITHUB_SHA"],
              "runId": int(os.environ["GITHUB_RUN_ID"]), "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
              "productStatus": "NOT_QUALIFIED", "verdict": "setup-or-inconclusive"}
    try:
        installed = prepare_native_package(platform, root, direct_publish_args=("-p:NativeDarwinStockAttachProof=true",))
        record["buildProfile"] = "private-darwin-stock-attach-proof"
        save(output / "inputs.json", installed)
        host = Path(installed["host"])
        record.update(packageSha256=installed["packageSha256"], hostSha256=installed["hostSha256"],
                      serverSha256=installed["serverSha256"], runtimeSha256=installed["runtimeSha256"])
        with TemporaryDirectory(prefix="ncd-", dir="/private/tmp") as scratch:
            work = Path(scratch).resolve(strict=True)
            debugger = stock(platform, work, output, record)
            program, sources = build_fixture(REPO, work / "f")
            record.update(fixtureSources=sources, fixtureSha256=sha256(program))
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
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        save(output / "summary.json", record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
