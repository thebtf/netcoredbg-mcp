"""Join original clean-guest observations to an assembled candidate registration."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

from . import native_clean_linux_transport as linux
from . import native_clean_windows_boot as windows
from . import native_linux_guest_plans as plans
from .native_expression_consumer import tool_envelope
from .native_install_runner import require
from .native_posix_provision_choice import HOSTS, recorded_release

WIN_HOST = "ncd-051-host-inputs"
WIN_OUTPUT = "ncd-051-interactive-evidence"
LINUX_ENTRY = (linux.GUEST_HOST, "--legacy-compat", "--project", "/opt/project")


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()]


def stamp(registration):
    return {name: registration[name] for name in linux.STAMP}


def sha_manifest(text, *, prefix=""):
    files = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  " + re.escape(prefix) + r"(.+)", line)
        require(match is not None, "Invalid guest SHA-256 manifest line")
        digest, name = match.groups()
        require(name not in files, "Duplicate guest SHA-256 manifest member")
        files[name] = digest
    require(files, "Empty guest SHA-256 manifest")
    return files


def received(registration, receipt):
    require(
        all(
            type(receipt.get(key)) is type(value) and receipt[key] == value
            for key, value in registration.items()
        )
        and receipt["observer"] == stamp(registration)
        and windows.positive_int(receipt["jobId"]),
        "Guest did not receive the exact assembled package in this reservation",
    )


def qmp_shutdown(output):
    transcript = jsonl(output / "qmp.jsonl")
    messages = [row["message"] for row in transcript]
    require(
        "QMP" in messages[0] and transcript[0]["direction"] == "receive",
        "Missing original QMP greeting",
    )
    requests, replies, events = {}, {}, []
    pending = None
    for index, row in enumerate(transcript[1:], 1):
        message = row["message"]
        if row["direction"] == "send":
            seq = message["id"]
            require(
                pending is None and type(seq) is int and seq == len(requests) + 1,
                "Foreign or overlapping original QMP request",
            )
            pending = seq
            requests[seq] = (index, message["execute"])
        elif row["direction"] == "receive" and "event" in message:
            events.append((index, message))
        else:
            require(
                row["direction"] == "receive"
                and pending is not None
                and message["id"] == pending
                and "error" not in message
                and "return" in message,
                "Unmatched or failed QMP exchange",
            )
            replies[pending] = (index, message["return"])
            pending = None
    require(
        pending is None
        and tuple(name for _, name in requests.values() if name != "screendump")
        == ("qmp_capabilities", "query-kvm", "query-block", "cont", "query-status", "quit"),
        "Missing original QMP boot or shutdown exchange",
    )
    by_name = {name: (started, *replies[seq]) for seq, (started, name) in requests.items()}
    blocks = [row["inserted"] for row in by_name["query-block"][2] if "inserted" in row]
    (inputs,) = [row for row in blocks if PurePosixPath(row["file"]).name == "input.iso"]
    (results,) = [row for row in blocks if PurePosixPath(row["file"]).name == "results.img"]
    require(
        by_name["query-kvm"][2] == {"enabled": True, "present": True}
        and inputs["ro"] is True
        and results["ro"] is False,
        "QMP did not witness KVM and restricted guest media",
    )
    shutdowns = [
        i
        for i, m in events
        if m["event"] == "SHUTDOWN" and m["data"] == {"guest": True, "reason": "guest-shutdown"}
    ]
    require(len(shutdowns) == 1, "Missing or ambiguous voluntary Windows shutdown in QMP wire")
    (guest_pos,) = shutdowns
    status_start, status_end, status = by_name["query-status"]
    quit_start, _, _ = by_name["quit"]
    require(
        not any(m["event"] in ("BLOCK_IO_ERROR", "GUEST_PANICKED") for _, m in events)
        and by_name["cont"][1] < guest_pos < status_start < status_end < quit_start
        and status["status"] == "shutdown"
        and status["running"] is False,
        "Windows did not shut down before the QMP quit",
    )


def direct_retirement(receipts, direct):
    audit = load(receipts / "process-audit.json")
    starts = load(receipts / "process-starts.json")
    exits = load(receipts / "process-exits.json")
    client = direct["client"]
    device = audit["inputDevice"]["device"]
    client_path = PureWindowsPath(client["imagePath"])
    alias = PureWindowsPath(device + str(client_path)[2:])

    def image(path):
        parsed = PureWindowsPath(path or "")
        return client_path if parsed == alias else parsed

    def retired(start):
        after = min(
            (
                row["recordId"]
                for row in starts
                if row["pid"] == start["pid"] and row["recordId"] > start["recordId"]
            ),
            default=audit["endRecordId"] + 1,
        )
        matches = [
            row
            for row in exits
            if row["pid"] == start["pid"] and start["recordId"] < row["recordId"] < after
        ]
        require(len(matches) == 1, "Missing or ambiguous original direct-control exit")
        (row,) = matches
        require(
            image(row["image"]) == image(start["image"])
            and windows.windows_ticks(row["createdUtc"])
            >= windows.windows_ticks(start["createdUtc"])
            and re.fullmatch(r"0x[0-9a-f]{1,8}", row["status"], re.IGNORECASE),
            "Invalid original direct-control exit",
        )
        return row

    (root,) = [
        row
        for row in starts
        if row["pid"] == client["pid"]
        and image(row["image"]) == client_path
        and abs(windows.windows_ticks(row["createdUtc"]) - int(client["startTicks"])) <= 20_000_000
    ]
    descendants = {root["recordId"]: root}
    latest = {root["pid"]: root}
    for row in sorted(starts, key=lambda row: row["recordId"]):
        if row["recordId"] <= root["recordId"]:
            continue
        parent = latest.get(row["parentPid"])
        if (
            parent
            and parent["recordId"] in descendants
            and image(row["parentImage"]) == image(parent["image"])
            and row["recordId"] < retired(parent)["recordId"]
        ):
            descendants[row["recordId"]] = row
        latest[row["pid"]] = row
    for role in ("client", "adapter", "target"):
        process = direct[role]
        (birth,) = [
            row
            for row in descendants.values()
            if row["pid"] == process["pid"]
            and image(row["image"]) == PureWindowsPath(process["imagePath"])
            and abs(windows.windows_ticks(row["createdUtc"]) - int(process["startTicks"]))
            <= 20_000_000
        ]
        require(int(retired(birth)["status"], 16) == 0, f"Nonzero direct-control {role} exit")
    for birth in descendants.values():
        retired(birth)
    return sorted(descendants)


def verify_windows(registration, evidence):
    output = evidence / WIN_OUTPUT
    host = evidence / WIN_HOST
    receipts = output / "guest/evidence"
    staged = load(output / "observation.json")
    candidate = load(host / "candidate.json")
    received(registration, candidate)
    identity = staged["identity"]
    require(
        identity["BOOT_SCOPE"] == windows.ASSEMBLED_SCOPE
        and identity["BOOT_MODE"] == "qualification"
        and identity["GITHUB_REF"] == "refs/heads/task/NCD-047"
        and identity["GITHUB_SHA"]
        == identity["GITHUB_WORKFLOW_SHA"]
        == identity["checked_out_sha"]
        == registration["sourceSha"]
        and identity["GITHUB_RUN_ID"] == str(registration["runId"])
        and identity["GITHUB_RUN_ATTEMPT"] == str(registration["attempt"]),
        "Foreign or diagnostic Windows guest observation",
    )
    try:
        windows.host_admission(identity, "Linux", "x86_64", True)
    except SystemExit as error:
        raise ValueError("Windows guest host reservation failed its original admission") from error
    require(
        staged["candidate"] == candidate
        and staged["image"]["local_sha256"] == windows.PUBLISHED_VHDX_SHA256,
        "Unbound Windows guest package or publisher image",
    )
    media = staged["media"]
    members = sha_manifest(
        (host / "payload-members.sha256").read_text(encoding="utf-8"), prefix="./"
    )
    require(
        members == {name: row["sha256"] for name, row in media["payload_files"].items()}
        and members["candidate.sha256"]
        == hashlib.sha256((registration["packageSha256"] + "\n").encode()).hexdigest(),
        "Windows host media manifest does not corroborate the staged package inputs",
    )
    windows.require_registered_package(
        candidate, identity, media["payload_files"], media["installed_executables"]
    )
    upload = load(host / "observer-upload.json")
    original = upload["workflow_run"]
    require(
        windows.positive_int(upload["id"])
        and re.fullmatch(r"sha256:[0-9a-f]{64}", upload["digest"])
        and upload["name"]
        == f"NCD-051-observer-inputs-{registration['runId']}-{registration['attempt']}"
        and original["id"] == registration["runId"]
        and original["head_sha"] == registration["sourceSha"],
        "Foreign Windows observer input upload",
    )
    staged["guest_completion"] = load(receipts / "guest-completion.json")
    require(
        "failure" not in staged and "results_export_failure" not in staged,
        "Windows guest observer failed",
    )
    cleanup = staged["cleanup"]
    require(
        cleanup["scratch_removed"] is True
        and all(
            windows.positive_int(cleanup[role]["pid"])
            and cleanup[role]["method"] == "already-exited"
            and windows.zero_exit(cleanup[role]["prior_exit"])
            and windows.zero_exit(cleanup[role]["exit_code"])
            for role in ("qemu", "qemu-kvm-admission", "swtpm")
        ),
        "Windows guest host cleanup was not natural and complete",
    )
    qmp_shutdown(output)
    with (receipts / "process-audit-policy.csv").open(encoding="utf-8-sig", newline="") as stream:
        policy = [row for row in csv.DictReader(stream) if row["Subcategory"] == "Process Creation"]
    require(
        len(policy) == 1 and policy[0]["Inclusion Setting"] == "Success",
        "Missing successful Windows process audit policy",
    )
    terminal = load(receipts / "client/terminal.json")
    session = load(receipts / "interactive-session.json")
    for role in ("client", "peer", "fixture"):
        observed = load(receipts / f"client/{role}-process.json")
        require(
            observed == terminal[role]
            and windows.positive_int(observed["pid"])
            and observed["sessionId"] == session["sessionId"]
            and re.fullmatch(r"[1-9][0-9]{17}", observed["startTicks"]),
            f"Windows terminal does not bind the original {role} lifetime",
        )
    result = windows.require_guest_completion(
        windows.GuestMedia(Path("input.iso"), Path("results.img"), media["account"]),
        output,
        staged,
        guest_paired=True,
    )
    direct = direct_retirement(receipts, result["directControl"])
    journey = staged["windows_product_journey"]
    return {
        "launchPid": terminal["fixture"]["pid"],
        "attachPid": journey["attach"]["target"]["pid"],
        "heldRunId": journey["heldRunId"],
        "effectRunId": journey["effectRunId"],
        "cancelReplyObserved": journey["cancelReplyObserved"],
        "directAuditStarts": direct,
        "ordinaryAuditStarts": [row["startRecordId"] for row in journey["retiredProcesses"]],
        "raw": {
            "hostInputs": WIN_HOST,
            "qmp": f"{WIN_OUTPUT}/qmp.jsonl",
            "guest": f"{WIN_OUTPUT}/guest/evidence",
        },
    }


def sdk_requests(path):
    rows = iter(jsonl(path))
    seen_ids, catalog, calls = set(), set(), []

    def response(request):
        row = next(rows, {})
        reply = row.get("message", {})
        key = request["id"]
        require(
            type(key) in (str, int)
            and key not in seen_ids
            and row.get("direction") == "server"
            and reply.get("jsonrpc") == "2.0"
            and type(reply.get("id")) is type(key)
            and reply["id"] == key
            and "method" not in reply
            and "error" not in reply
            and isinstance(reply.get("result"), dict),
            "Missing, foreign or failed original Linux SDK reply",
        )
        seen_ids.add(key)
        return reply["result"]

    first = next(rows, {})
    request = first.get("message", {})
    require(
        first.get("direction") == "client"
        and request.get("jsonrpc") == "2.0"
        and request.get("method") == "initialize",
        "Missing original Linux SDK initialization",
    )
    initialized = response(request)
    require(
        initialized["protocolVersion"] == request["params"]["protocolVersion"]
        and initialized["serverInfo"]["name"] == "netcoredbg-mcp-stateless",
        "Foreign Linux SDK server or protocol",
    )
    require(
        next(rows, {})
        == {
            "direction": "client",
            "message": {"method": "notifications/initialized", "jsonrpc": "2.0"},
        },
        "Missing original Linux SDK initialized notification",
    )
    for row in rows:
        request = row["message"]
        require(
            row["direction"] == "client" and request["jsonrpc"] == "2.0",
            "Unexpected Linux SDK wire direction",
        )
        result = response(request)
        if request["method"] == "tools/list":
            names = [entry["name"] for entry in result["tools"]]
            require(
                not catalog
                and names
                and len(names) == len(set(names))
                and not result.get("nextCursor"),
                "Invalid original Linux SDK tool catalog",
            )
            catalog = set(names)
        else:
            require(
                request["method"] == "tools/call" and result.get("isError") is not True,
                "Unexpected or failed Linux SDK exchange",
            )
            data, body = tool_envelope(result)
            require(
                isinstance(body.get("data"), dict) and "error" not in body,
                "Original Linux SDK tool failed",
            )
            calls.append((request["params"]["name"], request["params"]["arguments"], data))
    return catalog, calls


def guest_idle(path):
    header, row = path.read_text(encoding="utf-8").splitlines()
    require(
        header.split() == ["PID", "PPID", "COMMAND"]
        and re.fullmatch(r"[1-9][0-9]*\s+[1-9][0-9]*\s+/bin/sleep infinity", row),
        "Linux guest retained a client, target, adapter or worker process",
    )


def linux_transport(evidence):
    observed = linux.verify_exec(
        (evidence / "installed.exec").read_text(encoding="utf-8"),
        linux.GUEST_HOST,
        family=True,
        argv=LINUX_ENTRY,
    )
    linux.require_execs(observed, observed.execs[:1])
    require(
        set(observed.thread_groups.values()) == {observed.root}
        and set(observed.exits.values()) == {0},
        "Linux catalog journey did not retire the exact peer without children",
    )
    catalog, calls = sdk_requests(evidence / "stdio.jsonl")
    ((name, args, data),) = calls
    require(
        {"attach_debug", "search_source"} <= catalog
        and name == "search_source"
        and args == {"pattern": linux.PROJECT_MARKER}
        and data["count"] == 1
        and data["results"]
        == [{"file": linux.SOURCE_FILE, "line": 1, "context": linux.SOURCE_TEXT.rstrip()}],
        "Linux SDK did not return the exact mounted project marker",
    )


def linux_debug(directory, platform, container):
    raw = (directory / "installed.exec").read_text(encoding="utf-8")
    trace = linux.verify_exec(
        raw, linux.GUEST_HOST, family=True, argv=LINUX_ENTRY, attach_boundary=True
    )
    observation = load(directory / "observation.json")
    args = observation["command"]
    require(
        args[:10]
        == [
            "docker",
            "exec",
            "-i",
            container,
            "/bin/sh",
            "-c",
            linux.DEBUG_PEER,
            "debug-peer",
            observation["launchAdapter"]["image"],
            "/tmp/n47d",
        ]
        and (directory / "peer.sh").read_text(encoding="utf-8") == linux.DEBUG_PEER,
        "Linux debugger trace and independent target are from another guest or supervisor",
    )
    roles = linux.verify_debug_family(trace, observation)
    require(
        not linux.ptrace_conflict(trace, observation["launchAdapter"]["image"])
        and not linux.ptrace_conflict(trace, observation["launchAdapter"]["image"], staged=True),
        "Linux exec observer interfered with the debugger",
    )
    prepared = load(directory / "prepared.json")
    mounted = sha_manifest((directory / "mounted.sha256").read_text(encoding="utf-8"))
    require(
        mounted == prepared["files"]
        and not any(
            linux.INTERPRETER.fullmatch(part)
            or re.fullmatch(r"libpython.*\.so(?:\..*)?", part, re.IGNORECASE)
            for path in mounted
            for part in PurePosixPath(path).parts
        ),
        "Foreign or interpreter-bearing Linux debug mount",
    )
    _, tag, asset_name, _ = HOSTS[platform]
    release = recorded_release(tag)
    (asset,) = [entry for entry in release["assets"] if entry["name"] == asset_name]
    launched, attached = observation["launchAdapter"], observation["attachAdapter"]
    stock = {key: asset[key] for key in ("id", "name", "size", "digest", "browser_download_url")}
    require(
        all(
            prepared["stock"][key] == value
            for key, value in (
                ("releaseId", release["id"]),
                ("tag", tag),
                ("asset", stock),
                ("adapterSha256", mounted[launched["image"]]),
            )
        ),
        "Linux guest did not mount the recorded Samsung stock input",
    )
    stage = PurePosixPath(attached["image"]).parent
    staged = sha_manifest(observation["staged"]["sha256"])
    require(
        str(stage) == observation["staged"]["directory"]
        and launched["sha256"] == attached["sha256"] == mounted[launched["image"]]
        and staged
        == {
            str(stage / PurePosixPath(path).name): sha
            for path, sha in mounted.items()
            if PurePosixPath(path).parent == PurePosixPath(launched["image"]).parent
        },
        "Original private Linux attach stage differs from mounted Samsung bytes",
    )
    launcher = linux.GUEST_RUNTIME + "/dotnet"
    clr = (
        f"{linux.GUEST_RUNTIME}/shared/Microsoft.NETCore.App/{linux.RUNTIME_VERSION}/libcoreclr.so"
    )
    original = observation["original"]
    proc_samples = observation["originalProcessSamples"]
    samples = observation["originalSamples"]
    require(
        len(samples) == len(proc_samples) == 3
        and original == proc_samples[0]
        and all(windows.positive_int(original[key]) for key in ("pid", "ppid", "startTicks"))
        and windows.positive_int(samples[0]["startedUnixMs"])
        and all(
            sample["sequence"] == i
            and sample["debuggerAttached"] is attached_state
            and sample["pid"] == proc["pid"] == original["pid"]
            and sample["startedUnixMs"] == samples[0]["startedUnixMs"]
            and proc["startTicks"] == original["startTicks"]
            and proc["ppid"] == original["ppid"]
            and proc["exe"] == launcher
            and proc["coreclr"] == clr
            and proc["argv"]
            == [launcher, "exec", "--fx-version", linux.RUNTIME_VERSION, linux.GUEST_FIXTURE]
            and (attached_state or proc["tracerPid"] == 0)
            for i, (sample, proc, attached_state) in enumerate(
                zip(samples, proc_samples, (False, True, False)), 1
            )
        ),
        "Linux managed attach and detach samples do not bind one independent CLR lifetime",
    )
    boundary = observation["attachBoundary"]
    (adapter_exec,) = [
        line.split()[1]
        for line in raw.splitlines()
        if re.match(rf"{roles['attachAdapter']}\s+\d+\.\d+\s+execve\(", line)
    ]
    seconds, micros = adapter_exec.split(".")
    exec_ns = int(seconds) * 10**9 + int(micros) * 10**3
    require(
        boundary["targetPid"] == original["pid"]
        and boundary["kernelStartTicks"] == original["startTicks"]
        and windows.positive_int(boundary["requestStartedUnixNs"])
        and boundary["requestStartedUnixNs"] <= exec_ns <= boundary["requestEndedUnixNs"],
        "Original Linux attach boundary disagrees with the independent target",
    )
    catalog, calls = sdk_requests(directory / "stdio.jsonl")
    names = [name for name, _, _ in calls]
    require(
        {"start_debug", "get_output_tail", "stop_debug", "attach_debug"} <= catalog
        and len(names) >= 5
        and names[0] == "start_debug"
        and names[1:-3] == ["get_output_tail"] * (len(names) - 4)
        and names[-3:] == ["stop_debug", "attach_debug", "stop_debug"],
        "Linux SDK launch/attach order is incomplete",
    )
    nonce = observation["launchNonce"]
    launch_target = observation["launchTarget"]
    require(
        re.fullmatch(r"[0-9a-f]{32}", nonce)
        and calls[0][1]
        == {
            "program": linux.GUEST_FIXTURE,
            "cwd": "/tmp",
            "stop_at_entry": False,
            "pre_build": False,
            "env": {"NCD037_FACTS": nonce},
        }
        and calls[0][2]["success"] is True
        and all(args == {"lines": 30} for _, args, _ in calls[1:-3]),
        "Linux SDK did not start the exact fresh fixture command",
    )
    output = calls[-4][2]["output"].splitlines()
    (facts,) = [
        json.loads(line.removeprefix("NCD037_FACTS "))
        for line in output
        if line.startswith("NCD037_FACTS ")
    ]
    require(
        "NATIVE_PAUSE_READY" in output
        and facts == observation["launchFacts"]
        and facts["generation"] == nonce
        and facts["pid"] == roles["launchTarget"] != original["pid"]
        and facts["cwd"] == "/tmp"
        and facts["argv"] == [linux.GUEST_FIXTURE]
        and facts["startedUnixMs"] > 0
        and launch_target["coreclr"] == clr
        and launch_target["exe"] == launcher,
        "Linux launch did not return fresh original fixture output and process identity",
    )
    require(
        all(args == {} and data["success"] is True for _, args, data in (calls[-3], calls[-1]))
        and calls[-2][1:]
        == ({"process_id": original["pid"]}, {"success": True, "processId": original["pid"]}),
        "Linux SDK did not stop the launch and then attach/stop the independent target",
    )
    require(
        observation["launchRetired"] is True
        and observation["adapterExitedBeforeTarget"] is True
        and observation["targetExit"] == {"code": 0, "forcedByObserver": False}
        and observation["peerExit"] == 0
        and (directory / "original.stdout").read_text(encoding="utf-8").splitlines()
        == ["NATIVE_PAUSE_READY"]
        and all(
            (directory / name).read_text(encoding="utf-8").strip() == "0"
            for name in ("original.exit", "debug-peer.exit")
        ),
        "Missing natural Linux receiver and peer exit after passive adapter retirement",
    )
    guest_idle(directory / "guest-processes.final")
    return {
        "launchPid": roles["launchTarget"],
        "attachPid": original["pid"],
        "adapterPid": roles["attachAdapter"],
    }


class RecordedLane:
    """Feed the existing file-plan observer a single ordered, read-only MCP transcript."""

    def __init__(self, path):
        self.rows = iter(jsonl(path))

    def take(self, direction):
        row = next(self.rows, {})
        require(
            row.get("direction") == direction
            and isinstance(row.get("text"), str)
            and row["text"].endswith("\n"),
            f"Expected original Linux file-plan {direction} MCP frame",
        )
        return row["text"].encode("utf-8")

    def write(self, payload):
        require(
            self.take("sent") == payload,
            "Linux file-plan request or callback differs from the original",
        )

    async def drain(self):
        pass

    async def readline(self):
        return self.take("received")


async def replay_plans(directory, root, inputs, checks):
    lane = RecordedLane(directory / "stdio.jsonl")
    wire = plans.NotificationWire(SimpleNamespace(stdin=lane, stdout=lane))

    def snapshot(stage, name):
        row = next(checks, {})
        require(
            row.get("stage") == stage
            and row.get("guestPath") == str(root / name)
            and row.get("present") is (name != plans.MISSING),
            "Missing or foreign original Linux file snapshot",
        )
        locator = f"files/{stage}-{name}"
        if name == plans.MISSING:
            require(
                "artifact" not in row
                and "sha256" not in row
                and not (directory / locator).exists(),
                "A held Linux file was published after all",
            )
            return None
        content = (directory / locator).read_bytes()
        require(
            row.get("artifact") == locator
            and row.get("sha256") == hashlib.sha256(content).hexdigest(),
            "Original Linux file snapshot bytes do not match their receipt",
        )
        return content

    require(
        all(snapshot("seed", name) == expected for name, expected in inputs.items()),
        "Foreign Linux file-plan seed bytes",
    )
    snapshot("seed", plans.MISSING)
    result = {}
    await plans._exercise(wire, root, inputs, snapshot, result)
    require(
        next(checks, None) is None and next(lane.rows, None) is None,
        "Unexpected Linux file-plan observations after idle",
    )
    wire.accept_tail((directory / "after-eof.stdout").read_bytes())
    result["cancelReplyObserved"] = plans._cancel_reply(wire, result["cancelledRequest"])
    return result


def linux_files(directory, container):
    record = load(directory / "observation.json")
    nonce = re.fullmatch(r"/tmp/n47-plans-([0-9a-f]{32})/granted", record["root"])
    require(
        nonce is not None
        and record["container"] == container
        and record["command"][:6] == ["docker", "exec", "-i", "-w", "/opt/project", container],
        "Linux file-plan observation belongs to another guest",
    )
    root = PurePosixPath(record["root"])
    result = asyncio.run(
        replay_plans(directory, root, plans._inputs(root, nonce[1]), iter(record["fileChecks"]))
    )
    trace = linux.verify_exec(
        (directory / "installed.exec").read_text(encoding="utf-8"),
        linux.GUEST_HOST,
        family=True,
        argv=LINUX_ENTRY[:2],
    )
    result["fileWorkerPids"] = plans.verify_worker_family(trace)
    require(
        record["stdoutEof"] is True
        and record["workspaceRemoved"] is True
        and record["peerExit"] == 0
        and record.get("fileWorkerPids") == result["fileWorkerPids"],
        "Linux plan workers, peer EOF or workspace removal are unresolved",
    )
    guest_idle(directory / "guest-processes.final")
    return result


def verify_linux(registration, evidence):
    identity = load(evidence / "identity.json")
    require(
        identity["producer"] == identity["observer"] == stamp(registration)
        and identity["replay"] is False
        and identity["scope"] == "installed-transport"
        and identity["disposition"] == "full"
        and identity["journeys"] == ["transport", "debug", "files"],
        "Linux guest capture is diagnostic, partial or from another reservation",
    )
    candidate = load(evidence / "candidate.json")
    received(registration, candidate)
    for key in (
        "producerJobId",
        "packageArtifactId",
        "packageArchiveSha256",
        "packageSha256",
        "hostSha256",
        "payloadSha256",
        "packageMembers",
    ):
        require(
            identity[key] == registration[key],
            f"Linux guest receipt differs from the registered {key}",
        )
    require(
        identity["observerJobId"] == candidate["jobId"]
        and identity["baseImage"] == linux.BASE_IMAGE
        and identity["mountedHostSha256"] == registration["hostSha256"]
        and identity["serverSha256"]
        == identity["mountedServerSha256"]
        == registration["packageMembers"][linux.SERVER_NAME],
        "Linux guest did not observe the registered executable and managed server",
    )
    guest = identity["guest"]
    require(
        re.fullmatch(r"sha256:[0-9a-f]{64}", guest["image"]), "Missing Linux guest image identity"
    )
    platform = registration["platform"]
    linux.guest_admission(platform, guest["image"], guest["platform"], guest["machine"])
    isolation = load(evidence / "debug/isolation.json")
    user = isolation["user"]
    require(
        re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", user)
        and identity["image"] == f"{guest['image']} none {user}"
        and isolation["labels"]["netcoredbg-mcp.ncd-047.run"] == str(registration["runId"])
        and isolation["privileged"] is False
        and isolation["readonlyRootfs"] is True
        and isolation["capAdd"] in (None, [])
        and isolation["capDrop"] == ["ALL"]
        and isolation["securityOpt"] == ["no-new-privileges"]
        and not isolation["pidMode"]
        and isolation["network"] == "none"
        and isolation["mounts"]
        == dict.fromkeys(
            [
                "/opt/debug-control",
                "/opt/debug-fixture",
                "/opt/debug-runtime",
                "/opt/debug-stock",
                "/opt/installed",
                "/opt/project",
            ],
            False,
        ),
        "Linux guest did not retain the non-root, offline, read-only reservation",
    )
    linux.require_debug_stage_mount(isolation["stageMount"])
    helpers = load(evidence / "debug/installed-helpers.json")
    require(
        helpers.keys() == {linux.LINUX_HELPER, linux.STDOUT_HELPER},
        "Missing installed Linux guest helpers",
    )
    for name, helper in helpers.items():
        mode = int(helper["mode"], 8)
        require(
            helper["uid"] in (0, int(user.split(":")[0]))
            and helper["uid"] == helper["installUid"]
            and helper["gid"] == helper["installGid"]
            and helper["mode"] == helper["installMode"]
            and mode & 0o111
            and not mode & 0o6022
            and windows.zero_exit(helper["executableStatus"])
            and helper["sha256"] == registration["packageMembers"][name],
            "Linux helper is foreign or has unsafe execute mode",
        )
    removal = load(evidence / "guest-removal.json")
    container = removal["container"]
    require(
        re.fullmatch(r"[0-9a-f]{64}", container)
        and windows.zero_exit(removal["code"])
        and removal["stdout"].strip() == container
        and removal["stderr"] == "",
        "Original Linux guest removal is unresolved",
    )
    inventory = (evidence / "inventory.txt").read_text(encoding="utf-8").splitlines()
    rootfs = load(evidence / "rootfs-inventory.json")
    require(
        inventory[-2:]
        == ["", "No Python on PATH, in the package database, or in the guest mounts."]
        and inventory[:-2]
        and all(
            re.fullmatch(r"installed\t[\w.+:-]+", line)
            and not re.match(r"installed\t(?:python[0-9]|libpython|pypy)", line)
            for line in inventory[:-2]
        )
        and windows.positive_int(rootfs["entries"])
        and rootfs["pythonCandidates"] == [],
        "Linux inventory is missing or retains an interpreter candidate",
    )
    require(
        (evidence / "wrong-digest.txt").read_text(encoding="utf-8").strip()
        == f"SHA-256 mismatch: {registration['packageFile']}",
        "Missing Linux wrong-digest refusal",
    )
    linux.require_failed_python((evidence / "python-control.exec").read_text(encoding="utf-8"))
    require(
        load(evidence / "debug/controls/exit.json") == {"descriptor": 0},
        "Linux descriptor control did not retire",
    )
    linux.require_descriptor(
        (evidence / "debug/controls/descriptor.exec").read_text(encoding="utf-8"), "/usr/bin/true"
    )
    linux_transport(evidence)
    debug = linux_debug(evidence / "debug", platform, container)
    files = linux_files(evidence / "smoke", container)
    return {
        **debug,
        **files,
        "machine": guest["machine"],
        "raw": {
            "identity": "identity.json",
            "transport": "stdio.jsonl",
            "debug": "debug",
            "files": "smoke",
            "cleanup": "guest-removal.json",
        },
    }


def verify(registration: dict, evidence: Path) -> dict:
    """Replay one authenticated original guest archive extracted at its original root."""
    platform = registration["platform"]
    require(
        platform in {"windows-x64", "macos-x64", "macos-arm64"} or platform in linux.MACHINES,
        f"Unsupported clean guest: {platform}",
    )
    require(registration["card"] == "NCD-047", "Invalid clean guest candidate registration")
    try:
        if platform in {"macos-x64", "macos-arm64"}:
            from .native_macos_guest_root import verify as verify_mac

            inputs = load(evidence / "candidate.json")
            received(registration, inputs)
            return verify_mac(inputs, evidence)
        if platform == "windows-x64":
            return verify_windows(registration, evidence)
        return verify_linux(registration, evidence)
    except (OSError, KeyError, TypeError, IndexError, AttributeError) as error:
        raise ValueError(
            f"{platform} original guest evidence is missing or malformed: {error}"
        ) from error
