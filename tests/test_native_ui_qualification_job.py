import sys

import pytest

from . import native_ui_qualification_job as job


@pytest.mark.skipif(sys.platform != "win32", reason="Uses the Windows journey imports")
def test_every_released_ui_tool_has_exactly_one_real_qualification_family():
    owners = job.catalog_owners()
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
        job.add_family(groups, tmp_path / "monitor", tmp_path, {"ui_find_element": groups["ui_find_element"]})


def test_receipt_cannot_publish_evidence_from_a_different_attempt():
    stamp = dict(card="NCD-006", platform="windows-x64", sourceSha="a" * 40, runId=2, attempt=1, jobId=7)
    artifact = "NCD-006-windows-x64-2-1"
    pending = {**stamp, "artifact": artifact, "packageArtifact": f"package-{artifact}"}
    result = job.linked_receipt(stamp, pending, "sha256:" + "c" * 64, "d" * 64)
    assert result["archiveSha256"] == "c" * 64
    assert result["packageArchiveSha256"] == "d" * 64
    with pytest.raises(ValueError, match="another job"):
        job.linked_receipt({**stamp, "attempt": 2}, pending, "c" * 64, "d" * 64)
