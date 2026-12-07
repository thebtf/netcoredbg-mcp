"""Replay the hosted Windows stealth witness without opening the host desktop."""

import base64
import hashlib
import io
import json
import re
from pathlib import PureWindowsPath

from PIL import Image

from .installed_python_reference import DIGEST
from .native_stealth_launch_consumer import (
    CLOCK_TICK,
    FRAME,
    MARKER,
    POST_RELEASE_SECONDS,
    hover_refusal,
    matches,
    png_result,
    require_path,
    require_quiet,
    require_restore,
    require_settled_restore,
    state_pid,
    trace_rows,
    verify_png_marker,
    verify_png_provenance,
    verify_webp_marker,
    wheel_restore_rows,
)
from .native_window_discovery_consumer import Call, require
from .native_window_discovery_runner import exited_cleanly

CASES = ("positive", "foreign", "destination")
ROLES = ("original", "foreign", "target")
IDENTITY = ("sourceSha", "hostSha256", "wheelSha256", "referenceEntrySha256", "runId", "attempt", "jobId")
HISTORICAL = ("1631189281f46e5d08c70f897735df0e48e9ea7d", 47575296081, 1, 145847133473)
LEGACY_CUSTODY = {HISTORICAL, ("9e181d34d10df3af30f82c67173ba16aaef9e1ef", 47589643109, 1, 145892744855)}
OLD_FAILURE = "ObservationError: invalid PNG result"
UNIX_EPOCH_TICKS = 621355968000000000
HOVER = {"automation_id": "HostedStealthAbsentHoverControl"}
FIND = {"automation_id": "HostedStealthWitness"}
SCREENSHOT = {"format": "png", "max_width": 1568}


def read_json(path):
    return json.loads(path.read_bytes())


def positive_int(value):
    return type(value) is int and value > 0


def checked_identity(directory, identity):
    captured = read_json(directory / "identity.json")
    require(identity.get("platform") == "windows-x64" and identity.get("card") == "NCD-037"
            and captured.get("platform", "windows-x64") == "windows-x64",
            "Stealth identity is not the Windows lifecycle installation")
    require(all(captured[key] == identity[key] for key in IDENTITY)
            and captured["stockDebuggerSha256"] == identity["stockAdapterSha256"]
            and captured["wheelSha256"] == DIGEST
            and all(positive_int(captured[key]) for key in ("runId", "attempt", "jobId")),
            "Stealth identity differs from the exact installed pair, stock adapter or hosted job")
    for key in ("sourceSha", "hostSha256", "stockDebuggerSha256", "referenceEntrySha256",
                "fixtureSha256", "fixtureLauncherSha256", "candidateBridgeSha256", "referenceBridgeSha256"):
        require(re.fullmatch(r"[0-9a-f]{%s}" % (40 if key == "sourceSha" else 64), captured[key]) is not None,
                f"Invalid installed stealth identity hash: {key}")
    return captured


def wire_calls(path, expected):
    calls = []
    pending = None
    previous_id = 0
    previous_time = 0
    for row in read_json(path):
        frame = json.loads(row["text"])
        direction = row["direction"]
        if direction == "sent" and frame.get("method") == "tools/call":
            stamp = row.get("monotonicNs")
            require(pending is None and len(calls) < len(expected) and positive_int(frame["id"])
                    and frame["id"] > previous_id and positive_int(stamp) and stamp >= previous_time,
                    "Unexpected or unordered stealth wire request")
            name, args = expected[len(calls)]
            params = frame["params"]
            require(params["name"] == name and isinstance(params["arguments"], dict)
                    and (args is None or params["arguments"] == args), f"Unexpected raw {name} request")
            pending = (frame, stamp)
            previous_id = frame["id"]
        elif direction == "received" and (request_id := frame.get("id")) is not None:
            if type(request_id) is int and request_id < 3 and previous_id == 0:
                continue
            stamp = row.get("monotonicNs")
            if pending is None:
                raise ValueError("Stealth wire response has no matching request")
            sent, started = pending
            require(type(request_id) is int and request_id == previous_id and positive_int(stamp)
                    and stamp >= started and isinstance(frame.get("result"), dict) and "error" not in frame,
                    "Mismatched or unordered stealth wire response")
            params = sent["params"]
            result = frame["result"]
            if "structuredContent" in result:
                texts = [block for block in result.get("content", []) if block["type"] == "text"]
                require(len(texts) == 1 and json.dumps(json.loads(texts[0]["text"]), sort_keys=True) ==
                        json.dumps(result["structuredContent"], sort_keys=True),
                        f"Inconsistent raw {params['name']} reply encodings")
            calls.append((Call(params["name"], params["arguments"], sent, frame), started, stamp))
            pending = None
            previous_time = stamp
        elif "monotonicNs" in row:
            require(direction == "received" and frame.get("id") is None,
                    "Unexpected timed frame in stealth exchange")
    require(pending is None and len(calls) == len(expected), "Incomplete stealth wire exchange")
    return calls


