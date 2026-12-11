"""Compare installed provider and monitor clients on isolated owned fixtures."""

import asyncio
import json
import os
import shutil
import subprocess
from contextlib import nullcontext
from functools import partial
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


def save_boundary_diagnostic(output, label, side, rows) -> None:
    from .native_provider_evidence import bind_stage_rows, original_tool_pairs, replay_provider_boundary_stage, require_single_lifetime
    from .native_window_discovery_consumer import state
    with (output / f"{label}-fixture-witnesses.jsonl").open(encoding="utf-8") as handle:
        samples = [json.loads(line) for line in handle]
    first = next(mark["observation"] for mark in samples if mark["label"] == "provider-boundaries/invalid-mode")
    bound = state(first, required=("main",))
    wire = load(output / f"{label}-wire.json")
    originals = original_tool_pairs(wire)
    with (output / f"{label}-decoy-witnesses.jsonl").open(encoding="utf-8") as handle:
        origins = bind_stage_rows(rows, originals, map(json.loads, handle), bound)
    wire_lifetime = require_single_lifetime(originals, origins)
    replay_provider_boundary_stage(rows, origins, originals, (samples, bound), side, wire=wire)
    save(output / f"{label}-provider-boundaries.json", {"cases": rows, "origins": origins, "lifetime": wire_lifetime})


def diagnostic_profiles(selection):
    if selection == "both":
        return ("primary", "fallback")
    if selection in ("primary", "fallback"):
        return (selection,)
    raise ValueError(f"unknown installed backend: {selection!r}")


def candidate_reference_frameworks(card, tools, profiles, frameworks, candidate_slice, reference_frameworks):
    require(candidate_slice in (None, "invoke-pins", "first-named", "named-no-id", "named-scope", "selected-read",
                                "duplicate-ids", "invoke-reply-loss", "invoke-cancel", "click", "click-remaining", "click-window-name", "click-foreground-order", "click-foreground-control",
                                "physical-click", "minimized-click-corrective", "element-gestures",
                                "owned-drag", "drag-modifier-drift", "owned-hover", "scoped-keys", "owned-text-keys",
                                "owned-text-long-batch", "fallback-text-shortcut", "fallback-scoped-click", "literal-prompt-grid", "literal-prompt-open"),
            "unknown candidate-only slice")
    if candidate_slice in ("invoke-reply-loss", "invoke-cancel", "first-named"):
        expected = ("wpf", "winforms", "avalonia") if candidate_slice == "first-named" else ("wpf",)
        require(card == "NCD-030" and profiles == ("primary",) and frameworks == expected and tuple(tools) == ("ui_invoke",),
                f"{candidate_slice} requires only native primary invoke on {', '.join(expected)}")
    if candidate_slice in ("click", "click-remaining", "click-window-name", "click-foreground-order", "click-foreground-control"):
        require(card == "NCD-031" and profiles == ("primary",) and frameworks == ("wpf",) and tuple(tools) == ("ui_click",),
                "selector click requires only the installed native primary WPF route")
    if candidate_slice in ("physical-click", "minimized-click-corrective"):
        require(card == "NCD-031" and profiles == ("primary",) and frameworks == ("wpf",) and tuple(tools) == ("ui_click_at",),
                "physical click requires only the installed native primary WPF route")
    if candidate_slice in ("owned-drag", "drag-modifier-drift"):
        require(card == "NCD-031" and profiles == ("primary",) and frameworks == ("wpf",) and tuple(tools) == ("ui_drag",),
                "owned drag requires only the installed native primary WPF route")
    if candidate_slice == "owned-hover":
        require(card == "NCD-031" and profiles == ("primary",) and frameworks == ("wpf",) and tuple(tools) == ("ui_hover",),
                "owned hover requires only the installed native primary WPF route")
    if candidate_slice == "scoped-keys":
        require(card == "NCD-032" and profiles == ("primary",) and frameworks == ("wpf",) and tuple(tools) == ("ui_key_sequence",),
                "scoped keys require only the installed native primary WPF route")
    if candidate_slice == "literal-prompt-grid":
        require(card == "NCD-043" and profiles == ("primary",) and frameworks == ("wpf",) and
                tuple(tools) == ("start_debug", "ui_realize_virtualized_item", "ui_click", "stop_debug"),
                "literal grid prompt requires only its native primary WPF route and tools")
    if candidate_slice == "literal-prompt-open":
        from .native_protocol_prompt_open import TOOLS

        require(card == "NCD-043" and profiles == ("primary",) and frameworks == ("wpf",) and tuple(tools) == TOOLS,
                "literal Open requires only its installed primary WPF route and tools")
    if candidate_slice == "owned-text-keys":
        require(card == "NCD-032" and profiles in (("primary", "fallback"), ("fallback",)) and frameworks == ("wpf",) and
                tuple(tools) == ("ui_send_keys", "ui_send_keys_focused", "ui_send_keys_batch"),
                "owned text keys require all three native sends on both WPF profiles or on fallback alone")
    if candidate_slice == "owned-text-long-batch":
        require(card == "NCD-032" and profiles in (("primary", "fallback"), ("primary",), ("fallback",)) and
                frameworks == ("wpf",) and tuple(tools) == ("ui_send_keys_batch",),
                "long text batch requires only the installed WPF batch tool")
    if candidate_slice == "fallback-text-shortcut":
        require(card == "NCD-032" and profiles == ("fallback",) and frameworks == ("wpf",) and tuple(tools) == ("ui_send_keys",),
                "fallback shortcut requires only the installed WPF fallback targeted tool")
    if candidate_slice == "fallback-scoped-click":
        require(card == "NCD-031" and profiles == ("fallback",) and frameworks == ("wpf",) and tuple(tools) == ("ui_click",),
                "scoped fallback click requires only the installed native fallback WPF route")
    if candidate_slice == "element-gestures":
        require(card == "NCD-031" and profiles == ("primary",) and frameworks == ("wpf",) and
                tuple(tools) == ("ui_right_click", "ui_double_click"),
                "element gestures require only the installed native primary WPF route")
    if reference_frameworks is None:
        reference_frameworks = () if candidate_slice else frameworks
    require(set(reference_frameworks) <= set(frameworks) and not (candidate_slice and reference_frameworks), "wrong reference fixture set")
    return reference_frameworks


