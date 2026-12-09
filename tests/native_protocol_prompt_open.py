"""Bind the installed debug-gui Open example to its independently sampled receiver."""

import asyncio
import hashlib
import json
import math
import os
import re
import secrets
from pathlib import Path, PureWindowsPath

import psutil
from zipfile import ZipFile

from .native_literal_open_lease import LiteralOpenLease
from .native_protocol_prompt_exception import console_text
from .native_protocol_prompt_grid import PROMPT, TITLE
from .native_provider_evidence import original_tool_pairs, require_single_lifetime
from .native_replacement_verify import load, require, save, sha256, stream_sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_consumer import Call, FixtureState, Oracle, TITLES, call, state, tree_facts, wait_for_phase
from .native_window_discovery_runner import capture_side
from .native_window_read_pair import drained

TOOL = "ui_file_dialog"
DIALOG_TITLE = "Discovery File Dialog"
LITERAL_PATH = "C:/data/test.txt"
OPEN_MARKER = "ncd-034-open-input"
CELL = "literal-prompt-open"
NONCE = "NATIVE_DISCOVERY_LITERAL_PROMPT_OPEN_NONCE"
LEASE_IDENTITY = "NATIVE_DISCOVERY_LITERAL_PROMPT_OPEN_FILE_IDENTITY"
FILE_IDENTITY = re.compile(r"[0-9a-f]{8}:[0-9a-f]{16}")
TOOLS = ("start_debug", "get_debug_state", "ui_get_window_tree", "ui_switch_window", TOOL, "stop_debug")
ROUTE = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
         "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp", "GITHUB_JOB": "parity",
         "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_ARCH": "X64",
         "PARITY_CARD": "NCD-043", "PARITY_MODE": CELL,
         "PARITY_INSTALL_PLATFORM": "windows-x64", "PARITY_READ_PROFILE": "primary"}
ORIGINAL_SHA256 = "1153107f04cb1f615b20cc8183aade1593da916e31c19cf013809b93abf8b565"


def prompt_step(exchange):
    lines, title = console_text(exchange, PROMPT, TITLE)
    candidates = [(index, line) for index, line in enumerate(lines) if line.startswith("| Complete file dialog |")]
    require(len(candidates) == 1, "missing or duplicate file dialog example")
    index, line = candidates[0]
    match = re.fullmatch(r'\| Complete file dialog \| (ui_file_dialog\(path="([^"\n]+)"\)) — enters path and clicks Open \|', line)
    if index <= title or match is None or match[2] != LITERAL_PATH:
        raise ValueError("file dialog example changed its literal Open")
    return {"promptRequestId": exchange["request"]["id"], "messageIndex": 0, "line": index + 1,
            "literal": match[1], "params": {"name": TOOL, "arguments": {"path": match[2]}}}


def require_owned_open(before, owner: FixtureState, path):
    require(owner["started"].isdigit() and int(owner["started"]) > 0
            and (before.get("pid"), before.get("processStartTicks"), before.get("ownerHandle")) ==
            (owner["pid"], owner["started"], owner["windows"]["main"]["hwnd"])
            and before.get("schemaVersion") == 1 and before.get("role") == "main"
            and before.get("title") == DIALOG_TITLE and before.get("kind") == "open"
            and isinstance(before.get("dialogHandle"), str) and before["dialogHandle"].isdigit()
            and int(before["dialogHandle"]) > 0 and before["dialogHandle"] != before["ownerHandle"]
            and all(type(before.get(field)) is int and before[field] > 0 for field in ("generation", "openSeq", "seq"))
            and before.get("phase") == "open" and before.get("dialogVisible") is True
            and before.get("fileOkCount") == 0 and before.get("dialogResult") is None
            and before.get("markerRead") is None and not before.get("error") and not before.get("commandError"),
            "the Open picker is not untouched and owned by the original fixture")
    require(before.get("expectedPath") == path.replace("/", "\\"), "the original fixture staged a different file path")


