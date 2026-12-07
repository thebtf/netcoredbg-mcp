"""Run the paired installed WPF stealth witness on a disposable Windows desktop."""

import asyncio
import os
import shutil
from contextlib import AsyncExitStack
from pathlib import Path

from .installed_python_reference import DIGEST
from .installed_reference_consumer import PROTOCOL
from .native_installed_pair import owned_scratch
from .native_replacement_probe import RecordingWire
from .native_replacement_verify import require, save, sha256
from .native_stealth_launch_consumer import (
    TOOLS,
    ForegroundSamples,
    TimedWire,
    await_stage,
    launch,
    matches,
)
from .native_target_binding_consumer import require_runner
from .native_window_discovery_runner import (
    exited_cleanly,
    installed_entry,
    managed,
    private_environment,
)

CASES = ("positive", "foreign", "destination")
ROLES = ("original", "foreign", "target")


def hosted_scratch(sha, scratch):
    require_runner(sha)
    require(
        os.environ.get("PARITY_CARD") == "NCD-037"
        and os.environ.get("PARITY_STEALTH_HOSTED") == "1",
        "Hosted WPF witness requires the isolated NCD-037 desktop job",
    )
    run = int(os.environ["GITHUB_RUN_ID"])
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    scratch = Path(scratch).resolve(strict=True)
    require(
        scratch == owned_scratch("037-lifecycle", "windows-x64", run, attempt),
        "Hosted desktop witness scratch is outside the active job",
    )
    return scratch


def under(scratch, path, *, is_file=True):
    path = Path(path).resolve(strict=is_file)
    require(
        path.is_relative_to(scratch) and path != scratch and (not is_file or path.is_file()),
        f"Input or output is outside the hosted job scratch: {path}",
    )
    return path


def fixture_env(env, directory, role):
    hosted = {
        key: env[key] for key in ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "GITHUB_REPOSITORY")
    }
    return {
        **hosted,
        "NATIVE_STEALTH_FIXTURE_ROLE": role,
        "NATIVE_STEALTH_FIXTURE_DIR": str(directory),
    }


async def capture_cell(
    side, case, workspace, output, host, fixture, bridge, debugger, runtime, custody
):
    candidate = side == "candidate"
    label = f"{side}-{case}"
    dirs = {role: workspace / role for role in ROLES}
    for directory in dirs.values():
        directory.mkdir(parents=True)
    env = private_environment(workspace, host, debugger, None if candidate else bridge, runtime)
    if candidate:
        require(
            shutil.which("python", path=env["PATH"]) is None,
            "native PATH is not isolated from Python",
        )
        command, env = installed_entry(host, env, fixture, bridge, output / f"{label}-setup.json")
        env["NETCOREDBG_MCP_WINDOW_TRACE"] = "1"
        env["NETCOREDBG_MCP_ARTIFACT_ROOT"] = str(workspace / "artifacts")
    else:
        command = [host, "--project", fixture.parent]
    samples = ForegroundSamples()
    stderr = output / f"{label}-peer.stderr"
    frames = []
    proof = None
    try:
        async with AsyncExitStack() as stack:
            witnesses = {}
            for role in ("foreign", "original"):
                stream = stack.enter_context((output / f"{label}-{role}.stderr").open("wb"))
                custody[role] = {}
                process, _ = await stack.enter_async_context(
                    managed(
                        [fixture.with_suffix(".exe")],
                        workspace,
                        {**env, **fixture_env(env, dirs[role], role)},
                        stream,
                        custody[role],
                        decoy_dir=dirs[role],
                    )
                )
                ready = await await_stage(dirs[role], "ready")
                witnesses[role] = ready
                samples.track(ready, process.pid)
                if role == "foreign":
                    require(
                        not ready["visible"] and ready["hwnd"] == 0,
                        "foreign fixture was not initially gated",
                    )
                else:
                    require(
                        ready["visible"] and ready["hwnd"] > 0,
                        "isolated original GUI head did not start",
                    )
                    window = samples.window(ready["hwnd"])
                    require(
                        window["pid"] == process.pid
                        and matches(samples.take("original-ready"), window),
                        "isolated original GUI head could not acquire its own foreground",
                    )
            custody["peer"] = {}
            stream = stack.enter_context(stderr.open("wb"))
            peer, seen = await stack.enter_async_context(
                managed(
                    command,
                    fixture.parent,
                    env,
                    stream,
                    custody["peer"],
                    on_eof=lambda tail: transport.accept_tail(tail),
                )
            )
            transport = RecordingWire(peer)
            frames = transport.frames
            wire = TimedWire(transport)
            hello = await transport.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL,
                    "clientInfo": {"name": "hosted-stealth-witness", "version": "1"},
                    "capabilities": {},
                },
            )
            require(hello.get("protocolVersion") == PROTOCOL, "unexpected negotiated MCP protocol")
            await transport.send(method="notifications/initialized", params={})
            tools, _, _ = await transport.catalog("tools/list", "tools", "name")
            required = TOOLS | ({"ui_bring_to_front"} if candidate else set())
            require(
                required <= tools.keys(), f"installed peer lacks {sorted(required - tools.keys())}"
            )
            watch = asyncio.create_task(samples.watch())
            try:
                async with asyncio.timeout(60):
                    original = samples.window(witnesses["original"]["hwnd"])
                    proof = await launch(
                        wire,
                        samples,
                        dirs,
                        fixture,
                        peer,
                        seen,
                        original,
                        witnesses["foreign"],
                        candidate=candidate,
                        case=case,
                        env=lambda d, r: fixture_env(env, d, r),
                        stderr=stderr,
                        hd=output / f"{label}-hd.png",
                    )
            finally:
                watch.cancel()
                try:
                    await watch
                except asyncio.CancelledError:
                    pass
        require(
            set(custody) == {"peer", "original", "foreign"}
            and all(map(exited_cleanly, custody.values())),
            "hosted peer and fixture processes did not exit naturally on stop/EOF",
        )
        images = {Path(path).resolve() for path in custody["peer"]["images"]}
        require(debugger in images, "installed peer did not run the pinned stock debugger")
        if candidate:
            require(
                not any(path.name.lower().startswith(("python", "pypy")) for path in images),
                "native peer launched Python",
            )
        target_pid = proof["target"]["pid"]
        require(
            any(row["pid"] == target_pid for row in custody["peer"]["inventory"]),
            "target lifetime did not appear in the process custody record",
        )
        save(output / f"{label}-proof.json", proof)
        return proof
    finally:
        samples.close()
        save(output / f"{label}-wire.json", frames)
        save(output / f"{label}-foreground.json", samples.rows)
        save(output / f"{label}-custody.json", custody)
        for role, directory in dirs.items():
            path = directory / "stealth-observations.jsonl"
            if path.is_file():
                shutil.copyfile(path, output / f"{label}-{role}-fixture.jsonl")


