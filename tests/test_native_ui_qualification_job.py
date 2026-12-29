import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from . import native_ui_qualification_job as job
from .test_native_ui_qualification_pair import (
    COMPOSED,
    DOWNSTREAM,
    assembly_inputs,
    qualification_inputs,
)


@pytest.mark.parametrize(
    ("card", "mode", "provider_slice", "fixture_names"),
    [
        (
            "NCD-006", "qualification", "",
            ["WinFormsSelectionTen", "ProviderAttachFixture", "SmokeTestApp", "AvaloniaSmokeApp",
             "WpfSmokeApp"],
        ),
        (
            "NCD-006", "ui-downstream", "",
            ["ProviderAttachFixture", "SmokeTestApp", "AvaloniaSmokeApp", "WpfSmokeApp"],
        ),
        (
            "NCD-006", "ui-composed", "",
            ["ProviderAttachFixture", "SmokeTestApp", "AvaloniaSmokeApp", "WpfSmokeApp"],
        ),
        (
            "NCD-006", "ui-contract-gaps", "",
            ["ProviderAttachFixture", "SmokeTestApp", "AvaloniaSmokeApp"],
        ),
        ("NCD-006", "ui-keyboard-selectors", "", ["ProviderAttachFixture"]),
        (
            "NCD-028", "qualification", "",
            ["ProviderAttachFixture", "SmokeTestApp", "AvaloniaSmokeApp"],
        ),
        ("NCD-030", "owned-reads", "selection-removal", ["SmokeTestApp"]),
    ],
)
def test_hosted_fixture_preparation_publishes_each_owned_project(
    tmp_path, card, mode, provider_slice, fixture_names,
):
    shell = shutil.which("pwsh")
    if shell is None:
        pytest.skip("PowerShell 7 is needed to run the hosted preparation step")
    root = Path(__file__).resolve().parents[1]
    workflow = root / ".github/workflows/native-replacement.yml"
    steps = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["parity"]["steps"]
    name = "Prepare the selected owned desktop fixtures and any required reference bridge"
    (prepare,) = (step["run"] for step in steps if step.get("name") == name)
    # Run preparation without its desktop prerequisite or any builds.
    _, separator, prepare = prepare.partition("$scratch =")
    assert separator
    driver = tmp_path / "prepare.ps1"
    driver.write_text(
        """$ErrorActionPreference = 'Stop'
function git {}
function Expand-Archive {}
function dotnet {
    $project = if ($args[0] -eq 'run') { $args[2] } else { $args[1] }
    if ($project -notlike 'tests/fixtures/*') { return }
    if (-not (Test-Path -LiteralPath $project)) { throw "Missing fixture project: $project" }
    if ($args[0] -eq 'publish') { Split-Path -Leaf $args[([Array]::IndexOf($args, '-o') + 1)] }
}
""" + separator + prepare,
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-File", str(driver)],
        cwd=root,
        env={
            **os.environ,
            "PARITY_CARD": card, "PARITY_MODE": mode, "PROVIDER_SLICE": provider_slice,
            "PARITY_SNAPSHOT_CASE": "", "POINTER_CASE": "", "PARITY_SCRATCH": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=8,
    )
    assert (result.returncode, result.stdout.splitlines()) == (0, fixture_names), result.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Uses the Windows journey imports")
@pytest.mark.parametrize("batch, expected", [
    ("controls", {"clipboard", "grid-dialog", "monitor"}),
    ("display", {"pointer", "raster", "composed"}),
    ("keyboard", {"keyboard"}), ("grid-dialog", {"grid-dialog"}), ("monitor", {"monitor"}), ("composed", {"composed"}),
    ("click-reference", {"click-reference"}), ("click-candidate", {"click-candidate"}),
])
def test_partial_ui_cannot_replace_full_or_unregistered_evidence(monkeypatch, batch, expected):
    boundary = {"registered": True, "purpose": "qualification"}
    monkeypatch.setenv("CANDIDATE_MODE", "diagnostic")
    assert job.selected_families(boundary, batch) == expected
    for mixed in ({**boundary, "registered": False}, {**boundary, "purpose": "ui-keyboard-selectors"}):
        with pytest.raises(ValueError, match="registered diagnostic"):
            job.selected_families(mixed, batch)
    monkeypatch.setenv("CANDIDATE_MODE", "qualification")
    with pytest.raises(ValueError, match="registered diagnostic"):
        job.selected_families(boundary, batch)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows hosted PowerShell guard")
def test_assembly_desktop_guards_reject_replay_before_any_side_effect(tmp_path):
    shell = shutil.which("pwsh")
    if shell is None:
        pytest.skip("PowerShell 7 is needed to evaluate the admission guards")
    env = assembly_inputs(tmp_path)
    probe = r"""
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$bindRoot = '$PSScriptRoot = $env:N47_GUARD_ROOT' + [Environment]::NewLine
$Mode = 'guest-publisher'
$LeaseId = '7a3cdfe21e5b4c6699ae734297d065aa'
$IntegratedAdmission = $true
$HostedAdmission = $false
$scripts = @('Invoke-HostedDisplayTopology.ps1', 'Invoke-HostedSetupApiStaging.ps1',
             'Invoke-IsolatedClipboardProof.ps1')
foreach ($name in $scripts) {
    $tokens = $errors = $null
    $path = Join-Path $env:N47_GUARD_ROOT $name
    $ast = [Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
    if ($errors) { throw ($errors -join [Environment]::NewLine) }
    $statements = $ast.EndBlock.Statements
    if ($name -eq 'Invoke-IsolatedClipboardProof.ps1') {
        foreach ($assignment in $statements | Where-Object {
            $_ -is [Management.Automation.Language.AssignmentStatementAst] -and
            $_.Left.Extent.Text -in @('$qualification', '$integrated')
        }) { . ([scriptblock]::Create($bindRoot + $assignment.Extent.Text)) }
    }
    $entry = $statements | Where-Object {
        $_ -is [Management.Automation.Language.IfStatementAst]
    } | Select-Object -First 1
    -not (& ([scriptblock]::Create($bindRoot + $entry.Clauses[0].Item1.Extent.Text)))
}
"""
    env["N47_GUARD_ROOT"] = str(Path(__file__).resolve().parent)
    cases = (
        ({}, "True"), ({"CANDIDATE_RUN": "76/1"}, "False"),
        ({"CANDIDATE_UI_BATCH": "display"}, "False"), ({"PARITY_JOB_ID": "100"}, "False"),
        ({"RUNNER_ENVIRONMENT": "self-hosted"}, "False"),
    )
    for overrides, expected in cases:
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", probe],
            env={**os.environ, **env, **overrides},
            capture_output=True, text=True, timeout=8,
        )
        assert (result.returncode, result.stdout.splitlines()) == (0, [expected] * 3), result.stderr