def replay_effect(answer, before, after, owner: FixtureState, *, nonce=None):
    path = answer.arguments.get("path")
    require(isinstance(path, str) and answer.arguments == {"path": path}, "Open changed its exact tool arguments")
    request_id = answer.request["id"]
    require(before.get("nextRequest") == request_id and after.get("nextRequest") == request_id + 1,
            "the receiver samples did not bracket the original Open request")
    opened, closed = before["observation"], after["observation"]
    require_owned_open(opened, owner, path)
    payload = answer.body
    require(answer.error is None and payload.get("completed") is True and payload.get("path") == path
            and payload.get("input_status") == "acknowledged" and payload.get("application_outcome") == "unconfirmed"
            and payload.get("editMethod") in ("set_value(id=1148)", "set_value(edit within id=1148)",
                                               "replace_selection(edit id=1001 within id=FileNameControlHost)")
            and payload.get("buttonMethod") == "invoke(id=1)", "MCP did not acknowledge only the requested Open input")
    identity = ("pid", "processStartTicks", "ownerHandle", "dialogHandle", "generation", "openSeq", "title", "role")
    require(all(closed.get(field) == opened.get(field) for field in identity)
            and closed["seq"] > opened["seq"] and closed.get("kind") == "open"
            and closed.get("phase") == "closed" and closed.get("dialogDestroyed") is True
            and closed.get("dialogVisible") is False and closed.get("dialogResult") is True
            and closed.get("outcome") == "accepted" and closed.get("fileOkCount") == 1
            and not closed.get("error") and not closed.get("commandError"),
            "the original Open receiver did not acknowledge exactly one acceptance")
    expected = path.replace("/", "\\")
    marker = OPEN_MARKER if nonce is None else f"ncd-043-literal-open:{nonce}"
    require(all(closed.get(key) == expected for key in ("expectedPath", "acceptedPath", "returnedPath"))
            and closed.get("markerRead") == marker and closed.get("markerWritten") is None,
            "the application did not read the independent marker from the requested path")
    result = {"toolRequestId": request_id, "receiverPath": expected, "markerRead": closed["markerRead"],
              "inputStatus": payload["input_status"], "applicationOutcome": payload["application_outcome"]}
    if nonce is not None:
        identity = opened.get("literalFileIdentity")
        digest = hashlib.sha256(marker.encode("utf-8")).hexdigest()
        require(isinstance(identity, str) and FILE_IDENTITY.fullmatch(identity) is not None
                and closed.get("literalFileIdentity") == identity
                and opened.get("literalReadSha256") is None and closed.get("literalReadSha256") == digest,
                "the original file identity or receiver byte digest did not match")
        result.update(fileIdentity=identity, markerSha256=digest)
    return result


def require_original_main(answer):
    require(answer.error is None and [root["title"] for root in tree_facts(answer.body)["roots"]] == [TITLES["main"]],
            "the installed peer did not observe the original main window before opening the picker")


def require_selected_open(answer):
    require(answer.error is None and answer.body.get("switched") is True and answer.body.get("title") == DIALOG_TITLE,
            "the installed peer did not select the owned Open picker")


class LiteralOpenRefusal(ValueError):
    """The original MCP reply confirms that no Open input was dispatched."""


class LiteralOpenUnconfirmed(ValueError):
    """The original Open request returned, but the receiver did not prove acceptance."""


def record_open_failure_detail(failure: BaseException, key: str, error: Exception) -> None:
    vars(failure).setdefault("literal_open_details", {})[key] = f"{type(error).__name__}: {error}"


def open_failure_artifact(error: Exception) -> dict:
    result = {"error": f"{type(error).__name__}: {error}"}
    if details := getattr(error, "literal_open_details", None):
        result["details"] = details
    return result


