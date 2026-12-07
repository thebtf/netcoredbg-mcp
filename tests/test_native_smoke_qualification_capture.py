"""Exercise profile indexing without starting an installed peer."""

from __future__ import annotations

import json
from pathlib import Path

from tests import native_smoke_qualification_capture as capture


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})}


def test_profile_locator_separates_partial_and_failed_peer_exchanges(monkeypatch):
    evidence = Path("evidence")
    scenario = "probe-profiles"
    tool = "runtime_smoke_run_probe"
    cells = {side: {"evidence": f"scenarios/{scenario}/{side}"} for side in ("candidate", "reference")}
    candidate, reference = (evidence / cell["evidence"] / "frames.json" for cell in cells.values())
    wire = {
        candidate: [
            frame("sent", id=4, method="tools/call", params={"name": tool, "arguments": {"probe": {}, "name": "one"}}),
            frame("received", id=4, error={"code": -32602, "message": "refused"}),
            frame("sent", id=5, method="tools/call", params={"name": tool, "arguments": {"debug_preflight": True}}),
        ],
        reference: [
            frame("sent", id=4, method="tools/call", params={"name": tool, "arguments": {"probe": {}}}),
            frame("received", id=4, result={"content": []}),
        ],
    }
    original_load = capture.load
    monkeypatch.setattr(capture, "load", lambda path: wire[path] if path in wire else original_load(path))
    monkeypatch.setattr(Path, "is_file", lambda path: path in wire)
    failures = []

    indexed = capture.locate_profiles({scenario: {"sides": cells}}, evidence, failures)

    assert not failures
    assert len(indexed) == 25
    assert indexed[f"tool:{tool}/name"] == {
        "candidate": [{"scenario": scenario, "frames": candidate.relative_to(evidence).as_posix(),
                       "requestId": 4, "responseObserved": True}],
        "reference": [],
    }
    assert indexed[f"tool:{tool}/debug_preflight"]["candidate"][0]["responseObserved"] is False
    assert indexed[f"tool:{tool}/probe"]["reference"][0]["responseObserved"] is True


def test_combined_capture_retains_both_fixture_builds_under_one_install(tmp_path, monkeypatch):
    root = tmp_path / "hosted-install"
    initial = root / "project"
    sdk_bin = str(tmp_path / "sdk" / "dotnet")
    initial.mkdir(parents=True)

    def fixture(project, expected):
        project.write_text(f"project:{expected}", encoding="utf-8")
        build = project.parent / "bin" / "Debug" / "net8.0"
        build.mkdir(parents=True)
        for ext in ("dll", "pdb"):
            (build / f"{expected}.{ext}").write_bytes(f"{expected}:{ext}".encode())

    first = initial / f"{capture.output.FIXTURE}.csproj"
    fixture(first, capture.output.FIXTURE)
    sources = tmp_path / "tests" / "fixtures" / capture.VALUE_FIXTURE
    sources.mkdir(parents=True)
    (sources / "Program.cs").write_text("// retained independent fixture", encoding="utf-8")
    monkeypatch.setattr(capture.install, "TESTS", tmp_path / "tests")

    def build(sdk, command, project, *_, cwd):
        assert (sdk, command) == (sdk_bin, "build")
        assert project.parent == cwd and project.stem == capture.VALUE_FIXTURE
        fixture(project, capture.VALUE_FIXTURE)

    monkeypatch.setattr(capture.install, "run", build)
    staged = capture.prepare_fixtures(root, {"project": str(first), "buildSdk": sdk_bin},
                                      ("debug-preflight", "named-v1"))

    for key, archived, name in (("outputFixture", "output-fixture", capture.output.FIXTURE),
                                ("valueFixture", "value-fixture", capture.VALUE_FIXTURE)):
        program = Path(staged[key]["program"])
        assert program.is_relative_to(root) and program.read_bytes() == f"{name}:dll".encode()
        assert (root / "evidence" / archived / program.name).read_bytes() == program.read_bytes()
        assert staged[key]["files"][program.name] == capture.pair.sha256(program)
    assert Path(staged["outputFixture"]["project"]) == first
    assert (root / "evidence" / "value-fixture" / "source" / "Program.cs").read_text(encoding="utf-8") == "// retained independent fixture"
