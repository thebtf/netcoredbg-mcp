"""Exercise profile indexing without starting an installed peer."""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import native_smoke_qualification_capture as capture


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})}


def test_plan_file_worker_owns_layout_when_called_from_a_shared_install(tmp_path, monkeypatch):
    scenario, side = "plan-files", "candidate"
    work, archive, cell, _ = capture._cell_locations(tmp_path, scenario, side)
    archive.mkdir(parents=True)
    family = {"kind": "private-self-job", "observerPid": 10, "activeProcesses": 1, "totalProcesses": 2}
    monkeypatch.setattr(capture, "consumer_family", lambda: nullcontext(lambda: family))

    async def consume(identity, journey, arm, workspace, evidence, program):
        assert (journey, arm, workspace, evidence, program) == (scenario, side, work, archive, None)
        project = workspace / arm
        project.mkdir()
        (project / "plan.json").write_bytes(b"{}")
        capture.pair.save(evidence / arm / "opened.json", {"size": (project / "plan.json").stat().st_size})

    monkeypatch.setattr(capture, "observe_cell", consume)
    assert capture.observe_worker(tmp_path, {"platform": "windows-x64"}, scenario, side) == 0
    assert capture.load(cell / "opened.json") == {"size": 2}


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


def test_profile_locator_binds_original_attach_memory_wire_without_serialized_text(tmp_path):
    evidence = tmp_path / "evidence"
    source = evidence / "attach-case-memory" / "candidate" / "frames.json"
    tool = "run_runtime_smoke"
    request = {"direction": "sent", "id": 7, "method": "tools/call",
               "params": {"name": tool, "arguments": {"plan": {"cases": []}}}}
    response = {"direction": "received", "id": 7, "result": {"content": []}}
    scenario = {"sides": {"candidate": {"evidence": source.parent.relative_to(evidence).as_posix()}}}
    capture.pair.save(source, [request, response])
    failures = []
    rows = capture.locate_profiles({"attach-case-memory": scenario}, evidence, failures)
    assert not failures
    assert rows[f"tool:{tool}/plan"]["candidate"] == [{
        "scenario": "attach-case-memory", "frames": "attach-case-memory/candidate/frames.json",
        "requestId": 7, "responseObserved": True,
    }]
    assert not rows[f"tool:{tool}/plan"]["reference"]


@pytest.mark.parametrize("scenarios", [("debug-preflight", "named-v1"),
                                       ("smoke-v1-output/direct", "smoke-v1-output/durable", "named-v1")])
def test_combined_capture_retains_both_fixture_builds_under_one_install(tmp_path, monkeypatch, scenarios):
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
    sources = tmp_path / "tests" / "fixtures" / capture.values.FIXTURE
    sources.mkdir(parents=True)
    (sources / "Program.cs").write_text("// retained independent fixture", encoding="utf-8")
    monkeypatch.setattr(capture.install, "TESTS", tmp_path / "tests")

    built = []

    def build(sdk, command, project, *_, cwd):
        built.append(project.stem)
        assert (sdk, command) == (sdk_bin, "build")
        assert project.parent == cwd and project.stem == capture.values.FIXTURE
        fixture(project, capture.values.FIXTURE)

    monkeypatch.setattr(capture.install, "run", build)
    staged = capture.prepare_fixtures(root, {"project": str(first), "buildSdk": sdk_bin}, scenarios)

    assert built == [capture.values.FIXTURE]

    for key, archived, name in (("outputFixture", "output-fixture", capture.output.FIXTURE),
                                ("valueFixture", "value-fixture", capture.values.FIXTURE)):
        program = Path(staged[key]["program"])
        assert program.is_relative_to(root) and program.read_bytes() == f"{name}:dll".encode()
        assert (root / "evidence" / archived / program.name).read_bytes() == program.read_bytes()
        assert staged[key]["files"][program.name] == capture.pair.sha256(program)
    assert Path(staged["outputFixture"]["project"]) == first
    assert (root / "evidence" / "value-fixture" / "source" / "Program.cs").read_text(encoding="utf-8") == "// retained independent fixture"


STATE_JOURNEYS = ("relative-probe", "transitions", "phases", "action-threshold", "file-oracle",
                  "headless-input-policy", "no-operator-confidence", "cancel")
OUTPUT_CELLS = (
    ("mixed-output-oracle", None), ("output-phases", None),
    ("smoke-baseline-launch", "direct"), ("smoke-baseline-launch", "durable"),
    ("smoke-baseline-build", "direct"), ("smoke-baseline-build", "plan-file"), ("smoke-owned-cleanup", None),
    ("app-diagnostics", None), ("smoke-launch-diagnostics", None), ("app-diagnostics-poll", None),
    ("smoke-v1-launch", "direct"), ("smoke-v1-launch", "durable"),
    ("smoke-v1-output", "direct"), ("smoke-v1-output", "durable"), ("smoke-v1-scope", None),
)