async def open_from_prompt(wire, own, owner: FixtureState, nonce):
    from .native_file_dialog_consumer import require_refused, unchanged_dialog

    step = prompt_step(await wire.call("prompts/get", PROMPT))
    debug = await call(wire, "get_debug_state")
    require(debug.error is None and debug.body.get("debuggeePid") == owner["pid"],
            "the installed peer names a different receiver")
    require_original_main(await call(wire, "ui_get_window_tree", {"max_depth": 0}))
    opened = await own.command(wire, "open-file-dialog", "open", "prompt-open:picker")
    require_owned_open(opened, owner, LITERAL_PATH)
    require_selected_open(await call(wire, "ui_switch_window", {"name": DIALOG_TITLE}))
    before = await own.command(wire, "sample-file-dialog", "open", "prompt-open:before")
    next_before = wire.next_id
    require_owned_open(before, owner, LITERAL_PATH)
    require(opened["openSeq"] == opened["seq"] == 1 and before["seq"] == 2
            and all(before[key] == opened[key] for key in ("dialogHandle", "generation", "openSeq", "literalFileIdentity")),
            "the original Open picker changed before dispatch")
    answer = await call(wire, **step["params"])
    if (error := answer.error) and (answer.body.get("input_status"), answer.body.get("application_outcome")) == (
            "not_dispatched", "not_attempted"):
        require_refused(answer)
        refusal = LiteralOpenRefusal(error)
        try:
            after = await own.command(wire, "sample-file-dialog", ("open", "closed"), "prompt-open:after")
            require_owned_open(after, owner, LITERAL_PATH)
            unchanged_dialog(before, after)
            require(next_before == answer.request["id"] and wire.next_id == next_before + 1
                    and after["seq"] == before["seq"] + 1 and after.get("dialogDestroyed") is False
                    and after["literalFileIdentity"] == before["literalFileIdentity"]
                    and all(after.get(key) is None for key in ("returnedPath", "markerWritten", "literalReadSha256")),
                    "the untouched picker sample did not bracket the original Open refusal")
        except Exception as witness_error:
            record_open_failure_detail(refusal, "untouchedPicker", witness_error)
        raise refusal
    try:
        after = await own.command(wire, "sample-file-dialog", "closed", "prompt-open:after", retain_receiver_error=True)
        return {**step, **replay_effect(answer, {"observation": before, "nextRequest": next_before},
                                       {"observation": after, "nextRequest": wire.next_id}, owner, nonce=nonce)}
    except (TimeoutError, ValueError) as error:
        raise LiteralOpenUnconfirmed(f"Open request {answer.request['id']} has no proven receiver acceptance: {error}") from error


def replay(frames, before, after, owner: FixtureState):
    messages = [(frame["direction"], json.loads(frame["text"])) for frame in frames]
    prompts = [message for direction, message in messages if direction == "sent" and message.get("method") == "prompts/get"]
    require(len(prompts) == 1, "missing or duplicate original prompt request")
    render = prompts[0]
    replies = [message for direction, message in messages if direction == "received" and message.get("id") == render["id"]]
    require(len(replies) == 1 and render.get("jsonrpc") == replies[0].get("jsonrpc") == "2.0"
            and "method" not in replies[0], "invalid original prompt reply")
    step = prompt_step({"request": render, "response": replies[0]})
    pairs = original_tool_pairs(frames)
    opens = [pair for pair in pairs.values() if pair["request"]["params"].get("name") == TOOL]
    require(len(opens) == 1 and opens[0]["request"]["params"] == step["params"],
            "original Open request did not follow the exact rendered path")
    request, response = opens[0]["request"], opens[0]["response"]
    require(messages.index(("sent", render)) < messages.index(("received", replies[0]))
            < messages.index(("sent", request)) < messages.index(("received", response)),
            "Open did not follow the original prompt on the same wire")
    lifetime = require_single_lifetime(pairs, {TOOL: {"firstRequest": request["id"], "nextStageRequest": after["nextRequest"]}})
    controls = [("get_debug_state", {}), ("ui_get_window_tree", {"max_depth": 0}),
                ("ui_switch_window", {"name": DIALOG_TITLE})]
    active = [pair for ident, pair in pairs.items() if lifetime["start_debug"] < ident < request["id"]]
    require([pair["request"]["params"] for pair in active] ==
            [{"name": name, "arguments": arguments} for name, arguments in controls],
            "missing original debugger receiver binding")
    ordered_pairs = [pairs[lifetime["start_debug"]], *active, opens[0], pairs[lifetime["stop_debug"]]]
    positions = [messages.index((direction, pair[key])) for pair in ordered_pairs
                 for direction, key in (("sent", "request"), ("received", "response"))]
    require(positions == sorted(positions), "invalid Open lifecycle frame order")
    debug, tree, select = [Call(name, arguments, pair["request"], pair["response"])
                           for (name, arguments), pair in zip(controls, active, strict=True)]
    require(debug.error is None and debug.body.get("debuggeePid") == owner["pid"],
            "the installed peer names a different receiver")
    require_original_main(tree)
    require_selected_open(select)
    start = pairs[lifetime["start_debug"]]["request"]["params"]["arguments"]
    nonce = start.get("env", {}).get(NONCE, "")
    require(re.fullmatch(r"[0-9a-f]{32}", nonce) is not None, "missing original run nonce")
    require(set(pairs) == {lifetime["start_debug"], lifetime["stop_debug"], request["id"],
                          *(pair["request"]["id"] for pair in active)}, "unexpected action in the literal Open lifetime")
    return {**step, **replay_effect(Call(TOOL, step["params"]["arguments"], request, response),
                                   before, after, owner, nonce=nonce)}


