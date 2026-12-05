"""Observe the two scoped Avalonia read deadlines without building or starting the .NET MCP product."""

import asyncio
import os
import shutil
from functools import partial
from pathlib import Path

from .installed_python_reference import DIGEST, fetch_wheel, install_reference, release_dependencies
from .native_provider_reads_consumer import journey
from .native_replacement_verify import load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_runner import capture_side, fixture_runtime
from .native_window_read_pair import drained

PROFILE = """
from faulthandler import cancel_dump_traceback_later, dump_traceback_later
from netcoredbg_mcp.__main__ import run

dump_traceback_later(2, repeat=True)
try:
    raise SystemExit(run())
finally:
    cancel_dump_traceback_later()
"""


def main():
    env = os.environ
    source = env.get("GITHUB_SHA", "")
    require_runner(source)
    require(env.get("PARITY_CARD") == "NCD-030" and env.get("PARITY_MODE") == "owned-reads"
            and env.get("PROVIDER_SLICE") == "avalonia-reference-empty", "wrong frozen-wheel diagnostic scope")
    run, attempt = (int(env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    scratch = Path(env["PARITY_SCRATCH"]).resolve(strict=True)
    require(scratch == Path(env["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{run}-{attempt}", "unowned scratch")
    adapter = Path(env["PARITY_DEBUGGER"]).resolve(strict=True)
    fixture = (scratch / "AvaloniaSmokeApp/AvaloniaSmokeApp.dll").resolve(strict=True)
    require(adapter.is_relative_to(scratch) and fixture.is_relative_to(scratch), "unowned diagnostic input")
    output = scratch / "read-diagnostic"
    output.mkdir()
    root = scratch / "reference-empty-read"
    root.mkdir()
    wheel = fetch_wheel(root)
    require(sha256(wheel) == DIGEST, "not the frozen published wheel")
    python, host = install_reference(root / "released", wheel, release_dependencies(root))
    sdk = shutil.which("dotnet")
    if sdk is None:
        raise ValueError("no .NET runtime for the fixture")
    runtime = fixture_runtime(Path(sdk).resolve(strict=True), root / "fixture-runtime")
    save(output / "identity.json", {"card": "NCD-030", "sourceSha": source, "runId": run, "attempt": attempt,
         "jobId": int(env["PARITY_JOB_ID"]), "runnerImage": env["PARITY_RUNNER_IMAGE"], "wheelSha256": DIGEST,
         "fixtureSha256": sha256(fixture), "stockDebuggerSha256": sha256(adapter), "productStatus": "NOT_QUALIFIED"})
    try:
        observed = asyncio.run(capture_side(
            "reference", "avalonia", (fixture, host, None, adapter, runtime), root / "run", output, {}, cell="fallback",
            journey=partial(journey, fallback=True, assembled=True, reference_empty_probe=True),
            tools=("ui_property", "ui_read_text", "ui_get_selected_item"), reference_command=(python, "-c", PROFILE),
        ))
        save(output / "summary.json", {"error": None, "emptyMarker": observed.rows["selectors/tool:ui_property/present-empty-marker"]["facts"]})
    except Exception as error:
        save(output / "summary.json", {"error": f"{type(error).__name__}: {error}"})
        raise
    finally:
        cleanup = output / "fallback-avalonia-reference-processes.json"
        require(cleanup.is_file() and drained(load(cleanup)), "unconfirmed reference cleanup")


if __name__ == "__main__":
    main()