def output_key(journey, mode):
    return f"{journey}/{mode}" if mode else journey


def test_only_assembled_selects_the_full_observer_matrix():
    original = ("plan-files", "plan-file-supplement", "probe-profiles", "probe-guard",
                "plan-source-retention", "direct-plan", "debug-preflight")
    operations = ("declared-diagnostics", "named-v1")
    assert capture.selected_scenarios() == original
    assert capture.selected_scenarios(operations=True) == operations
    assert capture.selected_scenarios(evidence_guidance=True) == ("probe-profiles", "probe-guard")
    assert capture.selected_scenarios(file_effects=True) == ("smoke-baseline-build/plan-file", "smoke-evaluation/nested-plan-file")
    assert capture.selected_scenarios(assembled=True) == (
        *original, *operations, *STATE_JOURNEYS, "settle-contract", "root-trace-cleanup", "case-trace-cleanup",
        "plan-file-grammar", "fixture-restore", "fixture-restore-v2",
        *(output_key(journey, mode) for journey, mode in OUTPUT_CELLS),
        *(f"smoke-evaluation/{mode}" for mode in ("stopped", "running", "nested", "nested-plan-file")),
        "smoke-tracepoint", "smoke-nested-tracepoint", "smoke-process-metric",
        "attach-metric", "attach-case-memory",
    )


@pytest.mark.parametrize("side", ("candidate", "reference"))
@pytest.mark.parametrize("cell, route, argument", (
    *((name, "state", name) for name in STATE_JOURNEYS),
    ("fixture-restore", "restore", 1), ("fixture-restore-v2", "restore", 2),
    *((output_key(journey, mode), "output", (journey, mode)) for journey, mode in OUTPUT_CELLS),
))
def test_assembled_routes_keep_observer_arguments_and_evidence_paths(tmp_path, monkeypatch, side, cell, route, argument):
    work, evidence = tmp_path / "work", tmp_path / "evidence"
    work.mkdir()
    evidence.mkdir()
    entry, adapter, server, program = (tmp_path / name for name in (side, "stock", "server", "output.dll"))
    for path in (entry, adapter, server):
        path.write_bytes(path.name.encode())
    identity = {"platform": "windows-x64", "host": str(entry), "reference": str(entry), "server": str(server),
                "stockAdapter": str(adapter), "hostSha256": capture.pair.sha256(entry),
                "referenceEntrySha256": capture.pair.sha256(entry), "serverSha256": capture.pair.sha256(server),
                "stockAdapterSha256": capture.pair.sha256(adapter), "buildSdk": str(tmp_path / "dotnet"),
                "outputFixture": {"program": str(program)}}
    calls = []

    def record(name):
        async def call(*args, **kwargs):
            calls.append((name, args, kwargs))
        return call

    monkeypatch.setattr(capture.state, "observe", record("state"))
    monkeypatch.setattr(capture.plans, "observe_pair", record("restore"))
    monkeypatch.setattr(capture.output, "observe", record("output"))
    monkeypatch.setattr(capture, "private_env", lambda *_: {"PATH": ""})
    monkeypatch.setattr(capture.pair, "require_no_python", lambda _: [])
    monkeypatch.setattr(capture.shutil, "which", lambda *_, **__: None)

    asyncio.run(capture.observe_cell(identity, cell, side, work, evidence, None))

    if route == "state":
        assert calls == [(route, (side, entry, adapter, work / side, evidence / side, argument), {})]
    elif route == "restore":
        assert calls == [(route, ({side: entry}, adapter, work, evidence, identity), {"restore_version": argument})]
    else:
        journey, mode = argument
        relative = Path(side, mode) if mode else Path(side)
        if journey == "app-diagnostics-poll":
            program = None
        assert calls == [(route, (side, entry, adapter, {"PATH": ""}, work / relative, evidence / relative,
                                  program, journey, mode), {})]
        assert (evidence / relative / "candidate-python-path.json").exists() is (side == "candidate")


@pytest.mark.parametrize("unexpected", [None, "WHEEL_RUNTIME_BLOCKED", "NATIVE_ADMISSION_REFUSED"])
def test_assembled_settle_does_not_credit_a_missing_or_wrong_native_hit(unexpected):
    name = capture.state.OWNED_TRACEPOINT_SETTLE
    case = capture._ASSEMBLED_CASES[capture.state.SETTLE_JOURNEY]
    assert capture.assembled_row_status(case, name, {
        "candidate": {name: {"errors": [], "verdict": unexpected}},
    }) == "NATIVE_UNPROVEN"
    assert capture.assembled_row_status(case, name, {
        "candidate": {name: {"errors": [], "verdict": "NATIVE_OWNED_TRACEPOINT_HIT"}},
    }) == "NATIVE_VERIFIED"


