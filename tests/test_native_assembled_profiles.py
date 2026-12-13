"""Offline controls. Set NCD047_ARCHIVE_ROOT to a retained NCD-047 run directory."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

from . import native_protocol_content as content
from .native_assembled_profiles import (
    Archive,
    FamilyUpload,
    compose_current_profiles,
    read_diagnostic_family,
    smoke_record,
)

# Independent pins for the exact archived controls, never accepted as current evidence.
ARCHIVES = {
    "windows-debugger": (
        49001717931,
        16629081321,
        150719802079,
        "07d288dd477ab0312e5f44b5bf0cf0c49912c864",
        "d28da2067684aaf58fbffc2f0fbee292289a6dcc5a2a33fd6512f9c5c7c18b8a",
        "windows-x64",
        "debugger",
        212,
        67,
    ),
    "linux-debugger": (
        48999968366,
        16627409340,
        150714098847,
        "09112cd3a4cb2a2334d6e1ce9b92e34ed52e0449",
        "e37bbd10fc7fbde0ca541674092e276df479a8eaeb0a98c26d07bf9f6766e459",
        "linux-x64",
        "debugger",
        212,
        67,
    ),
    "windows-smoke": (
        48994147437,
        16625253723,
        150695272491,
        "96fd1e15bcf2b5ea442e496246e4ded5df04cebb",
        "3c7d39cc04762421062b71417fcff6c439177b12f849dade2b2f6eb5e82bec13",
        "windows-x64",
        "smoke",
        58,
        1,
    ),
}


def retained(key):
    directory = os.environ.get("NCD047_ARCHIVE_ROOT")
    if not directory:
        pytest.skip("NCD047_ARCHIVE_ROOT is required for retained archive controls")
    run, artifact, job, source, digest, platform, family, _, _ = ARCHIVES[key]
    path = Path(directory) / str(run) / f"{artifact}.zip"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    prefix, job_name = (
        ("NCD-047-diagnostic-candidate-smoke", "Installed smoke")
        if family == "smoke"
        else ("diagnostic-debugger-NCD-047", "Installed debugger")
    )
    with ZipFile(path) as archive:
        candidate = json.loads(archive.read("candidate.json"))
    # The archive hash pins the historical candidate stamp for this test only.
    registration = {
        k: v
        for k, v in candidate.items()
        if k not in ("jobId", "observer", "cases", "ownedCleanup")
    }
    assert (
        registration["runId"] == 48992380055
        and registration["sourceSha"] == "25d0e4508f290060b63660d9fffc22a89e19ac01"
    )
    upload = FamilyUpload(
        family,
        path,
        artifact,
        f"{prefix}-{platform}-{run}-1",
        digest,
        {
            "id": job,
            "name": f"{job_name} / {platform}",
            "head_sha": source,
            "run_id": run,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
        },
    )
    return registration, upload


def rewrite(upload, member, change):
    target = BytesIO()
    original = BytesIO(upload.archive) if isinstance(upload.archive, bytes) else upload.archive
    with ZipFile(original) as source, ZipFile(target, "w") as altered:
        for entry in source.infolist():
            raw = source.read(entry)
            if entry.filename == member:
                value = json.loads(raw)
                change(value)
                raw = json.dumps(
                    value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
            altered.writestr(entry, raw)
    payload = target.getvalue()
    return replace(upload, archive=payload, archive_sha256=hashlib.sha256(payload).hexdigest())


@pytest.mark.parametrize("key", ARCHIVES)
def test_diagnostic_reads_original_requests_and_never_issues_index(key):
    registration, upload = retained(key)
    result = read_diagnostic_family(registration, upload)
    rows = result["observations"]
    expected_count, expected_traces = ARCHIVES[key][-2:]
    assert result["mode"] == "diagnostic" and "profiles.json" not in result
    assert result["producer"]["runId"] != result["observer"]["runId"]
    assert len({row["id"] for row in rows}) == expected_count
    assert len({row["sourceEvidence"]["traceMember"] for row in rows}) == expected_traces
    assert len(result["missingProfiles"]) == 543 - expected_count
    with ZipFile(upload.archive) as archive:
        traces = {}
        for row in rows:
            evidence = row["sourceEvidence"]
            member = evidence["traceMember"]
            assert (
                evidence["artifactId"] == upload.artifact_id
                and evidence["archiveSha256"] == upload.archive_sha256
            )
            if member not in traces:
                raw = archive.read(member)
                assert evidence["members"][member] == hashlib.sha256(raw).hexdigest()
                traces[member] = {record["id"]: record for record in json.loads(raw)["records"]}
            original = traces[member][row["id"]]
            assert "status" not in row
            assert all(
                row[field] == original[field] for field in ("request", "reference", "actual")
            )


def test_diagnostic_rejects_replaced_upload_and_foreign_hosted_job():
    registration, upload = retained("windows-debugger")
    with pytest.raises(ValueError, match="ZIP digest differs"):
        read_diagnostic_family(registration, replace(upload, archive_sha256="1" * 64))
    with pytest.raises(ValueError, match="candidate observer job"):
        read_diagnostic_family(
            registration, replace(upload, job={**upload.job, "id": upload.job["id"] + 1})
        )


def test_diagnostic_rejects_substituted_install_fingerprint():
    registration, upload = retained("windows-smoke")
    altered = rewrite(upload, "candidate.json", lambda value: value.update(payloadSha256="1" * 64))
    with pytest.raises(ValueError, match="candidate registration"):
        read_diagnostic_family(registration, altered)


@pytest.mark.parametrize("duplicate", [False, True])
def test_diagnostic_rejects_profile_set_corruption(duplicate):
    registration, upload = retained("windows-debugger")

    def change(value):
        rows = value["rows"]
        if duplicate:
            rows[-1] = rows[0]
        else:
            rows.pop()

    altered = rewrite(upload, "profiles.json", change)
    with pytest.raises(ValueError, match="duplicate or unassigned"):
        read_diagnostic_family(registration, altered)


def test_debugger_rejects_nonempty_but_substituted_request():
    registration, upload = retained("linux-debugger")
    altered = rewrite(
        upload,
        "traces/add_breakpoint.json",
        lambda value: next(iter(value["records"][0]["request"].values()))[0]["params"][
            "arguments"
        ].update(line=65535),
    )
    with pytest.raises(ValueError, match="request differs from the observed exchange"):
        read_diagnostic_family(registration, altered)


def rewrite_render_capture(upload, arm, change, update_trace=None):
    member = f"raw/{arm}.json"
    altered = rewrite(upload, member, lambda value: change(value["capture"]))
    with ZipFile(BytesIO(altered.archive)) as archive:
        digest = hashlib.sha256(archive.read(member)).hexdigest()

    def seal(trace):
        side = "actual" if arm == "candidate" else "reference"
        for row in trace["records"]:
            row[side]["originals"][member] = digest
        if update_trace is not None:
            update_trace(trace)

    return rewrite(altered, "traces/mcp.json", seal)


@pytest.mark.parametrize("key", ["windows-debugger", "linux-debugger"])
@pytest.mark.parametrize(
    "arm,method,mutation",
    [
        ("candidate", "prompts/get", "missing"),
        ("reference", "resources/read", "altered"),
        ("reference", "prompts/get", "before_request"),
        ("candidate", "resources/read", "duplicate"),
        ("candidate", "prompts/get", "wrong_id_type"),
        ("reference", "resources/read", "wrong_entry"),
    ],
)
def test_debugger_rejects_unbound_render_frames(key, arm, method, mutation):
    registration, upload = retained(key)

    def change(capture):
        family = "prompts" if method == "prompts/get" else "resources"
        request = capture["capture"][family][0]["request"]
        frames = capture["frames"]
        sent, received = [
            index
            for index, frame in enumerate(frames)
            if json.loads(frame["text"]).get("id") == request["id"]
        ]
        if mutation == "missing":
            frames.pop(received)
        elif mutation == "altered":
            reply = json.loads(frames[received]["text"])
            reply["result"]["contents"][0]["text"] = "substituted resource response"
            frames[received]["text"] = json.dumps(reply) + "\n"
        elif mutation == "before_request":
            frames[sent], frames[received] = frames[received], frames[sent]
        elif mutation == "duplicate":
            frames.insert(received, frames[received])
        elif mutation == "wrong_id_type":
            reply = json.loads(frames[received]["text"])
            reply["id"] = float(reply["id"])
            frames[received]["text"] = json.dumps(reply) + "\n"
        else:
            capture["command"][0] += ".foreign"

    altered = rewrite_render_capture(upload, arm, change)
    with pytest.raises(ValueError, match="render"):
        read_diagnostic_family(registration, altered)


@pytest.mark.parametrize("profile", ["prompt:debug-scenario/problem", "resource:debug://state"])
def test_debugger_rejects_misattributed_render_variants(profile):
    registration, upload = retained("linux-debugger")

    def change(trace):
        rows = {row["id"]: row for row in trace["records"]}
        row = rows[profile]
        renders = row["actual"]["renders"]
        if profile == "prompt:debug-scenario/problem":
            for call_id in list(renders):
                if "problem" not in renders[call_id]["request"]["params"].get("arguments", {}):
                    del renders[call_id]
        else:
            renders.update(rows["resource:debug://threads"]["actual"]["renders"])
        row["request"]["candidate"] = [call["request"] for _, call in sorted(renders.items())]

    altered = rewrite(upload, "traces/mcp.json", change)
    with pytest.raises(ValueError, match="render"):
        read_diagnostic_family(registration, altered)


@pytest.mark.parametrize(
    "mutation,profile,family,request_id,error",
    [
        (
            "empty-messages",
            "prompt:dap-escape-hatch",
            "prompts",
            21,
            "unbound candidate prompt render",
        ),
        ("prompt-body", "prompt:dap-escape-hatch", "prompts", 21, "rendered body differs"),
        ("resource-type", "resource:debug://state", "resources", 48, "body type differs"),
    ],
)
def test_debugger_rejects_changed_render_even_when_wire_and_summaries_agree(
    mutation, profile, family, request_id, error
):
    registration, upload = retained("linux-debugger")

    def corrupt(reply):
        result = reply["result"]
        if mutation == "empty-messages":
            result["messages"] = []
        elif mutation == "prompt-body":
            result["messages"][0]["content"]["text"] += "\nUnexpected instruction."
        else:
            result["contents"][0]["text"] = "[]"

    def change(capture):
        for call in capture["exchanges"] + capture["capture"][family]:
            if call["request"]["id"] == request_id:
                corrupt(call["response"])
        for frame in capture["frames"]:
            reply = json.loads(frame["text"])
            if frame["direction"] == "received" and reply.get("id") == request_id:
                corrupt(reply)
                frame["text"] = json.dumps(reply) + "\n"
        capture["capture"]["binding"] = content.binding_of(capture["capture"])

    def change_trace(trace):
        row = next(row for row in trace["records"] if row["id"] == profile)
        corrupt(row["actual"]["renders"][str(request_id)]["response"])

    altered = rewrite_render_capture(upload, "candidate", change, change_trace)
    with pytest.raises(ValueError, match=error):
        read_diagnostic_family(registration, altered)


@pytest.mark.parametrize("side", ["reference", "actual"])
def test_smoke_rejects_an_absent_original_observation(side):
    registration, upload = retained("windows-smoke")
    altered = rewrite(
        upload, "traces/profiles.json", lambda value: value["records"][0].update({side: {}})
    )
    with pytest.raises(ValueError, match="missing original request/reference/actual"):
        read_diagnostic_family(registration, altered)


@pytest.mark.parametrize("side", ["reference", "actual"])
def test_resource_render_does_not_replace_active_observation(side):
    registration, upload = retained("linux-debugger")

    def remove_runtime(document):
        state = next(r for r in document["records"] if r["id"] == "resource:debug://state")
        del state[side]["runtime"]

    altered = rewrite(upload, "traces/mcp.json", remove_runtime)
    with pytest.raises(ValueError, match="active resource observation"):
        read_diagnostic_family(registration, altered)


def test_preflight_rejects_another_observer_even_with_unchanged_wire():
    _, upload = retained("windows-smoke")
    with ZipFile(upload.archive) as source:
        archive = Archive(source)
        rows = archive.json("installed-profiles/replayed.json")["rows"]
        row = next(r for r in rows if r["request"].get("case") == "debug-preflight")
        row["reference"]["jobId"] += 1
        with pytest.raises(ValueError, match="foreign frozen reference smoke"):
            smoke_record(archive, row, {})


@pytest.mark.parametrize("side", ["actual", "reference"])
def test_smoke_rejects_an_answer_before_its_request(side):
    _, upload = retained("windows-smoke")
    with ZipFile(upload.archive) as source:
        archive = Archive(source)
        rows = archive.json("installed-profiles/replayed.json")["rows"]
        row = next(r for r in rows if r["id"] == "tool:runtime_smoke_start")
        observed = row[side]
        wire = archive.wire("installed-profiles/" + observed["wire"])
        start, end = (i for i, (_, msg) in enumerate(wire) if msg.get("id") == observed["requestId"])
        wire[start], wire[end] = wire[end], wire[start]
        with pytest.raises(ValueError, match="reversed .* smoke exchange"):
            smoke_record(archive, row, {})


@pytest.mark.parametrize("side", ["actual", "reference"])
@pytest.mark.parametrize(
    "replacement",
    [
        {"error": {"code": -32603, "message": "Internal error"}},
        {"result": {"isError": True, "content": [{"type": "text", "text": '{"data":{"status":"RUNNING"}}'}]}},
        {"result": []},
        {"result": {"content": [{"type": "text", "text": "not JSON"}]}},
        {"result": {"content": [{"type": "text", "text": '{"error":"Run refused","data":{"status":"RUNNING"}}'}]}},
        {"result": {"content": [{"type": "text", "text": '{"data":{"status":"INVALID_SETUP"}}'}]}},
    ],
    ids=[
        "protocol-error", "tool-error", "malformed-result", "malformed-text", "application-error", "invalid-setup",
    ],
)
def test_smoke_rejects_an_original_reply_without_an_observation(side, replacement):
    _, upload = retained("windows-smoke")
    with ZipFile(upload.archive) as source:
        archive = Archive(source)
        rows = archive.json("installed-profiles/replayed.json")["rows"]
        row = next(r for r in rows if r["id"] == "tool:runtime_smoke_start")
        observed = row[side]
        wire = archive.wire("installed-profiles/" + observed["wire"])
        (reply,) = (
            msg for direction, msg in wire
            if direction == "received" and msg.get("id") == observed["requestId"]
        )
        del reply["result"]
        reply.update(replacement)
        with pytest.raises(ValueError, match=f"unsuccessful {side} smoke reply"):
            smoke_record(archive, row, {})


def test_smoke_rejects_a_modified_original_wire():
    registration, upload = retained("windows-smoke")
    member = "installed-profiles/scenarios/plan-files/candidate/frames.json"
    altered = rewrite(upload, member, lambda frames: frames.pop())
    with pytest.raises(ValueError, match="smoke original digest"):
        read_diagnostic_family(registration, altered)


def test_smoke_rejects_a_modified_criterion_trace():
    registration, upload = retained("windows-smoke")
    altered = rewrite(upload, "traces/criteria.json", lambda value: value["records"][0]["actual"].update(opaque={}))
    with pytest.raises(ValueError, match="unsealed smoke member: traces/criteria.json"):
        read_diagnostic_family(registration, altered)


def test_current_composer_cannot_relabel_a_diagnostic_observer():
    registration, debugger = retained("windows-debugger")
    _, smoke = retained("windows-smoke")
    ui = replace(smoke, family="ui", artifact_id=1, job={**smoke.job, "id": 2})
    # Relabeling the outer name still leaves a different independently registered observer run.
    renamed = replace(
        debugger,
        artifact_name=(f"profiles-debugger-NCD-047-windows-x64-{debugger.job['run_id']}-1"),
    )
    with pytest.raises(ValueError, match="not in the current candidate run and attempt"):
        compose_current_profiles(registration, [renamed, smoke, ui], current=registration)


def test_current_composer_refuses_a_later_attempt():
    registration, _ = retained("windows-smoke")
    attempt = {**registration, "attempt": 2, "packageArtifact": registration["packageArtifact"].removesuffix("-1") + "-2"}
    with pytest.raises(ValueError, match="selected current candidate"):
        compose_current_profiles(attempt, [], current=attempt)


def test_current_composer_does_not_infer_platform_absence():
    registration, debugger = retained("linux-debugger")
    with pytest.raises(ValueError, match="missing or duplicate current profile family"):
        compose_current_profiles(registration, [debugger], current=registration)
