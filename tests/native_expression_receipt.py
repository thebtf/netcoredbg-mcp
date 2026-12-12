"""Replay captured MCP exchanges and the packaged native engines; never launch a peer here."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .installed_python_reference import DIGEST, RELEASE, TESTS
from .native_expression_consumer import (
    MAX_LATE_REPLIES,
    SCHEMA as CONSUMER_SCHEMA,
    console_text,
    expired_budget,
    timeout_probe_arguments,
)

CARD = "NCD-008"
SCHEMA = "netcoredbg.native_expression_receipt.v1"
REPOSITORY = "thebtf/netcoredbg-mcp"

PLATFORMS = {
    "windows-x64": "NetCoreDbg.Mcp.Stateless.exe",
    "linux-x64": "NetCoreDbg.Mcp.Stateless",
}
VERSIONS = {
    "interpreter": "cpython",
    "jsonpath-ng": "1.8.0",
    "python": "3.12.12",
    "unicode": "15.0.0",
}
CASE_IDS = ("AC-008-1", "AC-008-2")
JOURNEY_ID = "output-journey"

# The card covers no catalog tool, prompt or resource; its two cases are the whole set.
COVERAGE = {"tools": [], "prompts": [], "resources": []}

SIDES = ("reference", "candidate")
SIDE_ROUTES = ("source", "jsonpath", "output")
SIDE_KEYS = tuple(f"{side}/{route}" for side in SIDES for route in SIDE_ROUTES)
REQUIRED_JOURNEY_TOOLS = (
    "output_checkpoint",
    "start_debug",
    "get_output",
    "search_output",
    "output_assert_since",
    "run_runtime_smoke",
    "search_source",
    "stop_debug",
)

EVIDENCE_FILES = (
    "inputs.json",
    "corpus.json",
    "golden.json",
    "engine.json",
    "consumer/cases.json",
    "consumer/manifest.json",
    "consumer/cleanup.json",
    "consumer/provenance.json",
    "consumer/reference.jsonl",
    "consumer/candidate.jsonl",
)


def require(ok: Any, message: str) -> None:
    if not ok:
        raise ValueError(message)


def encoded(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(encoded(value)).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stream_digest(stream) -> str:
    """Hash a binary stream in chunks; hashlib.file_digest needs Python 3.11."""
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return stream_digest(stream)


def _no_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON number: {token}")


def _unique(pairs: list[tuple[str, Any]], where: str) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs), f"duplicate JSON key in {where}")
    return result


def load(path: Path) -> Any:
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=lambda pairs: _unique(pairs, path.name),
        parse_constant=_no_constant,
    )


def load_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(
            line,
            object_pairs_hook=lambda pairs: _unique(pairs, f"{path.name}:{number}"),
            parse_constant=_no_constant,
        )
        require(isinstance(row, dict), f"non-object JSON line in {path.name}:{number}")
        rows.append(row)
    require(rows, f"empty wire record: {path.name}")
    return rows


def save(path: Path, value: Any) -> None:
    with path.open("xb") as stream:
        stream.write(encoded(value))





def basename(value: str) -> str:
    return Path(value.replace("\\", "/")).name


@dataclass(frozen=True)
class Expected:
    platform: str
    source_sha: str
    run_id: int
    attempt: int
    job_id: int
    runner_image: str


@dataclass
class Measured:
    evidence: Path
    inputs: dict
    provenance: dict
    cases: dict
    manifest: dict
    cleanup: dict
    corpus: dict
    corpus_bytes: bytes
    golden: dict
    engine: dict
    sided: dict[str, list[dict]]
    package: Path | None
    members: dict[str, str]


def package_members(path: Path) -> dict[str, str]:
    wanted = {*PLATFORMS.values(), "NetCoreDbg.Mcp.CodeSearch.Core.dll", "NetCoreDbg.Mcp.Stateless.dll", "coreclr.dll", "libcoreclr.so"}
    members = {}
    def collect(name, opened):
        if name in wanted:
            require(name not in members, f"duplicate product member: {name}")
            with opened() as stream:
                members[name] = stream_digest(stream)
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            for row in archive.infolist():
                if not row.is_dir(): collect(row.filename, lambda: archive.open(row))
    else:
        with tarfile.open(path, "r|gz") as archive:
            for row in archive:
                if row.isfile(): collect(row.name.removeprefix("./"), lambda: archive.extractfile(row))
    return members


def measure(evidence: Path, package: Path | None) -> Measured:
    require(evidence.is_dir(), f"missing evidence directory: {evidence}")
    for name in EVIDENCE_FILES:
        require((evidence / name).is_file(), f"missing archived evidence member: {name}")
    measured = Measured(
        evidence=evidence,
        inputs=load(evidence / "inputs.json"),
        provenance=load(evidence / "consumer/provenance.json"),
        cases=load(evidence / "consumer/cases.json"),
        manifest=load(evidence / "consumer/manifest.json"),
        cleanup=load(evidence / "consumer/cleanup.json"),
        corpus=load(evidence / "corpus.json"),
        corpus_bytes=(evidence / "corpus.json").read_bytes(),
        golden=load(evidence / "golden.json"),
        engine=load(evidence / "engine.json"),
        sided={
            side: load_jsonl(evidence / "consumer" / f"{side}.jsonl") for side in SIDES
        },
        package=package,
        members=package_members(package) if package is not None else {},
    )
    return measured


def verify_pinned(measured: Measured, pinned: Path) -> None:
    """Require the archived capture to be this commit's pinned corpus and capture."""
    pinned_corpus = (pinned / "native_expression_cases.json").read_bytes()
    require(
        measured.corpus_bytes.replace(b"\r\n", b"\n") == pinned_corpus.replace(b"\r\n", b"\n"),
        "archived corpus differs from the pinned corpus of this commit",
    )
    require(
        digest(measured.golden) == digest(load(pinned / "native_expression_expected.json")),
        "archived golden capture differs from the pinned capture of this commit",
    )


# ------------------------------------------------------------------ identity binding