async def capture_winforms10(peers, fixture, adapter, runtime, root, output, stamp):
    from .native_provider_reads_consumer import journey

    output.mkdir()
    require(sha256(fixture) == stamp["winforms10FixtureSha256"] and sha256(adapter) == stamp["stockDebuggerSha256"],
            "WinForms ten fixture or stock adapter changed after staging")
    save(output / "identity.json", {**stamp, "journey": "selection-removal", "requestedProfiles": ["primary"],
                                    "requestedReferenceFrameworks": ["winforms"],
                                    "fixtureDigests": {"winforms": sha256(fixture)}})
    for side, entry, helper in peers:
        expected_bridge = stamp[f"{side}BridgeSha256"]
        require(sha256(helper) == expected_bridge, f"{side}: different WinForms ten bridge")
        if side == "candidate":
            require(sha256(entry) == stamp["hostSha256"], "different native WinForms ten host")
        paths = (fixture, entry, helper, adapter, runtime)
        observed = await capture_side(side, "winforms", paths, root / ("winforms10-" + side), output, {},
                                      journey=partial(journey, action_repair=True, winforms10=True), tools=("ui_select_items",))
        label = "winforms-" + side
        require(drained(load(output / f"{label}-processes.json")), f"{label}: WinForms ten cleanup unconfirmed")
        row = observed.rows["tool:ui_select_items"]
        save(output / f"{label}-selection-removal.json", {"calls": row["raw"], "facts": row["facts"]})


def _retired_read_observer(output, label):
    from .native_provider_evidence import original_tool_pairs, retired_read_cases, retired_read_facts

    async def retain_retired_reads(wire, _):
        for tool, args in retired_read_cases().items():
            await wire.request("tools/call", {"name": tool, "arguments": args})
        save(output / f"{label}-retired-reads.json", retired_read_facts(original_tool_pairs(wire.frames)))

    return retain_retired_reads


