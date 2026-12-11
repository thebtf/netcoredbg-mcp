"""Data-only checks for the NCD-006 evidence index and receipt assembly.

Nothing here installs, launches or observes a peer. Each case feeds recorded rows for the
frozen catalog into one assembly call and checks what the judge would read back: 273
catalog rows, two acceptance cases, empty manifest coverage arrays, the exact artifact and
package names, and refusals for a missing row, an extra row, a cross-linked acceptance ID
and a run or package that does not belong to this card.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from . import native_ui_qualification_receipt as receipt
from .native_replacement_verify import frozen


def catalog_rows() -> list[str]:
    tools = frozen("catalog")["catalog"]["tools"]
    return [
        key
        for name, definition in tools.items()
        if name.startswith("ui_")
        for key in (
            f"tool:{name}",
            *(f"tool:{name}/{field}" for field in definition["inputSchema"]["properties"]),
        )
    ]


def stamp() -> dict:
    return {
        "card": "NCD-006",
        "platform": "windows-x64",
        "sourceSha": "a" * 40,
        "packageSha256": "b" * 64,
        "hostSha256": "c" * 64,
        "packageMembers": {name: "e" * 64 for name in receipt.MEMBERS},
        "runId": 411,
        "attempt": 2,
        "jobId": 412,
    }


def record(ident: str) -> dict:
    return {
        "id": ident,
        "observed": f"the installed host exercised {ident}",
        "status": "PRODUCT_WORKS",
        "request": {"tool": ident.partition("/")[2] or ident.removeprefix("tool:")},
        "reference": {"reply": {"ok": True}},
        "actual": {"reply": {"ok": True}},
    }


def groups(rows: list[str] | None = None) -> dict:
    rows = catalog_rows() if rows is None else rows
    grouped: dict[str, list[dict]] = {case: [record(case)] for case in receipt.CASES}
    for ident in rows:
        tool = ident.removeprefix("tool:").partition("/")[0]
        grouped.setdefault(tool, []).append(record(ident))
    return grouped


def write(output: Path, recorded: dict | None = None, status: dict | None = None) -> dict:
    return receipt.write_evidence(
        output, status if status is not None else stamp(), groups() if recorded is None else recorded,
        owned_cleanup=True,
    )


# ── the valid artifact ───────────────────────────────────────────────────


def test_valid_groups_write_the_exact_index_and_receipt(tmp_path):
    rows = catalog_rows()
    result = write(tmp_path)
    index = json.loads((tmp_path / "profiles.json").read_text(encoding="utf-8"))

    assert [row["id"] for row in index["rows"]] == rows
    assert len(set(row["id"] for row in index["rows"])) == len(rows) == 273
    assert not set(receipt.CASES) & set(row["id"] for row in index["rows"])
    assert all(row["status"] == "PRODUCT_WORKS" and row["observed"] for row in index["rows"])
    assert {key: index[key] for key in ("card", "sourceSha", "platform", "packageSha256")} == {
        "card": "NCD-006",
        "sourceSha": "a" * 40,
        "platform": "windows-x64",
        "packageSha256": "b" * 64,
    }

    locator = re.compile(r"traces/[A-Za-z0-9_/-]+\.json")
    for row in index["rows"]:
        assert locator.fullmatch(row["source"]) and "//" not in row["source"]
        trace = json.loads((tmp_path / row["source"]).read_text(encoding="utf-8"))
        assert {key: trace[key] for key in ("card", "sourceSha", "platform", "packageSha256")} == {
            key: index[key] for key in ("card", "sourceSha", "platform", "packageSha256")
        }
        sample = next(item for item in trace["records"] if item["id"] == row["id"])
        assert sample["observed"] == row["observed"]
        assert all(isinstance(sample[side], dict) and sample[side] for side in ("request", "reference", "actual"))

    assert result["artifact"] == "NCD-006-windows-x64-411-2"
    assert result["packageArtifact"] == "package-NCD-006-windows-x64-411-2"
    assert result["packageFile"] == "netcoredbg-mcp-native-windows-x64.zip"
    assert result["packageMembers"] == stamp()["packageMembers"]
    assert "packageArchiveSha256" not in result
    assert result["coverage"] == {"tools": [], "prompts": [], "resources": []}
    assert result["ownedCleanup"] is True
    assert [case["id"] for case in result["cases"]] == list(receipt.CASES)
    for case in result["cases"]:
        assert locator.fullmatch(case["source"])
        trace = json.loads((tmp_path / case["source"]).read_text(encoding="utf-8"))
        assert [item["id"] for item in trace["records"]] == [case["id"]]


def test_link_upload_binds_both_completed_uploads(tmp_path):
    result = write(tmp_path)
    assert receipt.link_upload(result, "f" * 64, "d" * 64) == {
        **result, "archiveSha256": "f" * 64, "packageArchiveSha256": "d" * 64,
    }


def test_unproved_cleanup_cannot_create_a_formal_index(tmp_path):
    with pytest.raises(ValueError, match="owned cleanup was not proved"):
        receipt.write_evidence(tmp_path, stamp(), groups(), owned_cleanup=False)
    assert list(tmp_path.iterdir()) == []


# ── the row set ──────────────────────────────────────────────────────────


def test_a_missing_catalog_row_is_refused(tmp_path):
    recorded = groups()
    recorded["ui_click"] = [item for item in recorded["ui_click"] if item["id"] != "tool:ui_click"]
    with pytest.raises(ValueError, match=r"missing rows: \['tool:ui_click'\]"):
        write(tmp_path, recorded)


def test_an_extra_row_is_refused(tmp_path):
    recorded = groups()
    recorded["ui_click"].append(record("tool:ui_click/timeoutSeconds"))
    with pytest.raises(ValueError, match=r"unexpected: \['tool:ui_click/timeoutSeconds'\]"):
        write(tmp_path, recorded)


def test_a_record_without_its_original_evidence_is_refused(tmp_path):
    recorded = groups()
    recorded["ui_click"][1]["actual"] = {}
    with pytest.raises(ValueError, match="missing actual for tool:ui_click"):
        write(tmp_path, recorded)


def test_a_partially_replayed_record_is_not_promoted(tmp_path):
    recorded = groups()
    recorded["ui_click"][0]["status"] = "PARTIALLY_WORKS"
    with pytest.raises(ValueError, match="replay did not prove tool:ui_click"):
        write(tmp_path, recorded)
    assert list(tmp_path.iterdir()) == []


def test_a_record_without_an_observation_is_refused(tmp_path):
    recorded = groups()
    recorded["ui_click"][1]["observed"] = "  "
    with pytest.raises(ValueError, match="missing observation: tool:ui_click"):
        write(tmp_path, recorded)


def test_an_empty_group_is_refused(tmp_path):
    recorded = groups()
    recorded["ui_click"] = []
    with pytest.raises(ValueError, match="no replayed records for ui_click"):
        write(tmp_path, recorded)


def test_two_groups_that_share_a_locator_are_refused(tmp_path):
    recorded = groups()
    moved = {"tool:ui_click/xpath", "tool:ui_click/name"}
    recorded["ui_click"] = [item for item in recorded["ui_click"] if item["id"] not in moved]
    recorded["ui/click"] = [record("tool:ui_click/xpath")]
    recorded["ui:click"] = [record("tool:ui_click/name")]
    with pytest.raises(ValueError, match="duplicate group locator: traces/ui-click.json"):
        write(tmp_path, recorded)


# ── acceptance IDs ───────────────────────────────────────────────────────


def test_an_acceptance_case_inside_a_tool_group_is_refused(tmp_path):
    recorded = groups()
    del recorded["AC-006-1"]
    recorded["ui_click"].append(record("AC-006-1"))
    with pytest.raises(ValueError, match="acceptance case outside its own group: AC-006-1"):
        write(tmp_path, recorded)


def test_an_acceptance_group_carrying_catalog_rows_is_refused(tmp_path):
    recorded = groups()
    recorded["AC-006-2"].append(record("tool:ui_click"))
    with pytest.raises(ValueError, match="catalog row inside an acceptance group: tool:ui_click"):
        write(tmp_path, recorded)


def test_a_repeated_evidence_id_is_refused(tmp_path):
    recorded = groups()
    recorded["ui_click"].append(record("tool:ui_click"))
    with pytest.raises(ValueError, match="duplicate evidence ID: tool:ui_click"):
        write(tmp_path, recorded)


def test_a_catalog_row_moved_into_an_acceptance_group_is_refused(tmp_path):
    recorded = groups()
    moved = [item for item in recorded["ui_click"] if item["id"] == "tool:ui_click/xpath"]
    recorded["ui_click"] = [item for item in recorded["ui_click"] if item not in moved]
    recorded["AC-006-1"].extend(moved)
    with pytest.raises(ValueError, match="catalog row inside an acceptance group: tool:ui_click/xpath"):
        write(tmp_path, recorded)


# ── run and package binding ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"card": "NCD-031"}, "wrong qualification cell"),
        ({"platform": "linux-x64"}, "wrong qualification cell"),
        ({"sourceSha": "A" * 40}, "wrong qualification source"),
        ({"runId": 0}, "missing qualification run identity"),
        ({"attempt": "2"}, "missing qualification run identity"),
        ({"packageSha256": "b" * 63}, "missing package identity: packageSha256"),
        ({"hostSha256": None}, "missing package identity: hostSha256"),
        ({"packageMembers": {}}, "wrong package member digest map"),
        ({"packageMembers": "e" * 64}, "missing package member digest map"),
        (
            {"packageMembers": {"NetCoreDbg.Mcp.Stateless.dll": "e" * 64, "coreclr.dll": "e" * 64}},
            "wrong package member digest map",
        ),
        (
            {"packageMembers": {**stamp()["packageMembers"], "YamlDotNet.dll": "e" * 64}},
            "wrong package member digest map",
        ),
        (
            {"packageMembers": {**stamp()["packageMembers"], "coreclr.dll": "E" * 64}},
            "wrong package member digest map",
        ),
    ],
)
def test_a_foreign_run_or_package_is_refused(tmp_path, change, message):
    with pytest.raises(ValueError, match=message):
        write(tmp_path, None, {**stamp(), **change})
    assert not (tmp_path / "profiles.json").exists()


def test_link_upload_refuses_another_run_and_a_non_digest(tmp_path):
    result = write(tmp_path)
    with pytest.raises(ValueError, match="receipt does not name its run"):
        receipt.link_upload({**result, "attempt": 3}, "f" * 64, "d" * 64)
    with pytest.raises(ValueError, match="receipt does not name its run"):
        receipt.link_upload({**result, "artifact": "NCD-006-windows-x64-410-2"}, "f" * 64, "d" * 64)
    with pytest.raises(ValueError, match="wrong qualification receipt"):
        receipt.link_upload({**result, "card": "NCD-031"}, "f" * 64, "d" * 64)
    for digest in ("F" * 64, "f" * 63, ""):
        with pytest.raises(ValueError, match="missing uploaded archive digest"):
            receipt.link_upload(result, digest, "d" * 64)
    with pytest.raises(ValueError, match="missing uploaded package digest"):
        receipt.link_upload(result, "f" * 64, "d" * 63)
    with pytest.raises(ValueError, match="wrong package upload locator"):
        receipt.link_upload({**result, "packageArtifact": "package-other"}, "f" * 64, "d" * 64)
