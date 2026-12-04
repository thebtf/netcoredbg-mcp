"""Index raw NCD-030 calls from one capture. Request coverage is not behavioral acceptance."""

import argparse
import json
import re
import zipfile
from collections import defaultdict
from pathlib import Path

from .native_provider_reads_consumer import FRAMEWORKS, SIDES, TOOLS
from .native_replacement_verify import encoded, frozen, load, require, sha256


def definitions():
    catalog = frozen("catalog")["catalog"]["tools"]
    return {tool: set(catalog[tool]["inputSchema"]["properties"]) for tool in TOOLS}


def indexed_calls(frames, tools):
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
            responses[i] = msg
    inventory = defaultdict(list)
    for i, key in requests.items():
        if i in responses:
            inventory[key].append(i)
    return inventory, sorted(requests.keys() - responses.keys())


def request_coverage(directory, stamp, tools=None):
    require(stamp.get("card") == "NCD-030" and stamp.get("platform") == "windows-x64" and
            re.fullmatch(r"[0-9a-f]{40}", stamp.get("sourceSha", "")) and
            re.fullmatch(r"[0-9a-f]{64}", stamp.get("packageSha256", "")), "not one identified NCD-030 Windows capture")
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