def verify_identity(measured: Measured, expected: Expected) -> dict:
    inputs, provenance = measured.inputs, measured.provenance
    require(expected.platform in PLATFORMS, f"unknown platform: {expected.platform}")
    require(re.fullmatch("[0-9a-f]{40}", expected.source_sha or "") is not None, "missing source SHA")
    require(
        all(
            type(value) is int and value > 0
            for value in (expected.run_id, expected.attempt, expected.job_id)
        ),
        "missing run, attempt or job identity",
    )
    require(bool(expected.runner_image.strip()), "missing runner image")
    require(inputs.get("card") == CARD, f"wrong card: {inputs.get('card')!r}")
    require(inputs.get("platform") == expected.platform, "input platform differs from this job")
    require(inputs.get("sourceSha") == expected.source_sha, "input source SHA differs from this run")
    require(inputs.get("runId") == expected.run_id, "input run id differs from this run")
    require(inputs.get("attempt") == expected.attempt, "input attempt differs from this run")
    require(
        inputs.get("runnerImage") == expected.runner_image,
        "input runner image differs from this job",
    )
    require(inputs.get("wheelSha256") == DIGEST, "reference wheel digest is not the pinned 0.23.17 build")
    require(inputs.get("referenceCommit") == RELEASE, "reference commit is not the pinned release")
    for key in ("hostSha256", "packageSha256", "debuggerSha256", "fixtureSha256"):
        require(re.fullmatch("[0-9a-f]{64}", str(inputs.get(key))) is not None, f"missing {key}")

    require(provenance.get("schema") == CONSUMER_SCHEMA, "unknown consumer evidence schema")
    require(provenance.get("platform") == expected.platform, "provenance platform differs from this job")
    require(provenance.get("goldenVersions") == VERSIONS, "provenance names another reference build")
    files = provenance.get("files")
    require(isinstance(files, dict), "provenance has no file identities")
    for label, key in (
        ("candidate", "hostSha256"),
        ("debugger", "debuggerSha256"),
        ("fixture", "fixtureSha256"),
    ):
        row = files.get(label)
        require(isinstance(row, dict) and isinstance(row.get("path"), str), f"provenance has no {label} identity")
        require(row.get("sha256") == inputs[key], f"provenance {label} digest differs from inputs.json")
    require(
        basename(files["candidate"]["path"]) == PLATFORMS[expected.platform],
        f"measured candidate is not {PLATFORMS[expected.platform]}",
    )
    require(
        files["corpus"].get("sha256") == sha256_bytes(measured.corpus_bytes),
        "provenance corpus digest differs from the archived corpus bytes",
    )
    require(
        files["golden"].get("sha256") == sha256(measured.evidence / "golden.json"),
        "provenance golden digest differs from the archived golden capture",
    )

    manifest = measured.manifest
    require(manifest.get("schema") == CONSUMER_SCHEMA, "unknown manifest schema")
    require(manifest.get("platform") == expected.platform, "manifest platform differs from this job")
    require(manifest.get("program") == files["fixture"]["path"], "manifest program is not the measured fixture")
    server_info = manifest.get("serverInfo")
    require(isinstance(server_info, dict) and set(server_info) == set(SIDES), "manifest lacks both server identities")
    for side in SIDES:
        row = server_info[side]
        require(
            isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"],
            f"manifest has no {side} server identity",
        )
    require(
        server_info["reference"]["name"] != server_info["candidate"]["name"],
        "both peers report one server identity",
    )
    return {
        "card": CARD,
        "platform": expected.platform,
        "sourceSha": expected.source_sha,
        "runId": expected.run_id,
        "attempt": expected.attempt,
        "jobId": expected.job_id,
        "runnerImage": expected.runner_image,
        "hostSha256": inputs["hostSha256"],
        "packageSha256": inputs["packageSha256"],
        "debuggerSha256": inputs["debuggerSha256"],
        "fixtureSha256": inputs["fixtureSha256"],
        "wheelSha256": DIGEST,
        "referenceCommit": RELEASE,
    }


def verify_package(measured: Measured, identity: dict) -> dict:
    """Require the archived bytes, the host and both engine assemblies to be the measured ones."""
    platform = identity["platform"]
    host_name = PLATFORMS[platform]
    assemblies = measured.engine.get("assemblies")
    require(
        isinstance(assemblies, dict) and set(assemblies) == {"core", "stateless"},
        "engine.json does not identify both assemblies",
    )
    for key in ("core", "stateless"):
        row = assemblies[key]
        require(
            isinstance(row, dict) and set(row) == {"name", "sha256"},
            f"malformed {key} assembly identity",
        )
        require(
            row["name"] == {"core": "NetCoreDbg.Mcp.CodeSearch.Core.dll", "stateless": "NetCoreDbg.Mcp.Stateless.dll"}[key],
            f"{key} assembly is not a managed assembly file name",
        )
        require(
            re.fullmatch("[0-9a-f]{64}", str(row["sha256"])) is not None,
            f"missing {key} assembly digest",
        )
    require(
        assemblies["core"]["sha256"] != assemblies["stateless"]["sha256"],
        "both assemblies report one digest",
    )
    named = measured.inputs.get("assemblies")
    require(isinstance(named, dict), "inputs.json records no installed assembly digests")
    require(encoded(named) == encoded(assemblies), "inputs.json and engine.json disagree on the assemblies")

    require(measured.package is not None, "missing actual candidate package")
    require(
        sha256(measured.package) == identity["packageSha256"],
        "archived package bytes differ from the measured package digest",
    )
    require(host_name in measured.members, f"package has no {host_name}")
    require(
        measured.members[host_name] == identity["hostSha256"],
        "packaged host differs from the measured host digest",
    )
    require("coreclr.dll" in measured.members or "libcoreclr.so" in measured.members,
            "package does not carry a self-contained CLR")
    for key in ("core", "stateless"):
        name, value = assemblies[key]["name"], assemblies[key]["sha256"]
        require(name in measured.members, f"package has no {name}")
        require(value == measured.members[name], f"packaged {key} assembly differs from its provenance digest")
    return assemblies


