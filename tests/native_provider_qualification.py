"""Reconstruct the NCD-033 receipt from original hosted MCP and fixture records."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path, PureWindowsPath

from .installed_python_reference import DIGEST, REFERENCE, RELEASE
from .native_provider_clipboard import require_host_admission
from .native_provider_fields import (
    CASES,
    FIELD,
    MAINTAINED,
    MODE,
    RESTART_REFUSAL,
    check_stop,
    field_result,
)
from .native_provider_reads import compare_cell, read_observation
from .native_replacement_verify import require, save, sha256
from .native_target_binding_consumer import require_runner
from .provider_attach_consumer import provider_transition

CARD, PLATFORM = "NCD-033", "windows-x64"
LIFECYCLES = ("launch", "attach")
PROFILES = ("primary", "fallback")
TOOLS = ("ui_text", "ui_clipboard_read", "ui_clipboard_write")
WIRE_CHECKS = (
    "field write: cancel before",
    "field write: cancel after",
    "field write: reply lost",
    "field write: retire before",
    "field write: retire after",
    "caller cancellation while waiting at the final target gate sends no marker",
    "late cancelled receiver cannot release a newer writer",
)


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def result_body(event):
    result = event["result"]
    require(result.get("isError") is not True, "protocol error is not an observation")
    content = result.get("structuredContent")
    if content is None:
        content = json.loads(result["content"][0]["text"])
    return content.get("result", content)


def calls(rows, tool):
    for index, row in enumerate(rows):
        if row.get("name") == tool and row.get("method") == "tools/call":
            yield index, row


def acknowledged_reply(request, **result):
    reply = {"name": request["name"], **result}
    if "requestId" in request:
        reply["requestId"] = request["requestId"]
    return reply


def cleanup(group, key, facts, last, rows, *, clipboard_session=None):
    processes = load(group / f"{key}-processes.json")
    require(
        processes["newDirectChildren"] == []
        and all(
            wait.get("state") in {"exited", "gone", "pid_reused"} for wait in processes["waits"]
        ),
        f"uncertain cleanup {key}",
    )
    images = [PureWindowsPath(row["image"]).name.lower() for row in processes["observed"]]
    require("netcoredbg.exe" in images, f"no stock adapter observed: {key}")
    if key.startswith("native-"):
        require(
            not any(name.startswith(("python", "pypy")) for name in images),
            "native peer invoked Python",
        )
    launched = key.endswith("-launch")
    start_name = "start_debug" if launched else "attach_debug"
    start, stop = list(calls(rows, start_name)), list(calls(rows, "stop_debug"))
    require(len(start) == len(stop) == 1, f"missing lifecycle for {key}")
    if clipboard_session is not None:
        require(type(clipboard_session) is int and clipboard_session > 0, "wrong clipboard session identity")
        peer = "netcoredbg.mcp.stateless.exe" if key.startswith("native-") else "netcoredbg-mcp.exe"
        observed = processes["observed"]
        peers = [row for row, name in zip(observed, images) if name == peer]
        bridges = [row for row, name in zip(observed, images) if name == "flauibridge.exe"]
        require(len(peers) == 1 and (bool(bridges) == ("-primary-" in key))
                and all(type(row.get("session")) is int and row["session"] == clipboard_session
                        and type(row.get("pid")) is int and row["pid"] > 0
                        and type(row.get("birth")) in (int, float) and row["birth"] > 0
                        for row in peers + bridges), f"clipboard process session differs from admission: {key}")
        indices = [i for i, row in enumerate(rows) if "clipboard_witness" in row]
        status = "stopped" if launched or key.startswith("published-") else "detach-unconfirmed"
        begin, end = start[0][0], stop[0][0]
        require(bool(indices) and begin + 1 < indices[0] <= indices[-1] < end < len(rows) - 1
                and rows[begin + 1] == acknowledged_reply(start[0][1], lifecycleReply="started")
                and rows[end + 1] == acknowledged_reply(stop[0][1], lifecycleReply=status),
                f"clipboard observations outside the acknowledged lifecycle: {key}")
    lifetime = {"processes": processes}
    if not launched:
        retired, closed = facts["retired"]["after"], facts["postClose"]["after"]
        require(
            not retired["exiting"]
            and not closed["exiting"]
            and closed["lifecycle"] == "post-close",
            "attach did not survive client close",
        )
        lifetime["retired"] = provider_transition(last, retired, last["target"])
        lifetime["closed"] = provider_transition(retired, closed, retired["target"])
    if group.name != "clipboard":
        check_stop(
            result_body(rows[stop[0][0] + 1]),
            launched=launched,
            published=key.startswith("published-"),
            native=key.startswith("native-"),
        )
    return lifetime


def read_cases(fallback):
    action = {"automation_id": "providerAttachTarget"}
    cases = {
        "read": {"action": "read", **action},
        "state": {"action": "get_state", **action},
        "alias": {"action": "state", **action},
        "exact": {"action": "assert_selection", **action, "selection_start": 1, "selection_end": 5},
        "different": {
            "action": "assert_selection",
            **action,
            "selection_start": 1,
            "selection_end": 6,
        },
        "absent": {"action": "read", "automation_id": "providerAbsentTarget"},
        "selector": {
            "action": "read",
            "name": "Provider proof target",
            "control_type": "Edit",
            "root_id": "providerTextRoot",
        },
    }
    if not fallback:
        cases["xpath"] = {"action": "read", "xpath": "//*[@AutomationId='providerAttachTarget']"}
    return cases


def text(group, key, rows, facts):
    writes = group.name == "writes"
    fallback = "-fallback-" in key
    launched = key.endswith("-launch")
    requests = (
        {label: arguments for label, arguments, _ in CASES} if writes else read_cases(fallback)
    )
    if writes and launched:
        requests["restart"] = {
            **FIELD,
            **MODE,
            "text": "ambiguous replacement must remain unchanged",
        }
    observed = list(calls(rows, "ui_text"))
    require(len(observed) == len(requests) + writes, f"unexpected text requests in {key}")
    cases, last = {}, None
    for (label, expected), (index, request) in zip(requests.items(), observed):
        before, reply, after = rows[index - 1], rows[index + 1], rows[index + 2]
        require(
            request["arguments"] == expected
            and reply["name"] == "ui_text"
            and before["case"] == after["case"] == label,
            f"uncorrelated field request {key}/{label}",
        )
        a, b = before["before"], after["after"]
        body = result_body(reply)
        data = (
            body["data"]
            if writes
            else read_observation(
                label, body, a, b, fallback, published=key.startswith("published-")
            )
        )
        require(
            facts[label]["data"] == data
            and facts[label]["before"] == a
            and facts[label]["after"] == b,
            "field summary differs from raw",
        )
        if last is None:
            require(
                (a["target"], a["sibling"]) == ("initial target", "initial sibling"),
                "receiver did not start fresh",
            )
        if label == "restart":
            (restart,) = calls(rows, "restart_debug")
            response = result_body(rows[restart[0] + 1])
            retired = before["retired"]
            require(
                restart[0] == index - 3
                and restart[1]["arguments"] == {"rebuild": False}
                and response["data"]["success"] is True
                and retired == last == facts[label]["retired"]
                and retired["processStartTicks"] != a["processStartTicks"]
                and type(a["exitedHelperPid"]) is int
                and a["exitedHelperPid"] > 0
                and data == RESTART_REFUSAL,
                "restart did not demonstrate rejection of the ambiguous new generation",
            )
            provider_transition(a, b, "initial target")
        else:
            if last is not None:
                provider_transition(last, a, last["target"])
            if writes:
                reason = next(reason for case, _, reason in CASES if case == label)
                field_result(data, a, b, expected["text"], reason)
        cases[label] = {"request": request, "response": reply, "before": before, "after": after}
        if not writes:
            cases[label]["data"] = data
        last = b
    if writes:
        index, request = observed[-1]
        response = result_body(rows[index + 1])["data"]
        require(
            request["arguments"] == {**FIELD, **MODE, "text": "after stop"}
            and index > list(calls(rows, "stop_debug"))[0][0]
            and response == {**RESTART_REFUSAL, "reason": "no_active_session"},
            "retired session could still write",
        )
    return cases, cleanup(group, key, facts, last, rows)


def clipboard(group, key, rows, facts, run, attempt, clipboard_session):
    marker = f"{run}-{attempt}"
    seed, literal = f"provider-seed-{marker}", f"測試 😀 e\u0301 {marker}"
    fallback = "-fallback-" in key
    planned = [
        (
            "empty-read",
            "read",
            {},
            {"text": "", "has_text": False},
            "initial-empty",
            "initial-empty",
        ),
        ("seed-read", "read", {}, {"text": seed, "has_text": True}, "seed", "seed"),
        (
            "unicode-write",
            "write",
            {"text": literal},
            {"written": True, "length": len(literal.encode("utf-16-le")) // 2},
            "seed",
            "seed" if fallback else "written",
        ),
        (
            "unicode-read",
            "read",
            {},
            {"text": literal, "has_text": True},
            "seed" if fallback else "written",
            "seed" if fallback else "written",
        ),
    ]
    if not fallback:
        planned += [
            (
                "busy-read",
                "read",
                {},
                {"success": False, "reason": "clipboard busy"},
                "locked",
                "locked",
            ),
            (
                "busy-write",
                "write",
                {"text": "must not be written"},
                {"written": False, "reason": "clipboard busy"},
                "locked",
                "locked",
            ),
            (
                "empty-write",
                "write",
                {"text": ""},
                {"written": True, "length": 0},
                "written",
                "empty-text",
            ),
            ("empty-text", "read", {}, {"text": "", "has_text": True}, "empty-text", "empty-text"),
        ]
    witnesses = [row for row in rows if "clipboard_witness" in row]
    require(
        witnesses[0]["clipboard_witness"]["state"] == "initial-empty"
        and witnesses[-1]["clipboard_witness"]["state"] == "cleared",
        "clipboard is not synthetic and cleared",
    )
    identity = witnesses[0]["pid"], witnesses[0]["birth"]
    previous = 0
    for sequence, row in enumerate(witnesses, 1):
        require(
            (row["pid"], row["birth"]) == identity
            and row["sequence"] > previous
            and row["clipboard_witness"]["sequence"] == sequence,
            "stale or unrelated clipboard witness",
        )
        previous = row["sequence"]
    observed = sorted([*calls(rows, "ui_clipboard_read"), *calls(rows, "ui_clipboard_write")])
    require(len(observed) == len(planned), "clipboard request coverage incomplete")
    cases = {}
    for (label, tool, args, data, before, after), (index, request) in zip(planned, observed):
        name = f"ui_clipboard_{tool}"
        want = (
            {"error": "FlaUI bridge required for Clipboard (STA threading)"} if fallback else data
        )
        first, reply, final = rows[index - 1], rows[index + 1], rows[index + 2]
        require(
            request["name"] == name
            and request["arguments"] == args
            and reply == acknowledged_reply(request, reply=want)
            and (first["clipboard_witness"]["state"], final["clipboard_witness"]["state"])
            == (before, after),
            f"clipboard effect differs: {key}/{label}",
        )
        require(
            facts[label]
            == {
                "before": first["clipboard_witness"],
                "after": final["clipboard_witness"],
                "data": want,
            },
            "clipboard summary differs from raw",
        )
        cases[label] = {"request": request, "response": reply, "before": first, "after": final}
    lifetime = {"clipboardFinal": witnesses[-1]}
    last = facts["retired"]["before"] if key.endswith("-attach") else None
    if last is not None:
        require(
            (last["pid"], last["processStartTicks"]) == identity
            and last["clipboard"] == witnesses[-1]["clipboard_witness"],
            "attach witness is unrelated to clipboard",
        )
    lifetime.update(cleanup(group, key, facts, last, rows, clipboard_session=clipboard_session))
    return cases, lifetime


def assemble(output, header, run, attempt, job, *, store, clipboard_session):
    groups = {}
    for kind, reference in (
        ("writes", "maintained"),
        ("reads", "published"),
        ("clipboard", "published"),
    ):
        group = output / kind
        groups[kind] = {}
        routes = ("",) if kind == "writes" else ("-primary", "-fallback")
        for route in routes:
            for lifetime in LIFECYCLES:
                results = {}
                for side in ("native", reference):
                    key = f"{side}{route}-{lifetime}"
                    rows = [
                        json.loads(line)
                        for line in (group / f"{key}.jsonl")
                        .read_text(encoding="utf-8")
                        .splitlines()
                    ]
                    require(
                        not any("failure" in row for row in rows), f"failed installed cell: {key}"
                    )
                    facts = load(group / f"{key}-fields.json")
                    results[side] = (
                        clipboard(group, key, rows, facts, run, attempt, clipboard_session)
                        if kind == "clipboard"
                        else text(group, key, rows, facts)
                    )
                groups[kind][f"{route.lstrip('-') or 'primary'}-{lifetime}"] = results
    for label, sides in groups["reads"].items():
        compare_cell(label, {side: {case: row["data"] for case, row in records.items()}
                             for side, (records, _) in sides.items()})
    wire = (output / "provider-wire.txt").read_text(encoding="utf-8-sig").splitlines()
    passes = [line[5:] for line in wire if line.startswith("PASS ")]
    require(
        set(WIRE_CHECKS).issubset(passes)
        and len(passes) == len(set(passes))
        and wire.count(f"Native provider wire checks passed: {len(passes)}") == 1
        and not any(line.startswith("FAIL ") for line in wire),
        "provider cancellation/retirement controls did not pass",
    )
    if store:
        (output / "traces").mkdir()

    def retain(relative, value):
        if store:
            save(output / relative, value)
        else:
            require(
                load(output / relative) == value, f"archived trace does not reconstruct: {relative}"
            )

    def emit(row, select, *, lifecycle=False):
        actual, expected = {}, {}
        for kind, matrix in groups.items():
            for cell, results in matrix.items():
                candidate = results["native"]
                reference = results["maintained" if kind == "writes" else "published"]
                selection = {
                    label
                    for label, event in candidate[0].items()
                    if select(kind, label, event["request"])
                }
                if not selection:
                    continue
                label = f"{kind}/{cell}"
                for destination, (events, details) in ((actual, candidate), (expected, reference)):
                    destination[label] = {"calls": {key: events[key] for key in sorted(selection)}}
                    if lifecycle:
                        destination[label]["lifetime"] = details
        require(
            bool(actual) and actual.keys() == expected.keys(),
            f"missing observed behavior for {row}",
        )
        if row == "AC-033-2":
            actual["controlledProviderWire"] = {
                "path": "provider-wire.txt",
                "cases": list(WIRE_CHECKS),
            }
        source = f"traces/{row.replace(':', '-').replace('/', '-')}.json"
        observed = f"{row}: observed through installed clients against independent fixture samples"
        picked = {
            cell: {label: record["request"] for label, record in events["calls"].items()}
            for cell, events in actual.items()
            if "calls" in events
        }
        retain(
            source,
            {
                **header,
                "records": [
                    {
                        "id": row,
                        "observed": observed,
                        "request": picked,
                        "actual": actual,
                        "reference": expected,
                    }
                ],
            },
        )
        return {"id": row, "observed": observed, "source": source, "status": "PRODUCT_WORKS"}

    baseline = load(REFERENCE / "catalog.json")["catalog"]["tools"]
    profiles = [emit(f"tool:{tool}", lambda _, __, call: call["name"] == tool) for tool in TOOLS]
    for tool in TOOLS:
        for field in baseline[tool]["inputSchema"]["properties"]:
            profiles.append(
                emit(
                    f"tool:{tool}/{field}",
                    lambda _, __, call: call["name"] == tool and field in call["arguments"],
                )
            )
    retain("profiles.json", {**header, "rows": profiles})
    cases = [
        emit("AC-033-1", lambda _, __, ___: True),
        emit(
            "AC-033-2",
            lambda _, label, __: label
            in {
                "restart",
                "missing-mode",
                "read-only",
                "unsupported",
                "empty-read",
                "unicode-write",
                "busy-read",
                "busy-write",
            },
            lifecycle=True,
        ),
    ]
    receipt = {
        **header,
        "coverage": {"tools": list(TOOLS), "prompts": [], "resources": []},
        "ownedCleanup": True,
        "runId": run,
        "attempt": attempt,
        "jobId": job,
        "artifact": f"{CARD}-{PLATFORM}-{run}-{attempt}",
        "cases": cases,
    }
    retain("qualification.json", receipt)
    return receipt


def main():
    (mode,) = sys.argv[1:]
    require(mode in ("capture", "receipt"), "unknown qualification mode")
    env = os.environ
    sha = env["GITHUB_SHA"]
    require_runner(sha)
    run, attempt, job = (
        int(env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "PARITY_JOB_ID")
    )
    require(
        min(run, attempt, job) > 0
        and env["GITHUB_JOB"] == "parity"
        and env["PARITY_CARD"] == CARD
        and env["PARITY_MODE"] == "qualification",
        "wrong qualification identity",
    )
    root = Path(env["PARITY_SCRATCH"]).resolve(strict=True)
    require(
        root
        == Path(env["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{run}-{attempt}",
        "wrong qualification scratch",
    )
    package = Path(env["PARITY_PACKAGE"]).resolve(strict=True)
    require(package.is_relative_to(root), "package outside qualification scratch")
    output = root / "evidence"
    admission = load(output / "clipboard" / "host-admission.json")
    require_host_admission(
        admission,
        {
            **env,
            "PROVIDER_CLIPBOARD_SESSION": str(admission["sessionId"]),
            "PROVIDER_CLIPBOARD_STATION": admission["station"],
        },
    )
    package_hash = sha256(package)
    writes, reads, clip = (
        load(output / group / "identity.json") for group in ("writes", "reads", "clipboard")
    )
    for row in (writes, reads, clip):
        require(
            row["sha"] == sha
            and row["packageSha256"] == package_hash
            and all(
                row[key] == writes[key] and re.fullmatch(r"[a-f0-9]{64}", row[key])
                for key in ("hostSha256", "fixtureSha256", "adapterSha256", "bridgeSha256")
            ),
            "mixed installed identities",
        )
    require(
        writes["referenceSource"] == MAINTAINED
        and reads["referenceSource"] == clip["referenceSource"] == RELEASE
        and reads["reference"]["sha256"] == clip["reference"]["sha256"] == DIGEST
        and reads["referenceBridgeSha256"] == clip["referenceBridgeSha256"],
        "wrong reference wheel or bridge",
    )
    header = {
        "card": CARD,
        "sourceSha": sha,
        "platform": PLATFORM,
        "packageSha256": package_hash,
        "hostSha256": writes["hostSha256"],
    }
    receipt = assemble(output, header, run, attempt, job, store=mode == "capture",
                       clipboard_session=admission["sessionId"])
    if mode == "receipt":
        digest = env["PARITY_ARCHIVE_DIGEST"].removeprefix("sha256:")
        require(bool(re.fullmatch(r"[a-f0-9]{64}", digest)), "missing uploaded archive digest")
        print(
            "NATIVE_REPLACEMENT_EVIDENCE "
            + json.dumps({**receipt, "archiveSha256": digest}, separators=(",", ":"))
        )


if __name__ == "__main__":
    main()
