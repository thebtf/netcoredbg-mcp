import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from . import native_ui_qualification_job as job


@pytest.mark.parametrize(
    ("card", "mode", "provider_slice", "fixture_names"),
    [
        (
            "NCD-006", "qualification", "",
            ["WinFormsSelectionTen", "ProviderAttachFixture", "SmokeTestApp", "AvaloniaSmokeApp",
             "WpfSmokeApp"],
        ),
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


def test_receipt_cannot_publish_evidence_from_a_different_attempt():
    stamp = dict(
        card="NCD-006", platform="windows-x64", sourceSha="a" * 40, runId=2, attempt=1, jobId=7,
    )
    artifact = "NCD-006-windows-x64-2-1"
    pending = {**stamp, "artifact": artifact, "packageArtifact": f"package-{artifact}"}
    result = job.linked_receipt(stamp, pending, "sha256:" + "c" * 64, "d" * 64)
    assert result["archiveSha256"] == "c" * 64
    assert result["packageArchiveSha256"] == "d" * 64
    with pytest.raises(ValueError, match="another job"):
        job.linked_receipt({**stamp, "attempt": 2}, pending, "c" * 64, "d" * 64)