# --------------------------------------------------------------- corpus and engine


def verify_semantics(measured: Measured) -> dict:
    """Require exact CPython/engine equality over one shared corpus."""
    corpus = measured.corpus
    require(set(corpus) == {"regex", "jsonpath"}, "corpus does not hold exactly the two families")
    corpus_sha = sha256_bytes(measured.corpus_bytes.replace(b"\r\n", b"\n"))
    require(
        measured.golden.get("sourceSha256") == corpus_sha,
        "golden capture was produced from a different corpus",
    )
    require(measured.engine.get("sourceSha256") == corpus_sha, "engine capture names a different corpus")
    require(measured.golden.get("versions") == VERSIONS, "golden capture is not the pinned CPython build")
    require(
        measured.provenance.get("goldenSourceSha256") == corpus_sha,
        "provenance golden capture was produced from another corpus",
    )
    ids: dict[str, list[str]] = {}
    golden_families = set(measured.golden) - {"versions", "sourceSha256"}
    engine_families = set(measured.engine) - {"sourceSha256", "assemblies"}
    require(golden_families == {"regex", "jsonpath"}, f"golden capture carries unexpected families: {sorted(golden_families)}")
    require(engine_families == golden_families, f"engine capture carries unexpected families: {sorted(engine_families)}")
    for family in ("regex", "jsonpath"):
        require(isinstance(corpus[family], list) and corpus[family], "expected a nonempty corpus list")
        expected = [row["id"] for row in corpus[family]]
        require(len(expected) == len(set(expected)), "duplicate corpus identifiers")
        ids[family] = expected
        require(
            set(measured.golden[family]) == set(expected),
            f"golden {family} id set differs from the corpus",
        )
        require(
            set(measured.engine[family]) == set(expected),
            f"engine {family} id set differs from the corpus",
        )
        for case_id in expected:
            golden_row = measured.golden[family][case_id]
            engine_row = measured.engine[family][case_id]
            require(
                encoded(golden_row) == encoded(engine_row),
                f"engine row differs from CPython for {family}/{case_id}",
            )
            status = golden_row.get("status")
            if family == "regex":
                require(status in ("match", "no_match", "invalid"), f"unknown golden regex status for {case_id}")
                if status == "invalid":
                    require(
                        isinstance(golden_row.get("message"), str) and "position" in golden_row and (golden_row["position"] is None or type(golden_row["position"]) is int),
                        f"golden error for {case_id} has no message and position",
                    )
                if status == "match":
                    require(
                        isinstance(golden_row.get("span"), list)
                        and len(golden_row["span"]) == 2
                        and isinstance(golden_row.get("groups"), list)
                        and isinstance(golden_row.get("groupSpans"), list)
                        and isinstance(golden_row.get("named"), dict),
                        f"golden match for {case_id} has no span, groups or names",
                    )
            else:
                require(status in ("selected", "invalid"), f"unknown golden jsonpath status for {case_id}")
                if status == "selected":
                    require(isinstance(golden_row.get("matches"), list), f"golden selection for {case_id} has no matches")
                else:
                    require(
                        isinstance(golden_row.get("errorType"), str)
                        and isinstance(golden_row.get("message"), str),
                        f"golden error for {case_id} has no type and message",
                    )
    return {
        "corpusSha256": corpus_sha,
        "corpusBytesSha256": sha256_bytes(measured.corpus_bytes),
        "goldenSha256": digest(measured.golden),
        "engineSha256": digest(measured.engine),
        "versions": VERSIONS,
        "ids": ids,
    }


def pin_paths(arguments: dict) -> dict:
    """Replace the runner's absolute probe paths by the pinned relative names.

    ``file_glob`` is left exactly as sent: the consumer passes a bare file name, so a
    directory-qualified value is a different search argument, not the same one.
    """
    pinned = dict(arguments)
    plan = pinned.get("plan")
    if isinstance(plan, dict):
        plan = json.loads(json.dumps(plan))
        for case in plan.get("cases") or []:
            for transition in case.get("transitions") or []:
                for probe in transition.get("probes") or []:
                    if isinstance(probe, dict) and isinstance(probe.get("path"), str):
                        probe["path"] = f"documents/{basename(probe['path'])}"
        pinned["plan"] = plan
    return pinned


