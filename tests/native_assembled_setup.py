"""Replay the original installed-client and recovery observations from one registered upload."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import native_install_runner as install
from . import native_posix_provision_choice as provision
from . import native_posix_qualification as posix
from .installed_python_reference import DIGEST, RELEASE, WHEEL
from .installed_reference_consumer import CLIENT, PROTOCOL
from .native_assembled_candidate import SERVER, image_name
from .native_install_journey import MARKER, PROFILE, VERSION
from .native_protocol_replay import matches, messages, reply_to

require = install.require
INIT_PARAMS = {"protocolVersion": PROTOCOL, "clientInfo": CLIENT, "capabilities": {"roots": {}}}
INSTALL_RAW = "raw/AC-046-1"
PRESERVE_RAW = "raw/AC-046-2"
PROVISION_RAW = "posix/raw/provision"
NATIVE = {"name": "netcoredbg-mcp-stateless", "version": "1.0.0"}
REFERENCE = {"name": "netcoredbg-mcp", "version": "1.25.0"}
DIRECTIONS = {
    "emitted": "client-project",
    "cwd": "cwd-project",
    "explicit": "explicit-project",
    "mcp-env": "mcp-env",
    "server-env": "server-env",
}


def _read(evidence, name):
    path = evidence / name
    require(
        path.is_file()
        and not path.is_symlink()
        and path.resolve().is_relative_to(evidence.resolve()),
        f"missing or unsafe installation evidence: {name}",
    )
    return path.read_bytes()


def _json(evidence, name):
    return json.loads(_read(evidence, name))


def _digest(value):
    require(
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), "invalid observed SHA-256"
    )
    return value


def _same_fields(observed, expected, message):
    require(all(observed.get(key) == value for key, value in expected.items()), message)


def _binding(registration, evidence):
    inputs = _json(evidence, "candidate.json")
    require(
        inputs == _json(evidence, "inputs.json"),
        "installed inputs differ from the final candidate record",
    )
    _same_fields(inputs, registration, "different installed package registration")
    stamp = {
        key: registration[key]
        for key in (
            "card",
            "platform",
            "sourceSha",
            "runId",
            "attempt",
            "packageArtifact",
            "packageFile",
        )
    }
    require(
        inputs["observer"] == stamp and registration["card"] == "NCD-047",
        "foreign installation observer reservation",
    )
    require(
        type(inputs["jobId"]) is int
        and inputs["jobId"] > 0
        and inputs["jobId"] != registration["producerJobId"],
        "installation is not from its independent observer",
    )
    platform = registration["platform"]
    require(platform in install.PLATFORMS, "unknown installed platform")
    parse = PureWindowsPath if platform == "windows-x64" else PurePosixPath
    root = parse(inputs["host"]).parent.parent
    require(
        root.is_absolute()
        and ".." not in root.parts
        and root.name == f"install-{registration['runId']}-{registration['attempt']}",
        "foreign installation data root",
    )
    scripts, launcher = (
        ("Scripts", "netcoredbg-mcp.exe")
        if platform == "windows-x64"
        else ("bin", "netcoredbg-mcp")
    )
    entry = root / "installed" / image_name(platform)
    server = entry.with_name(SERVER)
    reference = root / "oracle/env" / scripts / launcher
    for key, expected in {
        "package": root / registration["packageFile"],
        "host": entry,
        "server": server,
        "reference": reference,
        "wheel": root / WHEEL,
        "project": root / "project/NativePauseApp.csproj",
    }.items():
        require(parse(inputs[key]) == expected, f"foreign {key} path")
    require(
        inputs["wheelSha256"] == DIGEST
        and inputs["serverSha256"] == registration["packageMembers"][SERVER],
        "foreign frozen wheel or server assembly",
    )
    return inputs, root, entry, reference


def _case(evidence, inputs, number):
    case = f"AC-046-{number}"
    trace = _json(evidence, f"traces/{case}.json")
    _same_fields(trace, install.trace_identity(inputs), f"foreign {case} trace")
    (record,) = trace["records"]
    require(record["id"] == case, f"wrong {case} record")
    return install.case_record(case, record)


def _setup(evidence, side, record, work, entry):
    native = side == "candidate"
    source = f"{INSTALL_RAW}/{side}"
    first, again = (_json(evidence, f"{source}-{phase}.json") for phase in ("setup", "reuse"))
    prefix = ["--legacy-compat"] if native else []
    parse = type(entry)
    for observed, flag in ((first, "--setup"), (again, "setup")):
        argv = observed["argv"]
        require(
            parse(argv[0]) == entry
            and argv[1:] == [*prefix, flag]
            and type(observed["code"]) is int
            and observed["code"] == 0
            and observed["stopped"] is None,
            f"{side}: setup did not complete through the installed entry",
        )
    emitted = json.loads(first["stdout"])
    require(
        emitted == json.loads(again["stdout"]) == record["reusedConfig"],
        f"{side}: setup config changed on reuse",
    )
    selection = emitted["mcpServers"]["netcoredbg"]
    require(
        emitted == {"mcpServers": {"netcoredbg": selection}}
        and selection == record["emitted"]
        and record["setup"] == first["argv"]
        and parse(record["clientStore"]) == work / "client.json"
        and selection["args"] == [*prefix, "--project-from-cwd"],
        f"{side}: setup did not predict the client entry",
    )
    adapter = parse(selection["env"]["NETCOREDBG_PATH"])
    require(
        adapter == parse(record["adapter"])
        and adapter.is_relative_to(work / ("home" if native else "stock"))
        and ".." not in adapter.parts
        and adapter.stem == "netcoredbg",
        f"{side}: foreign emitted debugger",
    )
    expected_env = {"NETCOREDBG_PATH"}
    if native and isinstance(entry, PureWindowsPath):
        expected_env.add("FLAUI_BRIDGE_PATH")
    require(
        selection["env"].keys() == expected_env, f"{side}: unexpected setup environment override"
    )
    if native:
        require(
            parse(selection["command"]) == entry
            and "Downloaded a verified managed debugger." in first["stderr"]
            and "Existing debugger reused; no replacement was installed." in again["stderr"],
            "native cold setup or reuse was not observed",
        )
        if isinstance(entry, PureWindowsPath):
            require(
                parse(selection["env"]["FLAUI_BRIDGE_PATH"])
                == entry.parent / "bridge/FlaUIBridge.exe",
                "setup did not select the bundled FlaUI bridge",
            )
    else:
        require(
            selection["command"] == "netcoredbg-mcp"
            and f"Found via NETCOREDBG_PATH: {adapter}" in first["stderr"],
            "frozen setup did not use the installed wheel and explicit stock debugger",
        )
    expected_shim = hashlib.sha256(b"owned cache observation, not a loadable library").hexdigest()
    require(
        record["cachedShimSha256"] == expected_shim, f"{side}: no observed controlled shim cache"
    )
    return selection, adapter


def _body(reply):
    require(reply.get("isError") is False, "original MCP application call failed")
    envelope = reply.get("structuredContent")
    if envelope is None:
        envelope = json.loads(reply["content"][0]["text"])
    return envelope.get("result", envelope)["data"]


def _source(data, project, name, filename):
    require(
        type(project)(data["project_root"]) == project
        and type(data["count"]) is int
        and data["count"] == 1,
        "wrong original source project or match count",
    )
    (match,) = data["results"]
    require(
        match["name"] == name and type(project)(match["file"]) == type(project)(filename),
        "original source reply did not find the owned marker",
    )
    return match


def _clean(cleanup):
    require(
        cleanup["complete"] is True
        and cleanup["remaining"] == cleanup["unidentifiedPids"] == []
        and cleanup["observed"],
        "original client process cleanup was not confirmed",
    )
    return cleanup["observed"]


def _sdk(evidence, name, project, entry, selection, sdk_cwd, flags):
    rows = [json.loads(line) for line in _read(evidence, name).splitlines()]
    hello, *events, last = rows
    native = selection["command"] != "netcoredbg-mcp"
    expect = NATIVE if native else REFERENCE
    parse = type(entry)
    require(
        hello["command"] == selection["command"]
        and hello["args"] == selection["args"]
        and parse(hello["cwd"]) == sdk_cwd
        and hello["initialized"]["protocolVersion"] == PROTOCOL,
        "original SDK connection did not use the installed setup registration",
    )
    _same_fields(hello["initialized"]["serverInfo"], expect, "wrong original SDK server identity")
    process = _clean(last["cleanup"])
    if native:
        require(
            any(row["image"] and parse(row["image"]) == entry for row in process)
            and not any(
                parse(row["image"] or "").name.lower().startswith(("python", "pypy"))
                for row in process
            ),
            "SDK connection did not observe the native apphost without Python",
        )
    calls = [
        (row["tool"], row["arguments"], _body(row["reply"]))
        for row in events
        if row.get("method") == "tools/call"
    ]
    require(
        calls and calls[0][:2] == ("find_code_symbol", {"name": MARKER}),
        "original SDK source call is missing",
    )
    _source(calls[0][2], project, MARKER, project.name + "-marker.cs")
    if not flags:
        require(len(calls) == 1, "unexpected debug calls in the project precedence probe")
        return
    require(
        any(
            row.get("callback") == "roots/list"
            and any(r["uri"] == project.as_uri() for r in row["result"]["roots"])
            for row in events
        ),
        "ordinary SDK did not return the owned roots",
    )
    require(
        any(row["target"] for row in process)
        and any(parse(row["image"] or "").stem.lower() == "netcoredbg" for row in process),
        "no observed adapter and target lifetimes",
    )
    segments = []
    for call in calls[1:]:
        if call[0] == "start_debug":
            segments.append([])
        require(bool(segments), "debug reply without original start")
        segments[-1].append(call)
    require(len(segments) == len(flags), "missing original debug launch")
    for sequence, prebuild in zip(segments, flags, strict=True):
        start, *activity, stop = sequence
        args = start[1]
        marker = "from-profile" if prebuild else "from-tool"
        require(
            args["pre_build"] is prebuild
            and args["launch_profile"] == "install"
            and parse(args["cwd"]) == project
            and parse(args["program"]) == project / "bin/Debug/net8.0/NativePauseApp.dll"
            and start[2]["success"] is True,
            "wrong original debug launch",
        )
        require(
            stop[0] == "stop_debug" and stop[2]["success"] is True,
            "original debug launch did not stop",
        )
        require(
            any(
                tool == "get_output_tail"
                and {"NATIVE_PAUSE_READY", f"NATIVE_INSTALL_PROFILE={marker}"}
                <= set(data["output"].splitlines())
                for tool, _, data in activity
            ),
            "missing original target output",
        )
        if prebuild:
            require(
                parse(args["build_project"]) == project / "NativePauseApp.csproj"
                and any(
                    tool == "get_build_diagnostics" and data["success"] is True
                    for tool, _, data in activity
                ),
                "missing original pre-build result",
            )
        else:
            require(args["env"][PROFILE] == marker, "tool profile override was not requested")


def _installation(evidence, inputs, root, entry, reference):
    record = _case(evidence, inputs, 1)
    _same_fields(
        record["request"],
        {
            "client": "mcp",
            "wheelSha256": DIGEST,
            "nativeSha256": inputs["hostSha256"],
            "project": inputs["project"],
        },
        "foreign installed SDK request",
    )
    require(
        record["actual"]["adapterSha256"] == record["reference"]["adapterSha256"],
        "setup adapter bytes differ",
    )
    selected, locators = {}, {}
    for side, field, executable in (
        ("candidate", "actual", entry),
        ("reference", "reference", reference),
    ):
        work = root / "AC-046-1" / side
        registration, adapter = _setup(evidence, side, record[field], work, executable)
        selected[side] = registration
        sides = {}
        cwd = work / "cwd-project/nested"
        require(
            type(root)(record[field]["clientCwd"]) == cwd, "foreign SDK client working directory"
        )
        for route, directory in DIRECTIONS.items():
            name = f"{INSTALL_RAW}/{side}-{route}-sdk.jsonl"
            expected = work / directory
            config = registration
            if route in ("explicit", "mcp-env", "server-env"):
                config = {
                    **registration,
                    "args": [
                        *registration["args"][:-1],
                        "--project",
                        str(work / "explicit-project"),
                    ],
                }
            _sdk(
                evidence,
                name,
                expected,
                executable,
                config,
                cwd,
                [False, True] if route == "emitted" else [],
            )
            sides[route] = name
        locators[side] = {
            "setup": f"{INSTALL_RAW}/{side}-setup.json",
            "reuse": f"{INSTALL_RAW}/{side}-reuse.json",
            "routes": sides,
            "adapter": str(adapter),
        }
    return record, selected, locators


def _preservation(evidence, inputs, entry, record, selection):
    name = f"{PRESERVE_RAW}/working-after-rejection.json"
    observed = _json(evidence, name)
    stage = _case(evidence, inputs, 2)
    (projected,) = (
        item for item in stage["actual"]["cases"] if item["case"] == "working-after-rejection"
    )
    _same_fields(observed, projected, "replacement witness disagrees with the preservation trace")
    working = record["actual"]
    require(
        observed["request"]
        == {
            "store": working["clientStore"],
            "originalTrace": "../AC-046-1/candidate-emitted-sdk.jsonl",
        }
        and observed["reference"]["priorNativeLaunch"] == working["routes"]["emitted"],
        "foreign preservation baseline",
    )
    actual = observed["actual"]
    require(
        actual["state"] == "working-state.json"
        and actual["replay"]["trace"] == "working-after-emitted-sdk.jsonl"
        and actual["serverAssembly"] == inputs["server"]
        and actual["serverAssemblySha256"] == inputs["serverSha256"],
        "foreign installed preservation replay",
    )
    stdout, stderr = (
        f"{PRESERVE_RAW}/working-rejected.{stream}.txt" for stream in ("stdout", "stderr")
    )
    refused = _read(evidence, stderr).decode().strip()
    require(
        _read(evidence, stdout) == b""
        and "NETCOREDBG_PATH" in refused
        and "no fallback was selected" in refused
        and actual["attempt"]
        == {"code": 1, "message": refused, "argv": ["--legacy-compat", "setup"]},
        "original replacement refusal is missing",
    )
    state_name = f"{PRESERVE_RAW}/working-state.json"
    state = _json(evidence, state_name)
    before = state["before"]
    require(
        before == state["after"] and before["persistent"] and before["home"],
        "rejected setup changed the installation state",
    )
    work = type(entry)(working["clientStore"]).parent
    adapter = type(entry)(working["adapter"])
    adapter_member = adapter.relative_to(work / "home").as_posix()
    shim_file = "dbgshim.dll" if isinstance(entry, PureWindowsPath) else "libdbgshim.so"
    require(
        before["home"][f".netcoredbg-mcp/dbgshim/{VERSION}/{shim_file}"]["sha256"]
        == working["cachedShimSha256"]
        and before["home"][adapter_member]["sha256"] == working["adapterSha256"],
        "unbound preserved debugger or shim bytes",
    )
    registered = {
        "mcpServers": {"unrelated": {"command": "keep-other-server"}, "netcoredbg": selection},
        "preferences": {"keep": True},
    }
    _same_fields(
        before,
        {
            "registration": hashlib.sha256(json.dumps(registered).encode()).hexdigest(),
            "apphost": inputs["hostSha256"],
            "serverAssembly": inputs["serverSha256"],
            "adapter": working["adapterSha256"],
        },
        "preserved state did not belong to this installed client",
    )
    replay_name = f"{PRESERVE_RAW}/working-after-emitted-sdk.jsonl"
    _sdk(
        evidence,
        replay_name,
        work / "client-project",
        entry,
        selection,
        work / "cwd-project/nested",
        [False],
    )
    return {
        "state": state_name,
        "registrationSha256": before["registration"],
        "adapterSha256": before["adapter"],
        "refusal": stderr,
        "exitCode": 1,
        "replay": replay_name,
        "output": "NATIVE_INSTALL_PROFILE=from-tool",
    }


def _client_swap(evidence, candidate, reference):
    saved, selected, restored = (
        _read(evidence, f"rollback/client-{name}.json")
        for name in ("saved", "candidate", "restored")
    )
    require(
        saved == restored and selected != saved,
        "rollback did not restore the original client bytes",
    )
    before, during = json.loads(saved), json.loads(selected)
    require(
        before["mcpServers"]["netcoredbg"] == reference
        and during["mcpServers"]["netcoredbg"] == candidate
        and any(key != "netcoredbg" for key in before["mcpServers"]),
        "rollback used another setup selection",
    )
    before["mcpServers"]["netcoredbg"] = candidate
    require(before == during, "rollback selection changed unrelated client settings")
    return hashlib.sha256(selected).hexdigest(), hashlib.sha256(restored).hexdigest()


def _recovery_wire(frames, project, marker, server):
    wire = messages(frames)
    require(
        [direction for direction, _ in wire]
        == ["sent", "received", "sent", "sent", "received", "sent", "received"],
        "rollback wire is incomplete or out of order",
    )
    init, hello, initialized, lookup, callback, roots, result = [msg for _, msg in wire]
    matches(init, "initialize", INIT_PARAMS)
    reply_to(hello, init)
    require(
        hello["result"]["serverInfo"] == server and hello["result"]["protocolVersion"] == PROTOCOL,
        "rollback peer negotiated the wrong identity",
    )
    require(
        initialized == {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        "rollback peer never initialized",
    )
    matches(lookup, "tools/call", {"name": "find_code_symbol", "arguments": {"name": marker}})
    require(
        type(lookup["id"]) is int
        and type(init["id"]) is int
        and lookup["id"] != init["id"]
        and callback["method"] == "roots/list"
        and type(callback["id"]) in (int, str),
        "invalid rollback request IDs",
    )
    reply_to(roots, callback)
    (chosen,) = roots["result"]["roots"]
    require(chosen["uri"] == project.as_uri(), "rollback SDK roots callback used another project")
    reply_to(result, lookup)
    match = _source(_body(result["result"]), project, marker, "Marker.cs")
    require(
        match["line"] == 1
        and match["kind"] == "class"
        and match["context"] == f"public class {marker} {{ }}",
        "rollback did not read the recorded source marker",
    )
    return match


def _recovery(evidence, inputs, root, entry, reference, settings, mode):
    name = "rollback/recovery.json"
    record = _json(evidence, name)
    _same_fields(
        record,
        {
            "observer": inputs["observer"],
            "observerJobId": inputs["jobId"],
            "mode": mode,
            "ownedCleanup": True,
        },
        "foreign rollback observer or mode",
    )
    fields = (
        "sourceSha",
        "platform",
        "runId",
        "attempt",
        "producerJobId",
        "packageArtifactId",
        "packageArchiveSha256",
        "packageSha256",
        "hostSha256",
        "serverSha256",
        "payloadSha256",
    )
    require(
        record["candidateRegistration"] == {key: inputs[key] for key in fields},
        "foreign rollback installation",
    )
    historical = record["historicalInstallation"]
    _same_fields(
        historical,
        {
            "version": "0.23.17",
            "releaseCommit": RELEASE,
            "wheelSha256": DIGEST,
            "wheel": inputs["wheel"],
            "entry": inputs["reference"],
        },
        "wrong retained wheel",
    )
    parse = type(entry)
    windows = isinstance(entry, PureWindowsPath)
    require(
        parse(historical["python"]) == reference.with_name("python.exe" if windows else "python"),
        "historical interpreter outside the retained environment",
    )
    for member in (
        "netcoredbg_mcp/__init__.py",
        "netcoredbg_mcp/__main__.py",
        "netcoredbg_mcp-0.23.17.dist-info/METADATA",
    ):
        _digest(historical["members"][member])
    _digest(historical["interpreterSha256"])
    hashes = _client_swap(evidence, settings["candidate"], settings["reference"])
    project = root / "rollback/project"
    marker = record["marker"]
    source = _read(evidence, "rollback/Marker.cs")
    require(
        parse(record["clientConfig"]) == root / "rollback/client.json"
        and re.fullmatch(r"RollbackMarker[0-9a-f]{32}", marker)
        and source.decode().splitlines() == [f"public class {marker} {{ }}"]
        and hashlib.sha256(source).hexdigest() == record["sourceSha256"],
        "foreign rollback fixture source",
    )
    for phase, selection, executable, identity, config_hash, executable_hash in (
        ("candidate", settings["candidate"], entry, NATIVE, hashes[0], inputs["hostSha256"]),
        (
            "restored",
            settings["reference"],
            reference,
            REFERENCE,
            hashes[1],
            _digest(historical["entrySha256"]),
        ),
    ):
        peer = _json(evidence, f"rollback/{phase}-peer.json")
        require(
            peer == record[phase]
            and parse(peer["resolvedCommand"]) == executable
            and parse(peer["cwd"]) == project,
            f"{phase}: rollback peer was not selected from the installed client file",
        )
        _same_fields(
            peer,
            {
                "configSha256": config_hash,
                "selection": selection,
                "commandSha256": executable_hash,
                "serverInfo": identity,
                "forced": False,
                "stdoutEof": True,
                "trailingStdout": "",
            },
            f"{phase}: rollback command, config or natural EOF is unconfirmed",
        )
        require(
            type(peer["exitCode"]) is int and peer["exitCode"] == 0,
            f"{phase}: rollback peer failed on close",
        )
        images = [parse(row["image"]) for row in _clean(peer["cleanup"]) if row["image"]]
        if phase == "candidate" or windows:
            require(executable in images, f"{phase}: rollback did not observe the selected apphost")
        if phase == "candidate":
            require(
                not any(p.name.lower().startswith(("python", "pypy")) for p in images),
                "native rollback phase used Python",
            )
        else:
            module = (
                reference.parent.parent
                / ("Lib" if windows else "lib/python3.12")
                / "site-packages/netcoredbg_mcp/__main__.py"
            )
            require(
                any(p.name.lower().startswith("python") for p in images)
                and f"__file__: {module}" in _read(evidence, "rollback/restored.stderr").decode(),
                "restored peer did not execute the original wheel installation",
            )
        match = _recovery_wire(
            _json(evidence, f"rollback/{phase}-wire.json"), project, marker, identity
        )
        require(
            match == peer["result"], f"{phase}: rollback source summary disagrees with the wire"
        )
    return {
        "record": name,
        "wheelSha256": DIGEST,
        "restoredLauncherSha256": historical["entrySha256"],
        "restoredConfigSha256": hashes[1],
        "source": "rollback/Marker.cs",
        "marker": marker,
        "configs": [
            f"rollback/client-{phase}.json" for phase in ("saved", "candidate", "restored")
        ],
        "wires": [f"rollback/{phase}-wire.json" for phase in ("candidate", "restored")],
    }


def _image(evidence, folder, observation, path):
    name = f"{folder}/adapter-file.stdout"
    raw = _read(evidence, name).decode().strip()
    arch = provision.image_architecture(raw)
    require(
        arch
        and observation["image"] == raw
        and observation["architecture"] == arch
        and observation["fileExit"] == 0
        and observation["executable"] is True
        and PurePosixPath(observation["canonicalPath"]) == path,
        "stock adapter image differs from the original output",
    )
    _digest(observation["sha256"])
    return arch, name


def _cold(evidence, platform, work, route, reported, stderr, latest):
    require(
        reported is None
        and route["beforePathAdapter"] is None
        and PurePosixPath(route["path"]) == work / "empty-path",
        "frozen cold observation did not start without a debugger",
    )
    folder = f"{PROVISION_RAW}/frozen-cold"
    require(type(route["code"]) is int, "frozen cold CLI exit is missing")
    if route["code"] == 1:
        require(
            provision.cold_failure(platform, 1, stderr.encode(), latest)
            == "no-matching-latest-asset"
            and route["adapter"] is None
            and route["asset"] is None
            and route["managedDirectoryPresent"] is False
            and not (evidence / folder / "managed-config.json").exists(),
            "frozen cold no-asset outcome not observed",
        )
        return "no-matching-latest-asset", []
    require(
        route["code"] == 0 and route["managedDirectoryPresent"] is True,
        "frozen cold provisioning did not complete",
    )
    config_name = f"{folder}/managed-config.json"
    config = _json(evidence, config_name)["netcoredbg"]
    managed = work / "home/.netcoredbg-mcp/netcoredbg"
    adapter = PurePosixPath(config["path"])
    require(
        config["source"] == "github"
        and adapter.is_relative_to(managed)
        and ".." not in adapter.parts,
        "frozen cold adapter escaped its managed home",
    )
    arch, image = _image(evidence, folder, route["adapter"], adapter)
    expected = provision.latest_asset(platform, config["version"], stderr.encode(), latest)
    require(
        route["asset"]
        == {
            **expected,
            "member": adapter.relative_to(managed).as_posix(),
            "memberSha256": route["adapter"]["sha256"],
        },
        "wrong frozen latest asset or member",
    )
    verdict = (
        "selected-latest-asset"
        if arch == provision.HOSTS[platform][3]
        else "selected-other-architecture"
    )
    return verdict, [config_name, image]


def _posix(evidence, inputs, root, entry, reference):
    trace = _json(evidence, "posix/traces/AC-010-2.json")
    _same_fields(trace, posix.trace_identity(inputs), "foreign POSIX provisioning trace")
    record = posix.case_record(trace, "AC-010-2")
    require(
        PurePosixPath(record["request"]["install"]) == root / inputs["packageFile"],
        "foreign POSIX package input",
    )
    latest_name = f"{PROVISION_RAW}/samsung-latest.json"
    latest = _json(evidence, latest_name)
    require(
        latest["draft"] is latest["prerelease"] is False
        and record["reference"]["latestTag"] == latest["tag_name"],
        "foreign POSIX release metadata",
    )
    latest["assets"] = [
        {field: asset[field] for field in provision.ASSET_FIELDS} for asset in latest["assets"]
    ]
    stock = record["reference"]["stock"]
    platform = inputs["platform"]
    _, tag, filename, arch = provision.HOSTS[platform]
    pinned = provision.recorded_release(tag)
    (asset,) = (asset for asset in pinned["assets"] if asset["name"] == filename)
    _same_fields(
        stock["asset"],
        {"tag": tag, "releaseId": pinned["id"], **asset},
        "wrong pinned Samsung asset",
    )
    member = PurePosixPath(stock["asset"]["member"])
    scratch = root / "scratch/provision"
    require(
        not member.is_absolute() and ".." not in member.parts and member.name == "netcoredbg",
        "invalid stock member",
    )
    adapter = scratch / "stock" / member
    stock_arch, stock_image = _image(evidence, PROVISION_RAW, stock["adapter"], adapter)
    require(
        stock_arch == arch and stock["adapter"]["sha256"] == stock["asset"]["memberSha256"],
        "wrong pinned adapter bytes or architecture",
    )
    actual, raw = {}, {}
    for route in ("native-path", "frozen-path", "frozen-cold"):
        native = route == "native-path"
        exe = entry if native else reference
        folder = f"{PROVISION_RAW}/{route}"
        names = [f"{folder}/{leaf}" for leaf in ("route.json", "setup.stdout", "setup.stderr")]
        observed = _json(evidence, names[0])
        work = scratch / route
        prefix = ["--legacy-compat"] if native else []
        require(
            observed["route"] == route
            and observed["argv"] == [str(exe), *prefix, "--setup"]
            and PurePosixPath(observed["entry"]) == exe
            and PurePosixPath(observed["cwd"]) == work
            and PurePosixPath(observed["home"]) == work / "home"
            and observed["setupError"] is None
            and observed["adapterProcess"] is None,
            "foreign POSIX setup command or observer home",
        )
        stdout, stderr = (_read(evidence, name) for name in names[1:])
        selection = json.loads(stdout)["mcpServers"]["netcoredbg"]
        require(
            selection["command"] == (str(exe) if native else "netcoredbg-mcp")
            and selection["args"] == [*prefix, "--project-from-cwd"],
            "POSIX setup emitted a foreign entry",
        )
        reported = selection.get("env", {}).get("NETCOREDBG_PATH")
        if route == "frozen-cold":
            verdict, more = _cold(
                evidence, platform, work, observed, reported, stderr.decode(), latest
            )
            names.extend(more)
        else:
            require(
                reported
                == observed["reportedPath"]
                == observed["beforePathAdapter"]
                == str(adapter)
                and PurePosixPath(observed["path"]) == adapter.parent
                and observed["asset"] == stock["asset"],
                "POSIX PATH setup selected a different debugger",
            )
            _, image = _image(evidence, folder, observed["adapter"], adapter)
            names.append(image)
            require(
                type(observed["code"]) is int
                and observed["code"] == 0
                and observed["error"] is None
                and observed["managedDirectoryPresent"] is False
                and observed["adapter"] == stock["adapter"],
                "POSIX PATH setup did not preserve the pinned selection",
            )
            verdict = posix.PINNED
            marker = (
                "Existing debugger reused; no replacement was installed."
                if native
                else f"Found on PATH: {adapter}"
            )
            require(marker in stderr.decode(), "POSIX setup output did not confirm PATH reuse")
        require(
            observed["verdict"] == verdict,
            "POSIX route summary disagrees with original setup outputs",
        )
        actual[route], raw[route] = verdict, names
    require(record["actual"] == actual, "POSIX trace disagrees with original routes")
    posix.provision_assert(actual)
    return {
        "routes": actual,
        "raw": raw,
        "stockImage": stock_image,
        "latest": latest_name,
        "stockAdapterSha256": stock["adapter"]["sha256"],
        "architecture": arch,
    }


def verify(registration: dict, evidence: Path) -> dict:
    """Replay setup from the caller-authenticated, extracted observer archive."""
    try:
        inputs, root, entry, reference = _binding(registration, evidence)
        record, selections, raw = _installation(evidence, inputs, root, entry, reference)
        preservation = _preservation(evidence, inputs, entry, record, selections["candidate"])
        recovery = _recovery(evidence, inputs, root, entry, reference, selections, "qualification")
        facts = {
            "inputs": "candidate.json",
            "setup": raw,
            "replacement": preservation,
            "rollback": recovery,
        }
        if inputs["platform"] in posix.PLATFORMS:
            facts["provisioning"] = _posix(evidence, inputs, root, entry, reference)
        return facts
    except (KeyError, TypeError, AttributeError, IndexError, OSError) as exc:
        raise ValueError(f"incomplete installation evidence: {exc}") from exc