def fixture_log(path, role, complete):
    data = path.read_text(encoding="utf-8")
    require(data.endswith("\n"), f"Incomplete {role} fixture log")
    rows = [json.loads(line) for line in data.splitlines()]
    require(bool(rows), f"Missing {role} fixture observations")
    first = rows[0]
    require(positive_int(first["pid"]) and positive_int(first["birthUtcTicks"]),
            f"Missing {role} fixture lifetime")
    last = first["birthUtcTicks"]
    for index, row in enumerate(rows, 1):
        require(row["role"] == role and row["sequence"] == index and row["pid"] == first["pid"]
                and row["birthUtcTicks"] == first["birthUtcTicks"] and row["utcTicks"] >= last
                and all(type(row[key]) is int and row[key] == 0 for key in ("keys", "pointerButtons")),
                f"Unsettled, replayed or input-bearing {role} fixture record")
        last = row["utcTicks"]
    if complete:
        event(rows, "exit")
    return rows


def event(rows, stage):
    found = [row for row in rows if row["stage"] == stage]
    require(len(found) == 1, f"Expected one independent {stage} observation")
    return found[0]


def in_foreground(row, window):
    return (row["foregroundHwnd"], row["foregroundPid"], row["foregroundThreadId"]) == (
        window["hwnd"], window["pid"], window["threadId"])


def fixture_window(row, window):
    return row["visible"] is True and all(row[key] == window[key] for key in ("pid", "birthUtcTicks", "hwnd"))


def owned_window(window):
    require(set(window) == {"pid", "birthUtcTicks", "hwnd", "threadId"}
            and all(map(positive_int, window.values())), "Missing exact observed window capability")
    return window