def _capture_provider_artifacts(output, label, observed, tools, framework, side, profile):
    from .native_provider_coverage import indexed_calls, replay_selected_xpath
    from .native_provider_evidence import bind_stage_rows, original_tool_pairs, require_single_lifetime
    from .native_window_discovery_consumer import state

    frames = load(output / f"{label}-wire.json")
    _, unanswered = indexed_calls(frames, tools, released_wire=True)
    require(not unanswered, f"{label}: unanswered provider calls {unanswered}")
    with (output / f"{label}-fixture-witnesses.jsonl").open(encoding="utf-8") as samples:
        fixture_samples = [json.loads(line) for line in samples]
    replay = replay_selected_xpath(frames, fixture_samples, framework, side, profile)
    for key, row in replay.items():
        captured = observed.rows[key]
        require(row["facts"] == captured["facts"] and row["calls"] == captured["raw"],
                f"{label}: selected-row replay differs from the original journey")
    save(output / f"{label}-selected-selectors.json", replay)
    stages = {key: {"facts": row["facts"], "calls": row["raw"]}
              for key, row in observed.rows.items() if not key.startswith("candidate-safety/") }
    save(output / f"{label}-provider-stages.json", stages)
    tri = stages["edges/tool:ui_toggle"]["facts"]["cases"]
    range_cases = stages["edges/tool:ui_set_value"]["facts"]["cases"]
    error = None
    if any(case.get("cycleObserved") is False for case in tri):
        error = "the hosted provider did not establish the three-state cycle"
    elif any(case.get("patternObserved") is False for case in range_cases):
        error = "the progress receiver did not establish a read-only range pattern"
    safety = {}
    if side == "candidate":
        keys = ["foreign-invoke", "wrong-root-invoke"]
        if framework != "wpf":
            keys.append("stale-pin")
            if framework == "winforms" and profile == "primary":
                keys.append("hidden-root")
        elif profile == "fallback":
            keys.append("fallback-idless-stale")
        elif profile == "primary":
            keys.extend(("idless-invoke", "held-invoke", "tool:ui_toggle", "tool:ui_expand", "tool:ui_collapse",
                         "tool:ui_set_value", "tool:ui_select_items", "unreadable-selector"))
        for case in keys:
            key = "candidate-safety/" + case
            require(key in observed.rows, f"{label}: missing provider safety case {case}")
            row = observed.rows[key]
            safety[key] = {"facts": row["facts"], "calls": row["raw"]}
        save(output / f"{label}-provider-safety.json", safety)
    original_fixture = next(row["observation"] for row in fixture_samples
                            if row["label"] == "selected-selectors/xpath:before")
    originals = original_tool_pairs(frames)
    with (output / f"{label}-decoy-witnesses.jsonl").open(encoding="utf-8") as samples:
        origins = bind_stage_rows({**stages, **safety}, originals, map(json.loads, samples),
                                  state(original_fixture, required=("main",)),
                                  fixture_journal=fixture_samples)
    lifetime_frames = require_single_lifetime(originals, origins)
    save(output / f"{label}-provider-origins.json", {"lifetime": lifetime_frames, "stages": origins})
    return error


def capture_provider_cells(profiles, fixtures, adapter, runtime, scratch, root, output, tools, *,
                           after_stop=None, decoy_environment=None):
    """Capture assembled provider profiles from explicit installed entries and fixture paths."""
    from .native_provider_argument_probe import capture_omissions, cases, require_provider_descriptors

    omitted, idle_records, errors = cases(), {}, {}

    async def at_idle(wire, catalog, side):
        require_provider_descriptors(catalog, tools, side=side)
        omissions = await capture_omissions(wire, omitted, side=side)
        idle_records[side] = {"descriptors": {name: catalog[name] for name in tools}, "omissions": omissions}

    for profile, callback, peers in profiles:
        for framework, fixture in fixtures.items():
            for side, entry, helper in peers:
                label = ("fallback-" if profile == "fallback" else "") + framework + "-" + side
                first_provider = profile == "primary" and framework == next(iter(fixtures))
                if not first_provider and side not in idle_records:
                    errors[label] = "peer did not qualify the initial idle contract; target not admitted"
                    continue
                try:
                    cell_journey = callback
                    if framework == "avalonia" and side == "reference":
                        site = (entry.parent.parent / "Lib/site-packages").resolve(strict=True)
                        require(site.is_dir() and site.is_relative_to(scratch), "unowned Avalonia reference environment")
                        cell_journey = partial(callback, reference_site_packages=site)
                    observed = asyncio.run(capture_side(
                        side, framework, (fixture, entry, helper, adapter, runtime), root / f"{profile}-{framework}-{side}",
                        output, {}, profile, journey=cell_journey, tools=tools,
                        at_idle=at_idle if first_provider else None,
                        after_stop=_retired_read_observer(output, label) if framework == "wpf" else after_stop,
                        archive_held_invoke=first_provider and framework == "wpf" and side == "candidate",
                        decoy_environment=decoy_environment,
                    ))
                    discrepancy = _capture_provider_artifacts(output, label, observed, tools, framework, side, profile)
                    if discrepancy is not None:
                        errors[label] = discrepancy
                except Exception as exc:
                    errors[label] = f"{type(exc).__name__}: {exc}"
                    save(output / f"{label}-error.json", {"error": errors[label]})
                cleanup = output / f"{label}-processes.json"
                require(cleanup.is_file() and drained(load(cleanup)),
                        f"{label}: cleanup unconfirmed; no further fixture may start")
    save(output / "idle-contract.json", idle_records)
    if set(idle_records) != {"reference", "candidate"}:
        errors["idleProviderContract"] = "incomplete installed idle comparison"
    return errors


def _install_fallback_host(package, root, stamp):
    host = unpack(package, root / "optional-bridge-install")
    require(sha256(host) == stamp["hostSha256"], "different optional-bridge apphost")
    installed_bridge = host.parent / "bridge/FlaUIBridge.exe"
    require(sha256(installed_bridge) == stamp["candidateBridgeSha256"], "different optional bridge bytes")
    installed_bridge.rename(root / "parked-fixture-bridge.exe")  # The separate disposable install only.
    return host


