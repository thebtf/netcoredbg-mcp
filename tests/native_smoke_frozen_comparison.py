"""Replay only the five authenticated, negative 0.23.17 reference cells."""

from __future__ import annotations

import hashlib
import io
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from zipfile import BadZipFile, ZipFile

from .installed_python_reference import DIGEST, REFERENCE, RELEASE, WHEEL


class Disposition(str, Enum):
    __str__ = str.__str__
    __format__ = str.__format__

    WINDOWS_PREFLIGHT_RESTOP = "HISTORICAL_WINDOWS_PREFLIGHT_RESTOP"
    RUNNING_EVALUATE_TIMEOUT = "HISTORICAL_RUNNING_EVALUATE_TIMEOUT"
    IMPLICIT_CASE_MEMORY_PID_UNAVAILABLE = "HISTORICAL_IMPLICIT_CASE_MEMORY_PID_UNAVAILABLE"


@dataclass(frozen=True)
class FrozenComparison:
    disposition: Disposition
    status: str
    version: str
    sourceSha: str
    runId: int
    attempt: int
    jobId: int
    artifactId: int
    archiveSha256: str
    member: str
    memberSha256: str
    arguments: dict
    receiving: dict
    installation: dict


@dataclass(frozen=True)
class _Original:
    source: str
    run: int
    job: int
    artifact: int
    digest: str
    member: str


_PREFLIGHT = "debug-preflight"
_RUNNING = "smoke-evaluation/running"
_MEMORY = "attach-case-memory"
_WIN = "windows-x64"
_LINUX = "linux-x64"
_ORIGINALS = {
    (_PREFLIGHT, _WIN): _Original(
        "db18dde2f55420c6075c9bd553da0c11cefcd2e5", 47746226274, 146388548191, 16027952377,
        "49d2826b10c89a793a5f0fc586daf8a7da9e6d432fef1e93b67febd1e5c1d061",
        "scenarios/debug-preflight/reference/frames.json"),
    (_RUNNING, _WIN): _Original(
        "918a7f969cebb5840cc8d0c0f99e3d2daaafeca8", 47698696775, 146237507109, 16008067512,
        "d77775f84caa1240e8a66bf36b4f1ebe94a02d22d313d8dca6edae940845d828", "reference/frames.json"),
    (_RUNNING, _LINUX): _Original(
        "918a7f969cebb5840cc8d0c0f99e3d2daaafeca8", 47698696775, 146237507436, 16007608338,
        "c5de170fb39514ba8e51d0550173c8b566c1940bf96638401bf92c23b2b01fe8", "reference/frames.json"),
    (_MEMORY, _WIN): _Original(
        "6bdcf65d1014a01d2f9416e3f4608390468ab1a1", 47711686381, 146278606925, 16013122744,
        "d034a1f206405af88386c564e6d70f0764be0a7511b0ed98b0f3202a789f5ecc", "raw/reference/frames.json"),
    (_MEMORY, _LINUX): _Original(
        "6bdcf65d1014a01d2f9416e3f4608390468ab1a1", 47711686381, 146278606725, 16013253066,
        "2a3bccbe760db7b0a838a4ea6557e7c4640df2900adc6fa17ed0fcb269618e8c", "raw/reference/frames.json"),
}
_STOCK = {
    _WIN: "23fc802866a03c5aa02484937d61ecbccf0ca731718d1840b0871f153340a823",
    _LINUX: "03dbc5dd30471ff5648a973e9b1542fea6aca345fd913292159904c44aaf8c1a",
}
# Each Program.cs pair was compared against the original source commit. Only disabled diagnostic,
# literal-count and launch/lifecycle receipt routes differ; every other source change needs re-audit.
_FIXTURES = {
    _PREFLIGHT: ("outputFixture", "NativeOutputApp", "031da6a6f6d810b9f23ffe7818f3acefb7b0ff54b0eb8c6752735ad58d254904",
                 "184cfe730d21f5715f79ec5480b4a5833987fe888967fb013146675fab1810c5",
                 "b8255e0ae3222424141261583fab0cadf98385039bdd41a335f93b69359d57b5"),
    _RUNNING: ("valueFixture", "NativeValueApp", "0aed8be5160e596c483ee53f51d9a82d2944ff5782b0668f47b34c18708a133d",
               "fa32395697d6c5c65fc3b35fd8c7b15f7e7121abbf2fb8edd37d1e86a1247afd",
               "501d5cb78e56f954bc9ed3d9cf8e18d9e721a20d6539add1e39e0347a6180e46"),
    _MEMORY: ("attachFixture", "NativePauseApp", "0aed8be5160e596c483ee53f51d9a82d2944ff5782b0668f47b34c18708a133d",
              "16eaaa92522287d430400b9271351609c110569ab25f5d0811e19fd5a16d5ab8",
              "c3cc999022c52eec6cab1c0d6bbe41278ce8516afd97eb49a79e58640ed1f050"),
}
_SCHEMA = "netcoredbg.runtime_smoke.v2"
_VALIDATE = "runtime_smoke_validate_plan"
_RUN = "run_runtime_smoke"
_TIMEOUT = "Program did not pause within 5 seconds"
_UNAVAILABLE = "target process id unavailable"


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source_digest(data: bytes) -> str:
    return _digest(data.replace(b"\r\n", b"\n"))


