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


WINDOWS_UI_ORIGINALS = {
    "grid-dialog": (49014807735, 16634955458, 150762300117,
                    "bbde71f46d508f55b38918a396d472c37cf1162e",
                    "767b8f364ff25ad14997a9c78f489d69047c058818c3cd2345d43ac09600213f"),
    "keyboard": (49019146258, 16636241194, 150776334723,
                 "4863bfa38c65207b80fa4c61d073583f6efafbb2",
                 "14e084e507738bd97a38cb79bf97c218f2931405b372f4c6ff1137ef2a30db86"),
    "monitor": (49027876316, 16639578911, 150804615022,
                "8cc732fd7f5d552bf11450c01d0ac1f8be1cb928",
                "0a29cf3ba8b1ad1fc3bc900b27c11668c678e32f9e5de3418d11cf58fa3652cf"),
}


def windows_ui_original(family="monitor"):
    root = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not root:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    run, artifact, job, source, digest = WINDOWS_UI_ORIGINALS[family]
    path = Path(root) / str(run) / f"{artifact}.zip"
    with ZipFile(path) as archive:
        inputs = json.loads(archive.read("candidate.json"))
    if family == "monitor":
        assert inputs["runId"] == 49013923248 and inputs["packageArtifactId"] == 16632838722
    registration = {key: inputs[key] for key in indexed.REGISTRATION}
    upload = FamilyUpload(
        "ui", path, artifact, f"diagnostic-ui-NCD-047-windows-x64-{run}-1", digest,
        {
            "id": job, "name": "Installed UI / windows-x64", "run_id": run,
            "head_sha": source, "run_attempt": 1, "status": "completed", "conclusion": "success",
        },
    )
    return registration, upload


def test_original_windows_grid_summary_cannot_replace_the_observation():
    registration, upload = windows_ui_original("grid-dialog")
    ident = "tool:ui_grid/end_index"
    assert asyncio.run(grade_platform(registration, upload))["claims"][ident]["state"] == "OBSERVED"

    def substitute(document):
        row = next(row for row in document["observations"]["ui_grid"] if row["id"] == ident)
        row.update({field: {"profile": "primary"} for field in ("request", "actual", "reference")})

    forged = mutate(upload, "partial-ui.json", substitute)
    assert asyncio.run(grade_platform(registration, forged))["claims"][ident]["state"] == "MISSING"


@pytest.mark.parametrize(
    "substitution", ["ambiguous-summary", "primary-locator", "fallback-locator"]
)
def test_original_windows_keyboard_does_not_bind_fallback_to_a_primary_exchange(substitution):
    registration, upload = windows_ui_original("keyboard")
    tool, ident = "ui_send_keys_batch", "tool:ui_send_keys_batch"
    primary, fallback = "editor-long-primary", "editor-long-fallback"
    with ZipFile(upload.archive) as source:
        document = json.loads(source.read("partial-ui.json"))
        original = next(row for row in document["observations"][tool] if row["id"] == ident)
        first = original["request"][fallback][0]
        assert first in original["request"][primary]

        def reply(stage):
            member = "keyboard/" + original["actual"][stage]["files"]["wire"]
            messages = [(frame["direction"], json.loads(frame["text"]))
                        for frame in json.loads(source.read(member))]
            return next(message for direction, message in messages
                        if direction == "received" and message.get("id") == first["id"])

        assert reply(fallback) == reply(primary)

    assert asyncio.run(grade_platform(registration, upload))["claims"][ident]["state"] == "OBSERVED"

    def substitute(document):
        row = next(row for row in document["observations"][tool] if row["id"] == ident)
        if substitution == "ambiguous-summary":
            row["actual"] = {fallback: {"request": first}}
            row["request"] = {fallback: [first]}
        elif substitution == "primary-locator":
            row["actual"][fallback] = row["actual"][primary]
        else:
            row["actual"][primary] = row["actual"][fallback]

    forged = mutate(upload, "partial-ui.json", substitute)
    assert asyncio.run(grade_platform(registration, forged))["claims"][ident]["state"] == "MISSING"