def run(card, tools, journey, *, fallback=None, profiles=None, frameworks=("wpf",), candidate_slice=None,
        reference_frameworks=None, scope="owned-reads", maintained_foreground=False, qualification_stage=None,
        after_stop=None, primary_only=False, prior_bridge=False, provider_idle=False, decoy_environment=None,
        compare_observations=compare_pair):
    sha = os.environ.get("GITHUB_SHA", "")
    require_runner(sha)
    env = os.environ
    mode = env["PARITY_MODE"]
    window_stage = qualification_stage or env.get("PARITY_STATE_CASE")
    grid_gestures = card == "NCD-034" and scope == "grid-row-gestures"
    theme_effects = card == "NCD-032" and scope == "theme-effects"
    scoped_keys = card == "NCD-032" and scope in ("scoped-keys", "scoped-keys-remaining", "scoped-keys-boundary") and candidate_slice == "scoped-keys"
    literal_grid = card == "NCD-043" and scope == candidate_slice == "literal-prompt-grid"
    literal_open = card == "NCD-043" and scope == candidate_slice == "literal-prompt-open"
    if literal_open:
        from .native_protocol_prompt_open import open_failure_artifact, require_literal_runner

        require_literal_runner(sha)
    if literal_grid:
        require(env.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and env.get("RUNNER_OS") == "Windows",
                "literal grid prompt requires a manual Windows workflow dispatch")
    text_keys = card == "NCD-032" and scope == candidate_slice and scope in ("owned-text-keys", "owned-text-long-batch", "fallback-text-shortcut")
    qualifying = card == "NCD-035" and mode == "qualification"
    provider_qualification = card == "NCD-030" and mode == "qualification"
    lifetime_only = card == "NCD-035" and mode == "monitor-lifetime"
    owned_dialog = card == "NCD-034" and scope == "file-dialog-bindings"
    require(not owned_dialog or (profiles == ("primary",) and frameworks == ("wpf",) and reference_frameworks == ()
            and tuple(tools) == ("ui_file_dialog",)), "owned dialog diagnostics require only the native WPF peer")
    allowed_stages = {"reads": "owned-reads", "controls": "owned-window-states",
                      "foreground": "owned-window-states", "foreground-denial": "owned-window-states"}
    mode_ok = (mode == "qualification" and card == "NCD-029" and allowed_stages.get(qualification_stage) == scope
               if qualification_stage is not None else mode == scope or qualifying or lifetime_only or provider_qualification)
    require(env["PARITY_CARD"] == card and (scope in ("owned-reads", "owned-window-states", "grid-reads", "grid-selection", "grid-row-actions", "grid-offscreen-viewport") or grid_gestures or owned_dialog or literal_grid or literal_open or theme_effects or scoped_keys or text_keys) and mode_ok
            and (not primary_only or scope == "owned-reads"), "wrong hosted diagnostic scope")
    require(not candidate_slice or not (qualification_stage or maintained_foreground or primary_only or prior_bridge
            or after_stop or qualifying or lifetime_only), "candidate-only slice cannot share a qualification or foreground run")
    if profiles is None:
        profiles = diagnostic_profiles(env.get("PARITY_READ_PROFILE", "both"))
    require(not (qualification_stage or maintained_foreground) or profiles == ("primary", "fallback"),
            "qualification requires both installed backends")
    if theme_effects:
        from .native_theme_consumer import theme_capture

        require(profiles == ("primary", "fallback"), "theme diagnostic requires both installed backends")
    if primary_only or lifetime_only:
        profile_calls = [("primary", journey)]
        if prior_bridge and primary_only:
            profile_calls.append(("configured-prior", journey))
    else:
        profile_calls = [(name, (fallback or journey) if name == "fallback" else journey) for name in profiles]
    run_id, attempt, job_id = (int(env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "PARITY_JOB_ID"))
    scratch = Path(env["PARITY_SCRATCH"]).resolve(strict=True)
    require(scratch == Path(env["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{run_id}-{attempt}", "unowned scratch")

    def inside(path):
        path = Path(path).resolve(strict=True)
        require(path.is_file() and path.is_relative_to(scratch), f"input outside disposable scratch: {path.name}")
        return path

    package, adapter = inside(env["PARITY_PACKAGE"]), inside(env["PARITY_DEBUGGER"])
    projects = {"wpf": "ProviderAttachFixture", "winforms": "SmokeTestApp", "avalonia": "AvaloniaSmokeApp"}
    require(frameworks and set(frameworks) <= projects.keys() and len(set(frameworks)) == len(frameworks), "invalid fixture set")
    fixtures = {f: inside(scratch / projects[f] / (projects[f] + ".dll")) for f in frameworks}
    reference_frameworks = candidate_reference_frameworks(card, tools, profiles, frameworks, candidate_slice, reference_frameworks)
    provider_scope = env.get("PROVIDER_SLICE", "all")
    boundary_diagnostic = card == "NCD-030" and provider_scope == "provider-boundaries"
    require(not boundary_diagnostic or (not provider_idle and profiles == ("primary",) and frameworks == reference_frameworks == ("wpf",)),
            "focused provider boundaries require both primary WPF peers")
    assembled_fixtures = {"all": ("wpf", "winforms", "avalonia"), "wpf-assembled": ("wpf",), "avalonia-assembled": ("avalonia",)}
    require(not provider_idle or (card == "NCD-030" and profiles == ("primary", "fallback")
            and frameworks == reference_frameworks == assembled_fixtures.get(provider_scope) and not candidate_slice),
            "assembled provider run requires both peers and backends on every selected framework")
    require(not provider_qualification or (provider_idle and provider_scope == "all"),
            "provider qualification requires the assembled six-cell capture")
    winforms10 = inside(scratch / "WinFormsSelectionTen/SmokeTestApp.dll") if provider_qualification else None
    reference_bridge = None if not reference_frameworks else inside(scratch / "reference-bridge/FlaUIBridge.exe")
    stamp = identity(package, sha, env["PARITY_RUNNER_IMAGE"], run_id, attempt, job_id, paired=bool(reference_frameworks))
    stamp.update(
        card=card,
        scope=mode if card == "NCD-035" or provider_qualification else scope,
        requestedProfiles=[name for name, _ in profile_calls],
        requestedReferenceFrameworks=list(reference_frameworks),
        productStatus="NOT_QUALIFIED",
        fixtureDigests={framework: sha256(fixture) for framework, fixture in fixtures.items()},
        referenceBridgeSha256=sha256(reference_bridge) if reference_bridge is not None else None,
        stockDebuggerSha256=sha256(adapter),
    )
    if winforms10 is not None:
        stamp["winforms10FixtureSha256"] = sha256(winforms10)
    if frameworks == ("wpf",):
        stamp["fixtureSha256"] = stamp["fixtureDigests"]["wpf"]
    assembled_diagnostic = {"wpf-assembled": "assembled-wpf-diagnostic", "avalonia-assembled": "assembled-avalonia-diagnostic"}
    stamp["journey"] = (assembled_diagnostic.get(provider_scope, "assembled-provider-matrix")
                        if provider_idle else candidate_slice
                        if candidate_slice in ("invoke-reply-loss", "invoke-cancel", "first-named", "click", "click-remaining", "click-window-name", "click-foreground-order", "click-foreground-control",
                                               "physical-click", "minimized-click-corrective", "element-gestures",
                                               "owned-drag", "drag-modifier-drift", "owned-hover", "scoped-keys", "owned-text-keys",
                                               "owned-text-long-batch", "fallback-text-shortcut", "fallback-scoped-click", "literal-prompt-grid", "literal-prompt-open") else
                        env["PARITY_POINTER_CASE"] if card == "NCD-031" and env.get("PARITY_POINTER_CASE") in
                        ("minimized-click", "fallback-pointer-comparison") else
                        env["PROVIDER_SLICE"] if card == "NCD-030"
                        and env.get("PROVIDER_SLICE") in ("action-repair", "selection-removal", "avalonia-selection", "sibling-window", "provider-boundaries")
                        else window_stage)
    previous_bridge = inside(scratch / "prior-bridge/FlaUIBridge.exe") if prior_bridge else None
    if previous_bridge is not None:
        stamp["priorBridgeSha256"] = sha256(previous_bridge)
    if primary_only:
        stamp["diagnostic"] = "late-snapshot-selection" if prior_bridge else "large-snapshot-acquisition"
    root = scratch / ("installed-foreground" if maintained_foreground else "installed-read")
    output = scratch / ("evidence" if qualifying or provider_qualification else "read-diagnostic")
    if grid_gestures:
        output = scratch / "grid-row-gestures-raw"
        stamp["journey"] = scope
    if maintained_foreground:
        output /= "foreground"
    cached = scratch / "installed-read"
    if qualification_stage:
        root = scratch / ("qualification-" + qualification_stage)
        output = scratch / "evidence" / "raw" / qualification_stage
        cached = scratch / "qualification-reads"
    root.mkdir()
    output.mkdir(parents=True)
    reference = None
    if reference_frameworks:
        reference_root = root
        if (maintained_foreground or qualification_stage) and (cached / "released/captured").is_dir():
            from .installed_python_reference import WHEEL

            require(sha256(cached / WHEEL) == DIGEST, "wrong immutable published wheel in this run")
            compare(REFERENCE, cached / "released/captured")
            dependencies = cached / "lock/dependencies.txt"
            reference_root = cached
        else:
            wheel = fetch_wheel(root)
            dependencies = release_dependencies(root)
            compare(REFERENCE, install_and_capture(root / "released", wheel, dependencies, adapter))
        if maintained_foreground:
            from .native_foreground_consumer import maintained_install

            require(window_stage in ("foreground", "foreground-denial")
                    and tuple(tools) == ("ui_bring_to_front",), "wrong maintained foreground scope")
            reference, maintained_bridge, active_reference = maintained_install(root, dependencies, "primary" in profiles)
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
    require(sha256(candidate) == stamp["hostSha256"] and bridge != reference_bridge, "wrong installed product or bridge")
    stamp.update(candidateBridgeSha256=sha256(bridge), candidatePinsOnly=candidate_slice == "invoke-pins", candidateOnlySlice=candidate_slice)
    save(output / "identity.json", stamp)
    scoped_reference = None
    if candidate_slice == "fallback-scoped-click":
        from .native_fallback_pointer_consumer import REFERENCE as SCOPED_CLICK_REFERENCE
        from .native_fallback_pointer_consumer import retained_scoped_reference

        scoped_reference = retained_scoped_reference(inside(scratch / "fallback-pointer-original.zip"))
        save(output / "retained-fallback-scoped-click-reference.json", {**SCOPED_CLICK_REFERENCE, "evidence": scoped_reference})
    minimized_reference = None
    if candidate_slice == "minimized-click-corrective":
        from .native_minimized_click_consumer import retained_reference

        minimized_reference = retained_reference(inside(scratch / "minimized-click-original.zip"), stamp)
        save(output / "retained-minimized-click-reference.json", minimized_reference)
    sdk = shutil.which("dotnet")
    if sdk is None:
        raise ValueError("no .NET runtime for the fixture")
    fixture_major = 10 if card == "NCD-030" and stamp["journey"] == "selection-removal" else 8
    runtime = fixture_runtime(
        Path(sdk).resolve(strict=True), root / "fixture-runtime", major=fixture_major
    )
    if literal_grid or literal_open:
        paths = (fixtures["wpf"], candidate, bridge, adapter, runtime)
        try:
            asyncio.run(journey(sha, paths, root / "primary-wpf-candidate", output, {}))
        except Exception as exc:
            failure = open_failure_artifact(exc) if literal_open else {"error": f"{type(exc).__name__}: {exc}"}
            save(output / f"{scope}-wpf-candidate-failure.json", failure)
            raise
        return

    if provider_idle:
        def provider_profiles():
            for profile, callback in profile_calls:
                if profile == "primary":
                    peers = (("reference", reference, reference_bridge), ("candidate", candidate, bridge))
                else:
                    host = _install_fallback_host(package, root, stamp)
                    peers = (("reference", reference, None), ("candidate", host, None))
                yield profile, callback, peers

        errors = capture_provider_cells(provider_profiles(), fixtures, adapter, runtime, scratch, root, output,
                                        tools, after_stop=after_stop, decoy_environment=decoy_environment)
        completed = set()
        if not provider_qualification:
            from .native_provider_evidence import review_capture

            report = review_capture(output, stamp["sourceSha"])
            save(output / "replay-diagnostic.json", report)
            for name, cell in report["cells"].items():
                differences = cell["differences"]
                missing = set(cell["missingMatchedAnchors"]) - cell["verifiedDifferenceLocators"].keys()
                incomplete = {side: facts for side, facts in cell["sides"].items() if facts["status"] != "REPLAYED"}
                if differences or missing or incomplete:
                    errors[name] = str({"differences": differences, "missingAnchors": sorted(missing), "incomplete": incomplete})
                else:
                    framework, profile = name.split("/")
                    label = profile if framework == "wpf" else f"{profile}-{framework}"
                    save(output / f"{label}-comparison.json", cell)
                    completed.add((profile, framework))
        from .native_provider_coverage import request_coverage

        save(output / "request-coverage.json", request_coverage(output, stamp))
        save(output / "summary.json", {**stamp, "errors": errors, "verifiedSessionLifetimes": {},
             "comparedCells": sorted(p.name.removesuffix("-comparison.json") for p in output.glob("*-comparison.json")),
             "comparedProfiles": [name for name, _ in profile_calls if all((name, f) in completed for f in frameworks)]})
        if winforms10 is not None:
            runtime10 = fixture_runtime(Path(sdk).resolve(strict=True), root / "fixture-runtime10", major=10)
            asyncio.run(capture_winforms10((("reference", reference, reference_bridge), ("candidate", candidate, bridge)),
                                          winforms10, adapter, runtime10, root, output / "winforms10", stamp))
        require(not errors, f"installed read discrepancies: {errors}")
        if winforms10 is not None:
            from .native_provider_qualification_matrix import assembled_report, write_evidence

            write_evidence(output, stamp, assembled_report(output, stamp))
        return

    from .native_monitor_lifetime import Lifetime, verify as verify_lifetime

    errors, lifetime_results, primary_reference = {}, {}, {}
    completed = set()
    for profile, callback in profile_calls:
        host, selected = candidate, bridge
        if profile == "fallback":
            host = _install_fallback_host(package, root, stamp)
            selected = None
        for framework, fixture in fixtures.items():
            cell = profile if framework == "wpf" else f"{profile}-{framework}"
            sides = {}
            if profile == "configured-prior":
                require(framework in primary_reference, "missing reference selection witness")
                sides["reference"] = primary_reference[framework]
                peers = [("candidate", host, previous_bridge)]
            else:
                peers = [("reference", reference, reference_bridge if selected else None), ("candidate", host, selected)]
            for side, entry, helper in peers:
                if side == "reference" and framework not in reference_frameworks:
                    continue
                label = (profile + "-" if profile != "primary" else "") + framework + "-" + side
                cleanup = output / f"{label}-processes.json"
                if stamp["journey"] == "sibling-window" and side == "candidate" and "reference" not in sides:
                    errors[label] = "published peer did not enter and act on the owned sibling; no candidate dispatch"
                    continue
                paths = (fixture, entry, helper, adapter, runtime)
                lifetime = (Lifetime(side, paths, root / ("lifetime-" + side), output)
                            if profile == "primary" and (qualifying or lifetime_only) else None)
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
                    workplace = f"{profile}-{side}" if card in ("NCD-029", "NCD-032", "NCD-035") else f"{profile}-{framework}-{side}"
                    stop_observer = after_stop
                    if stamp["journey"] == "sibling-window":
                        stop_observer = _retired_read_observer(output, label)
                    cell_journey = partial(callback, paths=paths, output=output) if grid_gestures or owned_dialog else callback
                    capture = theme_capture(cell_journey, cleanup) if theme_effects else nullcontext(cell_journey)
                    with capture as guarded_journey:
                        observed = asyncio.run(capture_side(
                            side, framework, paths, root / workplace, output, {}, profile, journey=guarded_journey, tools=tools,
                            after_stop=stop_observer, reopen=lifetime.reopen if lifetime is not None else None,
                            configured_bridge=profile == "configured-prior",
                            decoy_environment=decoy_environment, window_stage=window_stage,
                        ))
                    if stamp["journey"] in ("fallback-pointer-comparison", "fallback-scoped-click"):
                        from .native_fallback_pointer_consumer import CASES, SCOPED_CASES, replay, require_scoped_click
                        from .native_window_discovery_consumer import normalize

                        journals = []
                        for kind in ("fixture", "decoy"):
                            with (output / f"{label}-{kind}-witnesses.jsonl").open(encoding="utf-8") as samples:
                                journals.append(list(map(json.loads, samples)))
                        scoped = candidate_slice == "fallback-scoped-click"
                        restored = replay(load(output / f"{label}-wire.json"), *journals, cases=SCOPED_CASES if scoped else CASES)
                        live = {case["case"]: case for row in observed.rows.values() for case in row["facts"]["cases"]}
                        require(normalize(restored) == live, f"{label}: original fallback replay differs from capture")
                        if scoped_reference is not None:
                            require_scoped_click(restored, scoped_reference)
                    if boundary_diagnostic:
                        save_boundary_diagnostic(output, label, side,
                            {key: {"facts": row["facts"], "calls": row["raw"]} for key, row in observed.rows.items()})
                    if stamp["journey"] == "selection-removal":
                        row = observed.rows["tool:ui_select_items"]
                        save(output / f"{label}-selection-removal.json", {"calls": row["raw"], "facts": row["facts"]})
                    if stamp["journey"] == "sibling-window":
                        save(output / f"{label}-sibling-window.json", {
                            key: {"calls": row["raw"], "facts": row["facts"]} for key, row in observed.rows.items()
                        })
                    if lifetime is not None:
                        lifetime_results[side] = verify_lifetime(lifetime.trace)
                    sides[side] = observed
                except Exception as exc:
                    errors[label] = f"{type(exc).__name__}: {exc}"
                    save(output / f"{label}-error.json", {"error": errors[label]})
                finally:
                    if lifetime is not None:
                        save(output / f"lifetime-{side}.json", lifetime.trace)
                require(cleanup.is_file() and drained(load(cleanup)), f"{label}: cleanup unconfirmed; no further fixture may start")
                if theme_effects:
                    require(label not in errors, f"{label}: theme proof interrupted; no further fixture may start: {errors}")
            if profile == "primary" and "reference" in sides:
                primary_reference[framework] = sides["reference"]
            if candidate_slice in ("duplicate-ids", "element-gestures", "owned-text-keys", None) and "candidate" in sides and framework not in reference_frameworks:
                captured = sides["candidate"].rows
                if candidate_slice is not None:
                    require(set(captured) == {"tool:" + name for name in tools}, "incomplete candidate-only receiver evidence")
                save(output / f"{cell}-{candidate_slice or 'candidate'}.json",
                     {key: {"calls": row["raw"], "facts": row["facts"]} for key, row in captured.items()})
            elif minimized_reference is not None and "candidate" in sides:
                from .native_minimized_click_consumer import compare_correction, replay
                from .native_provider_evidence import original_tool_pairs

                label = "wpf-candidate"
                frames = original_tool_pairs(load(output / f"{label}-wire.json"))
                rows = []
                for kind in ("fixture", "decoy"):
                    with (output / f"{label}-{kind}-witnesses.jsonl").open(encoding="utf-8") as journal:
                        rows.append(list(map(json.loads, journal)))
                replayed = replay(*rows, frames, side="candidate")
                save(output / "primary-minimized-click-candidate.json", replayed)
                observed = {key: {"calls": row["raw"], "facts": row["facts"]}
                            for key, row in sides["candidate"].rows.items()}
                require(replayed == observed, "minimized click replay differs from the installed journey")
                try:
                    compare_correction(replayed, minimized_reference["modes"])
                    save(output / "minimized-click-correction.json", {
                        "productStatus": "NOT_QUALIFIED", "candidateSourceSha": stamp["sourceSha"],
                        "referenceArchiveId": minimized_reference["archiveId"],
                        "referenceArchiveSha256": minimized_reference["archiveSha256"], "modes": replayed,
                    })
                except ValueError as exc:
                    errors[cell] = str(exc)
            elif candidate_slice and "candidate" in sides:
                require(len(tools) == 1, "candidate-only diagnostic must identify one tool")
                row = sides["candidate"].rows["tool:" + tools[0]]
                suffix = "pins" if candidate_slice == "invoke-pins" else candidate_slice
                save(output / f"{cell}-{suffix}.json", {"framework": framework, "profile": profile,
                                                       "calls": row["raw"], "facts": row["facts"]})
                if candidate_slice == "click-window-name":
                    alias = next(case for case in row["facts"]["cases"] if case["case"] == "selected-window-name")
                    if alias["refusal"]:
                        errors[cell] = f"selected window Name refused before dispatch: {alias['refusal']}"
            if stamp["journey"] == "minimized-click":
                for side, observation in sides.items():
                    save(output / f"{cell}-minimized-click-{side}.json",
                         {key: {"calls": row["raw"], "facts": row["facts"]} for key, row in observation.rows.items()})
            if set(sides) == {"reference", "candidate"}:
                try:
                    if maintained_foreground:
                        from .native_foreground_consumer import compare_foreground

                        comparison = compare_foreground(sides["reference"], sides["candidate"])
                    elif boundary_diagnostic:
                        left, right = sides["reference"], sides["candidate"]
                        comparison = left.merge(right, ["provider-boundaries/first-match", "provider-boundaries/invalid-mode",
                                                        "provider-boundaries/empty-selection"])
                    else:
                        comparison = compare_observations(sides["reference"], sides["candidate"], tools)
                    save(output / f"{cell}-comparison.json", comparison)
                    completed.add((profile, framework))
                except ValueError as exc:
                    errors[cell] = str(exc)
    if (qualifying or lifetime_only) and (set(lifetime_results) != {"reference", "candidate"}
            or lifetime_results["reference"] != lifetime_results["candidate"]):
        errors["lifetimes"] = "incomplete or different installed-client EOF and session-retirement outcomes"
    if card == "NCD-030":
        from .native_provider_coverage import request_coverage

        save(output / "request-coverage.json", request_coverage(output, stamp))
    save(output / "summary.json", {**stamp, "errors": errors, "verifiedSessionLifetimes": lifetime_results,
         "comparedCells": sorted(p.name.removesuffix("-comparison.json") for p in output.glob("*-comparison.json")),
         "comparedProfiles": [name for name, _ in profile_calls if all((name, f) in completed for f in frameworks)]})
    require(not errors, f"installed read discrepancies: {errors}")
    if candidate_slice in ("named-no-id", "named-scope", "duplicate-ids"):
        require(profiles == ("primary",) and frameworks == ("wpf",) and (output / f"primary-{candidate_slice}.json").is_file(),
                "missing primary WPF named receiver observation")
    if candidate_slice == "selected-read":
        require(frameworks == ("wpf",) and set(profiles) == {"primary", "fallback"} and
                all((output / f"{profile}-selected-read.json").is_file() for profile in profiles), "missing selected-row provider")
    if candidate_slice == "invoke-pins":
        require({p.name for p in output.glob("*-pins.json")} == {f"{profile}-{f}-pins.json" for profile in profiles for f in frameworks},
                "missing candidate replacement observations")
    if minimized_reference is not None:
        require((output / "minimized-click-correction.json").is_file(), "missing candidate-only minimized click comparison")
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