def check_custody(rows, fixtures, candidate, old_failure, workspace, program, *, legacy_paths):
    require(set(rows) == {"peer", "original", "foreign"} and all(map(exited_cleanly, rows.values())),
            "Stealth custody did not settle naturally to zero survivors")
    for custody in rows.values():
        waits = custody.get("wait_outcomes", {})
        require(custody.get("journeyFailure") == (OLD_FAILURE if old_failure else None)
                and not custody.get("unexpectedEofOutput")
                and set(waits) == {"beforeForcedCleanup", "afterForcedCleanup"}
                and all(item["state"] in ("exited", "gone", "pid_reused")
                        for phase in waits.values() for item in phase),
                "Stealth custody has an unresolved wait, EOF or journey failure")
    peer = rows["peer"]
    expected_host = (workspace.parent.parent / "work" / "install" / "NetCoreDbg.Mcp.Stateless.exe"
                     if candidate else workspace.parent.parent / "work" / "reference" / "env" / "Scripts" / "netcoredbg-mcp.exe")
    stock = workspace.parent.parent / "work" / "stock" / "netcoredbg" / "netcoredbg.exe"
    images = {PureWindowsPath(path) for path in peer["images"]}
    require({expected_host, stock} <= images and (not candidate or not any(
        path.name.lower().startswith(("python", "pypy")) for path in images)),
        "Stealth custody did not run the installed entry and the stock adapter in isolation")
    inventories = {}
    for role, record in rows.items():
        inventory = record["inventory"]
        indexed = {entry["pid"]: entry for entry in inventory}
        require(len(indexed) == len(inventory) and record["pid"] in indexed,
                "Ambiguous or missing process custody lifetime")
        inventories[role] = indexed
    require(inventories["peer"][peer["pid"]]["image"].lower() == expected_host.name.lower(),
            "Stealth custody root is not the installed entry")
    lifetimes = []
    for role in ROLES:
        ready = event(fixtures[role], "ready")
        record = rows["peer" if role == "target" else role]
        indexed = inventories["peer" if role == "target" else role]
        pid = ready["pid"]
        require(pid in indexed and (role == "target" or (
            record["pid"] == pid and indexed[pid]["image"] == program.with_suffix(".exe").name)),
            f"No process custody for the observed {role} lifetime")
        birth = indexed[pid]["birth"]
        require(type(birth) in (int, float) and abs(birth - (ready["birthUtcTicks"] - UNIX_EPOCH_TICKS) / 10**7) < 0.00001,
                f"Process custody disagrees with the observed {role} birth")
        lifetimes.append((pid, ready["birthUtcTicks"]))
    target_pid = lifetimes[-1][0]
    indexed = inventories["peer"]
    child = indexed[target_pid]
    parent = child["parent"]
    ancestors = set()
    stock_ancestors = []
    while parent in indexed and parent not in ancestors and parent != peer["pid"]:
        ancestor = indexed[parent]
        require(type(ancestor["birth"]) in (int, float) and 0 < ancestor["birth"] <= child["birth"],
                "Process custody ancestry has an incompatible birth")
        ancestors.add(parent)
        if ancestor["image"].lower() == stock.name:
            stock_ancestors.append(ancestor)
        child = ancestor
        parent = child["parent"]
    stock_observed = any(isinstance(row.get("imagePath"), str) and PureWindowsPath(row["imagePath"]) == stock
                         for row in stock_ancestors)
    if legacy_paths and all("imagePath" not in row for row in indexed.values()):
        stock_observed = (len(stock_ancestors) == 1
                          and sum(row["image"].lower() == stock.name for row in indexed.values()) == 1
                          and {path for path in images if path.name.lower() == stock.name} == {stock})
    require(parent == peer["pid"] and stock_observed
            and len({*(pid for pid, _ in lifetimes), peer["pid"]}) == 4,
            "Target is not a separate owned lifetime under the installed stock adapter")
    return [*lifetimes, (peer["pid"], indexed[peer["pid"]]["birth"])], peer["pid"]


def check_activation(exchange, target, foreground, *, activated):
    call = exchange[0]
    body = call.body
    expected = {"activated": activated, "stealth_mode": not activated,
                "activation_attempted": True, "foreground_matches_target": activated}
    if not activated:
        expected["activation_api_result"] = False
    require(call.error is None and all(body.get(key) is value for key, value in expected.items())
            and body.get("hwnd") == target["hwnd"]
            and body.get("target") == {"hwnd": target["hwnd"], "expected_pid": target["pid"],
                                       "observed_pid": target["pid"]}
            and body.get("foreground") == {key: foreground[key] for key in ("hwnd", "pid")},
            "Raw activation did not report the expected exact target and foreground outcome")