def pinned_arguments(family: str, case: dict) -> dict:
    """The exact public request the corpus case dictates."""
    if family == "regex":
        pattern = case.get("pattern") or ""
        return {
            "tool": "search_source",
            "arguments": {
                "pattern": "(?i)" + pattern if case.get("ignoreCase") else pattern,
                "file_glob": f"{case['id']}.cs",
                "max_results": 8,
            },
        }
    return {
        "tool": "run_runtime_smoke",
        "arguments": {
            "plan": {
                "schema": "netcoredbg.runtime_smoke.v2",
                "cases": [
                    {
                        "id": case["id"],
                        "transitions": [
                            {
                                "id": "t1",
                                "probes": [
                                    {
                                        "kind": "file.json",
                                        "phase": "after",
                                        "path": f"documents/{case['id']}.json",
                                        "jsonpath": case["expression"],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        },
    }


def transactions(frames, single_session=False):
    """Replay client requests in session order; request IDs restart after a peer reconnects.

    A session counts as open only once the released three-step handshake finished. The
    live client (``Peer.initialize``) cannot send a ``tools/call`` before it holds a
    successful ``initialize`` result and has sent ``notifications/initialized``, so an
    archive that carries only the ``initialize`` request cannot certify a console call
    that follows it. Replaced routes may still reopen their peer.

    Replies a request never claimed are held until the next request is sent, because the
    live client reads its stream only while it waits: at that moment the buffered reply is
    compared with the id being awaited, a smaller one is drained as a late reply under
    ``MAX_LATE_REPLIES``, and a larger one is the "unexpected response" it refuses.
    """
    active = None
    result = []
    opened = 0
    late = 0
    pending = []
    initialize_id = None
    replied = False
    notified = False

    def claim(expectation):
        """Settle buffered replies against the request id now being awaited."""
        nonlocal late
        if type(expectation) is not int:
            # Nothing the client would wait for: the live peer would answer a
            # server-initiated request here and keep reading, so the lines stay held.
            return
        buffered, pending[:] = list(pending), []
        for msg in buffered:
            # Peer.response rejects a reply whose id is not exactly an int, so 7.0
            # answering request 7 is not a reply the client would have accepted.
            require(type(msg.get("id")) is int, "tool reply id is not an integer")
            # A held line can only answer an earlier request. One that answers the request
            # about to be sent would have been received before that request was sent.
            require(msg["id"] < expectation,
                    f"unexpected response to {expectation}: reply {msg['id']} was already buffered")
            # One counter for the whole session: the live peer keeps every drained reply
            # in ``late_replies`` and never empties it between calls, so eight are allowed
            # and the ninth stops the request it was read during.
            require(late < MAX_LATE_REPLIES,
                    f"too many unanswered replies before response to {expectation}")
            late += 1

    for entry in frames:
        msg = json.loads(entry["text"], object_pairs_hook=lambda p: _unique(p, "stdio frame"))
        require(msg.get("jsonrpc") == "2.0", "non-protocol stdout")
        sent = entry["direction"] == "sent"
        require(sent or entry["direction"] == "received", "invalid frame direction")
        if sent and msg.get("method") == "initialize":
            opened += 1
            require(not single_session or opened == 1, "the console journey block spans more than one session")
            active = None
            # A stream line is read by one process only. Whatever the previous peer never
            # read died with it, so it is neither evidence for this session nor counted
            # against this session's ``late_replies``, which start empty on a replacement.
            pending.clear()
            late = 0
            initialize_id = msg.get("id") if type(msg.get("id")) is int else None
            # ``Peer.initialize`` waits for this id through the same reader, so a line
            # buffered before the handshake is drained there too.
            claim(initialize_id)
            replied = notified = False
        elif sent and msg.get("method") == "notifications/initialized":
            require(not single_session or (replied and not notified and "id" not in msg),
                    "expected one notification after the completed initialize handshake")
            notified = True
        elif sent and msg.get("method") == "tools/call":
            require(not single_session or opened == 1, "console tool call precedes initialize")
            require(not single_session or (replied and notified),
                    "console tool call precedes the completed initialize handshake")
            require(active is None and type(msg.get("id")) is int, "overlapping or invalid tool call")
            claim(msg["id"])
            active = {"request": msg, "response": None, "frames": [entry]}
            result.append(active)
        elif not sent and "method" not in msg and not replied and type(msg.get("id")) is int and msg["id"] == initialize_id:
            require(("result" in msg) != ("error" in msg), "invalid initialize reply")
            # An error reply is a terminal answer, but not an open session.
            replied = "result" in msg
        elif active is not None and not sent:
            active["frames"].append(entry)
            if "method" not in msg:
                require(type(msg.get("id")) is int, "tool reply id is not an integer")
                # The live client stops the request on a reply id above the waiting one
                # ("unexpected response to {request_id}"); a smaller id is the late reply
                # it drains and keeps. Replay has to make the same distinction, or it can
                # skip a reply the live client would have rejected and accept the next.
                require(msg["id"] <= active["request"]["id"],
                        f"unexpected response to {active['request']['id']}: a future reply id")
                if msg["id"] == active["request"]["id"]:
                    require(("result" in msg) != ("error" in msg), "invalid tool reply")
                    active["response"] = msg
                    active = None
                else:
                    require(late < MAX_LATE_REPLIES,
                            "too many unanswered replies before response to "
                            f"{active['request']['id']}")
                    late += 1
        elif not sent and "method" not in msg:
            # No request is outstanding, so the live client has not read this line yet.
            # It will read it inside the next wait, which is where ``claim`` settles it.
            pending.append(msg)
    return result


def grouped_side(rows, side):
    cases, journey, frames = {}, [], {}
    for row in rows:
        route = row["route"]
        require(row["side"] == side, "wrong peer in wire file")
        if "frames" in row:
            require(route not in frames, "duplicate raw frame block")
            # The console journey is one session on both peers; the source and file.json
            # routes may legitimately reopen a peer after an interrupted case.
            frames[route] = transactions(row["frames"], single_session=route == JOURNEY_ID)
        elif route == JOURNEY_ID:
            journey.append(row)
        else:
            require(row.get("case") and row["case"] not in cases, "missing or duplicate raw case")
            cases[row["case"]] = row
    require(set(frames) == {"search_source", "run_runtime_smoke/file.json", JOURNEY_ID}, "missing route frame block")
    return cases, journey, frames


def correlate(row, wire):
    """Bind a case row to its raw exchange, including a reply that arrived late.

    A call whose wait expired records ``response: None`` and keeps the reply it did
    receive under ``late``; the frames still carry both, because the peer drains a late
    reply through the same reader that records frames. Neither side is relaxed: a row
    that claims a reply the wire never carried is refused, and so is a row that drops a
    reply the wire did carry.

    This cannot decide *when* the reply arrived: an answer and a drained late reply look
    identical in the frames. ``reconcile_late_replies`` settles that against the session
    record, which is the only place the timing is written down.
    """
    require(row["request"] == wire["request"],
            "per-case request or reply differs from the actual wire exchange")
    late = row.get("late", [])
    require(isinstance(late, list), "late replies are not a list")
    if row["response"] is not None:
        require(encoded(row["response"]) == encoded(wire["response"]) and not late,
                "per-case request or reply differs from the actual wire exchange")
        return
    if not late:
        require(wire["response"] is None, "per-case request or reply differs from the actual wire exchange")
        return
    require(wire["response"] is not None and any(encoded(wire["response"]) == encoded(reply) for reply in late),
            "per-case request or reply differs from the actual wire exchange")


def checked_result(exchange):
    reply = exchange["response"]
    require(isinstance(reply, dict) and isinstance(reply.get("result"), dict) and "error" not in reply, "missing tool result")
    return reply["result"]


def require_bounded_search(body: dict) -> None:
    """A positive budget far below one tick must be answered as an expired deadline.

    Accepting a bare error, the zero-budget argument refusal or a partial result set
    here would let a peer that never bounded the search pass as bounded.
    """
    found = expired_budget(body)
    require(found["expired"],
            f"tiny positive budget was not reported as an expired deadline: {found['classification']}: {found['detail']}")
    require(found["partial_results"] is False, "a search that ran out of budget returned partial results")


def journey_facts(exchanges, measured):
    """Derive the one console journey from raw calls, keeping polls separate from assertions."""
    from .native_expression_consumer import (CANDIDATE_ASSERT_MATCH_LIMIT, CANDIDATE_OUTPUT_SEARCH_LIMIT,
        EXPRESSION_OUTPUT_PATTERN as pattern, FIXTURE_STDOUT, output_facts_norm, tool_facts)
    mapping = {}
    def expect(label, tool, **args):
        mapping[(tool, encoded(args))] = label
    expect("output_checkpoint", "output_checkpoint", name="parity")
    expect("stop", "stop_debug")
    expect("search_source_zero_timeout", "search_source", pattern="x", timeout_seconds=0)
    expect("search_source_expired_budget", "search_source", **timeout_probe_arguments())
    for key, p, context in (("search_output", "token", 1), ("search_output_invalid", "(", 0),
                            ("expression_search", pattern, 0), ("search_output_oversized", "x" * (CANDIDATE_OUTPUT_SEARCH_LIMIT + 1), 0)):
        expect(key, "search_output", pattern=p, context_lines=context)
    for key, req, denied, cap in (("required", ["PARITY_READY"], [], 5), ("forbidden", [], ["PARITY_FORBIDDEN"], 5),
                                  ("missing", ["PARITY_ABSENT_XYZ"], [], 5), ("invalid", ["("], [], 5),
                                  ("oversized_matches", ["PARITY_READY"], [], CANDIDATE_ASSERT_MATCH_LIMIT + 1)):
        expect("output_assert_since_" + key, "output_assert_since", checkpoint="parity", required=req, forbidden=denied, regex=True, max_matches=cap)
    expect("expression_assert", "output_assert_since", checkpoint="parity", required=[pattern], regex=True)
    for mode in ("default", "literal"):
        probe = {"kind": "output.since", "phase": "after", "checkpoint": "parity", "required": [pattern],
                 **({"max_matches": CANDIDATE_ASSERT_MATCH_LIMIT + 1} if mode == "default" else {"regex": False})}
        expect("smoke_" + mode, "run_runtime_smoke", plan={"schema": "netcoredbg.runtime_smoke.v2", "cases": [
            {"id": "expression-output", "transitions": [{"probes": [probe]}]}]})
    facts = {"available": True, "missingTools": None, "launched": False, "output_ready": False}
    ready = False
    for exchange in exchanges:
        name, args = (exchange["request"]["params"][k] for k in ("name", "arguments"))
        result = checked_result(exchange)
        body = tool_facts(result)
        if name == "start_debug":
            require("start" not in facts and "output_checkpoint" in facts
                    and args.get("program") == measured.provenance["files"]["fixture"]["path"], "wrong or repeated fixture launch")
            argv = args.get("args", [])
            require(args.get("pre_build") is False and len(argv) == 4 and argv[0] == "--stdout-lines" and basename(argv[1]) == "stdout.txt"
                    and argv[2:] == ["--hold-seconds", "120"] and args.get("cwd") == measured.provenance["fixture"]["cwd"], "wrong console fixture arguments")
            facts["start"] = body
            facts["launched"] = body.get("success") is True and result.get("isError") is not True
        elif name == "get_output":
            require(facts["launched"] and not args, "invalid output poll")
            text = console_text(body)
            ready |= all(line in text for line in (*FIXTURE_STDOUT, "PARITY_READY"))
            facts["output_ready"] = ready
        else:
            label = mapping.get((name, encoded(args)))
            require(label is not None and label not in facts, f"missing, unexpected or repeated {name} request")
            require(label == "output_checkpoint" or ready, "observed output before the fixture was ready")
            facts[label] = body
    require(set(mapping.values()) <= set(facts) and ready and exchanges[-1]["request"]["params"]["name"] == "stop_debug",
            "incomplete console journey")
    require_bounded_search(facts["search_source_expired_budget"])
    return output_facts_norm(facts)


def interrupted_cases(frames):
    """Case ids whose request never received a reply in one route frame block.

    The consumer keys a restart record by the corpus case id, while a ``search_source``
    call identifies its case by the file it was given. Both are reduced to the same id
    here, and a directory-qualified glob does not reduce to the bare case.
    """
    found = []
    for exchange in frames:
        if exchange["response"] is not None:
            continue
        arguments = exchange["request"]["params"]["arguments"]
        plan = arguments.get("plan")
        if isinstance(plan, dict):
            found.append(plan["cases"][0]["id"])
        else:
            require(isinstance(arguments.get("file_glob"), str), "interrupted call has no identifying argument")
            glob = arguments["file_glob"]
            found.append(glob[: -len(".cs")] if glob.endswith(".cs") else glob)
    return found


def route_restarts(measured, route, interrupted):
    """Require every replaced peer to be accounted for by the case that lost its reply.

    A peer that stopped answering leaves a session to clean up. The restart record is
    the only account of that session, so an interrupted call without one is unproven
    cleanup, and a restart record without an interrupted call describes nothing.
    """
    require(set(interrupted) == set(SIDES), f"{route}: interrupted cases are not reported for every side")
    for side in SIDES:
        rows = measured.cleanup["sides"][f"{side}/{route}"].get("restarts", [])
        require(all(isinstance(row, dict) and isinstance(row.get("case"), str) for row in rows),
                f"{side}/{route}: malformed restart record")
        replaced = sorted(row["case"] for row in rows)
        require(replaced == sorted(interrupted[side]),
                f"{side}/{route}: restarted sessions {replaced} do not match the interrupted calls {sorted(interrupted[side])}")


def reconcile_late_replies(measured, route, sides, cases):
    """A drained late reply is not a timely answer, even if its contents match."""
    require(measured.cleanup.get("schema") == CONSUMER_SCHEMA, "missing current cleanup schema")
    group = {"search_source": "source", "run_runtime_smoke/file.json": "jsonpath"}[route]
    timely = {}
    for side in SIDES:
        session = measured.cleanup["sides"][f"{side}/{group}"]
        require("lateReplies" in session,
                f"{side}/{route}: the session does not record the replies it drained late")
        late = session["lateReplies"]
        require(isinstance(late, list), f"{side}/{route}: late replies are not recorded as a list")
        require(all(isinstance(reply, dict) and "id" in reply for reply in late),
                f"{side}/{route}: a drained late reply is not a recorded reply message")
        late_ids = [reply["id"] for reply in late]
        require(all(type(reply_id) is int for reply_id in late_ids),
                f"{side}/{route}: a drained late reply has no integer request id")
        require(len(late_ids) == len(set(late_ids)), f"{side}/{route}: the same late reply is recorded twice")
        indexed, _, frames = sides[side]
        exchanges = frames[route]
        require(len(exchanges) == len(cases), f"{side}/{route}: wrong wire call count for late reply correlation")
        known = [exchange["request"]["id"] for exchange in exchanges]
        require(len(known) == len(set(known)),
                f"{side}/{route}: request ids are reused across sessions, so a late reply names no single call")
        require(set(late_ids) <= set(known), f"{side}/{route}: a late reply answers no call this route made")
        delayed = {reply["id"]: reply for reply in late}
        for case, exchange in zip(cases, exchanges, strict=True):
            item = indexed[case["id"]]
            reply_id = exchange["request"]["id"]
            if reply_id in delayed:
                require(encoded(delayed[reply_id]) == encoded(exchange["response"]),
                        f"{case['id']}: session late reply differs from the wire")
                require(item.get("response") is None,
                        f"{case['id']}: a reply drained after its wait expired is reported as the answer")
            else:
                require(not item.get("late"), f"{case['id']}: late reply absent from the session witness")
        # Wire bytes remain unchanged for correlation. Grade and restart accounting
        # both consume this separately timed view of those same exchanges.
        timely[side] = [{**wire, "response": None} if wire["request"]["id"] in delayed else wire for wire in exchanges]
    return timely


def verify_cleanup(measured, interrupted):
    from .native_expression_consumer import complete_cleanup
    from .native_expression_family import family_empty
    report = measured.cleanup
    family = report.get("kernelFamily")
    require(family_empty(measured.provenance.get("platform"), family)
            and family["observerPid"] == measured.provenance.get("consumerPid"), "incomplete owned process cleanup: kernel family")
    sides = report["sides"]
    require(set(sides) == set(SIDE_KEYS) and report.get("scratchRemoved") is True and report.get("scratchError") is None
            and report.get("remainingObservedProcesses") == 0 and complete_cleanup(SIDES, sides), "incomplete owned process cleanup")
    route_restarts(measured, "source", interrupted["source"])
    route_restarts(measured, "jsonpath", interrupted["jsonpath"])
    result = {}
    for side in SIDES:
        output = sides[f"{side}/output"]
        rows = output["observed"]
        require(set(output["roles"]) == {p["role"] for p in rows} and all(type(p.get("pid")) is int and p["pid"] > 0
                and p.get("create_time", 0) > 0 and p.get("executable") for p in rows), "missing actual process identities")
        require(any(p["role"] == "debugger" and p["executable"].casefold() == measured.provenance["files"]["debugger"]["path"].casefold() for p in rows),
                "stock adapter not observed")
        if side == "candidate":
            require(not any(basename(p["executable"]).lower().startswith(("python", "pypy")) for p in rows), "native session launched Python")
        result[side] = {"exit": output["exit_code"], "roles": output["roles"], "forced": output["forced_terminations"],
                        "remaining": output["remaining"],
                        "restarts": sorted(row["case"] for row in sides[f"{side}/jsonpath"].get("restarts", []))}
    return result


def grade(measured, expected, pinned):
    from . import native_expression_consumer as driver
    verify_pinned(measured, pinned)
    identity = verify_identity(measured, expected)
    assemblies = verify_package(measured, identity)
    semantics = verify_semantics(measured)
    sides = {s: grouped_side(measured.sided[s], s) for s in SIDES}
    stored = measured.cases["cases"]
    ids = [row["id"] for row in stored]
    expected_ids = [*semantics["ids"]["regex"], *semantics["ids"]["jsonpath"], JOURNEY_ID]
    require(ids == expected_ids and len(ids) == len(set(ids)) and all(set(data[0]) == set(ids[:-1]) for data in sides.values()), "wrong corpus row coverage or order")
    records = {row["id"]: row for row in stored}
    outcomes = {}
    timed = {}
    for family, route in (("regex", "search_source"), ("jsonpath", "run_runtime_smoke/file.json")):
        cases = measured.corpus[family]
        require(all(len(data[2][route]) == len(cases) for data in sides.values()), f"wrong wire call count for {route}")
        timed[route] = reconcile_late_replies(measured, route, sides, cases)
        for i, case in enumerate(cases):
            case_id = case["id"]
            gold = measured.golden[family][case_id]
            row = records[case_id]
            require(row["family"] == family and encoded(row["golden"]) == encoded(gold), "swapped corpus expectation")
            norms = []
            for side, (indexed, _, frames) in sides.items():
                item, wire = indexed[case_id], frames[route][i]
                correlate(item, wire)
                request = wire["request"]
                wanted = pinned_arguments(family, case)
                require(item["route"] == route and request["params"]["name"] == wanted["tool"] and pin_paths(request["params"]["arguments"]) == wanted["arguments"],
                        f"{case_id}: wrong public call")
                if family == "jsonpath":
                    from pathlib import PureWindowsPath, PurePosixPath
                    make = PureWindowsPath if expected.platform == "windows-x64" else PurePosixPath
                    probes = request["params"]["arguments"]["plan"]["cases"][0]["transitions"][0]["probes"]
                    require(make(probes[0]["path"]) == make(measured.cleanup["scratch"]) / side / "documents" / (case_id + ".json"), "JSON input path differs from fixture")
                wire = timed[route][side][i]
                if wire["response"] is None:
                    require(family == "jsonpath" and side == "reference" and case_id == "surrogate-key", "unanswered request")
                    # ``interrupted_json_call`` matches ``asyncio.TimeoutError``; on 3.10
                    # the builtin ``TimeoutError`` is a different class and would read as
                    # an ordinary transport error instead of the unanswered request.
                    norm = driver.interrupted_json_call(
                        case, request["params"], wire["frames"], asyncio.TimeoutError()
                    )["norm"]
                    require(norm["outcome"] == "unanswered_unicode_request" and item.get("inbound"), "missing actual server error notification")
                else:
                    norm = driver.regex_route_norm(checked_result(wire)) if family == "regex" else driver.jsonpath_reply_norm(wire["response"])
                require(encoded(norm) == encoded(item["norm"]) == encoded(row[side]), f"{case_id}: captured result disagrees with raw reply")
                norms.append(norm)
            if family == "regex":
                status, reasons = driver.regex_case_status(
                    gold, driver.golden_regex_capability(gold, case["text"]), *norms,
                    expected_file=driver.case_source_file(case),
                )
            else:
                status, reasons = driver.jsonpath_case_status(
                    gold, *norms, platform_supported=True, case=case
                )
            require(status in ("AGREE", "ROUTE_ONLY") and status == row["status"], f"{case_id}: {status}: {reasons}")
            outcomes[case_id] = {"family": family, "status": status, "reason": "; ".join(reasons) or "matched public and installed engine results"}
    result = {}
    requests = {}
    for side, (_, recorded, frames) in sides.items():
        found = frames[JOURNEY_ID]
        require(len(found) == len(recorded), "missing console call records")
        for claim, real in zip(recorded, found, strict=True): correlate(claim, real)
        result[side] = journey_facts(found, measured)
        require(encoded(result[side]) == encoded(records[JOURNEY_ID][side]), "reported console journey differs from actual replies")
        requests[side] = len(found)
    status, notes, _ = driver.output_journey_status(result["reference"], result["candidate"], driver.expected_token_lines(driver.FIXTURE_STDOUT))
    require(status == records[JOURNEY_ID]["status"] == "AGREE", f"console journey not qualified: {notes}")
    outcomes[JOURNEY_ID] = {"family": "output", "status": "AGREE", "reason": "both observed console journeys matched"}
    counted = {s: sum(r["status"] == s for r in outcomes.values()) for s in driver.STATUSES}
    manifest = measured.manifest
    require(measured.cases["summary"] == manifest["summary"] == counted and manifest["caseIds"] == ids and manifest["routesComplete"] is True
            and manifest["cleanupComplete"] is True and manifest["exitCode"] == 0, "capture summary does not match replay")
    interrupted = {
        "source": {side: interrupted_cases(rows) for side, rows in timed["search_source"].items()},
        "jsonpath": {side: interrupted_cases(rows) for side, rows in timed["run_runtime_smoke/file.json"].items()},
    }
    return {"identity": identity, "assemblies": assemblies, "semantics": semantics, "dispositions": outcomes,
            "journey": {"requests": requests, "facts": result}, "cleanup": verify_cleanup(measured, interrupted), "counts": counted, "routesComplete": True}


def observed_text(verdict: dict) -> dict[str, str]:
    """The two case sentences, shared by the trace and the logged receipt."""
    exempt = sorted(
        {row["reason"] for row in verdict["dispositions"].values() if row["status"] == "ROUTE_ONLY"}
    )
    return {
        "AC-008-1": (
            f"CPython {VERSIONS['python']} (Unicode {VERSIONS['unicode']}) and jsonpath-ng "
            f"{VERSIONS['jsonpath-ng']} produced {len(verdict['semantics']['ids']['regex'])} regex and "
            f"{len(verdict['semantics']['ids']['jsonpath'])} JSONPath rows; the installed assemblies "
            f"{verdict['assemblies']['core']['name']} and {verdict['assemblies']['stateless']['name']} "
            "reproduced every row exactly, including ordered matches, spans, capture slots, named groups, "
            "and error text with its position."
        ),
        "AC-008-2": (
            f"Both installed peers returned {verdict['counts']['AGREE']} agreeing public results and "
            f"{sum(1 for row in verdict['dispositions'].values() if row['status'] == 'ROUTE_ONLY')} "
            f"narrowly exempt observations ({', '.join(exempt) or 'none'}); the output journey answered "
            f"{verdict['journey']['requests']} calls across the two runs; matched effects, diagnostics and cleanup were replayed from the original evidence."
        ),
    }


def build_records(measured: Measured, verdict: dict, expected: Expected) -> dict[str, dict]:
    evidence = measured.evidence
    common = {
        "card": CARD,
        "platform": expected.platform,
        "sourceSha": expected.source_sha,
        "packageSha256": verdict["identity"]["packageSha256"],
        "hostSha256": verdict["identity"]["hostSha256"],
        "wheelSha256": DIGEST,
        "referenceCommit": RELEASE,
        "runId": expected.run_id,
        "attempt": expected.attempt,
        "jobId": expected.job_id,
        "sources": {
            name: {"path": name, "sha256": sha256(evidence / name)} for name in EVIDENCE_FILES
        },
    }
    semantics = verdict["semantics"]
    texts = observed_text(verdict)
    semantics_record = {
        **common,
        "records": [
            {
                "id": "AC-008-1",
                "observed": texts["AC-008-1"],
                "request": {
                    "corpus": {
                        "sha256": semantics["corpusSha256"],
                        "bytesSha256": semantics["corpusBytesSha256"],
                    },
                    "golden": {"sha256": semantics["goldenSha256"], "versions": semantics["versions"]},
                    "engine": {
                        "sha256": semantics["engineSha256"],
                        "sourceSha256": semantics["corpusSha256"],
                        "assemblies": verdict["assemblies"],
                    },
                    "families": {family: len(ids) for family, ids in semantics["ids"].items()},
                },
                "reference": {
                    "regex": measured.golden["regex"],
                    "jsonpath": measured.golden["jsonpath"],
                },
                "actual": {
                    "regex": measured.engine["regex"],
                    "jsonpath": measured.engine["jsonpath"],
                    "dispositions": {
                        case: {"status": row["status"], "reason": row["reason"]}
                        for case, row in sorted(verdict["dispositions"].items())
                        if row["family"] in ("regex", "jsonpath")
                    },
                },
            }
        ],
    }
    routes_record = {
        **common,
        "records": [
            {
                "id": "AC-008-2",
                "observed": texts["AC-008-2"],
                "request": {
                    "routes": ["search_source", "run_runtime_smoke/file.json", "output-journey"],
                    "journeyTools": list(REQUIRED_JOURNEY_TOOLS),
                    "reference": measured.provenance.get("files", {}).get("reference"),
                    "candidate": measured.provenance.get("files", {}).get("candidate"),
                    "debugger": measured.provenance.get("files", {}).get("debugger"),
                    "fixture": measured.provenance.get("files", {}).get("fixture"),
                    "serverInfo": measured.manifest.get("serverInfo"),
                },
                "reference": {
                    "dispositions": {
                        case: {"status": row["status"], "reason": row["reason"]}
                        for case, row in sorted(verdict["dispositions"].items())
                        if row["family"] != "output"
                    },
                    "outputJourney": verdict["journey"]["facts"]["reference"],
                },
                "actual": {
                    "dispositions": {
                        case: {"status": row["status"], "reason": row["reason"]}
                        for case, row in sorted(verdict["dispositions"].items())
                        if row["family"] != "output"
                    },
                    "outputJourney": verdict["journey"]["facts"]["candidate"],
                    "refusals": {
                        case: row.get("refusals")
                        for case, row in sorted(verdict["dispositions"].items())
                        if row.get("refusals")
                    },
                    "cleanup": verdict["cleanup"],
                },
            }
        ],
    }
    return {"traces/AC-008-1.json": semantics_record, "traces/AC-008-2.json": routes_record}


def receipt_line(verdict: dict, expected: Expected, archive_sha: str) -> dict:
    require(
        re.fullmatch("[0-9a-f]{64}", archive_sha or "") is not None,
        "missing evidence archive digest",
    )
    texts = observed_text(verdict)
    return {
        **verdict["identity"],
        "card": CARD,
        "assemblies": verdict["assemblies"],
        "corpusSha256": verdict["semantics"]["corpusSha256"],
        "goldenSha256": verdict["semantics"]["goldenSha256"],
        "engineSha256": verdict["semantics"]["engineSha256"],
        "coverage": COVERAGE,
        "ownedCleanup": True,
        "cases": [
            {
                "id": case_id,
                "status": "PRODUCT_WORKS",
                "observed": texts[case_id],
                "source": (
                    "traces/AC-008-1.json" if case_id == "AC-008-1" else "traces/AC-008-2.json"
                ),
            }
            for case_id in CASE_IDS
        ],
        "artifact": f"{CARD}-{expected.platform}-{expected.run_id}-{expected.attempt}",
        "archiveSha256": archive_sha,
        "routesComplete": verdict["routesComplete"],
        "caseSetSha256": digest(sorted(verdict["dispositions"])),
        "links": {
            "run": (
                f"https://github.com/{REPOSITORY}/actions/runs/{expected.run_id}"
                f"/attempts/{expected.attempt}"
            ),
            "job": (
                f"https://github.com/{REPOSITORY}/actions/runs/{expected.run_id}"
                f"/job/{expected.job_id}"
            ),
        },
    }


# ---------------------------------------------------------------------------- command


def cli(args: argparse.Namespace) -> int:
    evidence = args.evidence.resolve()
    package = args.package.resolve() if args.package else None
    if package is not None:
        require(package.is_file(), f"missing package: {package}")
    expected = Expected(
        platform=args.platform,
        source_sha=args.source_sha,
        run_id=args.run_id,
        attempt=args.attempt,
        job_id=args.job_id,
        runner_image=args.runner_image,
    )
    measured = measure(evidence, package)
    verdict = grade(measured, expected, TESTS / "fixtures")
    records = build_records(measured, verdict, expected)
    traces = evidence / "traces"
    if args.command == "capture":
        require(not traces.exists(), f"this evidence already carries traces: {traces}")
        require(verdict["routesComplete"], "the archived run does not cover every case")
        traces.mkdir()
        for name, record in records.items():
            save(evidence / name, record)
        exempt = sum(1 for row in verdict["dispositions"].values() if row["status"] == "ROUTE_ONLY")
        print(
            f"Captured {CARD} {args.platform}: AGREE={verdict['counts']['AGREE']} "
            f"ROUTE_ONLY={exempt} journey={verdict['journey']['requests']} requests"
        )
        return 0
    require(traces.is_dir(), f"no captured traces under {traces}")
    for name, record in records.items():
        require(
            encoded(load(evidence / name)) == encoded(record),
            f"archived {name} no longer matches the raw evidence",
        )
    require(verdict["routesComplete"], "the archived run does not cover every case")
    print(
        "NATIVE_REPLACEMENT_EVIDENCE "
        + json.dumps(receipt_line(verdict, expected, args.archive_sha256), sort_keys=True, separators=(",", ":"))
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("capture", "receipt"):
        sub = commands.add_parser(command)
        sub.add_argument("--evidence", type=Path, required=True)
        sub.add_argument("--platform", required=True, choices=sorted(PLATFORMS))
        sub.add_argument("--source-sha", required=True)
        sub.add_argument("--runner-image", required=True)
        sub.add_argument("--run-id", type=int, required=True)
        sub.add_argument("--attempt", type=int, required=True)
        sub.add_argument("--job-id", type=int, required=True)
        sub.add_argument("--package", type=Path, required=True)
        if command == "receipt":
            sub.add_argument("--archive-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        return cli(args)
    except ValueError as error:
        print(f"EVIDENCE_REJECTED: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