def _json(archive: ZipFile, member: str) -> Any:
    return json.loads(archive.read(member))


class _Wire:
    def __init__(self, frames: bytes):
        self.sent: dict[int, dict] = {}
        self.received: dict[int, dict] = {}
        for frame in json.loads(frames):
            direction = frame["direction"]
            if direction not in ("sent", "received"):
                continue
            message = json.loads(frame["text"]) if "text" in frame else frame
            if type(ident := message.get("id")) is not int:
                continue
            messages = self.sent if direction == "sent" else self.received
            _require(ident not in messages and (direction == "sent" or ident in self.sent), "ambiguous original wire")
            messages[ident] = message

    def call(self, ident: int, tool: str, *, reply: bool = True) -> tuple[dict, dict]:
        sent = self.sent[ident]
        _require(sent["method"] == "tools/call" and sent["params"]["name"] == tool, "historical wire tool differs")
        args = sent["params"]["arguments"]
        if not reply:
            _require(ident not in self.received, "historical wire unexpectedly received a reply")
            return args, {}
        result = self.received[ident]["result"]
        _require(result.get("isError") is False, "historical wire returned an MCP error")
        content, = result["content"]
        return args, json.loads(content["text"])


def _catalog(wire: _Wire, tools: Mapping[str, set[str]], *, listed: bool) -> str:
    raw = (REFERENCE / "catalog.json").read_bytes()
    _require(_source_digest(raw) == "3c4fdba602662411ee264d4b885bf4ba187de27a8b0087a180c1b515969ed418",
             "frozen wheel catalog digest differs")
    catalog = json.loads(raw)["catalog"]
    _require(wire.sent[1]["method"] == "initialize" and
             wire.received[1]["result"]["serverInfo"] == catalog["initialize"]["serverInfo"],
             "original MCP initialize identity differs")
    observed = {}
    if listed:
        _require(wire.sent[2]["method"] == "tools/list", "historical catalog request differs")
        entries = wire.received[2]["result"]["tools"]
        observed = {tool["name"]: tool for tool in entries}
        _require(len(entries) == len(observed) == 135, "historical catalog was incomplete")
    for tool, arguments in tools.items():
        _require(arguments <= catalog["tools"][tool]["inputSchema"]["properties"].keys() and (not listed or
                 arguments <= observed[tool]["inputSchema"]["properties"].keys()), "historical tool catalog differs")
    return _source_digest(raw)