async def capture_pair(
    *,
    sha,
    job_id,
    scratch,
    output,
    candidate,
    reference,
    fixture,
    debugger,
    reference_bridge,
    runtime,
):
    """Witness already installed peers and retain original evidence even on failure."""
    scratch = hosted_scratch(sha, scratch)
    require(type(job_id) is int and job_id > 0, "Missing active lifecycle job identity")
    output = under(scratch, output, is_file=False)
    candidate, reference, fixture, debugger, reference_bridge, runtime = (
        under(scratch, p)
        for p in (candidate, reference, fixture, debugger, reference_bridge, runtime)
    )
    bridge = under(scratch, candidate.parent / "bridge/FlaUIBridge.exe")
    require(
        candidate != reference and bridge != reference_bridge,
        "comparison must use separate installed peers and bridges",
    )
    under(scratch, fixture.with_suffix(".exe"))
    output.mkdir(parents=True)
    work = scratch / "installed-stealth-witness"
    work.mkdir()
    save(
        output / "identity.json",
        {
            "sourceSha": sha,
            "wheelSha256": DIGEST,
            "hostSha256": sha256(candidate),
            "stockDebuggerSha256": sha256(debugger),
            "fixtureSha256": sha256(fixture),
            "fixtureLauncherSha256": sha256(fixture.with_suffix(".exe")),
            "candidateBridgeSha256": sha256(bridge),
            "referenceBridgeSha256": sha256(reference_bridge),
            "referenceEntrySha256": sha256(reference),
            "runId": int(os.environ["GITHUB_RUN_ID"]),
            "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
            "jobId": job_id,
        },
    )
    results, failures = {}, {}
    for side, host, selected_bridge in (
        ("reference", reference, reference_bridge),
        ("candidate", candidate, bridge),
    ):
        for case in CASES:
            label = f"{side}-{case}"
            custody = {}
            try:
                results[label] = await capture_cell(
                    side,
                    case,
                    work / label,
                    output,
                    host,
                    fixture,
                    selected_bridge,
                    debugger,
                    runtime,
                    custody,
                )
            except Exception as exc:
                failures[label] = f"{type(exc).__name__}: {exc}"
                save(output / f"{label}-failure.json", {"error": failures[label]})
                require(
                    all(row.get("remaining_observed_processes") == 0 for row in custody.values()),
                    f"Unconfirmed process cleanup in {label}. No other desktop cell was started.",
                )
    save(
        output / "results.json",
        {
            "status": "UNQUALIFIED" if failures else "OBSERVED",
            "cases": results,
            "failures": failures,
        },
    )
    require(not failures, f"Hosted WPF stealth witness did not qualify: {failures}")
    return results