def test_original_windows_keyboard_rejects_replaced_fallback_response():
    registration, upload = windows_ui_original("keyboard")
    member = "keyboard/keyboard/raw/editor-long-fallback/fallback-wpf-candidate-wire.json"

    def substitute(frames):
        reply = next(frame for frame in frames if frame["direction"] == "received"
                     and json.loads(frame["text"]).get("id") == 5)
        message = json.loads(reply["text"])
        message["result"]["content"][0]["text"] = '{"data": {"substituted": true}}'
        reply["text"] = json.dumps(message)

    forged = mutate(upload, member, substitute)
    with pytest.raises(ValueError):
        asyncio.run(grade_platform(registration, forged))


def test_original_windows_diagnostic_derives_pointer_from_observer():
    registration, upload = windows_ui_original("keyboard")
    tool = "ui_send_system_event"

    def substitute(document):
        for row in document["observations"][tool]:
            row["sourceEvidence"] = {"observer": {"jobId": 1}, "members": {}}

    forged = mutate(upload, "partial-ui.json", substitute)
    claim = asyncio.run(grade_platform(registration, forged))["claims"][f"tool:{tool}"]
    assert claim["state"] == "OBSERVED"
    assert claim["sourceEvidence"]["observer"]["jobId"] == upload.job["id"]


@pytest.mark.parametrize("roots,run,artifact,digest", [
    (("discovery", "provider", "window-life"), 49002787973, 16630230979,
     "868f715c028a3ee6a3359f79c8fb3e4a0a5290679e27c832ef67dda722fd7faa"),
    (("clipboard",), 49010626916, 16631889211,
     "0a6e850a687429def5d71e97bfcb454ad7f03736d4d268ce7f4ce4be38b8f004"),
    (("raster",), 49010627330, 16631639924,
     "12049f626a39103a6865640d448fc2497f87a1ff4e3fbbf27823a3d9dd287978"),
])
def test_original_windows_prepared_families_reconstruct_frozen_rows(roots, run, artifact, digest):
    from . import native_assembled_contract as assembly
    from .native_ui_qualification_job import catalog_owners

    directory = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not directory:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    path = Path(directory) / str(run) / f"{artifact}.zip"
    with path.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == digest
    owners = catalog_owners()
    _, expected = indexed.frozen_catalog(indexed.CATALOG)
    with ZipFile(path) as source:
        archive = indexed.Archive(source)
        prepared = archive.json("prepared-pair.json")
        bound = {key: prepared[key] for key in (*indexed.STAMP, "jobId")}
        bound["packageSha256"] = prepared["package"]["sha256"]
        for family in roots:
            rows, _ = assembly._replay_windows_root(archive, family, bound)
            assert rows.keys() == {
                ident for ident in expected["ui"]
                if owners[ident.removeprefix("tool:").partition("/")[0]] == family
            }


@pytest.mark.parametrize(("mutation", "fixture", "stage", "diagnosis"), [
    ("swap-fixture", "winforms", "controls", "session does not own the original fixture"),
    ("edit-fixture", "winforms", "controls", "no witnessed Maximized state"),
    ("edit-decoy", "avalonia", "foreground", "decoy samples differ"),
    ("edit-comparison", "winforms", "controls", "framework comparison vs receiver replay"),
])
def test_original_framework_window_life_refuses_substituted_receiver_evidence(mutation, fixture, stage, diagnosis):
    from . import native_assembled_contract as assembly

    directory = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not directory:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    path = Path(directory) / "49002787973/16630230979.zip"
    root = f"window-life/raw/framework-{stage}/{fixture}/"
    suffix = "decoy" if mutation == "edit-decoy" else "fixture"
    member = root + ("primary-comparison.json" if mutation == "edit-comparison" else
                     f"{fixture}-candidate-{suffix}-witnesses.jsonl")
    rewritten = BytesIO()
    with ZipFile(path) as source, ZipFile(rewritten, "w") as target:
        archive = indexed.Archive(source)
        prepared = archive.json("prepared-pair.json")
        bound = {key: prepared[key] for key in (*indexed.STAMP, "jobId")}
        bound["packageSha256"] = prepared["package"]["sha256"]
        raw = source.read(member)
        if mutation == "swap-fixture":
            raw = source.read(root + f"{fixture}-reference-fixture-witnesses.jsonl")
        elif mutation == "edit-comparison":
            rows = json.loads(raw)
            rows["tool:ui_maximize_window"][0]["expectation"] = "forged-framework-outcome"
            raw = json.dumps(rows).encode()
        else:
            journal = [json.loads(line) for line in raw.splitlines()]
            label = "after-foreground" if mutation == "edit-decoy" else "tool:ui_maximize_window"
            observed = next(row["observation"] for row in journal if row["label"] == label)
            if mutation == "edit-fixture":
                assert observed["windows"]["main"]["state"] == "Maximized"
                observed["windows"]["main"]["state"] = "Normal"
            else:
                observed["fixture"]["events"]["mouse"] += 1
            raw = "\n".join(json.dumps(row) for row in journal).encode()
        for entry in source.infolist():
            target.writestr(entry, raw if entry.filename == member else source.read(entry))
    with ZipFile(rewritten) as source, pytest.raises(ValueError, match=diagnosis):
        assembly._replay_windows_root(indexed.Archive(source), "window-life", bound)


