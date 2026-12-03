"""Compare installed WPF clients once per backend; qualify only complete monitor evidence."""

import asyncio
import json
import subprocess
import os
import shutil
from pathlib import Path

from .installed_python_reference import (
    DIGEST,
    REFERENCE,
    compare,
    fetch_wheel,
    install_and_capture,
    release_dependencies,
)
from .native_replacement_bootstrap import unpack
from .native_replacement_verify import identity, load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_runner import capture_side, fixture_runtime


def drained(record):
    return (
        isinstance(record, dict)
        and set(record) == {"peer", "decoy"}
        and all(
            isinstance(row, dict)
            and type(row.get("pid")) is int
            and row["pid"] > 0
            and type(row.get("exit_code")) is int and row["exit_code"] == 0
            and row.get("forced") is False
            and type(row.get("remaining_observed_processes")) is int
            and row["remaining_observed_processes"] == 0
            for row in record.values()
        )
    )


def compare_pair(left, right, tools):
    required = {"tool:" + name for name in tools}
    require(
        required and required <= left.rows.keys() and left.rows.keys() == right.rows.keys(),
        "missing or unmatched installed observations",
    )
    return left.merge(right, sorted(left.rows))


def run(card, tools, journey, *, fallback=None, after_stop=None):
    sha = os.environ.get("GITHUB_SHA", "")
    require_runner(sha)
    env = os.environ
    mode = env["PARITY_MODE"]
    qualifying = card == "NCD-035" and mode == "qualification"
    lifetime_only = card == "NCD-035" and mode == "monitor-lifetime"
    require(
        env["PARITY_CARD"] == card and (mode == "owned-reads" or qualifying or lifetime_only),
        "wrong hosted read scope",
    )
    run_id, attempt, job_id = (
        int(env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "PARITY_JOB_ID")
    )
    scratch = Path(env["PARITY_SCRATCH"]).resolve(strict=True)
    require(
        scratch
        == Path(env["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{run_id}-{attempt}",
        "unowned scratch",
    )

    def inside(path):
        path = Path(path).resolve(strict=True)
        require(
            path.is_file() and path.is_relative_to(scratch),
            f"input outside disposable scratch: {path.name}",
        )
        return path

    package, adapter = inside(env["PARITY_PACKAGE"]), inside(env["PARITY_DEBUGGER"])
    fixture = inside(scratch / "ProviderAttachFixture/ProviderAttachFixture.dll")
    reference_bridge = inside(scratch / "reference-bridge/FlaUIBridge.exe")
    stamp = identity(package, sha, env["PARITY_RUNNER_IMAGE"], run_id, attempt, job_id)
    stamp.update(
        card=card,
        scope=mode,
        productStatus="NOT_QUALIFIED",
        fixtureSha256=sha256(fixture),
        referenceBridgeSha256=sha256(reference_bridge),
        stockDebuggerSha256=sha256(adapter),
    )
    root = scratch / "installed-read"
    output = scratch / ("evidence" if qualifying else "read-diagnostic")
    root.mkdir()
    output.mkdir()
    wheel = fetch_wheel(root)
    compare(
        REFERENCE,
        install_and_capture(root / "released", wheel, release_dependencies(root), adapter),
    )
    reference = (root / "released/env/Scripts/netcoredbg-mcp.exe").resolve(strict=True)
    if qualifying:
        python = reference.with_name("python.exe")
        data = subprocess.run([python, "-I", Path(__file__).with_name("native_snapshot_reference_retention.py")],
                              cwd=root, check=True, capture_output=True, timeout=30)
        save(output / "reference-retention.json", json.loads(data.stdout))
    candidate = unpack(package, root / "candidate")
    bridge = (candidate.parent / "bridge/FlaUIBridge.exe").resolve(strict=True)
    require(
        sha256(candidate) == stamp["hostSha256"] and bridge != reference_bridge,
        "wrong installed product or bridge",
    )
    stamp.update(wheelSha256=DIGEST, candidateBridgeSha256=sha256(bridge))
    save(output / "identity.json", stamp)
    sdk = shutil.which("dotnet")
    if sdk is None:
        raise ValueError("no .NET runtime for the fixture")
    runtime = fixture_runtime(Path(sdk).resolve(strict=True), root / "fixture-runtime")
    errors = {}
    from .native_monitor_lifetime import Lifetime, verify as verify_lifetime

    lifetime_results = {}
    for profile, callback in (("primary", journey), ("fallback", fallback or journey)):
        if lifetime_only and profile != "primary":
            continue
        host, selected = candidate, bridge
        if profile == "fallback":
            host = unpack(package, root / "optional-bridge-install")
            require(sha256(host) == stamp["hostSha256"], "different optional-bridge apphost")
            installed_bridge = host.parent / "bridge/FlaUIBridge.exe"
            require(
                sha256(installed_bridge) == stamp["candidateBridgeSha256"],
                "different optional bridge bytes",
            )
            installed_bridge.rename(
                root / "parked-fixture-bridge.exe"
            )  # The separate disposable install only.
            selected = None
        sides = {}
        for side, entry, helper in (
            ("reference", reference, reference_bridge if selected else None),
            ("candidate", host, selected),
        ):
            label = ("fallback-" if profile == "fallback" else "") + "wpf-" + side
            paths = (fixture, entry, helper, adapter, runtime)
            lifetime = Lifetime(side, paths, root / ("lifetime-" + side), output) if profile == "primary" and (qualifying or lifetime_only) else None
            if lifetime_only:
                try:
                    asyncio.run(lifetime.standalone())
                    lifetime_results[side] = verify_lifetime(lifetime.trace)
                except Exception as exc:
                    errors[label] = f"{type(exc).__name__}: {exc}"
                    save(output / f"{label}-error.json", {"error": errors[label]})
                finally:
                    save(output / f"lifetime-{side}.json", lifetime.trace)
                owners = lifetime.trace["peers"]
                require(owners and all(row.get("exit_code") == 0 and row.get("forced") is False
                                      and row.get("remaining_observed_processes") == 0 for row in owners.values()),
                        f"{label}: registration cleanup unconfirmed; no further fixture may start")
                continue
            try:
                sides[side] = asyncio.run(
                    capture_side(
                        side,
                        "wpf",
                        paths,
                        root / f"{profile}-{side}",
                        output,
                        {},
                        profile,
                        journey=callback,
                        tools=tools,
                        after_stop=after_stop,
                        reopen=lifetime.reopen if lifetime is not None else None,
                    )
                )
                if lifetime is not None:
                    lifetime_results[side] = verify_lifetime(lifetime.trace)
            except Exception as exc:
                errors[label] = f"{type(exc).__name__}: {exc}"
                save(output / f"{label}-error.json", {"error": errors[label]})
            finally:
                if lifetime is not None:
                    save(output / f"lifetime-{side}.json", lifetime.trace)
            cleanup = output / f"{label}-processes.json"
            require(
                cleanup.is_file() and drained(load(cleanup)),
                f"{label}: cleanup unconfirmed; no further fixture may start",
            )
        if set(sides) == {"reference", "candidate"}:
            try:
                save(
                    output / f"{profile}-comparison.json",
                    compare_pair(sides["reference"], sides["candidate"], tools),
                )
            except ValueError as exc:
                errors[profile] = str(exc)
    if (qualifying or lifetime_only) and (set(lifetime_results) != {"reference", "candidate"}
            or lifetime_results["reference"] != lifetime_results["candidate"]):
        errors["lifetimes"] = "incomplete or different installed-client EOF and session-retirement outcomes"
    save(
        output / "summary.json",
        {
            **stamp,
            "errors": errors,
            "verifiedSessionLifetimes": lifetime_results,
            "comparedProfiles": [
                p for p in ("primary", "fallback") if (output / f"{p}-comparison.json").is_file()
            ],
        },
    )
    require(not errors, f"installed read discrepancies: {errors}")
    if qualifying:
        from .native_monitor_receipt import write_evidence

        write_evidence(output, stamp)


def emit_monitor_receipt():
    from .native_monitor_receipt import receipt

    env = os.environ
    sha = env["GITHUB_SHA"]
    require_runner(sha)
    require(
        env["PARITY_CARD"] == "NCD-035" and env["PARITY_MODE"] == "qualification",
        "wrong receipt scope",
    )
    run_id, attempt, job_id = (
        int(env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "PARITY_JOB_ID")
    )
    output = Path(env["PARITY_SCRATCH"]) / "evidence"
    stamp = load(output / "identity.json")
    expected = identity(
        Path(env["PARITY_PACKAGE"]), sha, env["PARITY_RUNNER_IMAGE"], run_id, attempt, job_id
    )
    expected.update(card="NCD-035", scope="qualification")
    require(
        all(stamp.get(k) == v for k, v in expected.items()),
        "evidence does not belong to this installed package and job",
    )
    receipt(output, stamp, env["PARITY_ARCHIVE_DIGEST"].removeprefix("sha256:"))


if __name__ == "__main__":
    emit_monitor_receipt()
