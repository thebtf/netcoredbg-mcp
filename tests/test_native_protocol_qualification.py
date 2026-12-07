import hashlib
import json
from zipfile import ZipFile

import pytest

from . import native_protocol_qualification as qualification
from .native_installed_pair import save


@pytest.fixture
def staged(tmp_path):
    job = qualification.HostedJob("a" * 40, "windows-x64", 777, 2, 888)
    bundle = tmp_path / "netcoredbg-mcp-native-windows-x64.zip"
    install = tmp_path / "install"
    host = install / "NetCoreDbg.Mcp.Stateless.exe"
    with ZipFile(bundle, "x") as archive:
        for name in (host.name, *qualification.package_members(job.platform)):
            path = install / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
            archive.write(path, name)
    candidate = qualification.CandidateInstall.observe(job, bundle, host)
    reference = qualification.ReleasedWheel(tmp_path / "reference.whl", tmp_path / "reference" / "mcp")
    output = tmp_path / "evidence"
    return candidate, reference, output


def test_receipt_rejects_missing_runtime_producers(staged):
    candidate, reference, output = staged
    with pytest.raises(ValueError, match="debug-gui/file-picker.*debug-gui/persistent-modifiers"):
        qualification.prepare_receipt(output, candidate, reference, {}, store=True)
    assert not output.exists()


def test_receipt_does_not_accept_replacement_for_builtin_observer(staged):
    candidate, reference, output = staged
    with pytest.raises(ValueError, match="Cannot replace a formal protocol observer"):
        qualification.prepare_receipt(output, candidate, reference, {"pagination": True}, store=True)


def test_receipt_rejects_changed_installed_managed_bytes(staged):
    candidate, _, _ = staged
    candidate.executable.with_suffix(".dll").write_bytes(b"different managed host")
    with pytest.raises(ValueError, match="Installed member differs from package: NetCoreDbg.Mcp.Stateless.dll"):
        candidate.verify()


def test_receipt_rejects_case_aliased_package_member(staged):
    candidate, _, _ = staged
    with ZipFile(candidate.package, "a") as archive:
        archive.writestr(candidate.executable.name.lower(), b"other apphost")
    with pytest.raises(ValueError, match="ambiguous archive member"):
        candidate.verify()


@pytest.mark.parametrize("field", ("sourceSha", "platform", "runId", "attempt", "jobId", "packageSha256", "candidateEntry"))
def test_original_cannot_be_replayed_from_a_different_job_or_install(staged, field):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    save(output / "raw/candidate.json", {"origin": {**origin, field: "different"}, "capture": {}})
    archive = qualification.Originals(output, candidate, reference)
    with pytest.raises(ValueError, match="Foreign original member"):
        archive.read("raw/candidate.json")


def test_original_diagnostic_cannot_stand_in_for_fresh_capture(staged):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    save(output / "raw/candidate.json", {"origin": {**origin, "scope": "console-qualification"}, "capture": {}})
    with pytest.raises(ValueError, match="Foreign original member"):
        qualification.Originals(output, candidate, reference).read("raw/candidate.json")


def test_writer_refuses_original_modified_during_replay(staged):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    name = "raw/candidate.json"
    save(output / name, {"origin": origin, "capture": {"frames": []}})
    archive = qualification.Originals(output, candidate, reference)
    archive.read(name)
    with (output / name).open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="Original member changed"):
        archive.read(name)


def test_archived_success_flag_is_not_runtime_evidence(staged):
    candidate, reference, output = staged
    origin = qualification.qualification_origin(candidate, reference)
    save(output / "origin.json", origin)
    names = ("raw/reference.json", "raw/candidate.json")
    for name in names:
        save(output / name, {"origin": origin, "capture": {"legacy": {"passed": True}}})
    with pytest.raises(ValueError, match="used a different install"):
        qualification.Originals(output, candidate, reference).paired_protocol(names, qualification.replay_roots_fallback)


@pytest.mark.parametrize("member", (None, b'{"different":true}\n', b'{"original":true}\n'))
def test_uploaded_zip_needs_the_original_member_even_with_matching_outer_digest(tmp_path, member):
    path = tmp_path / "hosted.zip"
    name = "raw/candidate.json"
    with ZipFile(path, "x") as archive:
        if member is not None:
            archive.writestr(name, member)
    archive_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    original_digest = hashlib.sha256(b'{"original":true}\n').hexdigest()
    if member == b'{"original":true}\n':
        qualification.check_uploaded_members(path, archive_digest, {name: original_digest})
    else:
        with pytest.raises(ValueError, match="archive member|member differs"):
            qualification.check_uploaded_members(path, archive_digest, {name: original_digest})


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


@pytest.mark.parametrize("index", (150, 151))
def test_prompt_use_requires_the_literal_receiver_selector(staged, index):
    candidate, reference, output = staged
    profile = "prompt:debug-gui"
    tool = "ui_click"
    literal = 'ui_click(automation_id="CueDataGrid_Row_150")'
    render = {"messages": [{"role": "user", "content": {"type": "text", "text": literal}}]}
    origin = qualification.qualification_origin(candidate, reference)
    name = "raw/grid.json"
    save(output / "origin.json", origin)
    save(output / name, {"origin": origin, "capture": {
        "command": [str(candidate.executable)], "exchanges": [], "frames": [
            frame("sent", method="notifications/initialized"),
            frame("sent", id=3, method="prompts/get", params={"name": "debug-gui"}),
            frame("received", id=3, result=render),
            frame("sent", id=6, method="tools/call", params={"name": tool, "arguments": {
                "automation_id": f"CueDataGrid_Row_{index}",
            }}),
            frame("received", id=6, result={"content": [], "isError": False}),
        ],
    }})
    archive = qualification.Originals(output, candidate, reference)
    catalog = {"tools": {tool: {}}, "prompts": {}, "resources": {}}
    fresh = {"3": {"response": {"result": render}}}
    runtime = {"originals": {name: None}, "actual": {"promptUses": [
        {"member": name, "renderId": 3, "callId": 6, "literal": literal},
    ]}}
    if index == 150:
        qualification.bind_prompt_uses(archive, profile, fresh, runtime, catalog)
    else:
        with pytest.raises(ValueError, match="Wrong literal argument automation_id"):
            qualification.bind_prompt_uses(archive, profile, fresh, runtime, catalog)
