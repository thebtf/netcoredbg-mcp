"""Run one WPF diagnostic slice on each installed backend; never issue a full-card receipt."""

import asyncio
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
            and row.get("exit_code") == 0
            and row.get("forced") is False
            and row.get("remaining_observed_processes") == 0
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


def diagnostic_profiles(selection):
    if selection == "both":
        return ("primary", "fallback")
    if selection in ("primary", "fallback"):
        return (selection,)
    raise ValueError(f"unknown installed backend: {selection!r}")


def run(card, tools, journey, *, fallback=None, scope="owned-reads", maintained_foreground=False, qualification_stage=None):
    sha = os.environ.get("GITHUB_SHA", "")
    require_runner(sha)
    env = os.environ
    allowed_stages = {'reads': 'owned-reads', 'controls': 'owned-window-states', 'foreground': 'owned-window-states', 'foreground-denial': 'owned-window-states'}
    mode_ok = (env['PARITY_MODE'] == 'qualification' and card == 'NCD-029' and allowed_stages.get(qualification_stage) == scope
               if qualification_stage is not None else env['PARITY_MODE'] == scope)
    theme_effects = card == "NCD-032" and scope == "theme-effects"
    require(
        env["PARITY_CARD"] == card and (scope in ("owned-reads", "owned-window-states") or theme_effects) and mode_ok,
        "wrong hosted diagnostic scope",
    )
    profiles = diagnostic_profiles(env.get("PARITY_READ_PROFILE", "both"))
    if theme_effects:
        require(profiles == ("primary", "fallback"), "theme diagnostic requires both installed backends")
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
        scope=scope,
        requestedProfiles=list(profiles),
        productStatus="NOT_QUALIFIED",
        fixtureSha256=sha256(fixture),
        referenceBridgeSha256=sha256(reference_bridge),
        stockDebuggerSha256=sha256(adapter),
    )
    stamp["journey"] = env.get("PARITY_STATE_CASE")
    root = scratch / ("installed-foreground" if maintained_foreground else "installed-read")
    output = scratch / "read-diagnostic"
    if maintained_foreground: output /= "foreground"
    cached = scratch / "installed-read"
    if qualification_stage:
        require(profiles == ('primary', 'fallback'), 'qualification requires both installed backends')
        root = scratch / ('qualification-' + qualification_stage)
        output = scratch / 'evidence' / 'raw' / qualification_stage
        cached = scratch / 'qualification-reads'
    root.mkdir(); output.mkdir(parents=True)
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
        require(env.get("PARITY_STATE_CASE") in ("foreground", "foreground-denial") and tuple(tools) == ("ui_bring_to_front",), "wrong maintained foreground scope")
        reference, maintained_bridge, active_reference = maintained_install(root, dependencies, 'primary' in profiles)
        stamp["activeReference"] = active_reference
        if maintained_bridge is not None: reference_bridge = maintained_bridge
    else:
        reference = (reference_root / "released/env/Scripts/netcoredbg-mcp.exe").resolve(strict=True)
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
    for profile in profiles:
        callback = (fallback or journey) if profile == "fallback" else journey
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
            try:
                sides[side] = asyncio.run(
                    capture_side(
                        side,
                        "wpf",
                        (fixture, entry, helper, adapter, runtime),
                        root / f"{profile}-{side}",
                        output,
                        {},
                        profile,
                        journey=callback,
                        tools=tools,
                    )
                )
            except Exception as exc:
                errors[label] = f"{type(exc).__name__}: {exc}"
                save(output / f"{label}-error.json", {"error": errors[label]})
            cleanup = output / f"{label}-processes.json"
            require(
                cleanup.is_file() and drained(load(cleanup)),
                f"{label}: cleanup unconfirmed; no further fixture may start",
            )
            if theme_effects:
                require(label not in errors, f"{label}: theme proof interrupted; no further fixture may start: {errors}")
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
    save(
        output / "summary.json",
        {
            **stamp,
            "errors": errors,
            "comparedProfiles": [
                p for p in profiles if (output / f"{p}-comparison.json").is_file()
            ],
        },
    )
    require(not errors, f"installed read discrepancies: {errors}")