def test_original_windows_monitor_needs_reference_and_candidate_wires():
    registration, upload = windows_ui_original()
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

RESOURCE_ORIGINALS = (
    ("linux-arm64", 16637024866, 150793392603,
     "97dbc0aa738912b2c79e5888ba0ed45a9928130c30f0304f940414550d409038"),
    ("linux-x64", 16638123237, 150793392596,
     "3d57b280424759f773c2762ffbd4bf6ea49cd813b08378c77a0b8acaecb25f13"),
    ("macos-arm64", 16637742853, 150793392615,
     "519e4d6311b6973acb77b55928e65864d4d133b040724fb8eef6bc31e48cb71c"),
    ("macos-x64", 16638501164, 150793392571,
     "1b79cd9f342bd4851f1d8d19dfd858f0acdeaf9db2001f31b2e40bdee43dfb2c"),
)
RESOURCE_ROUTES = {
    "tool:ui_diff": {"ui_diff/captured"},
    "tool:ui_events": {"ui_events/read", "ui_events/stop"},
    "tool:ui_monitor_events": {"ui_monitor_events/retained-defaults", "ui_monitor_events/retained-options"},
    "tool:ui_monitor_poll": {"ui_monitor_poll/retained-defaults", "ui_monitor_poll/retained-options"},
    "tool:ui_monitor_wait": {"ui_monitor_wait/retained-defaults", "ui_monitor_wait/retained-options"},
    "tool:ui_drag": {"ui_drag/cached-ids"},
    "tool:ui_take_screenshot": {"ui_take_screenshot/strict-target"},
    "tool:ui_click_annotated": {"ui_click_annotated/current", "ui_click_annotated/generation"},
}


def resource_original(platform, artifact, observer_job, digest):
    root = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not root:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    path = Path(root) / "49024395842" / f"{artifact}.zip"
    with ZipFile(path) as archive:
        inputs = json.loads(archive.read("behavior/inputs.json"))
    assert (inputs["runId"], inputs["sourceSha"]) == (
        49021304368, "2f85d5ec2b12e382ec3b5dc90dbd507336b545be",
    )
    registration = {key: inputs[key] for key in indexed.REGISTRATION}
    upload = FamilyUpload(
        "posix", path, artifact, f"diagnostic-install-NCD-047-{platform}-49024395842-1", digest,
        {"id": observer_job, "name": f"Installed client / {platform}", "status": "completed",
         "conclusion": "success", "run_id": 49024395842, "run_attempt": 1,
         "head_sha": "10fc6cee9dc4a576cad6cf1fbd9f640f9568ce03"},
    )
    return registration, upload


