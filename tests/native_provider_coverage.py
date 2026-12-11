"""Index raw NCD-030 calls from one capture. Request coverage is not behavioral acceptance."""

import argparse
import json
import re
import zipfile
from collections import defaultdict
from pathlib import Path

from .native_provider_reads_consumer import FRAMEWORKS, SIDES, TOOLS, selected_xpath_cases, selected_xpath_evidence
from .native_replacement_verify import encoded, frozen, load, require, sha256
from .native_window_discovery_consumer import Call


def definitions():
    catalog = frozen("catalog")["catalog"]["tools"]
    return {tool: set(catalog[tool]["inputSchema"]["properties"]) for tool in TOOLS}


def indexed_calls(frames, tools, *, released_wire=False):
    requests, responses = {}, {}
    for frame in frames:
        msg = json.loads(frame["text"])
        if "id" not in msg or type(msg["id"]) is not int:
            continue
        i = msg["id"]
        direction = frame["direction"]
        if direction == "sent" and msg.get("method") == "tools/call":
            params = msg["params"]
            if params["name"] not in tools:
                continue
            require(i not in requests, f"duplicate tool request {i}")
            args = params.get("arguments", {})
            require(isinstance(args, dict), f"invalid arguments on {i}")
            requests[i] = (params["name"], encoded(args))
        elif direction == "received" and i in requests:
            require(i not in responses and ("result" in msg) != ("error" in msg), f"invalid or duplicate reply {i}")
            if released_wire and "result" in msg:
                result = msg["result"]
                require(isinstance(result, dict) and set(result) == {"content", "isError"}
                        and type(result["isError"]) is bool and isinstance(result["content"], list),
                        f"{requests[i][0]} request {i}: expected released text-only wire envelope")
            responses[i] = msg
    inventory = defaultdict(list)
    for i, key in requests.items():
        if i in responses:
            inventory[key].append(i)
    return inventory, sorted(requests.keys() - responses.keys())


def replay_selected_xpath(frames, witnesses, framework, side, profile):
    prefix = "selected-selectors/"
    marks = [row for row in witnesses if row["label"].startswith(prefix)]
    fallback = profile == "fallback"
    plan = tuple(selected_xpath_cases(fallback))
    require([row["label"] for row in marks] == [prefix + case + ":" + moment for case, _ in plan
            for moment in ("before", "after")], "missing, repeated or reordered selected-selector witness")
    first = marks[0]["nextRequest"]
    require(type(first) is int and first > 1, "invalid selected-selector request identity")
    ids = set(range(first - 1, first + len(plan)))
    messages = {}
    for frame in frames:
        msg = json.loads(frame["text"])
        ident = msg.get("id")
        if type(ident) is not int or ident not in ids:
            continue
        key = (frame["direction"], ident)
        require(msg.get("jsonrpc") == "2.0" and key[0] in ("sent", "received") and key not in messages,
                "invalid or duplicate selected-selector exchange")
        require(key[0] == "sent" or ("sent", ident) in messages, "selected-selector reply precedes its request")
        messages[key] = msg

    def exchange(ident, name, args):
        request = messages.get(("sent", ident), {})
        response = messages.get(("received", ident), {})
        require(request and request.get("method") == "tools/call" and
                request.get("params") == {"name": name, "arguments": args} and
                response and "method" not in response and "result" in response and "error" not in response,
                f"invalid or unmatched selected-selector request {ident} ({name})")
        return Call(name, args, request, response)

    binding = exchange(first - 1, "get_debug_state", {})
    pid = binding.body.get("debuggeePid")
    require(not binding.error and type(pid) is int and pid > 0, "missing original selected-selector ownership binding")
    origin = marks[0]["observation"]
    sequences = [mark["observation"].get("seq") for mark in marks]
    require(all(type(seq) is int for seq in sequences) and
            all(left < right for left, right in zip(sequences, sequences[1:])),
            "selected-selector receiver samples are not strictly ordered across requests")
    result = {}
    for offset, (case, args) in enumerate(plan):
        before, after = marks[2 * offset : 2 * offset + 2]
        ident = first + offset
        require(type(before["nextRequest"]) is int and before["nextRequest"] == ident and
                type(after["nextRequest"]) is int and after["nextRequest"] == ident + 1,
                "selected-selector witnesses belong to a different request stage")
        left, right = before["observation"], after["observation"]
        require(all(sample.get("pid") == pid and sample.get("processStartTicks") == origin.get("processStartTicks")
                    and sample.get("windows") == origin.get("windows") for sample in (left, right)),
                "selected-selector journal changed its bound receiver")
        call = exchange(ident, "ui_get_selected_item", args)
        result[prefix + case] = {"facts": selected_xpath_evidence(call, left, right, framework, side, fallback),
                                 "calls": [call.pair()], "fixtureSequences": [left["seq"], right["seq"]]}
    return result


def request_coverage(directory, stamp, tools=None, *, card="NCD-030"):
    require(stamp.get("card") == card and stamp.get("platform") == "windows-x64" and
            re.fullmatch(r"[0-9a-f]{40}", stamp.get("sourceSha", "")) and
            re.fullmatch(r"[0-9a-f]{64}", stamp.get("packageSha256", "")), f"not one identified {card} Windows capture")
    tools = definitions() if tools is None else tools
    expected = {f"tool:{tool}{'/' + arg if arg else ''}" for tool, args in tools.items() for arg in ('', *args)}
    cells = {}
    for framework in FRAMEWORKS:
        for profile in ("primary", "fallback"):
            peers, unanswered = {}, {}
            for side in SIDES:
                name = ("fallback-" if profile == "fallback" else "") + f"{framework}-{side}-wire.json"
                path = directory / name
                if path.is_file():
                    peers[side], unanswered[side] = indexed_calls(load(path), tools)
            anchors, pairs = set(), []
            if set(peers) == set(SIDES):
                ref, actual = peers['reference'], peers['candidate']
                for key in sorted(ref.keys() & actual.keys()):
                    tool, raw = key
                    args = json.loads(raw)
                    anchors.add(f"tool:{tool}")
                    anchors.update(f"tool:{tool}/{arg}" for arg in args.keys() & tools[tool])
                    pairs.append({"tool": tool, "arguments": args,
                                  "requestIds": [list(ids) for ids in zip(ref[key], actual[key])]})
            cells[f"{framework}/{profile}"] = {"peers": sorted(peers), "unanswered": unanswered,
                "pairedRequests": pairs, "missingAnchors": sorted(expected - anchors)}
    return {"kind": "paired-request-inventory", "productStatus": "NOT_QUALIFIED", "sourceSha": stamp['sourceSha'],
            "packageSha256": stamp['packageSha256'], "anchorCount": len(expected), "cells": cells}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path, help='extracted diagnostic directory or original diagnostic ZIP')
    parser.add_argument('--sha256', help='required published digest for a ZIP')
    args = parser.parse_args()
    if args.capture.is_dir():
        report = request_coverage(args.capture, load(args.capture / 'identity.json'))
    else:
        require(args.sha256 and sha256(args.capture) == args.sha256, 'original archive digest mismatch')
        with zipfile.ZipFile(args.capture) as archive:
            names = archive.namelist()
            require(len(names) == len(set(names)) and sum(i.file_size for i in archive.infolist()) <= 64 * 1024**2,
                    'duplicate members or oversized diagnostic archive')
            root = zipfile.Path(archive)
            report = request_coverage(root, load(root / 'identity.json'))
    print(json.dumps(report, ensure_ascii=True, sort_keys=True))


if __name__ == '__main__':
    main()
