import pytest

from . import native_debugger_qualification_evidence as proof
from .native_qualification_evidence import link_upload
from .native_replacement_verify import load


def origin(platform):
    names = ["NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll"]
    names += (
        ["coreclr.dll"]
        if platform == "windows-x64"
        else [
            "libcoreclr.so",
            "netcoredbg-mcp-linux-launch",
            "netcoredbg-adapter-stdout",
        ]
    )
    return {
        "card": "NCD-007",
        "scope": "qualification",
        "platform": platform,
        "sourceSha": "a" * 40,
        "runId": 41,
        "attempt": 1,
        "jobId": 17,
        "hostSha256": "b" * 64,
        "referenceEntrySha256": "1" * 64,
        "candidateEntry": "/qualification/install/native",
        "referenceEntry": "/qualification/reference/env/mcp",
        "packageSha256": "c" * 64,
        "wheelSha256": proof.WHEEL_DIGEST,
        "packageMembers": dict.fromkeys(names, "d" * 64),
    }


def row(ident):
    return {
        "id": ident,
        "status": "PRODUCT_WORKS",
        "observed": "Test fixture evidence",
        "request": {"original": 3},
        "reference": {"original": 7},
        "actual": {"original": 8},
    }


def groups():
    return {
        "contracts": [row(ident) for ident in proof.required_profiles()],
        "cases": [row(ident) for ident in proof.CASES],
    }


def test_family_cannot_emit_a_standalone_receipt_for_an_assembly(tmp_path):
    assembled = {**origin("linux-x64"), "assembly": {"card": "NCD-047"}}
    with pytest.raises(ValueError, match="Wrong installed debugger qualification"):
        proof.receipt(tmp_path, assembled, groups(), owned_cleanup=True)


@pytest.mark.parametrize("platform", ["windows-x64", "linux-x64"])
def test_index_binds_the_complete_frozen_contract_to_registered_uploads(tmp_path, platform):
    stamp = origin(platform)
    current = groups()
    receipt = proof.receipt(tmp_path, stamp, current, owned_cleanup=True)
    index = load(tmp_path / "profiles.json")
    anchors = {entry["id"] for entry in index["rows"]}
    assert len(anchors) == 212
    assert {
        "tool:evaluate_expression/frame_id",
        "prompt:debug",
        "resource:debug://state",
    } <= anchors
    assert all(not ident.startswith(("tool:ui_", "tool:runtime_smoke_")) for ident in anchors)
    assert "tool:run_runtime_smoke" not in anchors
    assert load(tmp_path / "traces/contracts.json")["records"] == current["contracts"]
    assert load(tmp_path / "traces/cases.json")["records"] == current["cases"]
    assert receipt["coverage"] == {"tools": [], "prompts": [], "resources": []}
    assert receipt["packageMembers"] == stamp["packageMembers"]
    assert receipt["referenceEntrySha256"] == stamp["referenceEntrySha256"]
    assert (receipt["candidateEntry"], receipt["referenceEntry"]) == (
        stamp["candidateEntry"], stamp["referenceEntry"],
    )
    assert {case["id"] for case in receipt["cases"]} == set(proof.CASES)
    linked = link_upload(receipt, "e" * 64, "f" * 64)
    assert linked["artifact"] == f"NCD-007-{platform}-41-1"
    assert linked["packageArtifact"] == f"package-{linked['artifact']}"
    assert (linked["archiveSha256"], linked["packageArchiveSha256"]) == ("e" * 64, "f" * 64)


@pytest.mark.parametrize(
    ("defect", "message"),
    [
        ("partial", "Replay did not prove"),
        ("missing", "Missing rows"),
        ("extra", "unexpected"),
        ("duplicate", "Duplicate"),
        ("cleanup", "cleanup"),
        ("member", "package members"),
        ("empty-original", "Missing reference"),
        ("reference-entry", "installed entry"),
        ("same-entry-path", "distinct installed debugger entry paths"),
    ],
)
def test_partial_or_substituted_originals_do_not_get_a_complete_index(tmp_path, defect, message):
    current, stamp = groups(), origin("linux-x64")
    records = current["contracts"]
    if defect == "partial":
        records[0]["status"] = "PARTIALLY_WORKS"
    elif defect == "missing":
        records.pop()
    elif defect == "extra":
        records.append(row("tool:ui_click"))
    elif defect == "duplicate":
        records.append(records[0])
    elif defect == "member":
        del stamp["packageMembers"]["netcoredbg-mcp-linux-launch"]
    elif defect == "empty-original":
        records[0]["reference"] = {}
    elif defect == "reference-entry":
        del stamp["referenceEntrySha256"]
    elif defect == "same-entry-path":
        stamp["candidateEntry"] = stamp["referenceEntry"]
    with pytest.raises(ValueError, match=message):
        proof.receipt(tmp_path, stamp, current, owned_cleanup=defect != "cleanup")
    assert not (tmp_path / "profiles.json").exists()


def test_original_json_and_index_share_the_uncompressed_archive_budget(tmp_path, monkeypatch):
    (tmp_path / "raw.jsonl").write_bytes(b"a" * 13)
    (tmp_path / "profiles.json").write_bytes(b"b" * 8)
    monkeypatch.setattr(proof, "TRACE_LIMIT", 12)
    monkeypatch.setattr(proof, "TRACE_BUDGET", 40)
    with pytest.raises(ValueError, match="Oversized structured.*raw.jsonl"):
        proof._structured_budget(tmp_path)
    monkeypatch.setattr(proof, "TRACE_LIMIT", 16)
    monkeypatch.setattr(proof, "TRACE_BUDGET", 20)
    with pytest.raises(ValueError, match="aggregate budget"):
        proof._structured_budget(tmp_path)
    monkeypatch.setattr(proof, "TRACE_BUDGET", 21)
    proof._structured_budget(tmp_path)


def test_archive_registration_requires_both_exact_upload_digests():
    receipt = {"artifact": "run", "packageArtifact": "package-run"}
    with pytest.raises(ValueError, match="upload digest"):
        link_upload(receipt, "a" * 64, "")
    with pytest.raises(ValueError, match="artifact locator"):
        link_upload({**receipt, "packageArtifact": "package-other"}, "a" * 64, "b" * 64)