@pytest.mark.parametrize(("platform", "artifact", "job", "digest"), RESOURCE_ORIGINALS)
def test_dependent_console_routes_keep_real_controls_without_windows_receipt(platform, artifact, job, digest):
    registration, upload = resource_original(platform, artifact, job, digest)
    claims = asyncio.run(grade_platform(registration, upload))["claims"]
    assert claims["tool:ui_get_window_tree"]["state"] == "OBSERVED"
    guarded = {"two-snapshots", "started-buffer", "started-monitor", "current-annotation", "verified-tree-cache"}
    for ident, routes in RESOURCE_ROUTES.items():
        claim = claims[ident]
        assert claim["state"] == "UNRESOLVED"
        for key in routes:
            gap = claim["reason"][key]
            assert gap["status"] == "CURRENT_WINDOWS_POSITIVE_UNVERIFIED"
            proof = gap["console"]
            assert proof["dependentOperationSent"] is False
            for side in ("reference", "candidate"):
                observed = proof["sides"][side]
                producers = observed["producerRefusalRequestIds"].values()
                assert producers and all(type(request_id) is int for request_id in producers)
                if proof["resource"] in guarded:
                    assert observed["emptyGuardRequestId"] < min(producers)
                if proof["resource"] in {"two-snapshots", "started-buffer", "started-monitor"}:
                    assert observed["failedProducerLookupRequestId"] > max(producers)
                else:
                    assert "failedProducerLookupRequestId" not in observed
    assert claims["tool:ui_clipboard_read"]["reason"]["ui_clipboard_read/default"] == "NO_PAIRED_ACTIVE_REQUEST"


@pytest.mark.parametrize("substitution", ["producer", "guard", "failed-lookup", "omitted-operation"])
def test_retained_console_disposition_cannot_substitute_report_metadata_for_raw_calls(substitution):
    registration, upload = resource_original(*RESOURCE_ORIGINALS[1])

    def substitute(report):
        row = report["uiCases"]["ui_diff/captured"]
        candidate = row["consoleDisposition"]["sides"]["candidate"]
        if substitution == "producer":
            candidate["producerRefusalRequestIds"]["ui_snapshot/id"] = 1
        elif substitution == "guard":
            del candidate["emptyGuardRequestId"]
        elif substitution == "failed-lookup":
            del row["originals"]["reference"]["phases"]["active"]["consoleControl"]
        else:
            row["originals"]["candidate"]["phases"]["active"]["requestId"] = candidate["failedProducerLookupRequestId"]

    with pytest.raises(ValueError, match="workbook differs from replayed originals"):
        asyncio.run(grade_platform(registration, mutate(upload, "behavior/comparison.json", substitute)))


@pytest.mark.parametrize("changed", ["sourceSha", "runId", "attempt", "job", "mode", "digest"])
def test_current_windows_relay_refuses_wrong_reservation_or_archive(registered_linux, changed):
    registration = {
        **registered_linux, "platform": "windows-x64", "producerJobId": 22, "packageArtifactId": 32,
        "packageArtifact": "package-NCD-047-windows-x64-10-1", "packageFile": "candidate.zip",
        "packageMembers": {member: "5" * 64 for member in indexed.PLATFORMS["windows-x64"]},
    }
    upload = FamilyUpload(
        "ui", b"not an archive", 33, "profiles-ui-NCD-047-windows-x64-10-1", "a" * 64,
        {"id": 23, "name": "Installed UI / windows-x64", "head_sha": registration["sourceSha"],
         "run_id": 10, "run_attempt": 1, "status": "completed", "conclusion": "success"},
    )
    if changed == "sourceSha":
        registration["sourceSha"] = "8" * 40
    elif changed == "runId":
        registration.update(runId=11, packageArtifact="package-NCD-047-windows-x64-11-1")
    elif changed == "attempt":
        registration.update(attempt=2, packageArtifact="package-NCD-047-windows-x64-10-2")
    elif changed == "job":
        upload = replace(upload, job={**upload.job, "id": registered_linux["producerJobId"]})
    elif changed == "mode":
        upload = replace(upload, artifact_name="diagnostic-ui-NCD-047-windows-x64-10-1")
    expected = {"job": "reused Windows relay", "mode": "wrong family upload name",
                "digest": "ZIP digest differs"}.get(changed, "foreign Windows relay reservation")
    with pytest.raises(ValueError, match=expected):
        asyncio.run(require_current_profiles(
            registered_linux, [], current=registered_linux, windows_ui=(registration, upload),
        ))