def test_assembly_checks_registered_bytes_before_staging_reference(monkeypatch, tmp_path):
    from .native_assembled_candidate import installed_identity
    from .test_native_ui_qualification_pair import candidate_zip, member_bytes

    env = assembly_inputs(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    scratch = Path(env["PARITY_SCRATCH"])
    package = Path(env["PARITY_PACKAGE"])
    package.unlink()
    candidate_zip(package, members={**member_bytes(), "YamlDotNet.dll": b"yaml"})
    installed = scratch / "installed"
    with job.ZipFile(package) as archive:
        archive.extractall(installed)
    receipt_path = scratch / "received.json"
    receipt = {
        **job.load(receipt_path), **installed_identity("windows-x64", installed),
        "packageSha256": job.sha256(package),
        "host": str(installed / "NetCoreDbg.Mcp.Stateless.exe"),
        "server": str(installed / "NetCoreDbg.Mcp.Stateless.dll"),
    }
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    boundary = {"card": "NCD-006", "platform": "windows-x64", "sourceSha": env["GITHUB_SHA"],
                "runId": 77, "attempt": 1, "jobId": 9123, "scratch": scratch,
                "purpose": "qualification", "registered": True}
    monkeypatch.setattr(job, "catalog_owners", lambda: None)
    reached = []

    def stop_after_package_check(path):
        reached.append(path)
        raise StopIteration

    monkeypatch.setattr(job, "fetch_wheel", stop_after_package_check)
    with pytest.raises(StopIteration):
        job.stage(tmp_path, boundary)
    assert reached == [scratch]
    package.write_bytes(b"not the registered candidate bytes")
    with pytest.raises(ValueError, match="foreign observation reservation"):
        job.stage(tmp_path, boundary)
    assert reached == [scratch]


def test_every_released_ui_tool_has_exactly_one_real_qualification_family():
    result = subprocess.run(
        [sys.executable, "-B", "-c",
         "import json, sys; sys.modules['netcoredbg_mcp'] = None; "
         "from tests.native_ui_qualification_job import catalog_owners; "
         "print(json.dumps(catalog_owners()))"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    owners = json.loads(result.stdout)
    assert len(owners) == 55
    assert owners["ui_get_window_tree"] == "discovery"
    assert owners["ui_hold_modifiers"] == "keyboard"
    assert owners["ui_take_annotated_screenshot"] == "raster"


def test_index_keeps_equal_wire_names_bound_to_their_original_family(tmp_path):
    groups = {}
    for family, tool in (("discovery", "ui_find_element"), ("monitor", "ui_start_monitor")):
        root = tmp_path / family
        root.mkdir()
        (root / "wire.json").write_text(tool, encoding="utf-8")
        row = {"id": f"tool:{tool}", "status": "PRODUCT_WORKS", "actual": {"wire": "wire.json"}}
        job.add_family(groups, root, tmp_path, {tool: [row]})
    for tool, (row,) in groups.items():
        path = tmp_path / row["evidenceRoot"] / row["actual"]["wire"]
        assert path.read_text(encoding="utf-8") == tool
    with pytest.raises(ValueError, match="duplicate owner"):
        job.add_family(
            groups, tmp_path / "monitor", tmp_path, {"ui_find_element": groups["ui_find_element"]},
        )


def test_assembly_cannot_emit_an_independent_ui_receipt():
    stamp = dict(card="NCD-006", platform="windows-x64", sourceSha="a" * 40, runId=2, attempt=1, jobId=7,
                 purpose="qualification", registered=True)
    with pytest.raises(ValueError, match="standalone"):
        job.linked_receipt(stamp, stamp, "c" * 64, "d" * 64)


def test_receipt_cannot_publish_evidence_from_a_different_attempt():
    stamp = dict(
        card="NCD-006", platform="windows-x64", sourceSha="a" * 40, runId=2, attempt=1, jobId=7,
        purpose="qualification",
    )
    artifact = "NCD-006-windows-x64-2-1"
    pending = {**stamp, "artifact": artifact, "packageArtifact": f"package-{artifact}"}
    result = job.linked_receipt(stamp, pending, "sha256:" + "c" * 64, "d" * 64)
    assert result["archiveSha256"] == "c" * 64
    assert result["packageArchiveSha256"] == "d" * 64
    with pytest.raises(ValueError, match="another job"):
        job.linked_receipt({**stamp, "attempt": 2}, pending, "c" * 64, "d" * 64)
    assert "purpose" not in result


@pytest.mark.parametrize(("admitted", "pending"), [
    ("ui-downstream", "qualification"),
    ("ui-downstream", "ui-downstream"),
    ("ui-composed", "qualification"),
    ("ui-composed", "ui-composed"),
    ("qualification", "ui-downstream"),
    ("qualification", "ui-composed"),
    ("ui-contract-gaps", "qualification"),
    ("ui-contract-gaps", "ui-contract-gaps"),
    ("qualification", "ui-contract-gaps"),
    ("ui-keyboard-selectors", "qualification"),
    ("qualification", "ui-keyboard-selectors"),
])
def test_diagnostic_cannot_emit_a_formally_named_artifact_receipt(admitted, pending):
    stamp = dict(card="NCD-006", platform="windows-x64", sourceSha="a" * 40, runId=2, attempt=1, jobId=7)
    artifact = "NCD-006-windows-x64-2-1"
    evidence = dict(stamp, artifact=artifact, packageArtifact=f"package-{artifact}", purpose=pending)
    with pytest.raises(ValueError, match="Only formal qualification"):
        job.linked_receipt(dict(stamp, purpose=admitted), evidence, "c" * 64, "d" * 64)


@pytest.mark.skipif(sys.platform != "win32", reason="Uses the Windows journey imports")
@pytest.mark.parametrize("failure", (None, "input", "composed", "display"))
def test_downstream_capture_retains_only_raw_evidence_and_stops_on_unconfirmed_cleanup(
    monkeypatch, tmp_path, failure,
):
    from . import native_physical_click_consumer as physical
    from . import native_pointer_qualification as pointer
    from . import native_raster_qualification as raster
    from . import native_ui_qualification_composed as composed
    from . import native_ui_qualification_display as display

    scratch, package, wheel, reference, _, boundary = qualification_inputs(monkeypatch, tmp_path, **DOWNSTREAM)
    monkeypatch.setattr(job, "WHEEL", wheel.name)
    monkeypatch.setenv("PARITY_PACKAGE", str(package))
    stock = scratch / "netcoredbg.exe"
    stock.write_bytes(b"stock debugger")
    monkeypatch.setenv("PARITY_DEBUGGER", str(stock))
    reference_dir = scratch / "reference-bridge"
    reference_dir.mkdir()
    shutil.copyfile(reference, reference_dir / reference.name)
    for name in ("wpf", "winforms", "avalonia", "calibration"):
        path = scratch / job.FIXTURES[name]
        path.parent.mkdir()
        path.write_bytes(name.encode())
        path.with_suffix(".exe").write_bytes(name.encode() + b"-apphost")
    controlled = scratch / job.CONTROLLED
    controlled.parent.mkdir()
    controlled.write_bytes(b"controlled raster observer")
    desktop = SimpleNamespace(user=SimpleNamespace(GetAsyncKeyState=lambda _: -1 if failure == "input" else 0))
    monkeypatch.setattr(physical, "DesktopWitness", lambda: nullcontext(desktop))

    def capture_composed(prepared, debugger, root):
        assert job.load(root.parent / "pointer/display-topology.json") == {"restored": True}
        assert (root.parent / "pointer/restored.json").is_file()
        root.mkdir()
        (root / "wire.json").write_text("composed original", encoding="utf-8")
        if failure == "composed":
            raise ValueError("composed ownership unconfirmed")
        return {"request": {"wire": "wire.json"}, "reference": {}, "actual": {}}

    def capture_base(prepared, debugger, root):
        root.mkdir()
        (root / "base.json").write_text("baseline original", encoding="utf-8")
        return {"original": "base.json"}

    @contextmanager
    def lease(prepared, root):
        trace = root / "display-topology.json"
        token = SimpleNamespace(trace=trace, active=True)
        try:
            yield token
        finally:
            token.active = False
            job.save(trace, {"restored": failure != "display"})
        if failure == "display":
            raise ValueError("display restoration unconfirmed")

    leases = {}

    def capture_offset(prepared, debugger, root, identity, active):
        assert active.active and not active.trace.exists()
        leases["pointer"] = active
        (root / "offset.json").write_text(identity["original"], encoding="utf-8")

    def capture_raster(prepared, debugger, root, *, controlled, calibration, lease):
        assert lease.active
        leases["raster"] = lease
        assert controlled.is_file() and calibration.read_bytes() == b"calibration"
        root.mkdir()
        (root / "pixels.png").write_bytes(b"raster original")
        return {}

    def capture_restored(prepared, debugger, root, identity):
        assert job.load(root / "display-topology.json") == {"restored": True}
        (root / "restored.json").write_text("restored original", encoding="utf-8")

    monkeypatch.setattr(composed, "capture_composed", capture_composed)
    monkeypatch.setattr(pointer, "capture_prepared_pointer_base", capture_base)
    monkeypatch.setattr(pointer, "capture_prepared_pointer_offset", capture_offset)
    monkeypatch.setattr(pointer, "capture_prepared_pointer_restored", capture_restored)
    monkeypatch.setattr(pointer, "replay_prepared_pointer", lambda *args: {})
    monkeypatch.setattr(display, "live_display", lease)
    monkeypatch.setattr(raster, "capture_prepared_raster", capture_raster)
    if failure:
        with pytest.raises(ValueError, match="clean input state|ownership unconfirmed|restoration unconfirmed"):
            job.capture(boundary)
    else:
        job.capture(boundary)

    raw = scratch / "ui-downstream"
    provenance = job.load(raw / "prepared-pair.json")
    assert provenance["purpose"] == "ui-downstream"
    assert provenance["runnerImage"] == "win25-vs2026:20261207.335.1"
    assert set(provenance["fixtures"]) == {"wpf", "winforms", "avalonia", "calibration"}
    assert provenance["package"]["sha256"] == job.sha256(package)
    assert (raw / "composed/wire.json").exists() == (failure not in ("input", "display"))
    assert (raw / "composed/diagnostic-replay.json").exists() == (failure is None)
    if failure != "input":
        assert leases["pointer"] is leases["raster"]
    assert (raw / "raster/pixels.png").exists() == (failure != "input")
    assert (raw / "pointer/restored.json").exists() == (failure not in ("input", "display"))
    assert not any((raw / name).exists() for name in ("profiles.json", "traces", "provider", "clipboard"))
    assert not (scratch / "evidence").exists() and not (scratch / job.PENDING).exists()
    with pytest.raises(ValueError, match="Only formal qualification"):
        job.emit(boundary)


def test_formal_capture_leaves_no_pending_receipt_if_package_changed(monkeypatch, tmp_path):
    scratch, package, wheel, reference, _, boundary = qualification_inputs(monkeypatch, tmp_path)
    monkeypatch.setattr(job, "WHEEL", wheel.name)
    monkeypatch.setenv("PARITY_PACKAGE", str(package))
    stock = scratch / "netcoredbg.exe"
    stock.write_bytes(b"stock debugger")
    monkeypatch.setenv("PARITY_DEBUGGER", str(stock))
    stage = scratch / "reference-bridge"
    stage.mkdir()
    shutil.copyfile(reference, stage / reference.name)
    for relative in set(job.FIXTURES.values()):
        fixture = scratch / relative
        fixture.parent.mkdir(exist_ok=True)
        fixture.write_bytes(b"fixture")
        fixture.with_suffix(".exe").write_bytes(b"apphost")
    for relative in (job.CONTROLLED, job.RUNTIME10, job.TEXT_REFERENCE, "clipboard-host-admission.json"):
        path = scratch / relative
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"prerequisite")

    def capture_with_changed_package(*_):
        with package.open("ab") as stream:
            stream.write(b"appended after the capture")
        return {}

    monkeypatch.setattr(job, "capture_families", capture_with_changed_package)
    monkeypatch.setattr(job.evidence, "write_evidence", lambda *args, **kwargs: {})
    with pytest.raises(ValueError, match="Candidate ZIP changed"):
        job.capture(boundary)
    assert not (scratch / job.PENDING).exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Uses the Windows journey imports")
@pytest.mark.parametrize("failure", (None, "input", "composed"))
def test_composed_diagnostic_runs_only_the_composed_fallback_cells(monkeypatch, tmp_path, failure):
    from . import native_held_modifier_consumer as held
    from . import native_physical_click_consumer as physical
    from . import native_ui_qualification_composed as composed

    scratch, package, wheel, reference, _, boundary = qualification_inputs(
        monkeypatch, tmp_path, **COMPOSED
    )
    monkeypatch.setattr(job, "WHEEL", wheel.name)
    monkeypatch.setenv("PARITY_PACKAGE", str(package))
    stock = scratch / "netcoredbg.exe"
    stock.write_bytes(b"stock debugger")
    monkeypatch.setenv("PARITY_DEBUGGER", str(stock))
    reference_dir = scratch / "reference-bridge"
    reference_dir.mkdir()
    shutil.copyfile(reference, reference_dir / reference.name)
    for name in ("wpf", "winforms", "avalonia", "calibration"):
        path = scratch / job.FIXTURES[name]
        path.parent.mkdir()
        path.write_bytes(name.encode())
        path.with_suffix(".exe").write_bytes(name.encode() + b"-apphost")
    desktop = SimpleNamespace(user=SimpleNamespace(GetAsyncKeyState=lambda _: -1 if failure == "input" else 0))
    monkeypatch.setattr(physical, "DesktopWitness", lambda: nullcontext(desktop))
    calls = []

    def capture_pointer_raster(prepared, debugger, output):
        raise AssertionError("the composed diagnostic must not touch pointer, display or raster")

    def capture_composed(prepared, debugger, root, *, fallback_only=False):
        calls.append(fallback_only)
        assert fallback_only is True
        assert job.load(root.parent / "starting-input.json") == {"pressed": []}
        root.mkdir()
        (root / "wire.json").write_text("composed fallback original", encoding="utf-8")
        if failure == "composed":
            raise ValueError("composed fallback ownership unconfirmed")
        return {"request": {"wire": "wire.json"}, "reference": {}, "actual": {}}

    monkeypatch.setattr(job, "capture_pointer_raster", capture_pointer_raster)
    monkeypatch.setattr(job, "capture_families", lambda *args: pytest.fail("composed must not capture other families"))
    monkeypatch.setattr(composed, "capture_composed", capture_composed)
    if failure:
        with pytest.raises(ValueError, match="clean input state|ownership unconfirmed"):
            job.capture(boundary)
    else:
        job.capture(boundary)

    raw = scratch / "ui-composed"
    provenance = job.load(raw / "prepared-pair.json")
    assert provenance["purpose"] == "ui-composed"
    assert provenance["runnerImage"] == "win25-vs2026:20261207.335.1"
    assert set(provenance["fixtures"]) == {"wpf", "winforms", "avalonia", "calibration"}
    assert provenance["package"]["sha256"] == job.sha256(package)
    assert calls == ([] if failure == "input" else [True])
    assert (raw / "composed/wire.json").exists() is (failure != "input")
    assert (raw / "composed/diagnostic-replay.json").exists() is (failure is None)
    assert not any((raw / name).exists() for name in ("pointer", "raster", "evidence"))
    assert job.load(raw / "starting-input.json") == {
        "pressed": [] if failure != "input" else list(held.CHECKED)
    }
    assert not (scratch / "evidence").exists() and not (scratch / job.PENDING).exists()
    with pytest.raises(ValueError, match="Only formal qualification"):
        job.emit(boundary)


@pytest.mark.parametrize("purpose", ("ui-composed", "ui-contract-gaps", "ui-keyboard-selectors"))
def test_diagnostic_staging_skips_unrelated_families_and_references(monkeypatch, tmp_path, purpose):
    monkeypatch.setattr(job, "catalog_owners", lambda: pytest.fail("composed must not claim catalog owners"))
    monkeypatch.setattr(job, "fetch_wheel", lambda scratch: scratch.mkdir())
    monkeypatch.setattr(job.pair, "dotnet_host", lambda: pytest.fail("composed needs no .NET 10 runtime"))
    monkeypatch.setattr(job, "stage_text_reference", lambda *args: pytest.fail("composed needs no text reference"))
    scratch = tmp_path / "run"
    job.stage(tmp_path, {"purpose": purpose, "scratch": scratch})
    assert scratch.is_dir() and not any(scratch.iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Uses the live raster runner admission")
def test_raster_requires_the_same_current_downstream_pair(monkeypatch, tmp_path):
    from . import native_raster_qualification as raster

    scratch, _, _, _, _, boundary = qualification_inputs(monkeypatch, tmp_path, **DOWNSTREAM)
    prepared = SimpleNamespace(boundary=boundary, scratch=scratch)
    with pytest.raises(ValueError, match="raster evidence outside run scratch"):
        raster.capture_prepared_raster(prepared, scratch, tmp_path, controlled=scratch, calibration=scratch, lease=None)
    prepared.boundary = {**boundary, "purpose": "qualification"}
    with pytest.raises(ValueError, match="wrong live raster qualification"):
        raster.capture_prepared_raster(prepared, scratch, tmp_path, controlled=scratch, calibration=scratch, lease=None)