def replay_original(path):
    """Reuse NCD-034 47936472842/1 original 16110688848, without crediting a prompt use."""
    require(sha256(path) == ORIGINAL_SHA256, "wrong original NCD-034 dialog ZIP")
    with ZipFile(path) as archive:
        require(archive.testzip() is None, "corrupt original NCD-034 dialog ZIP")
        prefix = "wpf-candidate-"
        require(drained(json.loads(archive.read(prefix + "processes.json"))), "original package did not drain naturally")
        originals = original_tool_pairs(json.loads(archive.read(prefix + "wire.json")))
        pair = originals[14]
        params = pair["request"]["params"]
        require(params["name"] == TOOL, "wrong original NCD-034 Open request")
        rows = [json.loads(line) for line in archive.read(prefix + "fixture-witnesses.jsonl").splitlines()]
        before, after = (next(row for row in rows if row["label"] == label)
                         for label in ("open:selected-wrong-mode:after", "open:after"))
        owner = state(next(row["observation"] for row in rows if row["label"] == "main"), required=("main",))
        return replay_effect(Call(TOOL, params["arguments"], pair["request"], pair["response"]), before, after, owner)


def require_literal_runner(source_sha):
    require_runner(source_sha)
    route = ROUTE
    if os.environ.get("GITHUB_JOB") == "mcp-qualification":
        from .native_protocol_qualification_job import ROUTE as qualification_route, hosted

        require(hosted("windows-x64").source == source_sha, "Wrong formal Open source")
        route = {**qualification_route, "NCD043_PLATFORM": "windows-x64"}
    require(re.fullmatch(r"[0-9a-f]{40}", source_sha) is not None and os.environ.get("RUNNER_OS") == "Windows"
            and os.environ.get("PARITY_POINTER_CASE") != "decoy-exit"
            and all(os.environ.get(key) == value for key, value in route.items()),
            "literal Open requires the exact public hosted primary Windows scope")
    return route


def path_status(path):
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    return {"volume": status.st_dev, "fileId": status.st_ino, "attributes": status.st_file_attributes}


def require_cleanup(cleanup, facts):
    parent, file = cleanup.get("parentIdentity"), cleanup.get("fileIdentity")
    require(all(isinstance(value, str) and FILE_IDENTITY.fullmatch(value) for value in (parent, file))
            and parent != file and parent[:8] == file[:8] and file == facts.get("fileIdentity")
            and cleanup.get("closeOrder") == ["file", "parent"] and not cleanup.get("readbackError")
            and all(key in cleanup and cleanup[key] is None for key in ("parentBefore", "parentAfter", "fileAfter")),
            "literal Open did not retire only its own file and parent in order")