@pytest.mark.parametrize(("route", "action"), [("read", "read"), ("stop", "stop")])
def test_original_windows_monitor_positive_is_the_called_action(route, action):
    from . import native_assembled_contract as assembly
    from . import native_posix_ui_profiles as profiles

    registration, upload = windows_ui_original()
    plan, = (profile for profile in profiles.build_profiles(Path("unused"))
             if profiles.identity(profile) == f"ui_events/{route}")
    catalog, expected = indexed.frozen_catalog(indexed.CATALOG)
    observer = assembly._observer(upload, registration, diagnostic=True)
    with indexed.verified_archive(upload) as archive:
        rows = assembly._indexed(archive, upload, registration, observer, catalog,
                                 expected["ui"], diagnostic=True)
        wires = assembly._ui_wires(archive, "monitor")
        proof = assembly._windows_route_attempts(rows["tool:ui_events/buffer_id"], plan, wires, {})
        assert proof.keys() == {"reference", "candidate"}
        for side, attempts in proof.items():
            assert all(call["arguments"]["action"] == action for call in attempts.values())
            assert all(call["wire"] == f"monitor/wpf-{side}-wire.json" for call in attempts.values())
        # A current row for another operand or a successful start is not a consumer receipt.
        assert assembly._windows_route_attempts(rows["tool:ui_events/max_events"], plan, wires, {}) is None


@pytest.mark.parametrize(("tool", "request_id"), [
    ("ui_monitor_events", "46"), ("ui_monitor_poll", "45"), ("ui_monitor_wait", "47"),
])
def test_original_windows_defaults_require_the_omitted_options(tool, request_id):
    from . import native_assembled_contract as assembly
    from . import native_posix_ui_profiles as profiles

    registration, upload = windows_ui_original()
    plans = {p.key: p for p in profiles.build_profiles(Path("unused")) if p.tool == tool}
    catalog, expected = indexed.frozen_catalog(indexed.CATALOG)
    observer = assembly._observer(upload, registration, diagnostic=True)
    with indexed.verified_archive(upload) as archive:
        rows = assembly._indexed(archive, upload, registration, observer, catalog,
                                 expected["ui"], diagnostic=True)
        wires = assembly._ui_wires(archive, "monitor")
        base = rows[f"tool:{tool}"]
        proof = assembly._windows_route_attempts(base, plans["retained-defaults"], wires, {})
        assert {side: set(calls) for side, calls in proof.items()} == {
            "reference": {request_id}, "candidate": {request_id},
        }
        assert all(set(calls[request_id]["arguments"]) == {"monitor_id"} for calls in proof.values())


@pytest.mark.parametrize("control", ["wait-profile", "diff-profile", "timeout_ms", "poll_interval_ms"])
def test_original_windows_monitor_requires_the_fixed_profile_operands(control):
    from . import native_assembled_contract as assembly
    from . import native_posix_ui_profiles as profiles

    registration, upload = windows_ui_original()
    tool, key = ("ui_diff", "captured") if control == "diff-profile" else ("ui_monitor_wait", "retained-options")
    plan, = (p for p in profiles.build_profiles(Path("unused")) if (p.tool, p.key) == (tool, key))
    catalog, expected = indexed.frozen_catalog(indexed.CATALOG)
    observer = assembly._observer(upload, registration, diagnostic=True)
    with indexed.verified_archive(upload) as archive:
        rows = assembly._indexed(archive, upload, registration, observer, catalog,
                                 expected["ui"], diagnostic=True)
        wires = assembly._ui_wires(archive, "monitor")
        row = rows[f"tool:{tool}"]
        if control in ("wait-profile", "diff-profile"):
            assert assembly._windows_route_attempts(row, plan, wires, {}) is None
            return

        # Exercise the exact predicate with the retained PASS request's operands.
        plan = replace(plan, arguments={"timeout_ms": 5000, "poll_interval_ms": 5})
        proof = assembly._windows_route_attempts(row, plan, wires, {})
        assert {side: set(calls) for side, calls in proof.items()} == {
            "reference": {"70"}, "candidate": {"70"},
        }
        for side in proof:
            request = next(req for _, req, _ in wires[side][tool] if req["id"] == 70)
            args = request["params"]["arguments"]
            original = args[control]
            args[control] += 1
            assert assembly._windows_route_attempts(row, plan, wires, {}) is None
            args[control] = original