def _fixture(archive: ZipFile, scenario: str, identity: Mapping, original: dict, directory: Path, windows: bool) -> None:
    key, fixture, project_digest, program_old, program_current = _FIXTURES[scenario]
    project_name = f"{fixture}.csproj"
    sources = {project_name: project_digest, "Program.cs": program_current}
    if scenario == _MEMORY:
        sources["linux_exec_bootstrap.c"] = "35e4c4f8dfec032d7b9648b1ab3839fd63d696310beef0a55a4fe7ea37a6b024"
    files = identity[key]["files"]
    _require({name for name in files if name.startswith("source/")} == {f"source/{name}" for name in sources},
             "candidate fixture has unaudited source inputs")
    for name, normalized in sources.items():
        data = (directory / name).read_bytes()
        _require(_digest(data) == files[f"source/{name}"] and _source_digest(data) == normalized,
                 f"candidate exercised fixture input changed: {name}")
    if scenario == _PREFLIGHT:
        for name, normalized in ((project_name, project_digest), ("Program.cs", program_old)):
            source = f"source/{name}"
            data = archive.read(f"output-fixture/{source}")
            _require(_digest(data) == original[key]["files"][source] and _source_digest(data) == normalized,
                     "original preflight fixture source differs")
    elif scenario == _RUNNING:
        data = archive.read("fixture-source.cs")
        _require(_digest(data) == original["sourceSha256"] and _source_digest(data) == program_old,
                 "original running evaluation fixture source differs")
    else:
        old_program = "f650ba2dd4edfc2d1fcdd0e67354e81b0971ad2a1e5167618e317704ec53866d" if windows else program_old
        old_project = "925a8bc9c08440f7c53445bfa02625af7aea0e63d8b56137909308ef6e2191df" if windows else project_digest
        _require(original["fixtureSources"] == {"Program.cs": old_program, project_name: old_project},
                 "original attached fixture source digests differ")


def _check_launch(scenario: str, launch: Mapping | None, nonce: str | None, program: str, path_type: type) -> None:
    _require(isinstance(launch, Mapping) and isinstance(nonce, str) and re.fullmatch(r"[0-9a-f]{32}", nonce),
             "missing observed fixture launch or nonce")
    assert launch is not None
    if scenario == _PREFLIGHT:
        keys = {"NCD042_OUTPUT_DIR", "NCD042_OUTPUT_NONCE", "NCD042_SMOKE_ORACLE"}
        _require(set(launch) == {"program", "cwd", "pre_build", "stop_at_entry", "env"} and
                 launch["stop_at_entry"] is False and set(launch["env"]) == keys and
                 launch["env"]["NCD042_SMOKE_ORACLE"] == "1" and launch["env"]["NCD042_OUTPUT_NONCE"] == nonce and
                 path_type(launch["cwd"]) == path_type(program).parent and
                 path_type(launch["env"]["NCD042_OUTPUT_DIR"]).is_absolute(), "preflight launch input changed")
    else:
        keys = {"NCD040_ORACLE_DIR", "NCD040_ORACLE_NONCE"}
        _require(set(launch) == {"program", "cwd", "pre_build", "env"} and set(launch["env"]) == keys and
                 launch["env"]["NCD040_ORACLE_NONCE"] == nonce and
                 path_type(launch["cwd"]) == path_type(program).parents[3] and
                 path_type(launch["env"]["NCD040_ORACLE_DIR"]).is_absolute(), "running fixture launch input changed")
    _require(launch["program"] == program and path_type(program).is_absolute() and launch["pre_build"] is False,
             "original fixture program or build option differs")


def _plan(scenario: str, nonce: str | None, baseline: str | None, path_type: type) -> dict:
    if scenario == _PREFLIGHT:
        return {"debug_preflight": True, "probe": {"kind": "output.field", "name": "original", "checkpoint": "before-release",
                                                   "source": "oracle", "reason": "ready", "field": "marker"}}
    if scenario == _RUNNING:
        _require(isinstance(nonce, str) and re.fullmatch(r"[0-9a-f]{32}", nonce), "missing running oracle nonce")
        assert nonce is not None
        return {"plan": {"schema": _SCHEMA, "cases": [{"id": "running", "transitions": [{"id": "sample",
                "settle": {"idle_ms": 0}, "probes": [{"kind": "debug.evaluate", "name": "answer", "phase": "after",
                "expression": f"{int(nonce[:3], 16)} * 13 + 7"}]}]}]}}
    _require(isinstance(baseline, str) and path_type(baseline).is_absolute() and ".." not in path_type(baseline).parts and
             path_type(baseline).name == "case-memory-baseline.json", "attached fixture baseline path differs")
    return {"plan": {"schema": _SCHEMA, "metrics_thresholds": {"working_set_delta_mb": {"max": 16}},
            "cases": [{"id": "memory-limits", "transitions": [{"id": "allocation", "settle": {"idle_ms": 0},
            "action": {"kind": "wait", "idle_ms": 2400}, "probes": [{"kind": "file.json", "phase": "before",
            "name": "baseline", "path": baseline, "jsonpath": "$.nonce"}]}]}]}}


