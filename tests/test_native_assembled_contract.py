"""Offline controls. NCD047_ARCHIVE_ROOT enables exact retained Actions originals."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

from . import native_assembled_profiles as indexed
from .native_assembled_contract import (
    FamilyUpload,
    grade_platform,
    require_current_matrix,
    require_current_profiles,
)
from .test_native_assembled_profiles import retained


@pytest.fixture
def registered_linux():
    return {
        "card": "NCD-047",
        "platform": "linux-x64",
        "sourceSha": "7" * 40,
        "runId": 10,
        "attempt": 1,
        "producerJobId": 20,
        "packageArtifactId": 30,
        "packageArtifact": "package-NCD-047-linux-x64-10-1",
        "packageFile": "candidate.tar.gz",
        "packageArchiveSha256": "1" * 64,
        "packageSha256": "2" * 64,
        "payloadSha256": "3" * 64,
        "hostSha256": "4" * 64,
        "packageMembers": {member: "5" * 64 for member in indexed.PLATFORMS["linux-x64"]},
    }


def behavior_upload(registration, path=b"not an archive", *, job_id=21, artifact_id=31, run=10):
    return FamilyUpload(
        "posix",
        path,
        artifact_id,
        f"profiles-behavior-NCD-047-linux-x64-{run}-1",
        "a" * 64,
        {
            "id": job_id,
            "name": "Installed behavior / linux-x64",
            "head_sha": registration["sourceSha"],
            "run_id": run,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
        },
    )


def test_catalog_only_cannot_supply_the_frozen_contract(registered_linux):
    with pytest.raises(ValueError, match="unproved current profiles") as rejected:
        asyncio.run(require_current_profiles(registered_linux, [], current=registered_linux))
    for anchor in (
        "tool:start_debug/program",
        "tool:ui_click/x",
        "tool:run_runtime_smoke/plan",
        "resource:debug://state",
        "prompt:debug-exception",
    ):
        assert anchor in str(rejected.value)


@pytest.mark.parametrize("field,value", [("attempt", 2), ("sourceSha", "8" * 40), ("runId", 9)])
def test_foreign_producer_is_rejected_before_reading_any_archive(registered_linux, field, value):
    with pytest.raises(ValueError, match="foreign selected candidate"):
        asyncio.run(
            require_current_profiles(
                registered_linux, [], current={**registered_linux, field: value}
            )
        )


@pytest.mark.parametrize("job_id,artifact_id", [(20, 31), (21, 30)])
def test_producer_cannot_observe_its_own_upload(registered_linux, job_id, artifact_id):
    upload = behavior_upload(registered_linux, job_id=job_id, artifact_id=artifact_id)
    with pytest.raises(ValueError, match="duplicate or swapped"):
        asyncio.run(require_current_profiles(registered_linux, [upload], current=registered_linux))


def test_duplicate_observer_family_cannot_fill_a_missing_family(registered_linux):
    uploads = [
        behavior_upload(registered_linux),
        behavior_upload(registered_linux, job_id=22, artifact_id=32),
    ]
    with pytest.raises(ValueError, match="duplicate or inapplicable profile family"):
        asyncio.run(require_current_profiles(registered_linux, uploads, current=registered_linux))


def test_observer_must_be_in_the_exact_current_run(registered_linux):
    upload = behavior_upload(registered_linux, run=11)
    with pytest.raises(ValueError, match="foreign current observer"):
        asyncio.run(require_current_profiles(registered_linux, [upload], current=registered_linux))


def test_matrix_cannot_be_sampled_down_to_one_platform(registered_linux):
    with pytest.raises(ValueError, match="missing or foreign candidate platform"):
        asyncio.run(
            require_current_matrix(
                {"linux-x64": registered_linux}, {"linux-x64": []}, current=registered_linux
            )
        )


def posix_original(run, artifact, observer_job, head, digest):
    root = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not root:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    path = Path(root) / str(run) / f"{artifact}.zip"
    with ZipFile(path) as archive:
        inputs = json.loads(archive.read("behavior/inputs.json"))
    assert inputs["runId"] == 48992380055 and inputs["packageArtifactId"] == 16623419319
    assert inputs["sourceSha"] == "25d0e4508f290060b63660d9fffc22a89e19ac01"
    registration = {key: inputs[key] for key in indexed.REGISTRATION}
    observer = FamilyUpload(
        "posix",
        path,
        artifact,
        f"diagnostic-install-NCD-047-linux-x64-{run}-1",
        digest,
        {
            "id": observer_job,
            "name": "Installed client / linux-x64",
            "head_sha": head,
            "run_id": run,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
        },
    )
    return registration, observer


@pytest.fixture
def posix_ui():
    return posix_original(
        49018633617,
        16635881550,
        150774663370,
        "577fd862b84476312bee0ec3761d81c7ca343e2d",
        "a3c2bcaef6706195306a87824b05f91892785242e05b0ad804a26b008cb644f5",
    )


@pytest.mark.parametrize("field", ["requestId", "arguments", "wireOutcome", "sources"])
def test_regrading_old_labels_never_changes_a_client_exchange(field):
    from .native_assembled_contract import _same_ui_originals

    def rows(status):
        active = dict(status=status, requestId=36, arguments={}, sources=[], wireOutcome={"modifiers": []})
        return {"ledger": dict(tool="ui_get_held_modifiers", route="backend", operands=[], preconditions=[],
                               status="PAIRED_REQUESTS_UI_DELTA_OBSERVED",
                               originals={"candidate": dict(wire="original", phases={"active": active})})}

    stored, current = rows("previous"), rows("empty ledger")
    assert _same_ui_originals(stored, current)
    del current["ledger"]["originals"]["candidate"]["phases"]["active"][field]
    assert not _same_ui_originals(stored, current)


def test_regrade_console_restrictions_with_missing_sibling_route(posix_ui):
    registration, upload = posix_ui
    result = asyncio.run(grade_platform(registration, upload))
    claims = result["claims"]
    assert result["mode"] == "diagnostic" and "profiles.json" not in result
    assert len(claims) == 543
    assert {row["state"] for row in claims.values()} == {"OBSERVED", "UNRESOLVED", "MISSING"}
    assert claims["tool:ui_invoke"]["state"] == "UNRESOLVED"
    assert claims["tool:run_runtime_smoke"]["state"] == "MISSING"
    assert all(row.get("status") is None for row in claims.values())
    assert any(
        row["sourceEvidence"]["artifactId"] == upload.artifact_id
        for row in claims.values()
        if row["state"] == "OBSERVED"
    )


def test_regrade_durable_and_active_smoke_without_crediting_ui(tmp_path, monkeypatch):
    from . import native_posix_active_smoke as active

    fixture = tmp_path / active.FIXTURE.name
    fixture.write_bytes(active.FIXTURE.read_bytes().replace(b"\r\n", b"\n"))
    monkeypatch.setattr(active, "FIXTURE", fixture)
    registration, upload = posix_original(
        49017556712,
        16635127867,
        150771179334,
        "4a2f5998c17b15132c99c5bf00a9c77043be3a7a",
        "5be15f00f10f852125285f8bd23e1c0c102161861d34ab107164ebe42af0503d",
    )
    result = asyncio.run(grade_platform(registration, upload))
    rows = result["claims"]
    assert rows["tool:runtime_smoke_mark_event_cursor/include_trace_source"]["state"] == "OBSERVED"
    assert rows["tool:ui_invoke"]["state"] == "MISSING"
    assert sum(row["state"] == "OBSERVED" for row in rows.values()) == 34


def mutate(upload, member, change=None):
    members = {member} if isinstance(member, str) else set(member)
    payload = BytesIO()
    with ZipFile(upload.archive) as source, ZipFile(payload, "w") as target:
        for entry in source.infolist():
            value = source.read(entry)
            if entry.filename in members:
                if change is None:
                    continue
                document = json.loads(value)
                change(document)
                value = json.dumps(document).encode()
            target.writestr(entry, value)
    raw = payload.getvalue()
    return replace(upload, archive=raw, archive_sha256=hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize(
    "substitution", ["member", "summary", "removed", "outer", "host", "members", "job"]
)
def test_console_regrade_rejects_replaced_or_missing_original(posix_ui, substitution):
    registration, upload = posix_ui
    if substitution == "host":
        registration = {**registration, "hostSha256": "1" * 64}
        forged = upload
    elif substitution == "members":
        registration = {
            **registration,
            "packageMembers": {**registration["packageMembers"], indexed.SERVER: "2" * 64},
        }
        forged = upload
    elif substitution == "job":
        forged = replace(upload, job={**upload.job, "id": upload.job["id"] + 1})
    elif substitution == "outer":
        forged = replace(upload, archive_sha256="1" * 64)
    elif substitution == "summary":
        forged = mutate(
            upload,
            "behavior/comparison.json",
            lambda report: report["uiCases"]["ui_invoke/id"].update(
                status="PAIRED_PLATFORM_REFUSALS_OBSERVED"
            ),
        )
    else:
        forged = mutate(
            upload,
            "behavior/ui-discovery/candidate/frames.json",
            (lambda frames: frames.pop()) if substitution == "member" else None,
        )
    with pytest.raises(
        ValueError,
        match=(
            "digest differs|substituted POSIX original|missing or unverified|workbook differs"
            "|foreign candidate registration|installed observation owner"
        ),
    ):
        asyncio.run(grade_platform(registration, forged))


def test_diagnostic_cannot_be_promoted_by_renaming_upload(posix_ui):
    registration, upload = posix_ui
    renamed = replace(
        upload,
        artifact_name=upload.artifact_name.replace("diagnostic-install", "profiles-behavior"),
        job={**upload.job, "name": "Installed behavior / linux-x64"},
    )
    with pytest.raises(ValueError, match="foreign current observer"):
        asyncio.run(require_current_profiles(registration, [renamed], current=registration))


def test_full_retained_debugger_family_uses_the_same_claim_table():
    registration, upload = retained("windows-debugger")
    claims = asyncio.run(grade_platform(registration, upload))["claims"]
    assert claims["prompt:debug-exception"]["state"] == "OBSERVED"
    assert claims["tool:ui_invoke"]["state"] == "MISSING"
    assert sum(row["state"] == "OBSERVED" for row in claims.values()) == 212


def test_original_windows_monitor_needs_reference_and_candidate_wires():
    root = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not root:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    path = Path(root) / "49014811017/16633967087.zip"
    with ZipFile(path) as archive:
        inputs = json.loads(archive.read("candidate.json"))
    assert inputs["runId"] == 49013923248 and inputs["packageArtifactId"] == 16632838722
    registration = {key: inputs[key] for key in indexed.REGISTRATION}
    upload = FamilyUpload(
        "ui",
        path,
        16633967087,
        "diagnostic-ui-NCD-047-windows-x64-49014811017-1",
        "6b0c09e0fd1b51bb74426104b75f388bdc2071057fa174e995de1aa7e71ea181",
        {
            "id": 150762310035,
            "name": "Installed UI / windows-x64",
            "run_id": 49014811017,
            "head_sha": "bbde71f46d508f55b38918a396d472c37cf1162e",
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
        },
    )
    ident = "tool:ui_diff/fields"
    assert asyncio.run(grade_platform(registration, upload))["claims"][ident]["state"] == "OBSERVED"
    missing = mutate(
        upload, ("monitor/fallback-wpf-reference-wire.json", "monitor/wpf-reference-wire.json")
    )
    with pytest.raises(ValueError, match="missing or oversized monitor original"):
        asyncio.run(grade_platform(registration, missing))


def test_same_run_diagnostic_remains_nonqualifying_even_under_current_name():
    root = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not root:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    path = Path(root) / "49018156425/16635398702.zip"
    with ZipFile(path) as archive:
        inputs = json.loads(archive.read("behavior/inputs.json"))
    assert inputs["runId"] == inputs["observer"]["runId"] == 49018156425
    registration = {key: inputs[key] for key in indexed.REGISTRATION}
    upload = FamilyUpload(
        "posix",
        path,
        16635398702,
        "profiles-behavior-NCD-047-macos-x64-49018156425-1",
        "c6ce29bbe06d411b38341a5b1fa6adb9e6151ba2439581ed0d4f08de205368c2",
        {
            "id": 150774857000,
            "name": "Installed behavior / macos-x64",
            "run_id": 49018156425,
            "head_sha": inputs["sourceSha"],
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
        },
    )
    with pytest.raises(ValueError, match="foreign POSIX comparison identity"):
        asyncio.run(require_current_profiles(registration, [upload], current=registration))