def test_original_console_failed_producer_lookup_cannot_be_replaced_by_a_hash():
    registration, upload = resource_original(*RESOURCE_ORIGINALS[1])
    comparison, frames = "behavior/comparison.json", "behavior/ui-discovery/candidate/frames.json"
    with ZipFile(upload.archive) as source:
        report = json.loads(source.read(comparison))
        original = json.loads(source.read(frames))
    lookup = report["uiCases"]["ui_diff/captured"]["consoleDisposition"]["sides"]["candidate"]
    trimmed = [frame for frame in original
               if json.loads(frame["text"]).get("id") != lookup["failedProducerLookupRequestId"]]
    assert len(original) - len(trimmed) == 2
    replacement_hash = hashlib.sha256(json.dumps(trimmed).encode()).hexdigest()

    def substitute(document):
        if isinstance(document, list):
            document[:] = trimmed
        else:
            document["replayedCells"]["ui-discovery/candidate"]["frames.json"] = replacement_hash

    forged = mutate(upload, (comparison, frames), substitute)
    with pytest.raises(ValueError, match="missing ui_diff request ID"):
        asyncio.run(grade_platform(registration, forged))


def test_display_group_keeps_composed_case_separate_from_tool_claims():
    root = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not root:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    path = Path(root) / "49031123705/16640903458.zip"
    with ZipFile(path) as archive:
        inputs = json.loads(archive.read("candidate.json"))
        groups = json.loads(archive.read("partial-ui.json"))["observations"]
    assert "AC-006-2" in groups
    upload = FamilyUpload(
        "ui", path, 16640903458, "diagnostic-ui-NCD-047-windows-x64-49031123705-1",
        "08103722392ac8b777500eba3947447b68bed6f59b80fe8cb0e046a2da16b7c5",
        dict(id=150815122629, name="Installed UI / windows-x64", run_id=49031123705, run_attempt=1,
             head_sha="04f970ce69ddc97189d917852cf35d23b0f3be6d", status="completed", conclusion="success"),
    )
    registration = {key: inputs[key] for key in indexed.REGISTRATION}
    claims = asyncio.run(grade_platform(registration, upload))["claims"]
    assert {key for key, claim in claims.items() if claim["state"] == "OBSERVED"} == {
        row["id"] for rows in groups.values() for row in rows if row["id"].startswith("tool:")
    }


def test_original_windows_pointer_and_raster_contain_the_dependent_positive_routes():
    from zipfile import Path as ZipPath

    from . import native_assembled_contract as assembly
    from . import native_posix_ui_profiles as profiles
    from .native_raster_receipt import replay_prepared_raster

    root = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not root:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    path = Path(root) / "49031123705/16640903458.zip"
    with path.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == (
            "08103722392ac8b777500eba3947447b68bed6f59b80fe8cb0e046a2da16b7c5"
        )
    with ZipFile(path) as source:
        archive = indexed.Archive(source)
        drag, _ = assembly._windows_drag_attempts(archive, archive.json("prepared-pair.json"))
        assert all(
            {"from_automation_id", "to_automation_id"} <= routes["drag/cache-copy"][0]["params"]["arguments"].keys()
            for routes in (drag["reference"], drag["candidate"])
        )
        raster = replay_prepared_raster(
            ZipPath(source, "raster/"), archive.json("raster/raw/identity.json"),
            archive.json("raster/raw/displays.json"),
        )
        cases = {
            "ui_take_screenshot/strict-target": ("raster", raster, "matched-geometry"),
            "ui_click_annotated/current": ("raster", raster, "click-published-mark"),
            "ui_click_annotated/generation": ("raster", raster, "click-explicit-generation"),
        }
        for profile in profiles.build_profiles(Path("unused")):
            if profiles.identity(profile) not in cases:
                continue
            family, groups, route = cases[profiles.identity(profile)]
            base, = (row for row in groups[profile.tool] if row["id"] == f"tool:{profile.tool}")
            attempts = assembly._windows_route_attempts({**base, "evidenceRoot": family}, profile, {}, drag)
            assert {side: set(proofs) for side, proofs in attempts.items()} == {
                "reference": {route}, "candidate": {route},
            }

