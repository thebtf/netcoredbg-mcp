"""Capture the installed NCD-006 qualification or its downstream diagnostic."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from zipfile import ZipFile

from . import native_installed_pair as pair
from . import native_ui_qualification_receipt as evidence
from .installed_python_reference import WHEEL, fetch_wheel, install_reference, run
from .native_replacement_verify import frozen, load, require, save, sha256
from .native_ui_assembly_admission import SCOPE
from .native_ui_qualification_pair import (
    COMPOSED,
    CONTRACT_GAPS,
    DOWNSTREAM,
    KEYBOARD_SELECTORS,
    admitted_run,
    attachment_identity,
    prepared_pair,
    staged_file,
)
from .native_window_discovery_runner import fixture_runtime

FIXTURES = {
    "wpf": "ProviderAttachFixture/ProviderAttachFixture.dll",
    "provider": "ProviderAttachFixture/ProviderAttachFixture.dll",
    "winforms": "SmokeTestApp/SmokeTestApp.dll",
    "avalonia": "AvaloniaSmokeApp/AvaloniaSmokeApp.dll",
    "winforms10": "WinFormsSelectionTen/SmokeTestApp.dll",
    "calibration": "WpfSmokeApp/WpfSmokeApp.dll",
}
TEXT_REFERENCE = "text-reference.json"
PENDING = "ui-qualification-pending.json"
CONTROLLED = "controlled/TypedBitBltFallbackBridgeHost.exe"
RUNTIME10 = "fixture-runtime-10/dotnet.exe"


def stage_text_reference(checkout: Path, scratch: Path) -> dict:
    from .native_ui_text_clipboard_qualification import MAINTAINED

    work = scratch / "text-reference"
    work.mkdir()
    archive, source, dist = (work / name for name in ("source.zip", "source", "dist"))
    run(
        "git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "archive", "--format=zip",
        f"--output={archive}", MAINTAINED, "--", "bridge", "src", "pyproject.toml", "uv.lock",
        "scripts", "tools", "README.md", "LICENSE", cwd=checkout,
    )
    with ZipFile(archive) as package:
        package.extractall(source)
    run("uv", "build", "--wheel", "--out-dir", dist, cwd=source)
    wheel, = dist.glob("*.whl")
    requirements = work / "dependencies.txt"
    run(
        "uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--output-file",
        requirements, cwd=source,
    )
    _, entry = install_reference(work / "installed", wheel, requirements)
    bridge_dir = work / "bridge"
    run(
        "dotnet", "publish", source / "bridge/FlaUIBridge.csproj", "-c", "Release", "-o", bridge_dir,
        cwd=checkout, timeout=180,
    )
    result = {"sourceSha": MAINTAINED}
    for key, path in (("wheel", wheel), ("entry", entry), ("bridge", bridge_dir / "FlaUIBridge.exe")):
        file = staged_file(path, scratch, f"maintained text {key}")
        result[key], result[f"{key}Sha256"] = str(file), sha256(file)
    return result


def catalog_owners() -> dict:
    from .native_grid_qualification import TOOLS as grid
    from .native_keyboard_qualification import TOOLS as keyboard
    from .native_monitor_receipt import TOOLS as monitor
    from .native_pointer_qualification_replay import TOOLS as pointer
    from .native_provider_reads_consumer import TOOLS as provider
    from .native_raster_receipt import PROFILE_CALLS as raster
    from .native_ui_text_clipboard_qualification import TOOLS as clipboard
    from .native_window_discovery_receipt import TOOLS as discovery
    from .native_window_life_qualification import TOOLS as window

    families = {
        "window-life": window, "discovery": discovery, "provider": provider,
        "keyboard": keyboard, "clipboard": clipboard, "grid-dialog": grid,
        "monitor": monitor, "pointer": pointer, "raster": raster,
    }
    owners = {}
    for family, tools in families.items():
        for tool in tools:
            require(tool not in owners, f"Multiple qualification owners for {tool}")
            owners[tool] = family
    released = {tool for tool in frozen("catalog")["catalog"]["tools"] if tool.startswith("ui_")}
    require(owners.keys() == released, "The nine qualification families do not own the frozen UI catalog")
    return owners


def stage(checkout: Path, boundary: dict) -> None:
    formal = boundary["purpose"] == "qualification"
    if formal:
        catalog_owners()
    scratch = boundary["scratch"]
    if os.environ.get("CANDIDATE_SCOPE") == SCOPE:
        package = staged_file(Path(os.environ["PARITY_PACKAGE"]), scratch, "candidate package")
        registered_package(boundary, package)
    fetch_wheel(scratch)
    if not formal:
        return
    installed = pair.dotnet_host()
    require(installed is not None, "The selection-removal fixture needs the hosted .NET 10 runtime")
    runtime = fixture_runtime(installed, scratch / "fixture-runtime-10", major=10)
    require(runtime == scratch / RUNTIME10, "Unexpected staged .NET 10 runtime")
    save(scratch / TEXT_REFERENCE, stage_text_reference(checkout, scratch))


def add_family(groups: dict, root: Path, output: Path, rows: dict) -> None:
    require(root.is_dir() and root != output and root.is_relative_to(output), "Invalid family root")
    require(bool(rows), f"{root.name} returned no replayed rows")
    locator = root.relative_to(output).as_posix()
    for tool, records in rows.items():
        require(tool.startswith("ui_") and tool not in groups, f"Wrong or duplicate owner for {tool}")
        require(bool(records), f"No paired originals for {tool}")
        require(all(
            row.get("status") == "PRODUCT_WORKS"
            and (row["id"] == f"tool:{tool}" or row["id"].startswith(f"tool:{tool}/"))
            for row in records
        ), f"Unproved or misplaced profile for {tool}")
        groups[tool] = [{**row, "evidenceRoot": locator} for row in records]


def selected_families(boundary: dict, selection: str) -> frozenset[str] | None:
    if not selection or selection == "all":
        return None
    require(boundary.get("registered") and boundary["purpose"] == "qualification"
            and os.environ.get("CANDIDATE_MODE") == "diagnostic", "partial UI must be a registered diagnostic")
    batches = {
        "controls": ("clipboard", "grid-dialog", "monitor"),
        "display": ("pointer", "raster", "composed"),
        "keyboard": ("keyboard",), "grid-dialog": ("grid-dialog",), "monitor": ("monitor",), "composed": ("composed",),
        "click-reference": ("click-reference",), "click-candidate": ("click-candidate",),
    }
    require(selection in batches, "unknown UI batch")
    return frozenset(batches[selection])


def capture_families(prepared, debugger: Path, output: Path, *, selected=None) -> dict:
    from . import native_grid_qualification as grid
    from . import native_provider_qualification_matrix as provider
    from . import native_keyboard_qualification as keyboard
    from . import native_ui_monitor_qualification as monitor
    from . import native_ui_qualification_composed as composed
    from . import native_ui_text_clipboard_qualification as text
    from . import native_window_discovery_runner as discovery
    from . import native_window_life_qualification as window

    scratch = prepared.scratch
    owners = catalog_owners()
    groups = {}

    def keep(root, rows):
        expected = {tool for tool, family in owners.items() if family == root.name}
        require(rows.keys() == expected, f"Missing or unexpected tool evidence in {root.name}")
        add_family(groups, root, output, rows)

    for name, capture, extra in (
        ("window-life", window.capture_prepared_window_life,
         {"maintained_requirements": scratch / "lock/dependencies.txt"}),
        ("discovery", discovery.capture_prepared_discovery, {}),
        ("provider", provider.capture_prepared_provider_matrix,
         {"winforms10_runtime": scratch / RUNTIME10}),
        ("keyboard", keyboard.capture_prepared_keyboard, {}),
        ("clipboard", text.capture_prepared_text_clipboard,
         {"maintained": load(scratch / TEXT_REFERENCE),
          "clipboard_admission": scratch / "clipboard-host-admission.json"}),
        ("grid-dialog", grid.capture_prepared_grid_dialog, {}),
        ("monitor", monitor.capture_prepared_monitor, {}),
    ):
        if selected is None or name in selected:
            root = output / name
            keep(root, capture(prepared, debugger, root, **extra))

    if selected and selected.intersection(("click-reference", "click-candidate")):
        from .native_pointer_pair_adapter import capture_missing_restored

        action, = selected
        capture_missing_restored(prepared, debugger, output / "pointer", side=action.removeprefix("click-"))
    if selected is None or "pointer" in selected:
        pointer_rows, raster_rows = capture_pointer_raster(prepared, debugger, output)
        keep(output / "pointer", pointer_rows)
        keep(output / "raster", raster_rows)
    if selected is None or "composed" in selected:
        case_root = output / "composed"
        case = composed.capture_composed(prepared, debugger, case_root)
        require(case["id"] == evidence.CASES[1] and case_root.is_dir(), "Wrong composed journey origin")
        groups[evidence.CASES[1]] = [{**case, "evidenceRoot": case_root.relative_to(output).as_posix()}]
    if selected is not None:
        return groups
    groups[evidence.CASES[0]] = [{
        "id": evidence.CASES[0],
        "status": "PRODUCT_WORKS",
        "observed": "Each released UI tool and argument was observed on the installed pair",
        "request": {"index": "profiles.json"},
        "reference": {"inputs": "prepared-pair.json", "index": "profiles.json"},
        "actual": {"inputs": "prepared-pair.json", "index": "profiles.json"},
    }]
    return groups


def capture_pointer_raster(prepared, debugger: Path, output: Path) -> tuple[dict, dict]:
    from . import native_pointer_qualification as pointer
    from . import native_raster_qualification as raster
    from . import native_ui_qualification_display as display_controller

    scratch = prepared.scratch
    pointer_root, raster_root = output / "pointer", output / "raster"
    pointer_identity = pointer.capture_prepared_pointer_base(prepared, debugger, pointer_root)
    with display_controller.live_display(prepared, pointer_root) as display:
        pointer.capture_prepared_pointer_offset(
            prepared, debugger, pointer_root, pointer_identity, display
        )
        raster_capture = raster.capture_prepared_raster(
            prepared, debugger, raster_root, controlled=scratch / CONTROLLED,
            calibration=Path(prepared.fixtures["calibration"]["dll"]), lease=display
        )
    restored = load(display.trace)
    pointer.capture_prepared_pointer_restored(prepared, debugger, pointer_root, pointer_identity)
    return pointer.replay_prepared_pointer(pointer_root, pointer_identity, restored), raster_capture


def diagnostic_input(output: Path) -> None:
    """Refuse to open fixture windows while any physical key is still held."""
    from .native_held_modifier_consumer import pressed
    from .native_physical_click_consumer import DesktopWitness

    with DesktopWitness() as desktop:
        down = pressed(desktop)
    save(output / "starting-input.json", {"pressed": down})
    require(not down, "The installed diagnostic requires a clean input state")


def diagnostic_replay(case_root: Path, case: dict) -> None:
    save(case_root / "diagnostic-replay.json", {
        field: case[field] for field in ("request", "reference", "actual")
    })


def capture_downstream(prepared, debugger: Path, output: Path) -> None:
    from .native_ui_qualification_composed import capture_composed

    diagnostic_input(output)

    # Match formal qualification: confirm display retirement before opening composed windows.
    capture_pointer_raster(prepared, debugger, output)
    case_root = output / "composed"
    diagnostic_replay(case_root, capture_composed(prepared, debugger, case_root))


def capture_composed_diagnostic(prepared, debugger: Path, output: Path) -> None:
    """Run only the composed capture and replay, with no display, pointer or raster route."""
    from .native_ui_qualification_composed import capture_composed

    diagnostic_input(output)
    case_root = output / "composed"
    diagnostic_replay(case_root, capture_composed(prepared, debugger, case_root, fallback_only=True))


def capture_contract_gaps(prepared, debugger: Path, output: Path, *, keyboard_only=False) -> None:
    from . import native_keyboard_qualification as keyboard
    from . import native_window_life_qualification as window

    diagnostic_input(output)
    if not keyboard_only:
        root = output / "window-life"
        rows = window.capture_prepared_window_life(
            prepared, debugger, root,
            maintained_requirements=prepared.scratch / "lock/dependencies.txt", framework_only=True,
        )
        save(root / "diagnostic-replay.json", rows)
    root = output / "keyboard"
    rows = keyboard.capture_prepared_keyboard(prepared, debugger, root, selectors_only=True)
    save(root / "diagnostic-replay.json", rows)


def attest(package: Path, prepared) -> None:
    """Re-verify both installed profiles and the exact candidate ZIP after the capture."""
    for profile in (prepared.primary, prepared.fallback):
        attachment_identity(profile.root, prepared.identity["members"])
    require(sha256(package) == prepared.identity["packageSha256"], "Candidate ZIP changed")


def registered_package(boundary: dict, package: Path) -> dict:
    from .native_assembled_candidate import require_consumer, verify_install

    inputs = load(boundary["scratch"] / "received.json")
    observation = {
        **boundary, "card": "NCD-047", "packageSha256": sha256(package),
        "hostSha256": inputs["hostSha256"],
    }
    require_consumer(inputs, observation, os.environ["CANDIDATE_MODE"])
    require(package == Path(inputs["package"]), "wrong registered UI package path")
    verify_install(inputs)
    return inputs


def capture(boundary: dict) -> None:
    scratch = boundary["scratch"]
    purpose = boundary["purpose"]
    selected = selected_families(boundary, os.environ.get("CANDIDATE_UI_BATCH", ""))
    formal = purpose == "qualification"
    package = staged_file(Path(os.environ["PARITY_PACKAGE"]), scratch, "candidate package")
    if boundary.get("registered"):
        from .native_assembled_candidate import verify_install

        inputs = registered_package(boundary, package)
    debugger = staged_file(Path(os.environ["PARITY_DEBUGGER"]), scratch, "stock adapter")
    wheel, bridge = scratch / WHEEL, scratch / "reference-bridge/FlaUIBridge.exe"
    names = FIXTURES if formal else ("wpf", "winforms", "avalonia")
    if purpose == KEYBOARD_SELECTORS:
        names = ("wpf",)
    elif purpose in (DOWNSTREAM, COMPOSED):
        names = (*names, "calibration")
    fixtures = {name: scratch / FIXTURES[name] for name in names}
    if formal or purpose == DOWNSTREAM:
        staged_file(scratch / CONTROLLED, scratch, CONTROLLED)
    if formal:
        for relative in (RUNTIME10, TEXT_REFERENCE, "clipboard-host-admission.json"):
            staged_file(scratch / relative, scratch, relative)
    output = scratch / ("evidence" if formal else purpose)
    output.mkdir()
    groups = None
    with prepared_pair(boundary["sourceSha"], package, wheel, bridge, fixtures) as prepared:
        save(output / "prepared-pair.json", prepared.record)
        if purpose == COMPOSED:
            capture_composed_diagnostic(prepared, debugger, output)
        elif purpose == DOWNSTREAM:
            capture_downstream(prepared, debugger, output)
        elif purpose in (CONTRACT_GAPS, KEYBOARD_SELECTORS):
            capture_contract_gaps(prepared, debugger, output, keyboard_only=purpose == KEYBOARD_SELECTORS)
        elif selected is not None:
            diagnostic_input(output)
            groups = capture_families(prepared, debugger, output, selected=selected)
        else:
            groups = capture_families(prepared, debugger, output)
    attest(package, prepared)
    if boundary.get("registered"):
        verify_install(inputs)
        require(prepared.identity["members"]["NetCoreDbg.Mcp.Stateless.exe"] == inputs["hostSha256"],
                "unregistered UI profile apphost")
        save(output / "candidate.json", inputs)
    if selected is not None:
        save(output / "partial-ui.json", {"families": sorted(selected), "observations": groups})
    elif groups is not None:
        write_qualification(prepared, output, boundary, groups)


def write_qualification(prepared, output: Path, boundary: dict, groups: dict) -> None:
    scratch = boundary["scratch"]
    member_hashes = prepared.identity["members"]
    stamp = {
        **boundary,
        "packageSha256": prepared.identity["packageSha256"],
        "hostSha256": member_hashes["NetCoreDbg.Mcp.Stateless.exe"],
        "packageMembers": {name: member_hashes[name] for name in evidence.MEMBERS},
    }
    receipt = evidence.write_evidence(output, stamp, groups, owned_cleanup=True)
    if boundary.get("registered"):
        save(output / "ui-family.json", receipt)
    else:
        save(scratch / PENDING, {**receipt, "purpose": boundary["purpose"]})


def linked_receipt(boundary: dict, pending: dict, archive: str, package_archive: str) -> dict:
    require(not boundary.get("registered"), "a candidate cannot publish a standalone UI receipt")
    require(boundary["purpose"] == pending.get("purpose") == "qualification",
            "Only formal qualification can publish an evidence receipt")
    require(all(pending.get(key) == boundary[key] for key in (
        "card", "platform", "sourceSha", "runId", "attempt", "jobId",
    )), "The qualification receipt belongs to another job")
    receipt = {key: value for key, value in pending.items() if key != "purpose"}
    return evidence.link_upload(receipt, archive.removeprefix("sha256:"), package_archive.removeprefix("sha256:"))


def emit(boundary: dict) -> None:
    require(boundary["purpose"] == "qualification", "Only formal qualification can publish an evidence receipt")
    result = linked_receipt(
        boundary,
        load(boundary["scratch"] / PENDING),
        os.environ.get("PARITY_ARCHIVE_DIGEST", ""),
        os.environ.get("PARITY_PACKAGE_ARCHIVE_DIGEST", ""),
    )
    print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps(result, separators=(",", ":")))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("stage", "capture", "receipt"))
    args = parser.parse_args()
    boundary = admitted_run(os.environ["GITHUB_SHA"])
    if args.command == "stage":
        stage(Path(__file__).resolve().parents[1], boundary)
    elif args.command == "capture":
        capture(boundary)
    else:
        emit(boundary)


if __name__ == "__main__":
    main()
