"""Compare one provider slice on isolated installed peers, without issuing a full-card receipt."""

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


def run(card, tools, journey, *, fallback=None, profiles=None, frameworks=("wpf",), candidate_slice=None, reference_frameworks=None, scope="owned-reads", maintained_foreground=False, qualification_stage=None):
    sha = os.environ.get("GITHUB_SHA", "")
    require_runner(sha)
    env = os.environ
    allowed_stages = {'reads': 'owned-reads', 'controls': 'owned-window-states', 'foreground': 'owned-window-states', 'foreground-denial': 'owned-window-states'}
    mode_ok = (env['PARITY_MODE'] == 'qualification' and card == 'NCD-029' and allowed_stages.get(qualification_stage) == scope
               if qualification_stage is not None else env['PARITY_MODE'] == scope)
    require(
        env["PARITY_CARD"] == card and scope in ("owned-reads", "owned-window-states") and mode_ok,
        "wrong hosted diagnostic scope",
    )
    if profiles is None:
        profiles = diagnostic_profiles(env.get("PARITY_READ_PROFILE", "both"))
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
    projects = {"wpf": "ProviderAttachFixture", "winforms": "SmokeTestApp", "avalonia": "AvaloniaSmokeApp"}
    require(frameworks and set(frameworks) <= projects.keys() and len(set(frameworks)) == len(frameworks),
            "invalid fixture set")
    fixtures = {f: inside(scratch / projects[f] / (projects[f] + ".dll")) for f in frameworks}
    require(candidate_slice in (None, "invoke-pins", "named-no-id", "named-scope", "selected-read", "duplicate-ids", "invoke-reply-loss"), "unknown candidate-only slice")
    if candidate_slice == "invoke-reply-loss":
        require(card == "NCD-030" and profiles == ("primary",) and frameworks == ("wpf",) and tuple(tools) == ("ui_invoke",),
                "reply loss requires one native primary WPF invoke")
    if reference_frameworks is None:
        reference_frameworks = () if candidate_slice else frameworks
    require(set(reference_frameworks) <= set(frameworks) and not (candidate_slice and reference_frameworks), "wrong reference fixture set")
    reference_bridge = None if not reference_frameworks else inside(scratch / "reference-bridge/FlaUIBridge.exe")
    stamp = identity(package, sha, env["PARITY_RUNNER_IMAGE"], run_id, attempt, job_id, paired=bool(reference_frameworks))
    stamp.update(
        card=card,
        scope=scope,
        requestedProfiles=list(profiles),
        requestedReferenceFrameworks=list(reference_frameworks),
        productStatus="NOT_QUALIFIED",
        fixtureDigests={framework: sha256(fixture) for framework, fixture in fixtures.items()},
        referenceBridgeSha256=sha256(reference_bridge) if reference_bridge is not None else None,
        stockDebuggerSha256=sha256(adapter),
    )
    if frameworks == ("wpf",):
        stamp["fixtureSha256"] = stamp["fixtureDigests"]["wpf"]
    stamp["journey"] = "invoke-reply-loss" if candidate_slice == "invoke-reply-loss" else env.get("PARITY_STATE_CASE")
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
    reference = None
    if reference_frameworks:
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
        stamp["wheelSha256"] = DIGEST
    candidate = unpack(package, root / "candidate")
    bridge = (candidate.parent / "bridge/FlaUIBridge.exe").resolve(strict=True)
    require(
        sha256(candidate) == stamp["hostSha256"] and bridge != reference_bridge,
        "wrong installed product or bridge",
    )
    stamp.update(candidateBridgeSha256=sha256(bridge), candidatePinsOnly=candidate_slice == "invoke-pins", candidateOnlySlice=candidate_slice)
    save(output / "identity.json", stamp)
    sdk = shutil.which("dotnet")
    if sdk is None:
        raise ValueError("no .NET runtime for the fixture")
    runtime = fixture_runtime(Path(sdk).resolve(strict=True), root / "fixture-runtime")
    errors = {}
    completed = set()
    for profile, callback in (("primary", journey), ("fallback", fallback or journey)):
        if profile not in profiles:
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
        for framework, fixture in fixtures.items():
            cell = profile if framework == "wpf" else f"{profile}-{framework}"
            sides = {}
            for side, entry, helper in (
                ("reference", reference, reference_bridge if selected else None),
                ("candidate", host, selected),
            ):
                if side == "reference" and framework not in reference_frameworks:
                    continue
                label = ("fallback-" if profile == "fallback" else "") + framework + "-" + side
                try:
                    sides[side] = asyncio.run(
                        capture_side(
                            side,
                            framework,
                            (fixture, entry, helper, adapter, runtime),
                            root / (f"{profile}-{side}" if card == "NCD-029" else f"{profile}-{framework}-{side}"),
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
            if candidate_slice == "duplicate-ids" and "candidate" in sides:
                captured = sides["candidate"].rows
                require(set(captured) == {"tool:" + name for name in tools}, "incomplete duplicate-action observations")
                save(output / f"{cell}-duplicate-ids.json", {key: {"calls": row["raw"], "facts": row["facts"]} for key, row in captured.items()})
            elif candidate_slice and "candidate" in sides:
                require(len(tools) == 1, "candidate-only diagnostic must identify one tool")
                row = sides["candidate"].rows["tool:" + tools[0]]
                suffix = "pins" if candidate_slice == "invoke-pins" else candidate_slice
                save(output / f"{cell}-{suffix}.json", {"framework": framework, "profile": profile,
                                                  "calls": row["raw"], "facts": row["facts"]})
            if not candidate_slice and framework not in reference_frameworks and "candidate" in sides:
                captured = sides["candidate"].rows
                save(output / f"{cell}-candidate.json", {key: {"calls": row["raw"], "facts": row["facts"]} for key, row in captured.items()})
            if set(sides) == {"reference", "candidate"}:
                try:
                    save(
                        output / f"{cell}-comparison.json",
                        compare_pair(sides["reference"], sides["candidate"], tools),
                    )
                    completed.add((profile, framework))
                except ValueError as exc:
                    errors[cell] = str(exc)
    if card == "NCD-030":
        from .native_provider_coverage import request_coverage

        save(output / "request-coverage.json", request_coverage(output, stamp))
    save(
        output / "summary.json",
        {
            **stamp,
            "errors": errors,
            "comparedCells": sorted(p.name.removesuffix("-comparison.json") for p in output.glob("*-comparison.json")),
            "comparedProfiles": [
                p for p in ("primary", "fallback") if all((p, f) in completed for f in frameworks)
            ],
        },
    )
    require(not errors, f"installed read discrepancies: {errors}")
    if candidate_slice in ("named-no-id", "named-scope", "duplicate-ids"):
        require(profiles == ("primary",) and frameworks == ("wpf",) and
                (output / f"primary-{candidate_slice}.json").is_file(), "missing primary WPF named receiver observation")
    if candidate_slice == "selected-read":
        require(frameworks == ("wpf",) and set(profiles) == {"primary", "fallback"} and
                all((output / f"{profile}-selected-read.json").is_file() for profile in profiles), "missing selected-row provider")
    if candidate_slice == "invoke-pins":
        require({p.name for p in output.glob("*-pins.json")} ==
                {f"{profile}-{f}-pins.json" for profile in ("primary", "fallback") for f in frameworks},
                "missing candidate replacement observations")