def _preflight(archive: ZipFile, wire: _Wire, prefix: str, original: dict, observed: dict, path_type: type):
    proof = _json(archive, prefix + "v2-preflight-observations.json")
    nonce = proof["nonce"]
    pid, birth = proof["owned"]["target"]
    launch, started = wire.call(2, "start_debug")
    _check_launch(_PREFLIGHT, launch, nonce, original["outputFixture"]["program"], path_type)
    fixture_pid, ticks = map(int, archive.read(prefix + f"{nonce}.identity").split())
    _require(started["data"]["success"] is True and fixture_pid == pid and ticks == proof["fixtureTicks"] and
             abs(ticks / 10_000_000 - birth) < 1, "preflight receiving fixture identity differs")
    args = _plan(_PREFLIGHT, None, None, path_type)
    validated, validation = wire.call(21, "runtime_smoke_validate_probe")
    admitted, admission = wire.call(23, "runtime_smoke_run_probe")
    validation, admission = validation["data"], admission["data"]
    run_id = admission["run_id"]
    _require(args == validated == admitted == _json(archive, prefix + "v2-preflight-request.json") and
             validation["status"] == "PASS" and validation["can_run"] is True and not validation.get("run_id") and
             validation["run_created"] is False and admission["run_created"] is True and
             validation["generated_plan"] == admission["generated_plan"] and
             admission["generated_plan"]["debug_preflight"] is True and run_id == proof["runId"],
             "reference preflight did not validate and admit the original generated probe")
    armed, _ = wire.call(13, "add_breakpoint")
    locations_before, before = wire.call(20, "list_breakpoints")
    locations_after, after = wire.call(22, "list_breakpoints")
    points, = after["data"].values()
    point, = points
    _require(locations_before == locations_after == {} and before["data"] == after["data"] and point["verified"] is True and
             (armed["line"], path_type(armed["file"])) == (point["line"], path_type(proof["source"])),
             "preflight validation changed the original breakpoint")
    result_args, terminal = wire.call(25, "runtime_smoke_get_result")
    terminal = terminal["data"]
    case, = terminal["cases"]
    transition, = case["transitions"]
    probe, = transition["probes"]["after"]
    cleared, listed = wire.call(26, "list_breakpoints")
    continued, stopped = wire.call(29, "continue_execution")
    stdout, _ = wire.call(464, "get_output", reply=False)
    continue_ids = [ident for ident, message in wire.sent.items()
                    if message.get("params", {}).get("name") == "continue_execution"]
    _require(result_args == {"run_id": run_id} and terminal["run_id"] == run_id and terminal["final"] is True and
             terminal["status"] == probe["status"] == "PASS" and probe["value"] == nonce and
             probe["kind"] == "output.field" and probe["name"] == "original" and cleared == continued == {} and
             listed["data"] == {} and continue_ids == [29] and stopped["state"] == "stopped" and
             stopped["reason"] == "breakpoint" and stopped["timed_out"] is False and
             stopped["location"]["line"] == armed["line"] and
             path_type(stopped["location"]["file"]) == path_type(armed["file"]) and stdout == {"category": "stdout"} and
             observed["fixture"] is None and observed["failure"].startswith("TimeoutError:"),
             "reference did not re-stop at the original cleared breakpoint")
    return Disposition.WINDOWS_PREFLIGHT_RESTOP, terminal["status"], args, {
        "pid": pid, "birth": birth, "nonce": nonce, "runId": run_id, "line": armed["line"], "source": armed["file"],
        "stdoutReplyPresent": False, "fixtureExitedNormally": False, "requests": [13, 20, 21, 22, 23, 25, 26, 29, 464],
    }


