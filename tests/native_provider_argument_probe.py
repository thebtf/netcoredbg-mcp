"""Capture only missing provider arguments on installed peers without starting a target."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

from .installed_python_reference import DIGEST, fetch_wheel, install_reference, release_dependencies
from .installed_reference_consumer import PROTOCOL
from .native_replacement_bootstrap import unpack
from .native_replacement_probe import RecordingWire, environment
from .native_replacement_verify import frozen, identity, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_runner import managed

_MARKER = "UnusedProviderArgumentMarker"
_TOOL_INPUTS = {
    "ui_collapse": {"automation_id": _MARKER},
    "ui_expand": {"automation_id": _MARKER},
    "ui_get_selected_item": {"automation_id": _MARKER},
    "ui_property": {"action": "read", "property": "Name", "automation_id": _MARKER},
    "ui_select_items": {"automation_id": _MARKER, "indices": [0]},
    "ui_set_value": {"automation_id": _MARKER, "value": 3},
}


def cases():
    catalog = frozen("catalog")["catalog"]["tools"]
    return {
        f"{name}.{field}": (field, {"name": name, "arguments": {k: v for k, v in args.items() if k != field}})
        for name, args in _TOOL_INPUTS.items()
        for field in catalog[name]["inputSchema"]["required"]
    }


def refusal(reply, field):
    if "error" in reply:
        require("result" not in reply and isinstance(reply["error"], dict) and isinstance(reply["error"].get("message"), str),
                "invalid protocol refusal")
        channel, text, envelope = "protocol-error", reply["error"]["message"], reply["error"]
    else:
        envelope = reply.get("result")
        require(isinstance(envelope, dict) and type(envelope.get("isError")) is bool, "not an MCP tool result")
        blocks = envelope.get("content")
        require(isinstance(blocks, list) and len(blocks) == 1 and isinstance(blocks[0], dict)
                and blocks[0].get("type") == "text" and isinstance(blocks[0].get("text"), str), "expected a single text block")
        text = blocks[0]["text"]
        if envelope["isError"]:
            channel = "tool-error"
        else:
            body = json.loads(text)
            require(isinstance(body, dict) and isinstance(body.get("error"), str) and body["error"]
                    and not {"data", "success", "invoked"}.intersection(body), "the incomplete request was not refused")
            require("structuredContent" not in envelope or envelope["structuredContent"] == body,
                    "structured refusal differs from the text seen by the client")
            channel, text = "tool-body-error", body["error"]
    return {"channel": channel, "wireKeys": sorted(envelope), "namedField": field in text,
            "echoedInput": _MARKER in text, "reportedError": text}


def observations(frames, expected):
    sent, received = {}, {}
    for frame in frames:
        direction, msg = frame["direction"], json.loads(frame["text"])
        require(direction in ("sent", "received") and msg.get("jsonrpc") == "2.0", "invalid MCP frame")
        if direction == "sent" and msg.get("method") == "tools/call":
            key = msg.get("id")
            require(type(key) is int and key not in sent, "duplicated or missing tool request ID")
            sent[key] = msg["params"]
        if direction == "received" and msg.get("id") in sent:
            key = msg["id"]
            require(type(key) is int and key not in received and "method" not in msg, "duplicated or invalid tool reply")
            received[key] = msg
    require(list(sent.values()) == [params for _, params in expected.values()] and received.keys() == sent.keys(),
            "not all omitted fields received a correlated reply")
    return {label: {"id": key, **refusal(received[key], field)}
            for (label, (field, _)), key in zip(expected.items(), sent, strict=True)}


def replay_idle_contract(frames, tools, side):
    prefix = []
    sent, received = {}, {}
    for frame in frames:
        message = json.loads(frame["text"])
        direction = frame["direction"]
        if (direction == "sent" and message.get("method") == "tools/call" and
                message.get("params", {}).get("name") == "start_debug"):
            break
        prefix.append(frame)
        key = message.get("id")
        if type(key) is int:
            table = sent if direction == "sent" else received
            require(key not in table and (direction == "sent" or key in sent), "duplicate or unsolicited idle MCP frame")
            table[key] = message
    else:
        raise ValueError("the initial idle requests were not followed by the owned launch")
    expected = cases()
    omissions = observations(prefix, expected)
    require_peer_validation(omissions, expected, side)
    catalogs = [key for key, request in sent.items() if request.get("method") == "tools/list"]
    require(len(catalogs) == 1 and catalogs[0] in received, "missing original idle provider catalog")
    ident = catalogs[0]
    reply = received[ident]
    catalog = reply.get("result")
    require(sent[ident].get("params") == {} and set(reply) == {"jsonrpc", "id", "result"} and
            isinstance(catalog, dict) and not catalog.get("nextCursor"), "invalid or incomplete idle provider catalog")
    entries = catalog.get("tools")
    require(isinstance(entries, list) and all(isinstance(row, dict) and isinstance(row.get("name"), str)
                                               for row in entries), "invalid idle provider descriptors")
    selected = [row for row in entries if row["name"] in tools]
    descriptors = {row["name"]: row for row in selected}
    require(len(selected) == len(descriptors) == len(tools), "missing or repeated idle provider descriptor")
    require_provider_descriptors(descriptors, tools, side=side)
    return {"descriptors": descriptors, "omissions": omissions}


def require_peer_validation(records, expected, side):
    for label in expected:
        row = records[label]
        require(row["channel"] == "tool-error" and row["wireKeys"] == ["content", "isError"] and row["namedField"]
                and (side == "reference" or not row["echoedInput"]),
                f"{label}: the installed {side} did not return the released argument-error channel and field")


def require_released_validation(records, expected):
    for side in ("reference", "candidate"):
        require_peer_validation(records[side], expected, side)


async def capture_omissions(wire, expected, *, side):
    start = len(wire.frames)
    for _, params in expected.values():
        await wire.call("tools/call", params)
    rows = observations(wire.frames[start:], expected)
    require_peer_validation(rows, expected, side)
    return rows


def require_provider_descriptors(descriptors, tools, *, side):
    catalog = frozen("catalog")["catalog"]["tools"]
    for name in tools:
        expected = catalog[name]
        if side == "candidate" and name == "ui_invoke":
            expected = {
                **expected,
                "description": "Invoke the selected control through InvokePattern. A prior observation remains pinned. No physical click or automatic retry.",
                "annotations": {**expected["annotations"], "readOnlyHint": False},
            }
        require(descriptors.get(name) == expected, f"{name}: {side} provider descriptor differs from the accepted contract")


async def capture(entry, flags, workspace, debugger, output, side, expected):
    workspace.mkdir()
    env = environment(workspace, entry, debugger)
    if side == "candidate":
        require(not any(shutil.which(exe, path=env["PATH"]) for exe in ("python", "python3", "py")),
                "Python is visible to the native peer")
    proof, frames = {}, []
    try:
        with (output / f"{side}.stderr").open("xb") as stderr:
            async with managed([entry, *flags], workspace, env, stderr, proof) as (proc, _):
                wire = RecordingWire(proc)
                frames = wire.frames
                async with asyncio.timeout(60):
                    hello = await wire.request("initialize", {"protocolVersion": PROTOCOL,
                        "clientInfo": {"name": "required-provider-arguments", "version": "1"}, "capabilities": {}})
                    require(hello.get("protocolVersion") == PROTOCOL, "wrong released protocol")
                    await wire.send(method="notifications/initialized", params={})
                    records = await capture_omissions(wire, expected, side=side)
    finally:
        save(output / f"{side}-wire.json", frames)
        save(output / f"{side}-processes.json", proof)
    allowed = {entry.name.casefold(), "conhost.exe"} | ({"python.exe"} if side == "reference" else set())
    require(proof["forced"] is False and proof["exit_code"] == 0 and proof["remaining_observed_processes"] == 0
            and all(Path(name).name.casefold() in allowed for name in proof["images"]),
            f"{side} opened a helper/target or did not close naturally")
    return records


def main():
    source = os.environ.get("GITHUB_SHA", "")
    require_runner(source)
    require(os.environ.get("PARITY_CARD") == "NCD-030" and os.environ.get("PROVIDER_SLICE") == "required-fields"
            and os.environ.get("PARITY_MODE") == "owned-reads", "wrong hosted diagnostic scope")
    run, attempt, job = (int(os.environ[k]) for k in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "PARITY_JOB_ID"))
    scratch = Path(os.environ["PARITY_SCRATCH"]).resolve(strict=True)
    require(scratch == Path(os.environ["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{run}-{attempt}", "unowned scratch")
    package = Path(os.environ["PARITY_PACKAGE"]).resolve(strict=True)
    require(package.parent == scratch, "unowned candidate package")
    stamp = identity(package, source, os.environ["PARITY_RUNNER_IMAGE"], run, attempt, job)
    output = scratch / "read-diagnostic"
    output.mkdir()
    work = scratch / "required-fields"
    work.mkdir()
    debugger = work / "no-provisioned-debugger.exe"
    candidate = unpack(package, work / "candidate")
    require(sha256(candidate) == stamp["hostSha256"], "the installed host differs from the packaged host")
    wheel = fetch_wheel(work)
    require(sha256(wheel) == DIGEST, "not the frozen published wheel")
    _, reference = install_reference(work / "reference", wheel, release_dependencies(work))
    expected = cases()
    records = {side: asyncio.run(capture(entry, flags, work / f"{side}-run", debugger, output, side, expected))
               for side, entry, flags in (("reference", reference, []), ("candidate", candidate, ["--legacy-compat"]))}
    require(not debugger.exists(), "headless validation provisioned the debugger")
    parity_fields = ("channel", "wireKeys", "namedField", "echoedInput")
    differences = {label: [key for key in parity_fields if records["reference"][label][key] != records["candidate"][label][key]]
                   for label in expected}
    save(output / "summary.json", {**stamp,
         "card": "NCD-030", "journey": "required-fields", "wheelSha256": DIGEST, "observations": records,
         "differences": {label: fields for label, fields in differences.items() if fields}, "productStatus": "NOT_QUALIFIED"})
    require_released_validation(records, expected)


if __name__ == "__main__":
    main()