def screenshot_proof(exchange, proof, target, candidate, workspace, hd_path, historical, archived_inline):
    result = exchange[0].response["result"]
    blocks = result.get("content", [])
    images = [block for block in blocks if block["type"] == "image"]
    texts = [block for block in blocks if block["type"] == "text"]
    require(not result.get("isError") and len(blocks) == len(images) + len(texts) == 2
            and len(images) == len(texts) == 1, "Screenshot wire lacks the actual image and original metadata")
    metadata = json.loads(texts[0]["text"])
    size = (metadata["width"], metadata["height"])
    require(all(positive_int(n) and n <= 1568 for n in size) and metadata.get("preview_width") == size[0]
            and metadata.get("format") == "png" and (historical or list(size) == proof["coveredTargetSize"]),
            "Screenshot dimensions or format disagree with the original capture")
    if candidate and archived_inline:
        evidence = png_result(result, target, candidate=True, expected_size=size, archived_inline=True)
        require(evidence["status"] == "marker-decoded" and evidence == proof["png"],
                "Candidate PNG does not match its original capture receipt")
        return {**evidence, "size": list(size), "mime": "image/png"}

    if candidate:
        path = PureWindowsPath(metadata["hd_path"])
        require(path.is_absolute() and path.is_relative_to(workspace / "artifacts") and ".." not in path.parts
                and re.fullmatch(r"[A-Za-z0-9_-]{43}\.png", path.name) is not None
                and images[0].get("mimeType") == "image/webp",
                "Candidate WebP or private HD PNG path is invalid")
        require(hd_path.is_file(), "Missing independent candidate-positive-hd.png")
        with hd_path.open("rb") as stream:
            hd = stream.read(16 * 1024 * 1024 + 1)
        require(len(hd) <= 16 * 1024 * 1024, "Candidate HD PNG exceeded the expected byte limit")
        preview = base64.b64decode(images[0]["data"], validate=True)
        verify_png_provenance(metadata, target, hashlib.sha256(hd).hexdigest(),
                              hashlib.sha256(preview).hexdigest(), size)
        evidence = {"status": "marker-decoded", "sha256": verify_png_marker(hd, size),
                    "previewMime": "image/webp", "previewSha256": verify_webp_marker(preview, size),
                    "hdArtifact": hd_path.name}
        require(evidence == proof["png"], "Candidate images disagree with the original capture receipt")
        return {**evidence, "size": list(size), "hdPath": f"stealth/{hd_path.name}"}

    path = PureWindowsPath(metadata["hd_path"])
    require(path.is_absolute() and path.is_relative_to(workspace) and ".." not in path.parts
            and re.fullmatch(r"screenshot_[0-9a-f]{8}\.png", path.name) is not None
            and images[0].get("mimeType") == "image/webp" and metadata.get("mode") == "stealth",
            "Wheel screenshot did not carry a frozen WebP preview and its private HD PNG path")
    preview = base64.b64decode(images[0]["data"], validate=True)
    with Image.open(io.BytesIO(preview)) as image:
        require(image.format == "WEBP" and image.size == size, "Wheel preview bytes are not the original WebP")
        center = image.convert("RGB").getpixel((size[0] // 2, size[1] // 2))
        require(isinstance(center, tuple) and max(abs(a - b) for a, b in zip(center, MARKER)) <= 20,
                "Wheel WebP does not contain the observed debuggee marker")
    evidence = {"previewMime": "image/webp", "previewSha256": hashlib.sha256(preview).hexdigest()}
    if historical:
        require(not hd_path.exists(), "Historical HD PNG was not archived and cannot be substituted")
        return {**evidence, "status": "preview-only-historical-gap", "size": list(size)}

    require(hd_path.is_file(), "Missing independent reference-positive-hd.png")
    with hd_path.open("rb") as stream:
        hd = stream.read(16 * 1024 * 1024 + 1)
    require(len(hd) <= 16 * 1024 * 1024, "Wheel HD PNG exceeded the expected byte limit")
    with Image.open(io.BytesIO(hd)) as image:
        require(image.format == "PNG" and image.size == size, "Independent wheel HD artifact is not the captured PNG")
        rgb = image.convert("RGB")
        w, h = size
        histogram = dict((color, count) for count, color in (rgb.getcolors(w * h) or []))
        require(rgb.getpixel((w // 2, h // 2)) == MARKER and histogram.get(MARKER, 0) > w * h // 8
                and histogram.get(FRAME, 0) > w * h // 8, "Wheel HD PNG did not show the debuggee marker and frame")
    evidence.update(status="marker-decoded", sha256=hashlib.sha256(hd).hexdigest(), hdArtifact=hd_path.name)
    require(evidence == proof["png"], "Wheel preview or independently retained HD PNG disagrees with its capture receipt")
    return {**evidence, "size": list(size), "hdPath": f"stealth/{hd_path.name}"}


def prove_cell(directory, label, case, proof, historical, identity):
    candidate = label.startswith("candidate-")
    expected = [("start_debug", None), ("get_debug_state", {})]
    if case == "positive":
        expected += [("ui_hover", HOVER), ("ui_find_element", FIND), ("ui_take_screenshot", SCREENSHOT)]
        if candidate:
            expected += [("ui_bring_to_front", {}), ("ui_hover", HOVER), ("ui_bring_to_front", {}), ("ui_hover", HOVER)]
    if not historical:
        expected += [("stop_debug", {})]
    wire = f"{label}-wire.json"
    calls = wire_calls(directory / wire, expected)
    launch, state = calls[:2]
    start = launch[0]
    args = start.arguments
    env = args["env"]
    workspace = PureWindowsPath(env["NATIVE_STEALTH_FIXTURE_DIR"]).parent
    program = PureWindowsPath(args["program"])
    scratch = workspace.parent.parent
    require(args.get("stealth_mode") is True and args.get("stop_at_entry") is False
            and args.get("pre_build") is False and env.get("NATIVE_STEALTH_FIXTURE_ROLE") == "target"
            and env.get("RUNNER_ENVIRONMENT") == "github-hosted" and env.get("GITHUB_ACTIONS") == "true"
            and scratch.is_absolute() and ".." not in workspace.parts
            and scratch.name == f"ncd-037-lifecycle-windows-x64-{identity['runId']}-{identity['attempt']}"
            and PureWindowsPath(env["NATIVE_STEALTH_FIXTURE_DIR"]) == scratch / "installed-stealth-witness" / label / "target"
            and program == scratch / "work" / "wpf" / "ProviderAttachFixture.dll"
            and program.parent == PureWindowsPath(args["cwd"])
            and start.error is None and start.body.get("success") is True
            and PureWindowsPath(start.body["program"]) == program,
            "Raw start_debug did not launch the hosted target in stealth mode")

    fixtures = {role: fixture_log(directory / f"{label}-{role}-fixture.jsonl", role,
                                  not historical or role != "target") for role in ROLES}
    legacy_paths = tuple(identity[key] for key in ("sourceSha", "runId", "attempt", "jobId")) in LEGACY_CUSTODY
    lifetimes, peer_pid = check_custody(read_json(directory / f"{label}-custody.json"), fixtures,
                                       candidate, historical, workspace, program, legacy_paths=legacy_paths)
    foreground = f"{label}-foreground.json"
    rows = read_json(directory / foreground)
    require(rows and all(positive_int(row["monotonicNs"]) and positive_int(row["utcTicks"]) for row in rows)
            and all(a["monotonicNs"] <= b["monotonicNs"] and a["utcTicks"] <= b["utcTicks"] for a, b in zip(rows, rows[1:])),
            "Replayed or unordered independent foreground samples")

    def stage(name):
        row = event(rows, name)
        return rows.index(row)

    before, after, release, settled = map(stage, ("before-launch", "after-launch-reply",
                                                  "release-held-debuggee", "after-restore-window"))
    original = owned_window(rows[before]["window"])
    original_ready = event(fixtures["original"], "ready")
    foreign_ready = event(fixtures["foreign"], "ready")
    target_ready = event(fixtures["target"], "ready")
    target_released = event(fixtures["target"], "released")
    target_sample = next((row for row in rows[release:settled + 1]
                          if row["stable"] is True and in_foreground(target_released, row["window"])), None)
    if target_sample is None:
        raise ValueError("No independent foreground sample of the released target window")
    target = owned_window(target_sample["window"])
    require(before < after < release < settled and matches(rows[before], original) and matches(rows[after], original)
            and matches(rows[stage("original-ready")], original) and stage("original-ready") < before
            and rows[before]["monotonicNs"] <= launch[1] <= launch[2] <= rows[after]["monotonicNs"]
            and rows[release]["monotonicNs"] + POST_RELEASE_SECONDS * 1_000_000_000 <= state[1] <= state[2] <= rows[settled]["monotonicNs"]
            and fixture_window(original_ready, original) and fixture_window(target_released, target)
            and foreign_ready["visible"] is False and foreign_ready["hwnd"] == 0
            and target_ready["visible"] is False and target_ready["hwnd"] == 0
            and rows[before]["utcTicks"] - CLOCK_TICK <= target_ready["birthUtcTicks"] <= target_ready["utcTicks"]
            and target_ready["utcTicks"] <= rows[release]["utcTicks"] + CLOCK_TICK
            and rows[release]["utcTicks"] < target_released["utcTicks"] < rows[settled]["utcTicks"]
            and original["hwnd"] != target["hwnd"] and state[0].envelope.get("state") == "running"
            and state_pid(state[0]) == target["pid"],
            "Raw start/state and gated fixture lifetimes do not align with the witnessed foreground")
    ended = None if historical else event(fixtures["target"], "exit")
    if ended is not None:
        stop = calls[-1]
        require(stop[0].error is None and stop[0].envelope.get("state") == "idle"
                and stop[0].body.get("success") is True and ended["utcTicks"] > rows[settled]["utcTicks"]
                and ended["hwnd"] == target["hwnd"] and proof["targetExitCode"] == 0,
                "No actual successful terminal stop and natural exact target exit")
        require(proof["original"] == original and proof["target"] == target,
                "Case receipt replays a different original or debuggee window")

    controls = {}
    if case == "positive":
        require(matches(rows[release], original) and matches(rows[settled], original),
                "Original did not own the foreground around the timed restoration")
        reason, restore_foreground = "restored", target
    elif case == "foreign":
        acquired, preserved = map(stage, ("foreign-became-foreground", "foreign-before-target-release"))
        foreign = owned_window(rows[acquired]["window"])
        shown = event(fixtures["foreign"], "released")
        require(after < acquired < preserved < release and fixture_window(shown, foreign)
                and in_foreground(shown, foreign) and foreign["hwnd"] not in (original["hwnd"], target["hwnd"])
                and shown["utcTicks"] <= rows[acquired]["utcTicks"] + CLOCK_TICK,
                "Foreign foreground is not the independently released witness")
        require_quiet(rows[acquired:release + 1], 0, foreign)
        require(proof["foreign"] == foreign, "Foreign receipt does not name the observed lifetime")
        controls["foreign"] = foreign
        expected_windows = [original, foreign, target]
        reason, restore_foreground = "foreign_foreground", foreign
    else:
        staged = event(fixtures["original"], "replacement-staged")
        retired = event(fixtures["original"], "retired")
        replacement = owned_window(proof["replacement"])
        stage_index = stage("replacement-staged-without-activation")
        require(after < stage_index < release and matches(rows[stage_index], original)
                and matches(rows[release], original) and in_foreground(staged, original)
                and fixture_window(staged, replacement) and fixture_window(retired, replacement)
                and replacement["hwnd"] not in (original["hwnd"], target["hwnd"])
                and retired["retiredHwnd"] == original["hwnd"] and in_foreground(retired, target)
                and staged["utcTicks"] <= rows[stage_index]["utcTicks"] + CLOCK_TICK
                and rows[release]["utcTicks"] < retired["utcTicks"] < rows[settled]["utcTicks"] and retired == proof["retirement"] and ended is not None
                and not any(row["stage"] == "activated" and row["hwnd"] == replacement["hwnd"]
                            and row["utcTicks"] < ended["utcTicks"] for row in fixtures["original"]),
                "Retired original HWND or nonactivated same-birth replacement was not independently proved")
        controls.update(replacement=replacement, retiredFixtureSequence=retired["sequence"])
        expected_windows = [original, target]
        reason, restore_foreground = "destination_changed", target

    launch_rows = rows[:settled + 1]
    path = (require_settled_restore(launch_rows, before, original, target, target_released["utcTicks"])
            if case == "positive" else require_path(launch_rows, before, expected_windows))
    first_target = rows.index(path[1 if case != "foreign" else 2])
    require(first_target > release, "Target took foreground before its gated release")
    if case != "positive":
        require(all(matches(row, target) for row in rows[first_target:settled + 1]),
                "Original, foreign or replacement foreground returned after target acquisition")
        for role in ROLES:
            observed = event(fixtures[role], "sample")
            require(ended is not None and in_foreground(observed, target)
                    and rows[settled]["utcTicks"] <= observed["utcTicks"] < ended["utcTicks"],
                    "Independent fixture did not confirm the settled negative control")
        receipt_path = [path[0], path[-1], rows[settled]]
    else:
        receipt_path = path[:3]
    require(historical or proof["path"] == receipt_path, "Case receipt does not match the independent foreground chronology")

    stderr = directory / f"{label}-peer.stderr"
    session = None
    if candidate:
        trace = trace_rows(stderr)
        require(len(trace) == 1 and trace[0] == proof["restore"], "Duplicate, absent or replayed native restore trace")
        restore = trace[0]
        require_restore(restore, start.request["id"], reason, original, restore_foreground, target)
        session = restore["sessionId"]
        controls["restore"] = {key: restore[key] for key in ("reason", "dispatches", "sessionId")}
    else:
        log = wheel_restore_rows(stderr)
        if case == "positive":
            valid = bool(log) and (str(original["hwnd"]), "True", None) in log and all(
                hwnd == str(original["hwnd"]) and moved is None for hwnd, _, moved in log)
        elif case == "foreign":
            valid = log == [(None, None, str(restore_foreground["pid"]))]
        else:
            valid = bool(log) and all(row == (str(original["hwnd"]), "False", None) for row in log)
        require(valid and (historical or (proof["restore"] is None and [list(row) for row in log] == proof["wheelRestoreLog"])),
                "Wheel restore log does not corroborate the independently witnessed outcome")
        controls["wheelRestoreLog"] = log

    anchors = {"launchRequest": launch, "stateRequest": state}
    if case == "positive":
        hover, find, screenshot = calls[2:5]
        anchors.update(hoverRequest=hover, pngRequest=screenshot)
        require(hover_refusal(hover[0]) and find[0].error is None and find[0].body.get("found") is True
                and find[0].body.get("automationId") == FIND["automation_id"],
                "Stealth hover refusal or pinned screenshot target did not appear on the wire")

        def bracket(before_stage, after_stage, first, last):
            left, right = map(stage, (before_stage, after_stage))
            require(settled < left < right and rows[left]["monotonicNs"] <= first[1] <= last[2] <= rows[right]["monotonicNs"],
                    "Independent foreground bracket does not enclose the raw request")
            return left, right

        _, hover_end = bracket("before-stealth-hover", "after-stealth-hover", hover, hover)
        png_start, png_end = bracket("before-png", "after-png", find, screenshot)
        require(hover_end < png_start, "Stealth hover did not finish before PNG capture")
        png_bracket = [rows[png_start], rows[png_end]]
        require(historical or png_bracket == proof["pngBracket"], "PNG receipt replays a different foreground bracket")
        custody_id = tuple(identity[key] for key in ("sourceSha", "runId", "attempt", "jobId"))
        controls["png"] = screenshot_proof(screenshot, proof, target, candidate, workspace,
                                           directory / f"{label}-hd.png", historical,
                                           custody_id in LEGACY_CUSTODY)
        if candidate:
            denial, retained, activation, later = calls[5:9]
            guard_start, guard_end = bracket("before-guarded-denial", "after-guarded-denial", denial, retained)
            activation_start, activation_end = bracket("before-explicit-activation", "after-explicit-activation",
                                                     activation, activation)
            require(png_end < guard_start < guard_end < activation_start,
                    "PNG capture and guarded denial must finish before explicit activation")
            require_quiet(rows[settled:activation_start + 1], 0, original)
            anchors.update(denialRequest=denial, retainedStealthRequest=retained,
                           activationRequest=activation, postStealthHoverRequest=later)
            check_activation(denial, target, original, activated=False)
            check_activation(activation, target, target, activated=True)
            post_hover = later[0]
            ordinary_refusal = (post_hover.error is None and post_hover.body.get("status") == "BLOCKED"
                                and post_hover.body.get("pointerMutationState") == "not_started"
                                and "selector did not resolve" in post_hover.body.get("reason", ""))
            legacy_refusal = custody_id in LEGACY_CUSTODY and "not supported" in (post_hover.error or "").lower()
            require(hover_refusal(retained[0]) and (ordinary_refusal or legacy_refusal),
                    "Raw hover outcomes do not distinguish denied and successful activation")
            require(matches(rows[activation_end], target)
                    and [rows[activation_start], rows[activation_end]] == proof["activationBracket"],
                    "Explicit activation did not independently move foreground to the same target")
            guard = [row for row in fixtures["original"] if row["stage"] == "sample" and row["guard"]
                     and row["guard"]["state"] in ("locked", "released")][:3]
            require([row["guard"]["state"] for row in guard] == ["locked", "locked", "released"]
                    and all(in_foreground(row, original) for row in guard)
                    and positive_int(guard[0]["guard"]["keyboardHwnd"])
                    and guard[0]["guard"]["keyboardHwnd"] == guard[1]["guard"]["keyboardHwnd"]
                    and rows[png_end]["utcTicks"] - CLOCK_TICK <= guard[0]["utcTicks"] <= rows[guard_start]["utcTicks"] + CLOCK_TICK
                    and rows[guard_start]["utcTicks"] - CLOCK_TICK <= guard[1]["utcTicks"] <= rows[guard_end]["utcTicks"] + CLOCK_TICK
                    and rows[guard_end]["utcTicks"] - CLOCK_TICK <= guard[2]["utcTicks"] <= rows[activation_start]["utcTicks"] + CLOCK_TICK,
                    "Independent original foreground lock did not span the denied activation")
            controls["guardFixtureSequences"] = [row["sequence"] for row in guard]
        else:
            require_quiet(rows[settled:png_end + 1], 0, original)
    if ended is not None:
        anchors["stopRequest"] = calls[-1]
        def wire_utc(stamp):
            observed = rows[settled]
            return observed["utcTicks"] + (stamp - observed["monotonicNs"]) // 100

        require(wire_utc(calls[-2][2]) - CLOCK_TICK <= ended["utcTicks"]
                <= wire_utc(calls[-1][1]) + CLOCK_TICK,
                "Owned target exit did not occur after the live tools and before terminal stop")
        require(all(proof[key] == exchange[0].request["id"] for key, exchange in anchors.items()),
                "Case receipt request IDs disagree with the actual wire exchanges")
    locators = {key: exchange[0].request["id"] for key, exchange in anchors.items()}
    summary = {"wire": f"stealth/{wire}", "foreground": f"stealth/{foreground}",
               "custody": f"stealth/{label}-custody.json", "stderr": f"stealth/{stderr.name}",
               "fixtures": {role: f"stealth/{label}-{role}-fixture.jsonl" for role in ROLES},
               "peerPid": peer_pid, "peerBirthUnixSeconds": lifetimes[-1][1],
               "original": original, "target": target, "requests": locators,
               "path": [{key: row[key] for key in ("window", "monotonicNs")} for row in path],
               "settledNs": rows[settled]["monotonicNs"], **controls}
    return {"wire": summary["wire"], "start": start.request}, summary, lifetimes, session


def prove_stealth(output, identity):
    directory = output / "stealth"
    captured = checked_identity(directory, identity)
    results = read_json(directory / "results.json")
    labels = {f"{side}-{case}" for side in ("candidate", "reference") for case in CASES}
    historical = tuple(captured[key] for key in ("sourceSha", "runId", "attempt", "jobId")) == HISTORICAL
    missing = historical and results["failures"] == {"reference-positive": OLD_FAILURE}
    require(results["status"] == ("UNQUALIFIED" if missing else "OBSERVED")
            and results["failures"] == ({"reference-positive": OLD_FAILURE} if missing else {})
            and set(results["cases"]) == labels - ({"reference-positive"} if missing else set()),
            "Stealth inventory did not contain the six required installed case results")
    if missing:
        require(read_json(directory / "reference-positive-failure.json") == {"error": OLD_FAILURE}
                and not (directory / "reference-positive-proof.json").exists(),
                "Historical wheel failure disagrees with the retained case inventory")
    request, reference, actual = {}, {}, {}
    owned, sessions = set(), set()
    for case in CASES:
        request[case] = {}
        for side, destination in (("reference", reference), ("candidate", actual)):
            label = f"{side}-{case}"
            partial = missing and label == "reference-positive"
            proof = None if partial else read_json(directory / f"{label}-proof.json")
            require(partial or proof == results["cases"][label], "Case receipt differs from the runner inventory")
            sent, observed, lifetimes, session = prove_cell(directory, label, case, proof, partial, captured)
            require(owned.isdisjoint(lifetimes) and (session is None or session not in sessions),
                    "An installed stealth case reused a previous process lifetime or session")
            owned.update(lifetimes)
            if session is not None:
                sessions.add(session)
            request[case][side] = sent
            destination[case] = observed
    gaps = ["Historical wheel positive: actual WebP and same-window restoration verified. "
            "reference-positive-hd.png, natural target exit and terminal stop_debug were not captured."] if missing else []
    return {"request": request, "reference": reference, "actual": actual, "gaps": gaps}