def _validated_plan(wire: _Wire, expected: dict) -> dict:
    args, validation = wire.call(4, _VALIDATE)
    run_args, result = wire.call(5, _RUN)
    data = validation["data"]
    _require(args == run_args == expected and validation["state"] == "running" and
             data["status"] == "PASS" and data["can_run"] is True and data["validation_errors"] == [] and
             not data.get("run_id") and not data.get("run_created"), "reference plan or validation changed")
    return result["data"]


def _running(archive: ZipFile, wire: _Wire, prefix: str, original: dict, observed: dict, path_type: type):
    nonce = observed["nonce"]
    pid, birth = observed["target"]
    launch, started = wire.call(2, "start_debug")
    program = str(path_type(original["project"]).parent / "bin" / "Debug" / "net8.0" / "NativeValueApp.dll")
    _check_launch(_RUNNING, launch, nonce, program, path_type)
    state_args, running = wire.call(3, "get_debug_state")
    rows = [json.loads(line) for line in archive.read(prefix + "fixture.jsonl").splitlines()]
    ticks = rows[0]["birthUnixTicks"]
    _require(started["data"]["success"] is True and state_args == {} and running["state"] == "running" and
             running["data"]["debuggeePid"] == pid and running["data"]["debuggeeAlive"] is True and
             abs(ticks / 10_000_000 - birth) < 1 and sum(row["phase"] == "running" for row in rows) >= 3 and
             all((row["pid"], row["nonce"], row["birthUnixTicks"]) == (pid, nonce, ticks) for row in rows),
             "running probe was not bound to the original live fixture")
    args = _plan(_RUNNING, nonce, None, path_type)
    result = _validated_plan(wire, args)
    case, = result["cases"]
    transition, = case["transitions"]
    probe, = transition["probes"]["after"]
    _require(all(entry["status"] == "BLOCKED" and entry["reason"] == _TIMEOUT
                 for entry in (result, case, transition, probe)) and
             case["id"] == "running" and transition["id"] == "sample" and
             (probe["kind"], probe["name"], probe["value"]) == ("debug.evaluate", "answer", None) and
             transition["probes"]["before"] == [] and transition["after"] == {"debug.evaluate.answer": None},
             "reference running probe did not return the original five-second timeout with null value")
    return Disposition.RUNNING_EVALUATE_TIMEOUT, result["status"], args, {
        "pid": pid, "birthUnixTicks": ticks, "nonce": nonce, "probeValue": probe["value"], "reason": result["reason"],
        "requests": [2, 3, 4, 5],
    }


def _memory(archive: ZipFile, wire: _Wire, prefix: str, observed: dict, path_type: type):
    stage = observed["stages"]["attach"]
    memory = stage["caseMemory"]
    pid, birth = stage["target"]["pid"], stage["target"]["birth"]
    attach, result = wire.call(3, "attach_debug")
    _require(attach == {"process_id": pid} and result["state"] == "running" and
             result["data"] == {"success": True, "processId": pid}, "reference did not attach to the original PID")
    witnesses = prefix + "witnesses/attach-oracle/"
    before, during = (_json(archive, witnesses + f"sample-{index}.json") for index in (1, 2))
    allocation = _json(archive, witnesses + "allocated-memory.json")
    birth_ms = allocation["startedUnixMs"]
    _require(before == stage["before"] and during == stage["duringAttach"] and
             before["debuggerAttached"] is False and during["debuggerAttached"] is True and
             all((row["pid"], row["startedUnixMs"]) == (pid, birth_ms) for row in (before, during, allocation)) and
             abs(birth_ms - birth * 1000) <= 250 and allocation == memory["allocation"] and
             allocation["allocatedBytes"] == 32 * 1024 * 1024, "allocation does not belong to the original attached birth")
    baseline = memory["plan"]["cases"][0]["transitions"][0]["probes"][0]["path"]
    args = _plan(_MEMORY, None, baseline, path_type)
    result = _validated_plan(wire, args)
    case, = result["cases"]
    transition, = case["transitions"]
    wait, = transition["actions"]
    nonce_probe, = transition["probes"]["before"]
    metrics = transition["metrics"]
    fields = ("working_set_delta_mb", "private_bytes_delta_mb")
    _require(all(entry["status"] == "PASS" for entry in (result, case, transition, wait, nonce_probe)) and
             wait["route"] == "wait" and wait["idle_ms"] == 2400 and nonce_probe["resolved_path"] == baseline and
             nonce_probe["value"] == memory["nonce"] and transition["probes"]["after"] == [] and
             result["metrics_thresholds"] == args["plan"]["metrics_thresholds"] and
             result["failed_assertions"] == case["failed_assertions"] == [] and case["metrics"] == metrics and
             metrics["partial"] is True and all(metrics[name] is None and metrics["field_status"][name] ==
             {"status": "BLOCKED", "reason": _UNAVAILABLE} for name in fields),
             "reference memory outcome differs from the absent-PID PASS envelope")
    return Disposition.IMPLICIT_CASE_MEMORY_PID_UNAVAILABLE, result["status"], args, {
        "pid": pid, "birthUnixMs": birth_ms, "nonce": memory["nonce"], "allocatedBytes": allocation["allocatedBytes"],
        "metricFields": {name: metrics["field_status"][name] for name in fields}, "reason": _UNAVAILABLE,
        "thresholdAssertions": result["failed_assertions"], "requests": [3, 4, 5],
    }


