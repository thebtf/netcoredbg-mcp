"""Capture and replay the NCD-033 text and clipboard cases on NCD-006's prepared pair."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import subprocess
from pathlib import Path, PureWindowsPath
from zipfile import ZipFile

from .installed_python_reference import DIGEST, RELEASE
from .installed_reference_consumer import PROTOCOL
from .native_provider_clipboard import observation as observe_clipboard
from .native_provider_clipboard import require_host_admission
from .native_provider_fields import FIELD, MAINTAINED, MODE, checked_staging_parent, provider_schemas, run_cell, staged_provider_adapter
from .native_provider_qualification import calls, clipboard, load, result_body, text
from .native_provider_reads import compare_cell
from .native_provider_reads import observation as observe_text
from .native_replacement_verify import frozen, require, save, sha256
from .native_ui_qualification_pair import CARD, PLATFORM, attachment_identity, staged_file
from .native_window_discovery_runner import exited_cleanly, installed_entry, private_environment
from .provider_attach_consumer import provider_transition

TOOLS = ("ui_text", "ui_clipboard_read", "ui_clipboard_write")
LIFECYCLES = ("launch", "attach")
STAGES = {"writes": ("maintained", ("primary",)),
          "reads": ("published", ("primary", "fallback")),
          "clipboard": ("published", ("primary", "fallback"))}
RAW = "text-clipboard"


def admitted_clipboard(admission, stamp):
    session = admission.get("sessionId")
    require(type(session) is int and session > 0 and all(
        admission.get(key) == stamp[value] for key, value in (
            ("card", "card"), ("sourceSha", "sourceSha"), ("runId", "runId"),
            ("runAttempt", "attempt"), ("jobId", "jobId"), ("runnerImage", "runnerImage"),
        )
    ), "clipboard admission belongs to another qualification")
    require_host_admission(admission, {
        "GITHUB_JOB": "parity", "GITHUB_SHA": stamp["sourceSha"],
        "GITHUB_RUN_ID": str(stamp["runId"]), "GITHUB_RUN_ATTEMPT": str(stamp["attempt"]),
        "PROVIDER_CLIPBOARD_SESSION": str(session), "PROVIDER_CLIPBOARD_STATION": "WinSta0",
    })
    return session


def _label(stage, side, profile, lifecycle):
    return f"{side}-{lifecycle}" if stage == "writes" else f"{side}-{profile}-{lifecycle}"


def _checked_file(scratch, record, field):
    path = staged_file(Path(record[field]), scratch, field)
    require(sha256(path) == record[f"{field}Sha256"], f"staged {field} changed")
    return path


def _bind_maintained_modules(wheel, entry):
    checkout = Path(__file__).resolve().parents[1]
    site = entry.parent.parent / "Lib" / "site-packages"
    hashes = {}
    with ZipFile(wheel) as package:
        for module in ("netcoredbg_mcp/tools/ui_evidence.py", "netcoredbg_mcp/ui/provider_text.py"):
            committed = subprocess.check_output(["git", "show", f"{MAINTAINED}:src/{module}"], cwd=checkout)
            installed = site / module
            # Git archive can apply EOL conversion while preserving the pinned module.
            packed = package.read(module)
            require(packed.replace(b"\r\n", b"\n") == committed and installed.read_bytes() == packed,
                    f"wrong pinned maintained module: {module}")
            hashes[module] = sha256(installed)
    return hashes


def capture_prepared_text_clipboard(prepared, debugger: Path, output: Path, *, maintained, clipboard_admission: Path):
    """Return only replayed tool groups; never install, rebuild, or issue a receipt.

    `maintained` describes the separate pre-staged NCD-033 write reference. All other
    tools and read-only text actions use the frozen wheel already in `prepared`.
    """
    stamp = {key: prepared.boundary[key] for key in (
        "card", "platform", "sourceSha", "runId", "attempt", "jobId", "runnerImage",
    )}
    require((stamp["card"], stamp["platform"]) == (CARD, PLATFORM), "wrong text and clipboard qualification")
    scratch = prepared.scratch
    output = output.resolve()
    require(output != scratch and output.is_relative_to(scratch), "provider evidence outside run scratch")
    admission_path = staged_file(clipboard_admission, scratch, "clipboard admission")
    require(admission_path == scratch / "clipboard-host-admission.json", "wrong admission locator")
    admission = load(admission_path)
    admitted_clipboard(admission, stamp)
    require(os.environ.get("PARITY_CARD") == CARD and os.environ.get("PARITY_MODE") == "qualification"
            and os.environ.get("GITHUB_JOB") == "parity" and os.environ.get("GITHUB_SHA") == stamp["sourceSha"]
            and os.environ.get("GITHUB_RUN_ID") == str(stamp["runId"])
            and os.environ.get("GITHUB_RUN_ATTEMPT") == str(stamp["attempt"])
            and os.environ.get("PARITY_JOB_ID") == str(stamp["jobId"]), "wrong live provider qualification")

    profiles = {"primary": prepared.primary, "fallback": prepared.fallback}
    members = prepared.identity["members"]
    require(prepared.primary.bridge is not None and prepared.fallback.bridge is None
            and prepared.fallback.parked is not None, "wrong prepared provider profiles")
    for name, profile in profiles.items():
        actual = attachment_identity(profile.root, members, parked_bridge=profile.parked)
        require(Path(actual["host"]) == profile.host and actual["bridge"] == (str(profile.bridge) if profile.bridge else None),
                f"prepared {name} provider entry changed")
    require(sha256(prepared.package) == prepared.identity["packageSha256"], "prepared ZIP changed")
    fixture_record = prepared.fixtures["provider"]
    fixture = _checked_file(scratch, fixture_record, "dll")
    receiver = _checked_file(scratch, fixture_record, "exe")
    require(receiver == fixture.with_suffix(".exe"), "wrong staged provider fixture apphost")
    runtime = staged_file(prepared.fixture_runtime, scratch, "fixture runtime")
    require(sha256(runtime) == prepared.record["fixtureRuntime"]["sha256"], "prepared fixture runtime changed")
    debugger = staged_file(debugger, scratch, "stock debugger")
    entry = _checked_file(scratch, prepared.wheel, "entry")
    wheel = staged_file(Path(prepared.wheel["path"]), scratch, "frozen wheel")
    require(sha256(wheel) == prepared.wheel["sha256"] == DIGEST, "wrong published wheel")
    bridge = staged_file(Path(prepared.reference_bridge["path"]), scratch, "published bridge")
    require(sha256(bridge) == prepared.reference_bridge["sha256"], "prepared published bridge changed")
    write_entry, write_bridge, write_wheel = (_checked_file(scratch, maintained, field) for field in ("entry", "bridge", "wheel"))
    require(maintained["sourceSha"] == MAINTAINED and maintained["wheelSha256"] != DIGEST
            and write_entry != entry and write_bridge != bridge and write_wheel != wheel
            and maintained["bridgeSha256"] not in (members["bridge/FlaUIBridge.exe"], prepared.reference_bridge["sha256"]),
            "wrong maintained provider write reference")

    raw = output / RAW
    raw.mkdir(parents=True)
    root = prepared.work / RAW
    root.mkdir()
    save(raw / "host-admission.json", admission)
    identity = {**stamp, "packageSha256": prepared.identity["packageSha256"],
                "members": members, "fixture": fixture_record,
                "runtime": prepared.record["fixtureRuntime"], "debugger": str(debugger),
                "debuggerSha256": sha256(debugger), "work": str(root),
                "profiles": {name: {"entry": str(profile.host), "bridge": str(profile.bridge) if profile.bridge else None}
                             for name, profile in profiles.items()},
                "published": {"entry": str(entry), "entrySha256": prepared.wheel["entrySha256"],
                              "bridge": str(bridge), "bridgeSha256": prepared.reference_bridge["sha256"],
                              "wheelSha256": DIGEST, "sourceSha": RELEASE},
                "maintained": {key: maintained[key] for key in ("entry", "entrySha256", "bridge", "bridgeSha256", "wheel", "wheelSha256", "sourceSha")}}
    identity["maintained"]["installedModuleDigests"] = _bind_maintained_modules(write_wheel, write_entry)
    save(raw / "identity.json", identity)

    for stage, (reference, routes) in STAGES.items():
        stage_output = raw / stage
        stage_output.mkdir()
        for profile in routes:
            native = profiles[profile]
            fallback = profile == "fallback"
            ref = identity[reference]
            sides = (("native", native.host, native.bridge),
                     (reference, Path(ref["entry"]), None if fallback else Path(ref["bridge"])))
            for lifecycle in LIFECYCLES:
                for side, peer, helper in sides:
                    key = _label(stage, side, profile, lifecycle)
                    work = root / stage / key
                    work.mkdir(parents=True)
                    env = private_environment(work, peer, debugger, helper if side != "native" else None, runtime)
                    if side == "native":
                        require(not shutil.which("python", path=env["PATH"]), "native PATH resolves Python")
                        command, env = installed_entry(peer, env, fixture, helper, stage_output / f"{key}-setup.json")
                    else:
                        command = [str(peer), "--project", str(fixture.parent)]
                    driver = None
                    if stage == "reads":
                        driver = observe_text(fallback, published=side == "published", qualification=True)
                    elif stage == "clipboard":
                        driver = observe_clipboard(fallback, stamp=stamp)
                    prefix = side if stage == "writes" else f"{side}-{profile}"
                    asyncio.run(run_cell(prefix, lifecycle, command, env, debugger, helper, fixture, work,
                                         stage_output, read_fields=driver, clipboard=stage == "clipboard",
                                         integrated=True, clipboard_admission=admission))
    return replay_prepared_text_clipboard(output, identity)


def _replay_transport(rows, key, *, clipboard_stage):
    require(not any("failure" in row for row in rows), f"failed provider cell: {key}")
    observed = [(index, row) for index, row in enumerate(rows) if row.get("method") == "tools/call"]
    identifiers = [row.get("requestId") for _, row in observed]
    require(identifiers and all(type(ident) is int and ident > 0 for ident in identifiers)
            and identifiers == sorted(set(identifiers)), f"missing or repeated MCP request ID: {key}")
    for index, request in observed:
        if clipboard_stage and request["name"] in ("get_debug_state", "continue_execution"):
            continue
        require(index + 1 < len(rows) and rows[index + 1].get("requestId") == request["requestId"]
                and rows[index + 1].get("name") == request["name"] and "method" not in rows[index + 1],
                f"uncorrelated original MCP reply: {key}/{request['name']}")
    return {row["requestId"]: index for index, row in observed}


def _replay_receiver(rows, facts, events, key, stage, lifecycle, stamp, session):
    (index, start), = calls(rows, "start_debug" if lifecycle == "launch" else "attach_debug")
    (stop, stop_request), = calls(rows, "stop_debug")
    (owner_index, owner), = ((i, row["ownedReceiver"]) for i, row in enumerate(rows) if "ownedReceiver" in row)
    require(index + 1 < owner_index < stop and owner == facts["receiver"] and stop_request["arguments"] == {},
            f"missing owned provider lifecycle: {key}")
    first = owner["sample"]
    pid = first["pid"]
    require(type(pid) is int and pid > 0 and str(first["hwnd"]).isdecimal() and int(first["hwnd"]) > 0
            and str(first["processStartTicks"]).isdecimal() and int(first["processStartTicks"]) > 0
            and first["exiting"] is False and (first["target"], first["sibling"]) == ("initial target", "initial sibling"),
            f"invalid original receiver: {key}")
    fixture = PureWindowsPath(stamp["fixture"]["dll"])
    if lifecycle == "launch":
        args = start["arguments"]
        env = args["env"]
        expected_oracle = PureWindowsPath(stamp["work"]) / stage / key / key
        require(PureWindowsPath(args["program"]) == fixture and PureWindowsPath(args["cwd"]) == fixture.parent
                and args["pre_build"] is False and args["stop_at_entry"] is False
                and PureWindowsPath(env["PROVIDER_ATTACH_ORACLE_DIR"]) == expected_oracle
                and env["PROVIDER_TEXT_FIELD_PROOF"] == {"writes": "1", "reads": "read", "clipboard": "clipboard"}[stage],
                f"launch did not use the staged provider fixture: {key}")
        if stage == "clipboard":
            require(env["GITHUB_RUN_ID"] == str(stamp["runId"]) and env["GITHUB_RUN_ATTEMPT"] == str(stamp["attempt"])
                    and env["PROVIDER_CLIPBOARD_SESSION"] == str(session) and env["PROVIDER_CLIPBOARD_STATION"] == "WinSta0",
                    f"clipboard fixture did not receive its admitted identity: {key}")
    else:
        require(start["arguments"] == {"process_id": pid}, f"attached to a different receiver: {key}")
    if stage == "clipboard":
        require(owner.get("session") == session, f"clipboard receiver was not admitted: {key}")
        previous = first
        for witness in rows[owner_index + 1:stop]:
            if "clipboard_witness" not in witness:
                continue
            sample = witness["receiver"]
            require((sample["pid"], sample["processStartTicks"], sample["sequence"], sample["clipboard"])
                    == (witness["pid"], witness["birth"], witness["sequence"], witness["clipboard_witness"])
                    and sample["exiting"] is False, f"clipboard receiver journal differs: {key}")
            provider_transition(previous, sample, first["target"])
            previous = sample
    else:
        body = result_body(rows[index + 1])
        require(body.get("data", {}).get("success") is True and "error" not in body,
                f"debugger did not acknowledge owned receiver: {key}")
        if lifecycle == "attach":
            require(body["data"].get("processId") == pid, f"attach ack named another receiver: {key}")
        provider_transition(first, next(iter(events.values()))["before"]["before"], first["target"])
    return owner, owner_index, stop


def _replay_cleanup(group, key, lifecycle, side, profile, stamp, owner, processes, replacement):
    outcome = load(group / f"{key}-exit.json")
    peer = outcome["peer"]
    require(exited_cleanly(peer) and "retirementFailure" not in peer and "journeyFailure" not in peer,
            f"unconfirmed MCP EOF cleanup: {key}")
    selected = stamp["profiles"][profile] if side == "native" else stamp[side]
    entry = PureWindowsPath(selected["entry"])
    bridge = None if profile == "fallback" else PureWindowsPath(selected["bridge"])
    inventory = processes["observed"]
    require(len([row for row in inventory if row["pid"] == peer["pid"] and PureWindowsPath(row["image"]) == entry]) == 1,
            f"wrong installed peer: {key}")
    debugger = PureWindowsPath(stamp["debugger"])
    if side == "native" and lifecycle == "attach":
        recorded = checked_staging_parent(processes.get("stagingParent"))
        adapters = [row for row in inventory if staged_provider_adapter(row["image"], debugger, recorded)]
        require(len(adapters) == 1 and type(adapters[0].get("pid")) is int and adapters[0]["pid"] > 0
                and type(birth := adapters[0].get("birth")) in (int, float) and math.isfinite(birth) and birth > 0
                and adapters[0].get("sha256") == stamp["debuggerSha256"], f"wrong staged stock adapter: {key}")
        adapter = adapters[0]
        ended = [wait for wait in processes["waits"]
                 if all(wait.get(field) == adapter[field] for field in ("pid", "birth", "image", "sha256"))]
        require(len(ended) == 1 and ended[0]["state"] in {"exited", "gone", "pid_reused"}
                and outcome.get("attachedAdapter") == {**adapter, "stageRemoved": True}
                and outcome["attachedAdapter"]["stageRemoved"] is True, f"passive adapter retirement unconfirmed: {key}")
    else:
        require(any(PureWindowsPath(row["image"]) == debugger for row in inventory), f"wrong stock adapter: {key}")
    helpers = {PureWindowsPath(row["image"]) for row in inventory if PureWindowsPath(row["image"]).name.lower() == "flauibridge.exe"}
    require(helpers == ({bridge} if bridge is not None else set()), f"wrong provider bridge profile: {key}")
    pid = owner["sample"]["pid"]
    image = PureWindowsPath(owner["image"])
    fixture = PureWindowsPath(stamp["fixture"]["exe"])
    if lifecycle == "launch":
        require(outcome["attached"] is None and image in (fixture, PureWindowsPath(stamp["runtime"]["path"])),
                f"launch receiver not owned by installed peer: {key}")
        incarnations = [("launch", owner["sample"])]
        if replacement is not None:
            incarnations.append(("restart", replacement))
        for label, sample in incarnations:
            ticks = int(sample["processStartTicks"]) - 621355968000000000
            matches = [row for row in inventory if row["pid"] == sample["pid"]
                       and PureWindowsPath(row["image"]) == image
                       and type(birth := row.get("birth")) in (int, float) and math.isfinite(birth) and birth > 0
                       and abs(round(birth * 10_000_000) - ticks) <= math.ceil(2 * math.ulp(birth) * 10_000_000)]
            require(len(matches) == 1, f"{label} receiver not owned by installed peer: {key}")
    else:
        require(image == fixture and outcome["attached"] == {"pid": pid, "exitCode": 0}
                and not any(row["pid"] == pid for row in inventory), f"external receiver did not exit cleanly after EOF: {key}")


def _require_passive_detach(tail, stage, key, lifetime):
    message = f"missing original passive detach and EOF witness: {key}"
    if stage == "writes":
        require(len(tail) == 4, message)
        request, reply, *tail = tail
        require(request.get("method") == "tools/call" and request.get("name") == "ui_text"
                and request.get("arguments") == {**FIELD, **MODE, "text": "after stop"}
                and reply.get("name") == "ui_text" and reply.get("requestId") == request.get("requestId"), message)
    require(tail == [{"retiredReceiver": lifetime["retired"]}, {"postCloseReceiver": lifetime["closed"]}], message)


def _replay_cell(raw, stage, key, lifecycle, side, profile, stamp, session):
    group = raw / stage
    rows = [json.loads(line) for line in (group / f"{key}.jsonl").read_text(encoding="utf-8").splitlines()]
    offsets = _replay_transport(rows, key, clipboard_stage=stage == "clipboard")
    wanted = provider_schemas(side, stage == "clipboard")
    require(rows[0].get("initialize", {}).get("protocolVersion") == PROTOCOL
            and len(rows[1].get("schemas", [])) == len(wanted) and dict(rows[1]["schemas"]) == wanted,
            f"missing original advertised provider schemas: {key}")
    facts = load(group / f"{key}-fields.json")
    if stage == "clipboard":
        events, lifetime = clipboard(group, key, rows, facts, stamp["runId"], stamp["attempt"], session)
    else:
        events, lifetime = text(group, key, rows, facts)
    owner, first, stop = _replay_receiver(rows, facts, events, key, stage, lifecycle, stamp, session)
    restart = events.get("restart")
    _replay_cleanup(group, key, lifecycle, side, profile, stamp, owner, lifetime["processes"],
                    restart["after"]["after"] if restart is not None else None)
    if lifecycle == "attach":
        _require_passive_detach(rows[stop + 2:], stage, key, lifetime)
    else:
        tail = rows[-1].get("exitedReceiver")
        last = lifetime["clipboardFinal"] if stage == "clipboard" else next(reversed(events.values()))["after"]
        pid, birth = (last["pid"], last["birth"]) if stage == "clipboard" else (
            last["after"]["pid"], last["after"]["processStartTicks"])
        require(tail == {"pid": pid, "birth": birth}, f"missing launched receiver exit: {key}")
    locators = {}
    for case, event in events.items():
        ident = event["request"]["requestId"]
        index = offsets[ident]
        require(first < index - 1 and index + 2 < stop, f"effect outside owned lifetime: {key}/{case}")
        locators[case] = {
            "wire": f"{RAW}/{stage}/{key}.jsonl", "requestId": ident, "requestLine": index + 1,
            "responseLine": index + 2, "beforeLine": index, "afterLine": index + 3,
            "processes": f"{RAW}/{stage}/{key}-processes.json", "exit": f"{RAW}/{stage}/{key}-exit.json",
        }
    return events, locators


def _anchors(pairs):
    groups = {}
    catalog = frozen("catalog")["catalog"]["tools"]
    for tool in TOOLS:
        group = groups[tool] = []
        for field in (None, *catalog[tool]["inputSchema"]["properties"]):
            request, reference, actual = {}, {}, {}
            for cell, (ref, native) in pairs.items():
                chosen = [label for label, event in native[0].items() if event["request"]["name"] == tool
                          and (field is None or field in event["request"]["arguments"])]
                if chosen:
                    request[cell] = {label: native[0][label]["request"]["arguments"] for label in chosen}
                    reference[cell] = {label: ref[1][label] for label in chosen}
                    actual[cell] = {label: native[1][label] for label in chosen}
            ident = f"tool:{tool}" + (f"/{field}" if field is not None else "")
            require(request, f"no paired original argument for {ident}")
            row = {"id": ident, "request": request, "reference": reference, "actual": actual,
                   "observed": "Installed MCP request and reply bracketed by the owned receiver and clean exit",
                   "status": "PRODUCT_WORKS"}
            if any(cell.startswith("writes/") for cell in reference):
                row["maintainedDifference"] = {"sourceSha": MAINTAINED, "scope": "ui_text/set_text only",
                    "effect": "explicit provider replacement, without the released keyboard typing route"}
            group.append(row)
    return groups


def replay_prepared_text_clipboard(output: Path, identity: dict) -> dict:
    """Reconstruct only frozen anchors from original replies, witnesses and process exits."""
    raw = output / RAW
    require(load(raw / "identity.json") == identity and (identity["card"], identity["platform"]) == (CARD, PLATFORM),
            "mixed provider capture identity")
    require(identity["published"]["wheelSha256"] == DIGEST and identity["published"]["sourceSha"] == RELEASE
            and identity["maintained"]["sourceSha"] == MAINTAINED, "wrong provider reference identity")
    session = admitted_clipboard(load(raw / "host-admission.json"), identity)
    pairs = {}
    for stage, (reference, profiles) in STAGES.items():
        for profile in profiles:
            for lifecycle in LIFECYCLES:
                results = [_replay_cell(raw, stage, _label(stage, side, profile, lifecycle), lifecycle, side,
                                        profile, identity, session) for side in (reference, "native")]
                ref, native = results
                for label in native[0]:
                    require(label in ref[0] and ref[0][label]["request"]["arguments"] == native[0][label]["request"]["arguments"],
                            f"unmatched provider arguments: {stage}/{profile}/{label}")
                if stage == "reads":
                    compare_cell(f"{profile}-{lifecycle}", {side: {label: event["data"] for label, event in result[0].items()}
                                 for side, result in zip((reference, "native"), results)})
                pairs[f"{stage}/{profile}-{lifecycle}"] = (ref, native)
    return _anchors(pairs)