def test_case_owned_cleanup_is_not_inferred_from_a_successful_reference():
    name = capture.state.CASE_TRACE_CLEANUP
    case = capture._ASSEMBLED_CASES[name]
    row = {name: {"errors": [], "verdict": capture.state.CASE_TRACE_VERDICT}}
    assert capture.assembled_row_status(case, name, {"reference": row}) == "NATIVE_UNPROVEN"
    assert capture.assembled_row_status(case, name, {"candidate": row}) == "NATIVE_VERIFIED"


@pytest.mark.parametrize("platform, active, assembled, qualification, fault", [
    ("windows-x64", 1, False, False, None), ("windows-x64", 1, True, False, None),
    ("windows-x64", 2, True, False, None), ("linux-x64", 1, True, False, None),
    ("linux-x64", 2, True, False, None), ("windows-x64", 1, True, True, None),
    ("linux-x64", 1, True, True, None), ("linux-x64", 1, True, True, "missing"),
    ("windows-x64", 1, True, False, "truncated"), ("linux-x64", 1, True, True, "invalid"),
    ("windows-x64", 1, False, False, "mixed"), ("linux-x64", 1, True, True, "foreign"),
    ("linux-x64", 1, True, True, "scenario-error"),
])
def test_capture_keeps_historical_comparison_pending_and_stops_on_process_residue(
    tmp_path, monkeypatch, platform, active, assembled, qualification, fault,
):
    from tests import native_smoke_qualification_receipt as receipt
    root = tmp_path / "hosted"
    stamp: dict = {"sourceSha": "source"}
    if qualification:
        stamp.update(card="NCD-044", platform=platform, runId=1, attempt=1, jobId=2, packageSha256="package")
    prepared = []
    invoked = []
    stock = root / "stock-input" / "stock" / "netcoredbg"
    evidence = root / "evidence"
    tool = "run_runtime_smoke"

    def prepare(label, fixture, *, qualification_zip):
        prepared.append((label, fixture))
        assert qualification_zip
        root.mkdir()
        return root, {**stamp, "package": str(root / "package"), "wheel": str(root / "wheel"),
                      "hostSha256": "host", "reference": str(root / "reference"),
                      "packageMembers": {"YamlDotNet.dll": "test-package-member"}}

    def prepare_stock(*_):
        stock.parent.mkdir()
        return stock

    def child(command, **_):
        scenario, side = command[-2:]
        invoked.append((scenario, side))
        assert ("--assembled" in command) is (assembled and not qualification)
        assert ("--qualification" in command) is qualification
        family = ({"observerPid": 5, "kind": "private-self-job", "activeProcesses": active, "totalProcesses": 3}
                  if platform == "windows-x64" else {"observerPid": 5, "kind": "child-subreaper",
                                                     "waitStatus": "ECHILD" if active == 1 else "child-live"})
        _, _, path, worker = capture._cell_locations(root, scenario, side)
        report = {"error": None, "processFamily": family}
        if qualification:
            report.update(receipt.binding(capture.load(evidence / "identity.json")), scenario=scenario, side=side)
        if len(invoked) == 1 and fault:
            if fault == "missing":
                return SimpleNamespace(returncode=1)
            if fault == "truncated":
                worker.with_suffix(".json").write_text('{"processFamily":', encoding="utf-8")
                return SimpleNamespace(returncode=1)
            if fault == "invalid":
                report["processFamily"] = []
            elif fault == "mixed":
                family["waitStatus"] = "child-live"
            elif fault == "foreign":
                report["side"] = "reference"
            elif fault == "scenario-error":
                report["error"] = "scenario failed after launch"
                capture.pair.save(worker.with_suffix(".json"), report)
                return SimpleNamespace(returncode=1)
        capture.pair.save(worker.with_suffix(".json"), report)
        if scenario in (capture.memory.ATTACH_CASE_MEMORY, capture.memory.ATTACH_METRIC):
            capture.pair.save(path / capture.memory.VERDICT_FILE, {"verdict": "observed"})
        capture.pair.save(path / "observation.json", {"calls": {"launch": 1}, "failure": None})
        capture.pair.save(path / "frames.json", [
            frame("sent", id=1, method="tools/call", params={"name": tool, "arguments": {"plan": {}}}),
            frame("received", id=1, result={"content": []}),
        ])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(capture.install, "prepare", prepare)
    monkeypatch.setattr(capture.pair, "stock_adapter", prepare_stock)
    monkeypatch.setattr(capture.pair, "sha256", lambda path: capture.DIGEST if path.name == "wheel" else path.name)
    monkeypatch.setattr(capture.install, "archive_member", lambda _, member: "netcoredbg" if member == "netcoredbg" else "host")
    monkeypatch.setattr(capture, "prepare_fixtures", lambda *_: {})
    monkeypatch.setattr(capture.subprocess, "run", child)
    scenarios = ("debug-preflight", "smoke-v1-output/durable") if assembled else ("debug-preflight",)

    if qualification:
        scenarios = ("debug-preflight", "smoke-evaluation/running", capture.memory.ATTACH_CASE_MEMORY,
                     "smoke-evaluation/stopped", capture.memory.ATTACH_METRIC)

        def require_pending(_, manifest):
            if fault is not None:
                assert manifest["failures"]
                raise ValueError("missing archive")
            assert manifest["failures"] == []
            assert manifest["productStatus"] == "NOT_QUALIFIED"
            cells = manifest["scenarios"]
            for scenario in scenarios[:3]:
                pin = capture.historical_reference(platform, scenario)
                reference = cells[scenario]["sides"]["reference"]
                if pin is None:
                    assert reference["workerExit"] == 0
                else:
                    assert reference["status"] == "PENDING_HISTORICAL_COMPARISON"
                    assert not {"worker", "workerExit"} & reference.keys()
                    assert (scenario, "reference") not in invoked
            assert ("smoke-evaluation/stopped", "reference") in invoked
            assert ((capture.memory.ATTACH_METRIC, "reference") in invoked) is (platform == "linux-x64")
            raise ValueError("missing archive")

        monkeypatch.setattr(receipt, "prepare", require_pending)

    result = capture.capture(platform, stamp, root, scenarios, assembled=assembled, qualification=qualification)

    manifest = capture.load(evidence / "manifest.json")
    if fault is not None:
        assert result == 1
        cells = manifest["scenarios"][scenarios[0]]["sides"]
        assert cells["candidate"]["familyEmpty"] is (fault == "scenario-error")
        if fault == "scenario-error":
            assert cells["candidate"]["error"] == "scenario failed after launch"
            assert ("smoke-evaluation/stopped", "reference") in invoked
        else:
            assert invoked == [("debug-preflight", "candidate")]
            if "historicalReference" not in cells["reference"]:
                assert cells["reference"]["status"] == "NOT_RUN_PROCESS_RESIDUE"
        return
    if qualification:
        assert result == 1 and manifest["qualificationError"] == "ValueError: missing archive"
        assert manifest["productStatus"] == "NOT_QUALIFIED"
        return
    assert prepared == [(platform, "NativeOutputApp")]
    assert capture.load(evidence / "identity.json")["packageMembers"] == {"YamlDotNet.dll": "test-package-member"}
    assert manifest.get("productStatus") == ("NOT_QUALIFIED" if assembled else None)
    assert manifest.get("captureMode") == ("assembled" if assembled else None)
    cells = manifest["scenarios"]["debug-preflight"]["sides"]
    assert cells["candidate"]["familyEmpty"] is (active == 1)
    expected = [("debug-preflight", "candidate")]
    historical = assembled and platform == "windows-x64"
    if historical:
        reference = cells["reference"]
        path = evidence / reference["evidence"]
        assert reference["status"] == "NOT_COMPARED_HISTORICAL"
        assert capture.load(path / "historical-reference.json") == reference["historicalReference"]
        assert reference["historicalReference"]["artifactId"] == 16027952377
        assert "workerExit" not in reference and not (path / "frames.json").exists()
    elif active == 1:
        expected.append(("debug-preflight", "reference"))
        assert cells["reference"]["familyEmpty"] is True
    if assembled:
        mode_cells = manifest["scenarios"]["smoke-v1-output/durable"]["sides"]
        if active == 1:
            expected.extend(("smoke-v1-output/durable", side) for side in ("candidate", "reference"))
            for side, cell in mode_cells.items():
                path = f"scenarios/smoke-v1-output/{side}/durable"
                assert cell["evidence"] == path
                assert (evidence / path / "observation.json").is_file()
                assert manifest["profiles"][f"tool:{tool}/plan"][side][-1] == {
                    "scenario": "smoke-v1-output/durable", "frames": f"{path}/frames.json",
                    "requestId": 1, "responseObserved": True,
                }
        else:
            assert all(cell["status"] == "NOT_RUN_PROCESS_RESIDUE" for cell in mode_cells.values())
            assert not any((evidence / cell["evidence"] / "frames.json").exists() for cell in mode_cells.values())
    else:
        assert set(manifest) == {"sourceSha", "scenarios", "failures", "profiles"}
        assert set(cells["candidate"]) == {"evidence", "workerExit", "error", "processFamily", "familyEmpty",
                                            "rows", "issues", "rowErrors", "differences"}
    assert invoked == expected
    assert result == int(active != 1)