def classify_frozen_reference(archive: Path, *, scenario: str, pin: Mapping, identity: Mapping, fixture_dir: Path,
                              arguments: Mapping, launch_arguments: Mapping | None = None, nonce: str | None = None,
                              baseline_path: str | None = None) -> FrozenComparison:
    """Classify original historical wire only, after a caller independently verifies fresh native success."""
    platform = identity.get("platform")
    if not isinstance(platform, str) or (original := _ORIGINALS.get((scenario, platform))) is None:
        raise ValueError("unknown frozen reference cell")
    expected_pin = {"sourceSha": original.source, "runId": original.run, "attempt": 1, "jobId": original.job,
                    "artifactId": original.artifact, "artifactSha256": original.digest}
    _require(all(key in pin and type(pin[key]) is type(value) and pin[key] == value for key, value in expected_pin.items()),
             "frozen reference pin differs from the audited hosted upload")
    windows = platform == _WIN
    path_type = PureWindowsPath if windows else PurePosixPath
    stock = _STOCK[platform]
    adapter_name = "netcoredbg.exe" if windows else "netcoredbg"
    try:
        _require(identity["runnerOs"] == ("Windows" if windows else "Linux") and identity["runnerArch"] == "X64" and
                 identity["wheelSha256"] == DIGEST and identity["referenceVersion"] == "0.23.17" and
                 identity["referenceReleaseCommit"] == RELEASE and identity["stockRelease"] == "3.2.0-1092" and
                 identity["stockAdapterSha256"] == identity["stockArchiveMemberSha256"] == stock,
                 "current wheel, stock adapter or platform identity differs")
        expected = _plan(scenario, nonce, baseline_path, path_type)
        _require(json.dumps(dict(arguments), sort_keys=True) == json.dumps(expected, sort_keys=True),
                 "candidate plan arguments changed")
        if scenario != _MEMORY:
            _check_launch(scenario, launch_arguments, nonce, identity[_FIXTURES[scenario][0]]["program"], path_type)
        else:
            _require(launch_arguments is None, "launch is not the attached case-memory route")
        with archive.open("rb") as source:
            data = source.read(2 * 1024 * 1024 + 1)
        _require(len(data) <= 2 * 1024 * 1024 and _digest(data) == original.digest, "frozen reference archive digest differs")
        with ZipFile(io.BytesIO(data)) as retained:
            names = retained.namelist()
            _require(len(names) == len(set(names)) and retained.testzip() is None, "ambiguous or broken frozen archive CRC")
            saved = _json(retained, "identity.json")
            _require(saved["sourceSha"] == original.source and saved["platform"] == platform and saved["wheelSha256"] == DIGEST and
                     saved.get("stockAdapterSha256", saved.get("stockSha256")) == stock and
                     (scenario == _RUNNING or (saved["runId"], saved["attempt"], saved["stockRelease"]) ==
                      (original.run, 1, identity["stockRelease"])), "original source, platform or stock adapter differs")
            _fixture(retained, scenario, identity, saved, fixture_dir, windows)
            prefix = original.member.removesuffix("frames.json")
            observed = _json(retained, prefix + "observation.json")
            frames = retained.read(original.member)
            wire = _Wire(frames)
            entry = saved.get("reference")
            entry_hash = saved.get("referenceEntrySha256")
            if scenario == _PREFLIGHT:
                _require(saved["referenceVersion"] == "0.23.17" and saved["referenceReleaseCommit"] == RELEASE and
                         saved["stockArchiveMemberSha256"] == stock and observed["side"] == "reference" and
                         observed["command"][0] == entry and observed["adapter"]["sha256"] == stock,
                         "original preflight installation differs")
                catalog_member = "scenarios/probe-profiles/reference/frames.json"
                catalog_hash = _catalog(_Wire(retained.read(catalog_member)),
                                        {"runtime_smoke_validate_probe": {"probe", "debug_preflight"},
                                         "runtime_smoke_run_probe": {"probe", "debug_preflight"}}, listed=True)
                _catalog(wire, {}, listed=False)
                disposition, status, old_args, receiving = _preflight(retained, wire, prefix, saved, observed, path_type)
            elif scenario == _RUNNING:
                _require(observed["side"] == "reference" and observed["peer"] == entry and
                         saved["wheel"].endswith(WHEEL) and f"install-{original.run}-1" in path_type(entry).parts,
                         "original running evaluation installation differs")
                setup = _json(retained, "stock-setup.json")
                adapter = json.loads(setup["stdout"])["mcpServers"]["netcoredbg"]["env"]["NETCOREDBG_PATH"]
                root = path_type(saved["project"]).parents[1]
                copy = root / "reference" / "stock" / adapter_name
                _require(setup["code"] == 0 and path_type(adapter).name == adapter_name and
                         any(path_type(row["image"]) == copy and row["target"] is False
                             for row in observed["cleanup"]["observed"]), "original stock adapter was not observed")
                catalog_member = None
                catalog_hash = _catalog(wire, {_VALIDATE: {"plan"}, _RUN: {"plan"}}, listed=False)
                disposition, status, old_args, receiving = _running(retained, wire, prefix, saved, observed, path_type)
            else:
                side = _json(retained, "sides/reference.json")
                entry = side["entry"]
                _require(saved["wheelName"] == WHEEL and saved["releaseCommit"] == RELEASE and side["peer"] == "python" and
                         observed["peer"] == "python" and side["identity"] == saved and side["entrySha256"] == entry_hash and
                         side["outcome"]["passed"] is False and
                         _json(retained, prefix + "cleanup.json")["peerIdentity"]["image"] == entry,
                         "original attached reference installation differs")
                command = side["command"]
                adapter = command[command.index("--debugger") + 1]
                program = command[command.index("--program") + 1]
                _require(path_type(adapter).name == adapter_name and
                         adapter == observed["stages"]["attach"]["adapter"]["image"] and
                         path_type(program).name == saved["fixtureAssembly"],
                         "original attach did not exercise the stock adapter and fixture")
                catalog_member = original.member
                catalog_hash = _catalog(wire, {"attach_debug": {"process_id"}, _VALIDATE: {"plan"}, _RUN: {"plan"}}, listed=True)
                disposition, status, old_args, receiving = _memory(retained, wire, prefix, observed, path_type)
            _require(path_type(entry).name == ("netcoredbg-mcp.exe" if windows else "netcoredbg-mcp"),
                     "original installation did not run the released entry point")
            installation = {"wheelSha256": DIGEST, "releaseCommit": RELEASE, "stockAdapterSha256": stock,
                            "entry": entry, "entrySha256": entry_hash, "catalogSha256": catalog_hash,
                            "originalToolsListMember": catalog_member}
    except (BadZipFile, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise ValueError("invalid frozen reference or candidate evidence") from exc
    return FrozenComparison(disposition, status, "0.23.17", original.source, original.run, 1, original.job, original.artifact,
                            original.digest, original.member, _digest(frames), old_args, receiving, installation)
