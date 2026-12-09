"""Rebuild the bootstrap verdict from the installed clients' raw observations."""

from __future__ import annotations

import hashlib
import json
import ntpath
import re
import subprocess
import zipfile
from pathlib import PurePosixPath, PureWindowsPath

from .installed_python_reference import DIGEST, RELEASE, TESTS, release_counts
from .installed_reference_compare import differences, verify_negative_controls
from .native_installed_pair import sha256, stream_sha256
from .native_replacement_inventory import inventory
from .native_replacement_probe import MARKER, PROFILE, SOURCE
from .native_replacement_provenance import attach_origins

CARD = "NCD-027"
PLATFORM = "windows-x64"
HOST = "NetCoreDbg.Mcp.Stateless.exe"

FROZEN = {
    "catalog": "f24d471e530b613cafa6fcc75ab9cd2cdf7c0d1d",
    "observations": "ae5df6b8f9ec666c94296da5e535038e746ffd6e",
}
RAW_FILES = ("reference", "candidate", "released-catalog", "released-observations", "settings")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def target_path(value):
    return (PureWindowsPath if ntpath.splitdrive(value)[0] else PurePosixPath)(value)


def encoded(obj):
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")


def digest(obj):
    return hashlib.sha256(encoded(obj)).hexdigest()


def load(path):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), f"duplicate JSON key in {path.name}")
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def save(path, value):
    with path.open("xb") as stream:
        stream.write(encoded(value))


def frozen(name):
    return json.loads(subprocess.check_output(["git", "cat-file", "blob", FROZEN[name]], cwd=TESTS))


def identity(package, sha, runner_image, run_id, attempt, job_id, *, paired=True):
    head = subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=TESTS, text=True
    ).strip()
    require(sha == head and re.fullmatch("[0-9a-f]{40}", sha), "wrong source SHA")
    require(
        runner_image.strip() and all(type(v) is int and v > 0 for v in (run_id, attempt, job_id)),
        "missing run identity",
    )
    with zipfile.ZipFile(package) as archive:
        names = archive.namelist()
        require(
            len(set(n.casefold() for n in names)) == len(names), "duplicate native package member"
        )
        require(
            {HOST, "coreclr.dll", "bridge/FlaUIBridge.exe"} <= set(names),
            "incomplete native package",
        )
        with archive.open(HOST) as stream:
            host_sha = stream_sha256(stream)
    return {
        "card": CARD,
        "platform": PLATFORM,
        "sourceSha": sha,
        "runnerImage": runner_image,
        "runId": run_id,
        "attempt": attempt,
        "jobId": job_id,
        "hostSha256": host_sha,
        "packageSha256": sha256(package),
        **({"wheelSha256": DIGEST, "referenceCommit": RELEASE} if paired else {}),
    }


def check_equal(actual, expected, label):
    if encoded(actual) != encoded(expected):
        raise ValueError(f"{label} mismatch: {differences(expected, actual)[:4]}")


def verify_ids(rows, label):
    ids = [row["id"] for row in rows]
    require(bool(ids) and len(ids) == len(set(ids)), f"missing or duplicate {label} id")
    return ids


def verify_output(output, expected_identity, reader=load):
    check_equal(reader(output / "identity.json"), expected_identity, "source/package/run identity")
    raw = {name: reader(output / "raw" / f"{name}.json") for name in RAW_FILES}
    ledger, records = rebuild(raw, expected_identity)
    stored = reader(output / "ledger.json")
    verify_ids(stored["cases"], "case")
    check_equal(stored, ledger, "recomputed ledger")
    traces, summary = evidence(raw, expected_identity, ledger, records)
    for key, trace in traces.items():
        check_equal(reader(output / key), trace, key)
    check_equal(reader(output / "summary.json"), summary, "recomputed summary")
    return summary


def payload(call):
    request = call["request"]
    response = call["response"]
    require(response.get("id") == request["id"], "uncorrelated console response")
    result = response.get("result", {})
    require(
        not response.get("error") and not result.get("isError"), "positive console call was refused"
    )
    (text,) = result["content"]
    require(text["type"] == "text", "unexpected console result type")
    body = json.loads(text["text"])
    return body.get("result", body)


