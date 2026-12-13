"""Qualify source, build and live edit profiles with one exact installed package per OS."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlsplit

from .installed_python_reference import DIGEST
from .installed_reference_consumer import PROTOCOL
from .native_inspection_wire_replay import bind_calls, tool_body
from .native_install_runner import admit, archive_member, prepare, sha256
from .native_live_edit_runner import capture as capture_live_edit
from .native_live_edit_runner import require_progress
from .native_replacement_verify import frozen, load, require, save
from .native_source_roots_runner import SYMBOL, expect_rows, locations, observe_project_profile, verify_build_failure

CARD = "NCD-041"
SIDES = ("candidate", "reference")
SOURCE_TOOLS = ("find_code_symbol", "find_code_references", "search_source", "get_source_context")
ALL_TOOLS = (*SOURCE_TOOLS, "get_build_diagnostics", "apply_code_change")


async def capture(platform):
    root, inputs = prepare(platform, fixture=None)
    await capture_phases(root, inputs, root / "evidence")


async def capture_phases(root, inputs, evidence):
    platform = inputs["platform"]
    for key, profile in (("source", "qualification"), ("build", "diagnostics"), ("enc", None)):
        scratch = root / key
        output = evidence / key
        scratch.mkdir()
        output.mkdir()
        if profile is not None:
            await observe_project_profile(platform, scratch, inputs, output, profile=profile)
        else:
            await capture_live_edit(platform, prepared=(scratch, inputs, output))


def require_cleanup(record, *, target):
    cleanup = record["cleanup"]
    require(
        record.get("failure") is None
        and record["exit"] == 0
        and not record["forced"]
        and record.get("eof", record.get("naturalEof")) is True
        and cleanup["complete"] is True
        and cleanup["windowComplete"] is True
        and not cleanup["remaining"]
        and not cleanup["unidentifiedPids"],
        "Incomplete owned teardown",
    )
    actual = [[row["pid"], row["birth"]] for row in cleanup["observed"] if row["target"]]
    require(
        actual == ([target] if target is not None else []), "Unexpected original target identity"
    )
    return cleanup


def step(request, response, **extra):
    return {"request": request, "response": response, **extra}


def source_calls(frames):
    entries = [(raw["direction"], json.loads(raw["text"])) for raw in frames]
    require(len(entries) >= 3, "Missing initial ordinary MCP exchange")
    init, accepted, notified = entries[:3]
    require(
        init[0] == notified[0] == "sent"
        and accepted[0] == "received"
        and init[1]["method"] == "initialize"
        and init[1]["id"] == accepted[1]["id"]
        and accepted[1]["result"]["protocolVersion"] == PROTOCOL
        and notified[1]["method"] == "notifications/initialized",
        "Missing released ordinary MCP negotiation",
    )
    calls = []
    for outgoing, callback, offered, returned in zip(*(iter(entries[3:]),) * 4, strict=True):
        request, roots, grants, response = (
            record[1] for record in (outgoing, callback, offered, returned)
        )
        require(
            (outgoing[0], callback[0], offered[0], returned[0])
            == ("sent", "received", "sent", "received")
            and request["id"] == response["id"]
            and request["method"] == "tools/call"
            and roots["method"] == "roots/list"
            and roots["id"] == grants["id"]
            and len(grants["result"]["roots"]) == 1,
            "A query lost its own client root or wire result",
        )
        calls.append(step(request, response, rootsRequest=roots, rootsReply=grants))
    require(bool(calls), "Missing actual root-bound calls")
    return calls


def labelled(path, record):
    return {
        key: step(value.request, value.response)
        for key, value in bind_calls(load(path / "frames.json"), record["calls"]).items()
    }


def tool_name(call):
    return call["request"]["params"]["name"]


def arguments(call):
    return call["request"]["params"]["arguments"]


def verify_symbol_rows(calls, fixtures, platform):
    windows = platform == "windows-x64"
    path_type = PureWindowsPath if windows else PurePosixPath
    declarations = {path_type(root): locations(files) for root, files in fixtures.items()}
    require(len(declarations) == 2 and all(len(rows) == 2 for rows in declarations.values()),
            "Missing original source declaration fixtures")
    observed = set()
    for call in calls:
        if tool_name(call) != "find_code_symbol":
            continue
        (grant,) = call["rootsReply"]["result"]["roots"]
        uri = urlsplit(grant["uri"])
        require(uri.scheme == "file" and not (uri.netloc or uri.query or uri.fragment),
                "Symbol lookup did not receive a local fixture root")
        path = unquote(uri.path)
        root = path_type(path.lstrip("/") if windows else path)
        args = arguments(call)
        kind = args.get("kind")
        require(root in declarations and args.get("name") == SYMBOL and kind in (None, "class", "method"),
                "Symbol lookup did not use the expected fixture and selector")
        body = tool_body(call["response"])
        data = body.get("data")
        require(body.get("state") == "idle" and "error" not in body and isinstance(data, dict)
                and path_type(data.get("project_root", "")) == root,
                "Symbol lookup did not return a result for its granted root")
        expected = [] if kind == "method" else [dict(row, name=SYMBOL, kind="class") for row in declarations[root]]
        expect_rows(data, expected)
        observed.add((root, kind))
    require(observed == {(root, kind) for root in declarations for kind in (None, "class", "method")},
            "Missing symbol lookup results for a granted root or selector")


def success_rows(output, inputs, side, *, posix_stock=False):
    source_path, build_path = (output / kind / side for kind in ("source", "build"))
    expected_entry = inputs["host" if side == "candidate" else "reference"]
    records = {
        kind: load(path / "processes.json")
        for kind, path in (("source", source_path), ("build", build_path))
    }
    for record in records.values():
        require(
            record["side"] == side and record["command"][0] == expected_entry,
            "Wrong installed peer or side",
        )
        require_cleanup(record, target=None)
        require(
            not any(
                row["image"]
                and row["image"].lower().replace("\\", "/").split("/")[-1]
                in ("netcoredbg", "netcoredbg.exe")
                for row in record["cleanup"]["observed"]
            ),
            "Source/diagnostic route started a debugger",
        )
    calls = source_calls(load(source_path / "frames.json"))
    require(
        {tool_name(call) for call in calls} == set(SOURCE_TOOLS),
        "Missing requested source functions",
    )
    verify_symbol_rows(calls, load(source_path.parent / "fixtures.json"), inputs["platform"])
    context = [call for call in calls if tool_name(call) == "get_source_context"]
    require(
        len(context) >= 5
        and all("error" in tool_body(context[index]["response"]) for index in (-4, -2)),
        "Missing ordinary source refusal witnesses",
    )
    build = bind_calls(
        load(build_path / "frames.json"),
        {
            name: index
            for index, name in enumerate(
                ("before-build", "failed-build", "all-diagnostics", "errors-only"), 2
            )
        },
    )
    require(
        "error" in build["failed-build"].body
        and build["all-diagnostics"].body["data"]["success"] is False
        and build["errors-only"].body["data"]["warningCount"] > 0,
        "No real failed build with retained warning count",
    )
    path_type = PureWindowsPath if inputs["platform"] == "windows-x64" else PurePosixPath
    project = path_type(build["failed-build"].request["params"]["arguments"]["build_project"])
    verify_build_failure(
        build["failed-build"].body, build["all-diagnostics"].body["data"],
        build["errors-only"].body["data"], project.with_suffix(".cs"),
    )
    diagnostics = [step(row.request, row.response) for row in build.values()]
    enc = output / "enc"
    if inputs["platform"] == "linux-x64" or posix_stock:
        unsupported = load(enc / "enc-setup.json")
        require(
            unsupported["argv"][0] == inputs["host"]
            and unsupported["code"] == 1
            and "requires Windows x64" in unsupported["stderr"]
            and load(enc / "summary.json")["noLiveTarget"] is True,
            "No verified Linux EnC refusal",
        )
        managed = {"platformQualification": unsupported, "noLiveTarget": True}
    else:
        installed = load(enc / "identity.json")
        require(
            all(installed[k] == v for k, v in inputs.items())
            and installed["adapterVersion"] == "3.1.3-1062-enc.2"
            and sha256(enc / "Original.cs") == installed["fixtureSourceSha256"],
            "Wrong EnC package or fixture",
        )
        path = enc / side
        record = load(path / "observation.json")
        witness = record["witness"]
        require(
            record["side"] == side
            and record["command"][0] == expected_entry
            and re.fullmatch(r"[0-9a-f]{32}", witness["nonce"]),
            "Wrong live edit peer or fixture",
        )
        identity = (witness["pid"], witness["birth"])
        cleanup = require_cleanup(record, target=list(identity))
        logs = list(path.glob("*.jsonl"))
        require(len(logs) == 1, "Missing independent owned fixture journal")
        require_progress(
            logs[0].read_text(encoding="utf-8"),
            witness["nonce"],
            identity,
            (17, 31, 47) if side == "candidate" else (17, 17, 17),
        )
        wire = labelled(path, record)
        edits = [row for row in wire.values() if tool_name(row) == "apply_code_change"]
        replies = [tool_body(row["response"]) for row in edits]
        if side == "candidate":
            require(
                len(replies) == 3
                and replies[0]["data"]["success"] is True
                and "CS0103" in replies[1]["error"]
                and replies[2]["data"]["success"] is True,
                "Missing successful deltas around the compiler refusal",
            )
            require(
                witness["failedEditSourceDigest"]
                == hashlib.sha256(
                    (enc / "Original.cs").read_bytes().replace(b"return 17;", b"return 31;")
                ).hexdigest(),
                "First source change not retained during compile refusal",
            )
        else:
            compiler = load(enc / "wheel-compiler.json")
            proof = load(enc / "wheel-compiler-build.json")
            require(
                len(replies) == 1
                and "EnC compiler returned invalid JSON:" in replies[0]["error"]
                and proof["code"] != 0
                and "CS0246" in proof["stdout"]
                and "BaselineArtifacts" in proof["stdout"]
                and not any(
                    member.endswith("/BaselineArtifacts.cs") for member in compiler["sourceFiles"]
                )
                and sha256(path / "Final.cs") == sha256(enc / "Original.cs"),
                "Unexpected frozen wheel outcome",
            )
        managed = {
            "calls": wire,
            "fixture": witness,
            "journal": f"enc/{side}/{logs[0].name}",
            "cleanup": cleanup,
        }
    return calls, diagnostics, managed


def profile_pairs(peers):
    properties = frozen("catalog")["catalog"]["tools"]
    for tool in ALL_TOOLS:
        fields = properties[tool]["inputSchema"]["properties"]
        for field in (None, *fields):
            pair = []
            for sources, build, live in peers.values():
                if tool == "apply_code_change" and "calls" not in live:
                    pair.append(live)
                    continue
                wire = live["calls"].values() if tool == "apply_code_change" else (*sources, *build)
                matches = [
                    row
                    for row in wire
                    if tool_name(row) == tool and (field is None or field in arguments(row))
                ]
                require(bool(matches), f"Missing explicit observed input {tool}/{field}")
                pair.append({"calls": matches})
            yield f"tool:{tool}" + (f"/{field}" if field else ""), pair


def assemble(output, *, store, run, attempt, job):
    inputs = load(output / "inputs.json")
    require(inputs["wheelSha256"] == DIGEST, "Wrong frozen release wheel")
    header = {
        "card": CARD,
        **{key: inputs[key] for key in ("sourceSha", "platform", "packageSha256")},
    }
    peers = {side: success_rows(output, inputs, side) for side in SIDES}

    def retain(relative, value):
        path = output / relative
        if store:
            save(path, value)
        else:
            require(load(path) == value, f"Evidence differs from its originals: {relative}")

    def emit(key, pair):
        native, released = pair
        source = f"traces/{key.replace(':', '-').replace('/', '-')}.json"
        observed = f"{inputs['platform']}: real installed requests and correlated result for {key}"
        record = {
            "id": key,
            "observed": observed,
            "request": native,
            "reference": released,
            "actual": native,
        }
        retain(source, {**header, "records": [record]})
        return {"id": key, "observed": observed, "source": source, "status": "PRODUCT_WORKS"}

    if store:
        (output / "traces").mkdir()
    profiles = [emit(key, pair) for key, pair in profile_pairs(peers)]
    retain("profiles.json", {**header, "rows": profiles})
    cases = [
        emit("AC-041-1", [{"source": q, "diagnostics": b} for q, b, _ in peers.values()]),
        emit("AC-041-2", [live for _, _, live in peers.values()]),
    ]
    receipt = {
        **header,
        "coverage": {"tools": list(ALL_TOOLS), "prompts": [], "resources": []},
        "ownedCleanup": True,
        "runId": run,
        "attempt": attempt,
        "jobId": job,
        "hostSha256": inputs["hostSha256"],
        "artifact": f"{CARD}-{inputs['platform']}-{run}-{attempt}",
        "cases": cases,
    }
    retain("qualification.json", receipt)
    return receipt


def main():
    mode, platform, *extra = sys.argv[1:]
    if mode == "exercise":
        asyncio.run(capture(platform))
        return
    require(mode in ("capture", "receipt"), "Unexpected qualification operation")
    (raw_job,) = extra
    job = int(raw_job)
    output = admit(platform) / "evidence"
    inputs = load(output / "inputs.json")
    require(
        job > 0
        and inputs["sourceSha"] == os.environ["GITHUB_SHA"]
        and inputs["platform"] == platform
        and all(
            sha256(Path(inputs[key])) == inputs[key + "Sha256"]
            for key in ("host", "package", "server", "wheel")
        )
        and archive_member(Path(inputs["package"]), "NetCoreDbg.Mcp.Stateless.dll")
        == inputs["serverSha256"],
        "Installed source inputs do not match hosted evidence",
    )
    result = assemble(
        output,
        store=mode == "capture",
        run=int(os.environ["GITHUB_RUN_ID"]),
        attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
        job=job,
    )
    if mode == "receipt":
        digest = os.environ["SOURCE_ARCHIVE_DIGEST"]
        require(re.fullmatch(r"[0-9a-f]{64}", digest), "Missing exact archived evidence digest")
        print(
            "NATIVE_REPLACEMENT_EVIDENCE "
            + json.dumps({**result, "archiveSha256": digest}, separators=(",", ":"))
        )


if __name__ == "__main__":
    main()
