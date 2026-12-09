"""Observe the installed private server refusing configuration of an exited Mac CLR."""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .native_darwin_handoff import WITNESSED, observe
from .native_install_runner import admit, prepare_native_package, require, save
from .native_posix_reference_attach import stock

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
        record.update(packageSha256=installed["packageSha256"], hostSha256=installed["hostSha256"],
                      serverSha256=installed["serverSha256"], runtimeSha256=installed["runtimeSha256"],
                      observer="installed-server-dll-registry")
        with TemporaryDirectory(prefix="ncd-", dir="/private/tmp") as scratch:
            work = Path(scratch).resolve(strict=True)
            debugger = stock(platform, work, output, record)
            capture = output / "handoff"
            capture.mkdir()
            asyncio.run(observe(installed, debugger, work, capture, record))
            record["verdict"] = WITNESSED
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        save(output / "summary.json", record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
