"""Compare installed WPF clients once per backend; qualify only complete monitor evidence."""

import asyncio
import json
import os
import shutil
import subprocess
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
from .native_window_discovery_runner import capture_side, exited_cleanly, fixture_runtime


def drained(record):
    return (
        isinstance(record, dict)
        and set(record) == {"peer", "decoy"}
        and all(exited_cleanly(row) for row in record.values())
    )


def compare_pair(left, right, tools):
    required = {"tool:" + name for name in tools}
    require(
        required and required <= left.rows.keys() and left.rows.keys() == right.rows.keys(),
        "missing or unmatched installed observations",
    )
    return left.merge(right, sorted(left.rows))


def diagnostic_profiles(selection):
    if selection == "both":
        return ("primary", "fallback")
    if selection in ("primary", "fallback"):
        return (selection,)
    raise ValueError(f"unknown installed backend: {selection!r}")


def run(card, tools, journey, *, fallback=None, scope="owned-reads", maintained_foreground=False,
        qualification_stage=None, after_stop=None, primary_only=False, prior_bridge=False):
    sha = os.environ.get("GITHUB_SHA", "")
    require_runner(sha)
    env = os.environ
    mode = env["PARITY_MODE"]
    qualifying = card == "NCD-035" and mode == "qualification"
    lifetime_only = card == "NCD-035" and mode == "monitor-lifetime"
    allowed_stages = {
        'reads': 'owned-reads',
        'controls': 'owned-window-states',
        'foreground': 'owned-window-states',
        'foreground-denial': 'owned-window-states',
    }
    mode_ok = (
        env['PARITY_MODE'] == 'qualification' and card == 'NCD-029'
        and allowed_stages.get(qualification_stage) == scope
        if qualification_stage is not None
        else env['PARITY_MODE'] == scope
        or (card == 'NCD-035' and env['PARITY_MODE'] in ('qualification', 'monitor-lifetime'))
    )
    require(
        env["PARITY_CARD"] == card and scope in ("owned-reads", "owned-window-states") and mode_ok
        and (not primary_only or scope == 'owned-reads'),
        "wrong hosted diagnostic scope",
    )
    profiles = diagnostic_profiles(env.get("PARITY_READ_PROFILE", "both"))
    require(
        not (qualification_stage or maintained_foreground) or profiles == ('primary', 'fallback'),
        'qualification requires both installed backends',
    )
    if primary_only or lifetime_only:
        profile_calls = [("primary", journey)]
        if prior_bridge and primary_only:
            profile_calls.append(("configured-prior", journey))
    else:
        profile_calls = [(name, (fallback or journey) if name == "fallback" else journey) for name in profiles]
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
        scope=mode if card == "NCD-035" else scope,
        requestedProfiles=[name for name, _ in profile_calls],
        productStatus="NOT_QUALIFIED",
        fixtureSha256=sha256(fixture),
        referenceBridgeSha256=sha256(reference_bridge),
        stockDebuggerSha256=sha256(adapter),
    )
    stamp["journey"] = env.get("PARITY_STATE_CASE")
    previous_bridge = inside(scratch / 'prior-bridge/FlaUIBridge.exe') if prior_bridge else None
    if previous_bridge is not None:
        stamp['priorBridgeSha256'] = sha256(previous_bridge)
    if primary_only:
        stamp["diagnostic"] = "late-snapshot-selection" if prior_bridge else "large-snapshot-acquisition"
    root = scratch / ("installed-foreground" if maintained_foreground else "installed-read")
    output = scratch / ("evidence" if qualifying else "read-diagnostic")
    if maintained_foreground:
        output /= "foreground"
    cached = scratch / "installed-read"
    if qualification_stage:
        root = scratch / ('qualification-' + qualification_stage)
        output = scratch / 'evidence' / 'raw' / qualification_stage
        cached = scratch / 'qualification-reads'
    root.mkdir()
    output.mkdir(parents=True)
    reference_root = root
    if (maintained_foreground or qualification_stage) and (cached / "released/captured").is_dir():
        from .installed_python_reference import WHEEL
        require(sha256(cached / WHEEL) == DIGEST, "wrong immutable published wheel in this run")
        compare(REFERENCE, cached / "released/captured")
        dependencies = cached / 'lock/dependencies.txt'
        reference_root = cached
    else:
        wheel = fetch_wheel(root)
        dependencies = release_dependencies(root)
        compare(REFERENCE, install_and_capture(root / "released", wheel, dependencies, adapter))
    if maintained_foreground:
        from .native_foreground_consumer import maintained_install
        require(
            env.get("PARITY_STATE_CASE") in ("foreground", "foreground-denial")
            and tuple(tools) == ("ui_bring_to_front",),
            "wrong maintained foreground scope",
        )
        reference, maintained_bridge, active_reference = maintained_install(root, dependencies, 'primary' in profiles)
        stamp["activeReference"] = active_reference
        if maintained_bridge is not None:
            reference_bridge = maintained_bridge
    else:
        reference = (reference_root / "released/env/Scripts/netcoredbg-mcp.exe").resolve(strict=True)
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
    primary_reference = None
    for profile, callback in profile_calls:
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
        if profile == "configured-prior":
            require(primary_reference is not None, "missing reference selection witness")
            sides["reference"] = primary_reference
            peers = [("candidate", host, previous_bridge)]
        else:
            peers = [("reference", reference, reference_bridge if selected else None), ("candidate", host, selected)]
        for side, entry, helper in peers:
            label = (profile + "-" if profile != "primary" else "") + "wpf-" + side
            paths = (fixture, entry, helper, adapter, runtime)
            lifetime = Lifetime(side, paths, root / ("lifetime-" + side), output) if profile == "primary" and (qualifying or lifetime_only) else None
            if lifetime_only:
                require(lifetime is not None, f"{label}: monitor lifetime requires the primary profile")
                try:
                    asyncio.run(lifetime.standalone())
                    lifetime_results[side] = verify_lifetime(lifetime.trace)
                except Exception as exc:
                    errors[label] = f"{type(exc).__name__}: {exc}"
                    save(output / f"{label}-error.json", {"error": errors[label]})
                finally:
                    save(output / f"lifetime-{side}.json", lifetime.trace)
                owners = lifetime.trace["peers"]
                require(set(owners) == {"A", "B"} and all(exited_cleanly(row) for row in owners.values()),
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
                        configured_bridge=profile == "configured-prior",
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
        if profile == "primary":
            primary_reference = sides.get("reference")
        if set(sides) == {"reference", "candidate"}:
            try:
                if maintained_foreground:
                    from .native_foreground_consumer import compare_foreground
                    comparison = compare_foreground(sides["reference"], sides["candidate"])
                else:
                    comparison = compare_pair(sides["reference"], sides["candidate"], tools)
                save(output / f"{profile}-comparison.json", comparison)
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
                name for name, _ in profile_calls if (output / f"{name}-comparison.json").is_file()
            ],
        },
    )
    require(not errors, f"installed read discrepancies: {errors}")
    if qualifying:
        from .native_monitor_receipt import CELLS, SIDES, Capture, verify_selector_options, write_evidence

        capture = Capture(output, stamp)
        for cell in CELLS:
            for side in SIDES:
                verify_selector_options(capture.peer_calls(cell, side), cell)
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
