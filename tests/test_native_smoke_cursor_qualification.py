import json

import pytest

from . import native_smoke_cursor_qualification as qualification
from .native_install_runner import save, sha256


def frame(direction, body):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **body}) + "\n"}


def start_wire():
    return [frame("sent", {"id": 2, "method": "tools/call", "params": {
        "name": "runtime_smoke_start", "arguments": {"plan": {"name": "held-file"}},
    }}), frame("received", {"id": 2, "result": {"content": [{"type": "text", "text": json.dumps({
        "data": {"run_id": "original-run", "final": False},
    })}]}})]


def capture(root, name, frames):
    folder = root / name
    folder.mkdir()
    save(folder / "observation.json", {
        "exit": 0, "eof": True, "forced": False, "failure": None,
        "cleanup": {"complete": True, "remaining": []}, "calls": {"1:start-held-run": 2},
    })
    save(folder / "frames.json", frames)


@pytest.mark.parametrize(("damage", "reason"), [("duplicate", "ambiguous"), ("missing", "no matching reply")])
def test_unpaired_or_duplicate_original_wire_cannot_qualify(tmp_path, damage, reason):
    sent, reply = start_wire()
    frames = [sent, reply, reply] if damage == "duplicate" else [sent]
    capture(tmp_path, "candidate", frames)
    with pytest.raises(ValueError, match=reason):
        qualification.InstalledExchange(tmp_path, "candidate")


def test_a_catalog_default_change_invalidates_the_profile(tmp_path):
    for name in ("candidate", "reference"):
        advertised = []
        for tool in qualification.PROFILES:
            properties: dict[str, dict[str, object]] = (
                {"plan": {"type": "object"}} if tool == "runtime_smoke_start" else {}
            )
            if name == "candidate" and "plan" in properties:
                properties["plan"]["default"] = {}
            advertised.append({"name": tool, "inputSchema": {"properties": properties}})
        discovery = [frame("sent", {"id": 1, "method": "tools/list", "params": {}}),
                     frame("received", {"id": 1, "result": {"tools": advertised}})]
        capture(tmp_path, name, discovery + start_wire())
    candidate, reference = (qualification.InstalledExchange(tmp_path, name) for name in ("candidate", "reference"))
    with pytest.raises(ValueError, match="Advertised defaults differ"):
        list(qualification.profile_records(candidate, reference))


@pytest.mark.parametrize("archive_digest", ["2" * 64, "substituted"])
def test_only_bound_uploads_appear_in_the_receipt(tmp_path, monkeypatch, capsys, archive_digest):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    inputs = {"sourceSha": "1" * 40, "platform": "linux-x64", "packageMembers": {}}
    for key, file, digest in (("package", "bundle.zip", "packageSha256"),
                              ("host", "apphost", "hostSha256"), ("server", "server.dll", "serverSha256")):
        path = tmp_path / file
        path.write_bytes(file.encode())
        inputs.update({key: str(path), digest: sha256(path)})
    save(evidence / "inputs.json", inputs)
    save(evidence / "cases.json", {
        "card": "NCD-045", "sourceSha": inputs["sourceSha"], "platform": "linux-x64",
        "packageSha256": inputs["packageSha256"], "rows": [{"id": "AC-045-1"}, {"id": "AC-045-2"}],
    })
    monkeypatch.setattr(qualification, "admit", lambda _platform: tmp_path)
    for key, value in {"GITHUB_SHA": inputs["sourceSha"], "GITHUB_RUN_ID": "89", "GITHUB_RUN_ATTEMPT": "2",
                       "NCD045_JOB_ID": "90", "NCD045_EVIDENCE_DIGEST": archive_digest,
                       "NCD045_PACKAGE_DIGEST": f"sha256:{'3' * 64}"}.items():
        monkeypatch.setenv(key, value)
    if archive_digest == "substituted":
        with pytest.raises(ValueError, match="Missing exact artifact digest"):
            qualification.emit("linux-x64")
        assert not capsys.readouterr().out
        return
    qualification.emit("linux-x64")
    prefix, receipt = capsys.readouterr().out.split(" ", 1)
    assert prefix == "NATIVE_REPLACEMENT_EVIDENCE"
    receipt = json.loads(receipt)
    assert (receipt["runId"], receipt["attempt"], receipt["jobId"]) == (89, 2, 90)
    assert receipt["artifact"] == "NCD-045-linux-x64-89-2"
    assert receipt["archiveSha256"] == archive_digest
    assert receipt["packageArchiveSha256"] == "3" * 64
    assert receipt["packageSha256"] == sha256(tmp_path / "bundle.zip")