async def capture_open(source_sha, paths, workspace, output, proof):
    from .native_file_dialog_consumer import DialogOracle, PROFILE

    route = require_literal_runner(source_sha)
    fixture, host, bridge, debugger, runtime = paths
    runner_env = {key: os.environ[key] for key in ("RUNNER_TEMP", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")}
    scratch = Path(runner_env["RUNNER_TEMP"]).resolve(strict=True) / (
        f"native-replacement-{int(runner_env['GITHUB_RUN_ID'])}-{int(runner_env['GITHUB_RUN_ATTEMPT'])}"
    )
    if route is not ROUTE:
        from .native_installed_pair import owned_evidence
        from .native_protocol_content_runner import scratch_root

        run, attempt = (int(runner_env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
        scratch = scratch_root("windows-x64", run, attempt).resolve(strict=True)
        expected_output = owned_evidence("043-qualification-diagnostic", "windows-x64", run, attempt) / "windows" / "open"
        require(workspace == scratch / "work/ui/open" and output == expected_output, "Wrong formal Open cell")
        runner_env.update({key: os.environ[key] for key in ("NCD043_JOB_ID", "GITHUB_SHA")})
    else:
        require(output.resolve().is_relative_to(scratch), "Wrong diagnostic Open output")
    require(all(path.resolve().is_relative_to(scratch) and path.resolve() != scratch for path in (*paths, workspace)),
            "literal Open capture paths must belong to the exact hosted run")
    require(bridge.is_file(), "literal Open requires the installed primary provider")
    target_path = Path(LITERAL_PATH)
    parent_before = path_status(target_path.parent)
    require(parent_before is None, "literal Open refuses a preexisting parent")
    lease = LiteralOpenLease(target_path)
    nonce = secrets.token_hex(16)
    program_hash = sha256(fixture)
    oracle = workspace / "fixture"
    launch = {"program": str(fixture), "cwd": str(fixture.parent), "pre_build": False, "stop_at_entry": False,
              "env": {**PROFILE, **route, **runner_env, NONCE: nonce, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle)}}
    label = "wpf-candidate"
    cleanup: dict[str, object] = {"pid": None, "stopResponseFrameCount": None, "parentBefore": parent_before}

    open_failure = None

    async def journey(wire, program, directory, _decoy, _framework, _side):
        nonlocal open_failure
        require(program == fixture and directory == oracle and sha256(program) == program_hash,
                "literal Open receiver bytes changed before launch")
        started = await call(wire, "start_debug", launch)
        require(not started.error and started.body.get("success") is True, "the original WPF receiver did not start")
        bound = await wait_for_phase(Oracle(directory), "main", required=("main",), next_request=wire.next_id)
        cleanup["pid"] = bound["pid"]
        own = DialogOracle(directory, "main", bound["pid"], bound["windows"]["main"]["hwnd"])
        own.birth = bound["started"]
        try:
            await open_from_prompt(wire, own, bound, nonce)
        except (LiteralOpenRefusal, LiteralOpenUnconfirmed) as error:
            open_failure = error
        return psutil.Process(bound["pid"])

    async def after_stop(wire, target):
        cleanup["stopResponseFrameCount"] = len(wire.frames)
        while target.is_running() and wire.process.returncode is None:
            await asyncio.sleep(0.05)
        require(not target.is_running() and wire.process.returncode is None and not wire.process.stdin.is_closing(),
                "stop did not retire the original receiver before the MCP peer closed")

    capture_failure = None
    try:
        lease.provision(f"ncd-043-literal-open:{nonce}".encode("utf-8"), cleanup)
        launch["env"][LEASE_IDENTITY] = cleanup["fileIdentity"]
        await capture_side("candidate", "wpf", paths, workspace, output, proof, journey=journey,
                           tools=TOOLS, after_stop=after_stop)
    except BaseException as error:
        if open_failure is not None and isinstance(error, Exception):
            capture_failure = open_failure
            raise open_failure from error
        capture_failure = error
        raise
    finally:
        if lease.parent is not None:
            # Keep custody past capture_side's bounded process retirement, including MCP EOF.
            lease.retire(path_status, cleanup)
            try:
                save(output / "literal-open-cleanup.json", cleanup)
            except OSError as error:
                primary_failure = capture_failure or open_failure
                if primary_failure is None:
                    raise
                record_open_failure_detail(primary_failure, "cleanupReceiptWrite", error)
    if open_failure is not None:
        raise open_failure
    stamp = load(output / "identity.json")
    processes = load(output / f"{label}-processes.json")
    frames = load(output / f"{label}-wire.json")
    with (output / f"{label}-fixture-witnesses.jsonl").open(encoding="utf-8") as stream:
        main, opened, before, after = (json.loads(line) for line in stream)
    cleanup = load(output / "literal-open-cleanup.json")
    result = replay_capture(frames, (main, opened, before, after), processes, cleanup, launch,
                            stamp, sha256(fixture), host, bridge, debugger, runtime, route=route)
    save(output / "literal-open-replay.json", result)


def replay_capture(frames, samples, processes, cleanup, launch, stamp, program_hash, host, bridge, debugger, runtime, *, route=ROUTE):
    main, opened, before, after = samples
    require([row["label"] for row in samples] == ["main", "prompt-open:picker", "prompt-open:before", "prompt-open:after"],
            "literal Open needs exactly one original picker and its two bracketing samples")
    owner = state(main["observation"], required=("main",))
    facts = replay(frames, before, after, owner)
    picker, previous, effect = (row["observation"] for row in (opened, before, after))
    require_owned_open(picker, owner, LITERAL_PATH)
    require((picker["generation"], picker["openSeq"], picker["seq"], previous["seq"], effect["seq"]) == (1, 1, 1, 2, 3)
            and all(picker[key] == previous[key] for key in ("dialogHandle", "generation", "openSeq", "literalFileIdentity")),
            "literal Open changed the original picker or used more than one acceptance")
    pairs = original_tool_pairs(frames)
    start, stop = [pair for pair in pairs.values() if pair["request"]["params"]["name"] in ("start_debug", "stop_debug")]
    require(start["request"]["params"]["arguments"] == launch and launch["env"].items() >= route.items(),
            "installed MCP did not launch the exact opted-in receiver")
    formal = route is not ROUTE
    require(stamp["scope"] == ("qualification" if formal else CELL) and stamp["platform"] == "windows-x64" and stamp["card"] == "NCD-043"
            and stamp["requestedProfiles"] == ["primary"] and stamp["requestedReferenceFrameworks"] == []
            and (formal or stamp["productStatus"] == "NOT_QUALIFIED") and stamp["fixtureSha256"] == program_hash,
            "literal Open evidence describes a different installed cell")
    if formal:
        env = launch["env"]
        require(env["GITHUB_SHA"] == stamp["sourceSha"] and env["NCD043_JOB_ID"] == str(stamp["jobId"])
                and env["GITHUB_RUN_ID"] == str(stamp["runId"]) and env["GITHUB_RUN_ATTEMPT"] == str(stamp["attempt"]),
                "The literal lease belongs to a different qualification job")
    require(drained(processes), "the installed peer or decoy did not drain naturally")
    peer = processes["peer"]
    pid = owner["pid"]
    peer_images = {PureWindowsPath(image) for image in peer["images"]}
    adapters = {item["pid"] for item in peer["inventory"]
                if PureWindowsPath(item["imagePath"]) == PureWindowsPath(debugger) and item["parent"] == peer["pid"]}
    birth_ticks = int(owner["started"]) - 621355968000000000
    require(any(item["pid"] == pid and PureWindowsPath(item["imagePath"]) == PureWindowsPath(runtime)
                and item["parent"] in adapters
                and abs(round(item["birth"] * 10_000_000) - birth_ticks) <= math.ceil(2 * math.ulp(item["birth"]) * 10_000_000)
                for item in peer["inventory"]),
            "the original WPF receiver was not a child of the installed stock adapter")
    require({PureWindowsPath(image) for image in (host, bridge, debugger, runtime)} <= peer_images
            and not any(image.name.casefold().startswith(("python", "pypy")) for image in peer_images)
            and len({pid, peer["pid"], processes["decoy"]["pid"]}) == 3
            and any(row["pid"] == peer["pid"] and PureWindowsPath(row["imagePath"]) == PureWindowsPath(host)
                    for row in peer["inventory"]),
            "literal Open did not run in the original native package and receiver lifetime")
    stop_count = cleanup["stopResponseFrameCount"]
    require(type(stop_count) is int and 0 < stop_count <= len(frames), "missing original stop response position")
    stop_frame = frames[stop_count - 1]
    require(cleanup["pid"] == pid and stop_frame["direction"] == "received"
            and json.loads(stop_frame["text"]) == stop["response"], "marker cleanup did not follow the original stop")
    require_cleanup(cleanup, facts)
    require(launch["env"].get(LEASE_IDENTITY) == facts["fileIdentity"],
            "the receiver did not read the exact file provisioned before launch")
    return {**facts, "stopRequestId": stop["request"]["id"], "receiverPid": pid, "fixtureSha256": program_hash}


def replay_archives(diagnostic, package_artifact, *, diagnostic_sha256, package_archive_sha256,
                    source_sha, run_id, attempt, job_id):
    """Rebuild the diagnostic from the two GitHub artifacts and their trusted attempt metadata."""
    require(sha256(diagnostic) == diagnostic_sha256 and sha256(package_artifact) == package_archive_sha256,
            "literal Open archive does not match its GitHub digest")
    with ZipFile(diagnostic) as raw, ZipFile(package_artifact) as upload:
        require(len(set(raw.namelist())) == len(raw.namelist()) and raw.testzip() is None
                and upload.namelist() == ["netcoredbg-mcp-native-windows-x64.zip"], "invalid literal Open upload layout")
        raw_dir = "read-diagnostic/"
        stamp = json.loads(raw.read(raw_dir + "identity.json"))
        with upload.open(upload.namelist()[0]) as package_stream:
            require((stamp["sourceSha"], stamp["runId"], stamp["attempt"], stamp["jobId"]) == (source_sha, run_id, attempt, job_id)
                    and stream_sha256(package_stream) == stamp["packageSha256"],
                    "the installed package and diagnostic are from different sources or attempts")
            with ZipFile(package_stream) as package:
                require(len(set(name.casefold() for name in package.namelist())) == len(package.namelist()), "duplicate installed member")
                for member, field in (("NetCoreDbg.Mcp.Stateless.exe", "hostSha256"), ("bridge/FlaUIBridge.exe", "candidateBridgeSha256")):
                    with package.open(member) as executable:
                        require(stream_sha256(executable) == stamp[field], "installed package member changed")
        raw_path = PureWindowsPath("ProviderAttachFixture/ProviderAttachFixture.dll")
        program_hash = hashlib.sha256(raw.read(raw_path.as_posix())).hexdigest()
        frames = json.loads(raw.read(raw_dir + "wpf-candidate-wire.json"))
        start, = [pair["request"]["params"]["arguments"] for pair in original_tool_pairs(frames).values()
                  if pair["request"]["params"]["name"] == "start_debug"]
        env = start["env"]
        root = PureWindowsPath(env["RUNNER_TEMP"]) / f"native-replacement-{run_id}-{attempt}"
        candidate = root / "installed-read" / "candidate"
        host, bridge = candidate / "NetCoreDbg.Mcp.Stateless.exe", candidate / "bridge" / "FlaUIBridge.exe"
        runtime = root / "installed-read" / "fixture-runtime" / "dotnet.exe"
        setup = json.loads(raw.read(raw_dir + "wpf-candidate-setup.json"))["mcpServers"]["netcoredbg"]
        debugger = PureWindowsPath(setup["env"]["NETCOREDBG_PATH"])
        require(root.is_absolute() and PureWindowsPath(start["program"]) == root / raw_path
                and PureWindowsPath(start["cwd"]) == (root / raw_path).parent
                and PureWindowsPath(env["NATIVE_DISCOVERY_ORACLE_DIR"]) == root / "installed-read/primary-wpf-candidate/fixture"
                and env["GITHUB_RUN_ID"] == str(run_id) and env["GITHUB_RUN_ATTEMPT"] == str(attempt)
                and env.get("NATIVE_DISCOVERY_FILE_DIALOGS") == "1"
                and start["pre_build"] is False and start["stop_at_entry"] is False,
                "the native launch is outside the original hosted fixture layout")
        require(PureWindowsPath(setup["command"]) == host and setup["args"] == ["--legacy-compat", "--project-from-cwd"]
                and PureWindowsPath(setup["env"]["FLAUI_BRIDGE_PATH"]) == bridge
                and debugger.is_relative_to(root / "stock") and debugger.name == "netcoredbg.exe"
                and hashlib.sha256(raw.read(debugger.relative_to(root).as_posix())).hexdigest() == stamp["stockDebuggerSha256"],
                "the original MCP setup or stock adapter changed")
        samples = [json.loads(line) for line in raw.read(raw_dir + "wpf-candidate-fixture-witnesses.jsonl").splitlines()]
        processes = json.loads(raw.read(raw_dir + "wpf-candidate-processes.json"))
        cleanup = json.loads(raw.read(raw_dir + "literal-open-cleanup.json"))
        replayed = replay_capture(frames, samples, processes, cleanup, start, stamp, program_hash, host, bridge, debugger, runtime)
        require(replayed == json.loads(raw.read(raw_dir + "literal-open-replay.json")), "stored literal Open facts differ from originals")
        return replayed


if __name__ == "__main__":
    from .native_window_read_pair import run

    require_literal_runner(os.environ.get("GITHUB_SHA", ""))
    run("NCD-043", TOOLS, capture_open, profiles=("primary",), candidate_slice=CELL, scope=CELL)