def verify_wire(side):
    rows = side["wire"]
    ids = {row["request"]["id"] for row in rows}
    require(len(ids) == len(rows), "duplicate wire request")
    expected_frames = []
    for row in rows:
        req, res = row["request"], row["response"]
        require(
            type(req["id"]) is int and type(res.get("id")) is int and req["id"] == res["id"],
            "uncorrelated wire record",
        )
        expected_frames.extend((("sent", req), ("received", res)))
        if req["method"] == "initialize":
            expected_frames.append(
                ("sent", {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            )
    frames = side["frames"]
    require(len(expected_frames) == len(frames), "missing or extra stdio frames")
    for frame, (direction, message) in zip(frames, expected_frames, strict=True):
        require(
            frame["direction"] == direction and frame["text"].endswith("\n"), "invalid stdio frames"
        )
        check_equal(json.loads(frame["text"]), message, "stdio frames")
    by_id = {row["request"]["id"]: row for row in rows}
    for call in side["calls"].values():
        require(
            encoded(call) == encoded(by_id.get(call["request"]["id"])),
            "console result missing from raw wire",
        )
    catalog = side["catalog"]
    (init,) = (r for r in rows if r["request"]["method"] == "initialize")
    check_equal(catalog["initialize"], init["response"]["result"], "wire negotiation")
    for method, family, key in (
        ("tools/list", "tools", "name"),
        ("prompts/list", "prompts", "name"),
        ("resources/list", "resources", "uri"),
        ("resources/templates/list", "resourceTemplates", "uriTemplate"),
    ):
        outcomes = [
            r["response"]["result"][family] for r in rows if r["request"]["method"] == method
        ]
        require(outcomes, f"no {method} wire response")
        entries = [entry for page in outcomes for entry in page]
        names = [entry[key] for entry in entries]
        require(len(names) == len(set(names)), f"duplicate {family} in wire response")
        check_equal(catalog[family], dict(zip(names, entries, strict=True)), f"wire {family}")
        check_equal(catalog["order"][family], names, f"wire order {family}")
        check_equal(catalog["pages"][family], list(map(len, outcomes)), f"wire pages {family}")


def refusal(call, label):
    request = call["request"]
    response = call["response"]
    require(response.get("id") == request["id"], f"uncorrelated {label} response")
    require("result" in response and "error" not in response, f"{label} used a transport error")
    result = response["result"]
    require(result.get("isError") is True, f"{label} did not refuse the request")
    (item,) = result["content"]
    require(item.get("type") == "text", f"unexpected {label} content type")
    return request, item["text"]


def verify_profile_pair(reference, candidate):
    tool, field = PROFILE["tool"], PROFILE["field"]
    args = {"name": tool, "arguments": {field: PROFILE["invalid"]}}
    expected = (
        f"Error executing tool {tool}: 1 validation error for {tool}Arguments\n"
        f"{field}\n  Input should be a valid integer "
        "[type=int_type, input_value={}, input_type=dict]\n"
        "    For further information visit https://errors.pydantic.dev/2.12/v/int_type"
    )
    ref_tools, native_tools = (side["catalog"]["tools"] for side in (reference, candidate))
    require(
        ref_tools[tool]["inputSchema"]["properties"][field]["type"] == "integer"
        and tool not in native_tools,
        "missing-tool witness changed",
    )
    for side, answer in ((reference, expected), (candidate, f"Unknown tool: {tool}")):
        request, text = refusal(side["calls"]["profile"], "profile")
        require(request["method"] == "tools/call", "wrong profile method")
        check_equal(request["params"], args, "paired profile request")
        check_equal(text, answer, "paired profile refusal")
    return {"reference": expected, "candidate": f"Unknown tool: {tool}"}


def missing_selector(reference, candidate):
    tool, field = "ui_find_element", "name"
    require(
        field in reference[tool]["inputSchema"]["properties"]
        and tool in candidate
        and field not in candidate[tool]["inputSchema"]["properties"],
        "missing-selector witness changed",
    )
    return "/tools/ui_find_element/inputSchema/properties/name"


def console(side):
    calls = side["calls"]
    require(
        calls["state"]["request"]["params"]["name"] == "get_debug_state", "wrong idle-state request"
    )
    require(payload(calls["state"])["state"] == "idle", "expected idle state")
    query = calls["symbol"]["request"]["params"]
    require(query["name"] == "find_code_symbol", "wrong symbol request")
    (match,) = payload(calls["symbol"])["data"]["results"]
    require(
        match["name"] == query["arguments"]["name"]
        and match["file"] == "Marker.cs"
        and match["line"] == 1,
        "owned marker was not found",
    )
    unknown = calls["unknown"]
    name = unknown["request"]["params"]["name"]
    rejected = unknown["response"]
    result = rejected.get("result", {})
    require(
        rejected.get("id") == unknown["request"]["id"]
        and result.get("isError") is True
        and any(item.get("text") == f"Unknown tool: {name}" for item in result.get("content", [])),
        "wrong unknown-tool refusal",
    )
    require(
        side["cleanup"]["exit_code"] == 0
        and side["cleanup"]["remaining_observed_processes"] == 0
        and side["cleanup"]["forced"] is False,
        "owned cleanup failed",
    )
    return match


MAINTAINED = {
    391: "provider replacement and readback",
    493: "release held input after failure",
    497: "same-window capture and protected fallback",
    498: "independent media attribution",
    500: "retain the original desktop target",
    501: "WPF action, PNG and cleanup",
}


def source_deltas(sha):
    rows = subprocess.check_output(
        ["git", "log", "--first-parent", "--format=%H %s", f"{RELEASE}..{sha}"],
        cwd=TESTS,
        text=True,
        encoding="utf-8",
    ).splitlines()
    result = []
    for row in rows:
        commit, subject = row.split(" ", 1)
        number = re.search(r"#(\d+)\b", subject)
        pr = int(number[1]) if number else None
        result.append(
            {
                "sha": commit,
                "title": subject,
                "pr": pr,
                "maintainedContract": MAINTAINED.get(pr) if pr is not None else None,
                "qualified": False,
            }
        )
    require(set(MAINTAINED) <= {r["pr"] for r in result}, "missing maintained public source delta")
    return result


def case_keys(ledger):
    ids = [f"case/{key}" for key in verify_ids(ledger["cases"], "case")]
    for anchor in ledger["anchors"]:
        ids.append("anchor/" + anchor["id"])
        ids.extend("option/" + option["id"] for option in anchor["options"])
    for group, rows in ledger["referenceSettings"].items():
        if group in ("cli", "environment", "config"):
            ids.extend(f"{group}/{row['source']}/{row['name']}" for row in rows)
    ids.extend("delta/" + row["sha"] for row in ledger["maintainedChanges"])
    require(len(set(ids)) == len(ids), "duplicate semantic case ID")
    return ["v1/" + key for key in sorted(ids)]


def rebuild(raw, stamp):
    for key in FROZEN:
        check_equal(raw["released-" + key], frozen(key), "pinned wheel " + key)
    ref, candidate = raw["reference"], raw["candidate"]
    baseline = raw["released-catalog"]["catalog"]
    counts = release_counts(baseline)
    for kind in counts:
        check_equal(ref["catalog"][kind], baseline[kind], "independent reference " + kind)
    require(
        digest(raw["settings"])
        == "aedf853a7403eaba5bac117ebccc7b3880e842e2ef060116a52b8fa31f38e18a",
        "pinned 0.23.17 CLI/environment/config inventory mismatch",
    )
    markers = [console(side) for side in (ref, candidate)]
    for side, marker in zip((ref, candidate), markers, strict=True):
        verify_wire(side)
        for option in ("help", "version"):
            observation = side["cli"][option]
            require(
                observation["code"] == 0 and observation["stdout"].strip(),
                f"empty or failed compatibility CLI --{option}",
            )
        require("--project" in side["cli"]["help"]["stdout"], "missing project override in help")
        check_equal(marker["name"], side["fixture"]["symbol"], "owned fixture symbol")
        requested_root = side["command"][side["command"].index("--project") + 1]
        check_equal(
            payload(side["calls"]["symbol"])["data"]["project_root"],
            requested_root,
            "explicit project root",
        )
    expected_fixture = {
        "file": "Marker.cs",
        "symbol": MARKER,
        "sourceSha256": hashlib.sha256(SOURCE).hexdigest(),
    }
    for side in (ref, candidate):
        check_equal(side["fixture"], expected_fixture, "owned fixture source")
    check_equal(markers[0]["name"], markers[1]["name"], "positive sibling symbol")
    controls = verify_negative_controls(ref["catalog"])
    ref_tools, cand_tools = ref["catalog"]["tools"], candidate["catalog"]["tools"]
    partial = missing_selector(ref_tools, cand_tools)
    profile = verify_profile_pair(ref, candidate)
    diffs = differences(
        ref_tools["ui_find_element"]["inputSchema"], cand_tools["ui_find_element"]["inputSchema"]
    )
    gaps = {"unadvertised": sorted(ref_tools.keys() - cand_tools.keys()), "ui_find_element": diffs}
    ledger = inventory(ref["catalog"], candidate["catalog"])
    ledger.update(
        {
            "cli": {k: raw[k]["cli"] for k in ("reference", "candidate")},
            "referenceSettings": raw["settings"],
            "maintainedChanges": source_deltas(stamp["sourceSha"]),
            "wireObservations": raw["released-observations"]["observations"],
            "currentGaps": gaps,
            "profileWitness": profile,
            "catalogEvidence": {
                k: {"raw": f"raw/{k}.json", "digest": digest(raw[k]), "command": raw[k]["command"]}
                for k in ("reference", "candidate")
            },
        }
    )
    attach_origins(ledger, raw, digest)
    case_ids = case_keys(ledger)
    require(ledger["productStatus"] == "NOT_QUALIFIED", "bootstrap cannot qualify product parity")
    provenance = {
        k: stamp[k]
        for k in (
            "sourceSha",
            "hostSha256",
            "packageSha256",
            "runnerImage",
            "runId",
            "attempt",
            "jobId",
        )
    }
    return ledger, [
        {
            "id": "AC-027-1",
            "observed": (
                f"Reference: {counts['tools']} tools, {counts['prompts']} prompts, "
                f"{counts['resources']} resources. Candidate: {len(cand_tools)} tools. "
                f"Inventory: {len(case_ids)} planned cases."
            ),
            "request": {
                "methods": [
                    "tools/list",
                    "prompts/list",
                    "resources/list",
                    "resources/templates/list",
                ]
            },
            "reference": {"counts": counts, "pages": ref["catalog"]["pages"]},
            "actual": {
                "pages": candidate["catalog"]["pages"],
                "gaps": gaps,
                "caseSetSha256": digest(case_ids),
            },
        },
        {
            "id": "AC-027-2",
            "observed": (
                f"Both consoles returned idle and located {markers[0]['name']} in Marker.cs. "
                f"On the same run the reference refused {PROFILE['tool']} "
                f"{PROFILE['field']}={PROFILE['invalid']} through argument validation naming "
                f"that field, while the candidate answered its documented "
                f"'{profile['candidate']}' because it does not advertise the tool. "
                "Controls detected a removed tool and changed required list at their exact paths."
            ),
            "request": {
                "positive": ref["calls"]["symbol"]["request"],
                "profile": ref["calls"]["profile"]["request"],
            },
            "reference": {
                "calls": ref["calls"],
                "profile": profile["reference"],
                "missingFieldPointer": partial,
            },
            "actual": {
                "calls": candidate["calls"],
                "profile": profile["candidate"],
                "missingFieldPointer": partial,
                "missingFieldOn": "candidate",
                "expectedControlPaths": list(controls),
                "cleanup": candidate["cleanup"],
            },
        },
        {
            "id": "AC-027-3",
            "observed": (
                "Replayed the pinned wheel, package, run identity, raw inputs and case set. "
                "Product is not qualified."
            ),
            "request": {"referenceRelease": RELEASE, "sourceSha": stamp["sourceSha"]},
            "reference": {"wheelSha256": DIGEST, "frozenBlobs": FROZEN},
            "actual": {
                **provenance,
                "caseSetSha256": digest(case_ids),
                "ledgerSha256": digest(ledger),
            },
        },
    ]


def evidence(raw, stamp, ledger, records):
    common = {k: stamp[k] for k in ("card", "platform", "sourceSha", "packageSha256")}
    names = ("inventory", "controls", "provenance")
    traces = {
        f"traces/{name}.json": {**common, "records": [record]}
        for name, record in zip(names, records, strict=True)
    }
    cases = [
        {
            "id": trace["records"][0]["id"],
            "status": "PRODUCT_WORKS",
            "observed": trace["records"][0]["observed"],
            "source": path,
        }
        for path, trace in traces.items()
    ]
    return traces, {
        **stamp,
        "artifact": f"{CARD}-{PLATFORM}-{stamp['runId']}-{stamp['attempt']}",
        "ownedCleanup": True,
        "coverage": {"tools": [], "prompts": [], "resources": []},
        "cases": cases,
        "productStatus": ledger["productStatus"],
        "caseSetSha256": digest(case_keys(ledger)),
        "rawSha256": {k: digest(v) for k, v in raw.items()},
    }
