"""Drive the installed reference and candidate MCP servers over real stdio for expression parity.

The corpus in ``tests/fixtures/native_expression_cases.json`` and the golden capture in
``tests/fixtures/native_expression_expected.json`` come from the separately installed
CPython 3.12.12 / jsonpath-ng 1.8.0 reference (``tests/native_expression_reference.py``),
so neither side of the comparison produces its own expectation. The golden capture is
also checked against itself before use: a substituted span, capture or selection fails
``golden_regex_consistency`` / ``golden_jsonpath_consistency`` and is reported.

Three public routes are exercised per family:

* ``search_source`` over real project files (regex match / no match / refusal),
* ``search_output`` plus ``output_checkpoint`` / ``output_assert_since`` over real
  debuggee stdout produced by ``tests/fixtures/NativeExpressionApp``,
* ``run_runtime_smoke`` ``file.json`` probes for JSONPath selection.

Every observation keeps the exact stdio request/response frames, and each row records
which golden fields a route *cannot* expose (spans, captures, match counts) as
``unobservedGoldenFields`` instead of silently claiming agreement. A route that
refuses an expression by design is reported as ``CONTROLLED_REFUSAL``; it is never
counted as parity.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import psutil

from .installed_reference_consumer import PROTOCOL, require
from .native_expression_family import consumer_family, family_empty
from .native_replacement_probe import RecordingWire

SCHEMA = "netcoredbg.native_expression_consumer.v3"
CLIENT = {"name": "native-expression-consumer", "version": "1"}
CALL_TIMEOUT = 90.0
BOOT_TIMEOUT = 45.0
# One budget, owned here. ``main`` cancels every in-flight session and finishes its
# cleanup inside ``SCENARIO_TIMEOUT``; the runner's watchdog waits out ``WATCHDOG_GRACE``
# beyond it, so a hard kill can only happen after the consumer's own orderly stop.
SCENARIO_TIMEOUT = 1500.0
WATCHDOG_GRACE = 300.0

# Public limits the probes exercise. The candidate documents these; the reference
# does not implement them, so an asymmetry is a finding, not parity.
CANDIDATE_OUTPUT_SEARCH_LIMIT = 256 * 1024
CANDIDATE_ASSERT_MATCH_LIMIT = 256

# A positive search budget the route cannot meet, plus a harmless literal that is
# absent from the fixture. Together they separate "the deadline expired" from
# "the argument was invalid" and from "the pattern simply did not match".
TIMEOUT_PROBE_PATTERN = "PARITY_ABSENT_TIMEOUT"
TIMEOUT_PROBE_SECONDS = 0.000001
TIMEOUT_PROBE_GLOB = "timeout-probe.cs"


def timeout_probe_arguments() -> dict[str, Any]:
    """The exact public arguments of the expired-budget probe, shared by every reader."""
    return {
        "pattern": TIMEOUT_PROBE_PATTERN,
        "file_glob": TIMEOUT_PROBE_GLOB,
        "timeout_seconds": TIMEOUT_PROBE_SECONDS,
        "max_results": 8,
    }

FIXTURE_STDOUT = (
    "alpha token beta",
    "TOKEN upper",
    "PARITY_FORBIDDEN marker",
    "trailing",
    "PAIR.☃:go-go",
)
EXPRESSION_OUTPUT_LINE = FIXTURE_STDOUT[-1]
EXPRESSION_OUTPUT_PATTERN = r"^PAIR\.\N{SNOWMAN}:(?P<word>go)-(?P=word)$"

# Variables a side must not inherit. An ambient Python module search would make the
# "installed reference" import whatever the operator's shell points at, and a pinned
# project root would override the roots the consumer advertises for its own scratch
# tree. HOME/USERPROFILE stay: the stock adapter resolves dbgshim through them.
FILTERED_ENVIRONMENT = (
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "PYTHONUSERBASE",
    "PYTHONSAFEPATH",
    "PYTHONEXECUTABLE",
    "__PYVENV_LAUNCHER__",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "CONDA_SHLVL",
    "NETCOREDBG_PROJECT_ROOT",
    "MCP_PROJECT_ROOT",
)

# A journey is only compared when every tool it calls is advertised by both sides.
REQUIRED_OUTPUT_TOOLS = (
    "get_output",
    "search_output",
    "output_checkpoint",
    "output_assert_since",
    "run_runtime_smoke",
    "start_debug",
    "stop_debug",
)

STATUSES = (
    "AGREE",
    "PARTIAL",
    "DIVERGENT",
    "CONTROLLED_REFUSAL",
    "ROUTE_ONLY",
    "UNREPRESENTABLE",
    "UNAVAILABLE",
    "SKIPPED",
)


# --------------------------------------------------------------------------- helpers


def same_path(left: str | Path, right: str | Path) -> bool:
    return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(
        str(Path(right).resolve())
    )


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def lone_surrogate(text: str) -> bool:
    return any("\ud800" <= character <= "\udfff" for character in text)


def tool_envelope(result: dict | None) -> tuple[dict, dict]:
    """Return ``(data, payload)`` for either result envelope shape."""
    result = result or {}
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        data = structured.get("data")
        return (data if isinstance(data, dict) else structured), structured
    content = result.get("content") or []
    if content and isinstance(content[0], dict) and isinstance(content[0].get("text"), str):
        try:
            payload = json.loads(content[0]["text"])
        except json.JSONDecodeError:
            return {}, {"text": content[0]["text"]}
        if isinstance(payload, dict):
            data = payload.get("data")
            return (data if isinstance(data, dict) else payload), payload
    return {}, {}


def refusal_text(result: dict | None, payload: dict) -> str:
    result = result or {}
    for key in ("error", "message", "reason"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    content = result.get("content") or []
    if content and isinstance(content[0], dict) and isinstance(content[0].get("text"), str):
        return content[0]["text"][:512]
    return ""


def is_refusal(result: dict | None, payload: dict) -> bool:
    result = result or {}
    if result.get("isError") is True:
        return True
    if isinstance(payload.get("error"), str) and payload["error"]:
        return True
    return payload.get("success") is False


# --------------------------------------------------------------------- golden checks


def golden_regex_consistency(case: dict, row: dict) -> list[str]:
    """Reject a golden row whose span/capture/text do not describe the same match.

    Python span indexes count code points, so the check slices the corpus text by
    code point, never by UTF-16 code unit.
    """
    problems: list[str] = []
    status = row.get("status")
    text = case.get("text") or ""
    if status == "no_match":
        if set(row) - {"status"}:
            problems.append("no_match row carries match fields")
        return problems
    if status == "invalid":
        for key in ("message", "position"):
            if key not in row:
                problems.append(f"invalid row lacks {key}")
        if not str(row.get("message") or "").strip():
            problems.append("invalid row has an empty message")
        return problems
    if status != "match":
        return [f"unknown golden status {status!r}"]
    span = row.get("span")
    if not (isinstance(span, list) and len(span) == 2 and all(type(item) is int for item in span)):
        return ["match row has no integer span"]
    start, end = span
    points = list(text)
    if not 0 <= start <= end <= len(points):
        return [f"span {span} is outside the corpus text length {len(points)}"]
    if "".join(points[start:end]) != row.get("text"):
        problems.append("span does not slice to the recorded match text")
    groups = row.get("groups")
    group_spans = row.get("groupSpans")
    named = row.get("named")
    if not isinstance(groups, list) or not isinstance(group_spans, list) or not isinstance(named, dict):
        return problems + ["match row lacks groups/groupSpans/named"]
    if len(groups) != len(group_spans):
        problems.append("groups and groupSpans lengths differ")
    for index, (value, group_span) in enumerate(zip(groups, group_spans)):
        if not (isinstance(group_span, list) and len(group_span) == 2):
            problems.append(f"groupSpans[{index}] is not a pair")
            continue
        g_start, g_end = group_span
        if g_start == -1 and g_end == -1:
            if value is not None:
                problems.append(f"groups[{index}] must be null for an unmatched group")
            continue
        if not 0 <= g_start <= g_end <= len(points):
            problems.append(f"groupSpans[{index}] is outside the corpus text")
            continue
        if "".join(points[g_start:g_end]) != value:
            problems.append(f"groupSpans[{index}] does not slice to groups[{index}]")
    for name, value in named.items():
        if value is not None and value not in groups:
            problems.append(f"named[{name!r}] is not one of the recorded groups")
    return problems


def golden_jsonpath_consistency(row: dict) -> list[str]:
    """Reject a golden selection whose flattened value contradicts its matches."""
    status = row.get("status")
    if status == "invalid":
        # NotImplementedError() has a real, empty message in jsonpath-ng.
        problems = [] if isinstance(row.get("message"), str) else ["invalid row has no string message"]
        if not isinstance(row.get("errorType"), str) or not row["errorType"].strip():
            problems.append("invalid row lacks errorType")
        return problems
    if status != "selected":
        return [f"unknown golden status {status!r}"]
    matches = row.get("matches")
    if not isinstance(matches, list):
        return ["selected row has no matches list"]
    expected = None if not matches else matches[0] if len(matches) == 1 else list(matches)
    if differences(row.get("value"), expected):
        return ["value does not match the recorded selections"]
    return []


# ------------------------------------------------------------------------ transport

# How many replies to earlier requests one session may still be holding unanswered.
# ``Peer.response`` drains them as evidence and refuses the one past this budget; the
# replay in the receipt enforces the same number per session, so both readings of one
# archive agree on whether the run stayed inside what the client would accept.
MAX_LATE_REPLIES = 8


class Peer(RecordingWire):
    """RecordingWire that also answers server-initiated requests (roots/list)."""

    def __init__(self, process: asyncio.subprocess.Process, roots: Path):
        super().__init__(process)
        self.roots = roots
        self.server_requests: list[dict] = []
        self.tools: list[str] | None = None
        # Replies to requests whose wait already expired. They are kept as evidence
        # and drained by id, so one timed-out call cannot desynchronise the session.
        self.late_replies: list[dict] = []

    async def load_tools(self) -> list[str]:
        """Record the advertised tool names. A missing route is real evidence."""
        _, order, _ = await self.catalog("tools/list", "tools", "name")
        self.tools = list(order)
        return self.tools

    def advertises(self, name: str) -> bool | None:
        """``None`` when the catalog itself was not observable."""
        return None if self.tools is None else name in self.tools

    async def answer(self, message: dict) -> None:
        self.server_requests.append(message)
        if message.get("method") == "roots/list":
            await self.send(
                id=message["id"],
                result={
                    "roots": [
                        {"uri": Path(self.roots).resolve().as_uri(), "name": "expression fixture"}
                    ]
                },
            )
            return
        await self.send(
            id=message["id"], error={"code": -32601, "message": "unsupported by consumer"}
        )

    async def response(self, request_id: int) -> dict:
        while True:
            message = await self.receive()
            if "method" in message:
                if "id" in message:
                    await self.answer(message)
                continue
            reply_id = message.get("id")
            if type(reply_id) is int and reply_id < request_id:
                # The request ids increase by one, so a smaller id is a reply to a
                # call whose wait already expired. Draining it here keeps the next
                # request readable and keeps the reply itself as evidence.
                require(
                    len(self.late_replies) < MAX_LATE_REPLIES,
                    f"too many unanswered replies before response to {request_id}",
                )
                self.late_replies.append(message)
                continue
            require(
                type(reply_id) is int and reply_id == request_id,
                f"unexpected response to {request_id}: {sorted(message)}",
            )
            require(
                ("result" in message) != ("error" in message),
                "response must have exactly one outcome",
            )
            return message

    async def initialize(self) -> dict:
        result = await self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "clientInfo": CLIENT,
                "capabilities": {"roots": {}},
            },
        )
        await self.send(method="notifications/initialized", params={})
        return result

    async def call_raw(self, name: str, arguments: dict) -> dict:
        return await self.call("tools/call", {"name": name, "arguments": arguments})


class Owned:
    """Pin exact process identities for one spawned server, then prove their death.

    Fresh psutil reads are not an atomic ownership primitive: this rejects observed
    reuse/reparenting and never signals a PID it did not admit.
    """

    MAX = 48

    def __init__(self, executable: Path, debugger: Path, fixture: Path) -> None:
        self.executable = executable
        self.debugger = debugger
        self.fixture = fixture
        client = psutil.Process()
        self.client = (client.pid, client.create_time())
        self.rows: dict[tuple[int, float], dict[str, Any]] = {}

    @staticmethod
    def live(identity: tuple[int, float]) -> psutil.Process | None:
        try:
            process = psutil.Process(identity[0])
            if process.create_time() != identity[1] or process.status() == psutil.STATUS_ZOMBIE:
                return None
            return process if process.is_running() else None
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return None

    def admit(self, parent: tuple[int, float], process: psutil.Process) -> None:
        identity = (process.pid, process.create_time())
        if identity == parent:
            return
        previous = self.rows.get(identity)
        if previous is not None:
            # Between fork and exec the debugger's child still has its parent's image.
            # Only that duplicate is provisional. Keep the bound server and any interpreter evidence.
            if (os.name != "posix" or previous["parent"] != parent or previous["role"] != "debugger"
                    or self.rows.get(parent, {}).get("role") != "debugger"):
                return
            current = self.live(identity)
            if current is None or current.exe() == previous["executable"]:
                return
            process = current
        elif len(self.rows) >= self.MAX:
            raise ValueError("owned process inventory exceeded its bound")
        if identity[1] < parent[1] or process.ppid() != parent[0]:
            raise ValueError(f"PID {process.pid} is not the immediate child of its parent")
        if self.live(parent) is None or self.live(identity) is None:
            raise ValueError(f"PID {process.pid} identity changed during admission")
        self.rows[identity] = {
            "pid": identity[0],
            "create_time": identity[1],
            "role": self.role(process),
            "executable": process.exe(),
            "parent": parent,
        }

    def role(self, process: psutil.Process) -> str:
        executable = process.exe()
        if same_path(executable, self.executable):
            return "server"
        if same_path(executable, self.debugger):
            return "debugger"
        try:
            arguments = process.cmdline()
        except (psutil.AccessDenied, psutil.ZombieProcess, OSError):
            arguments = []
        # The adapter launches a managed target as ``dotnet exec <assembly>``, so the
        # target name is an argument, not the image name.
        if any(Path(arg).is_absolute() and same_path(arg, self.fixture) for arg in arguments) or same_path(
            executable, self.fixture.with_suffix(".exe" if os.name == "nt" else "")
        ):
            return "debuggee"
        return "descendant"

    def bind(self, pid: int) -> None:
        # This PID comes from our successful subprocess creation, not a scan for
        # similar images. A POSIX console script runs under its shebang interpreter.
        process = psutil.Process(pid)
        self.admit(self.client, process)
        self.rows[(pid, process.create_time())]["role"] = "server"

    def capture(self) -> None:
        queue = list(self.rows)
        seen: set[tuple[int, float]] = set()
        index = 0
        while index < len(queue):
            identity = queue[index]
            index += 1
            if identity in seen:
                continue
            seen.add(identity)
            process = self.live(identity)
            if process is None:
                continue
            try:
                children = process.children(recursive=False)
            except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError):
                continue
            for child in children:
                try:
                    self.admit(identity, child)
                    child_identity = (child.pid, child.create_time())
                except (
                    psutil.NoSuchProcess,
                    psutil.ZombieProcess,
                    psutil.AccessDenied,
                    OSError,
                    ValueError,
                ):
                    continue
                if child_identity not in seen:
                    queue.append(child_identity)

    def expected_image(self, process: psutil.Process) -> str | None:
        """The role an executable *looks* like, without granting any authority."""
        try:
            executable = process.exe()
        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError):
            return None
        if same_path(executable, self.debugger):
            return "debugger"
        if same_path(executable, self.fixture) or same_path(
            executable, self.fixture.with_suffix(".exe" if os.name == "nt" else "")
        ):
            return "debuggee"
        return None

    def lookalikes(self) -> dict[str, Any]:
        """Read, never signal, this run's children that look like its targets.

        A matching image name is not ownership. On Linux a target outlives its server
        only by being reparented (to PID 1 unless this process is a subreaper); on
        Windows it is not reparented to Python at all. So a scan of our own children
        cannot prove that every descendant is gone, and a process this run did not
        admit through its immediate parent is never signalled here. The scan reports
        what it saw; any unadmitted lookalike makes cleanup unconfirmed.
        """
        root = self.live(self.client)
        if root is None:
            return {"performed": False, "error": "own process identity changed", "suspects": []}
        try:
            candidates = root.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError) as error:
            return {"performed": False, "error": repr(error), "suspects": []}
        suspects: list[dict[str, Any]] = []
        for candidate in candidates:
            try:
                identity = (candidate.pid, candidate.create_time())
                if identity in self.rows:
                    continue
                role = self.expected_image(candidate)
                if role is None:
                    continue
                suspects.append(
                    {
                        "pid": identity[0],
                        "create_time": identity[1],
                        "role": role,
                        "signal_sent": False,
                    }
                )
            except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError):
                continue
        return {"performed": True, "error": None, "suspects": suspects}

    def observe(self) -> list[dict[str, Any]]:
        self.capture()
        return [
            {key: value for key, value in row.items() if key != "parent"}
            for row in self.rows.values()
        ]

    def cleanup(self) -> dict[str, Any]:
        self.capture()
        forced = 0
        for role in ("debuggee", "debugger", "descendant", "server"):
            for identity, row in self.rows.items():
                if row["role"] != role:
                    continue
                process = self.live(identity)
                if process is None:
                    continue
                try:
                    process.kill()
                    forced += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if all(self.live(identity) is None for identity in self.rows):
                break
            time.sleep(0.05)
        alive = [identity for identity in self.rows if self.live(identity) is not None]
        # Every process named here was admitted through an observed immediate parent
        # and is signalled only through that identity; the scan that follows reads
        # image-name lookalikes and never signals them.
        lookalike_report = self.lookalikes()
        return {
            "observed_total": len(self.rows),
            "observed": list(self.rows.values()),
            "roles": sorted({row["role"] for row in self.rows.values()}),
            "forced_terminations": forced,
            "remaining": len(alive),
            "remaining_identities": [list(identity) for identity in alive],
            # Zero forced and zero unowned suspects are separate claims: a run can
            # prove it signalled nothing without proving no unrelated image survived.
            "lookalike_scan": lookalike_report,
            "unowned_suspects": len(lookalike_report.get("suspects") or []),
        }


# -------------------------------------------------------------------- route norms


# Search-source refusals come in two shapes that must not be merged: a pattern the
# dialect rejects, and a route that is not there at all. Both sides word a pattern
# error differently, so only the kind is compared, never the message.
PATTERN_REFUSAL_MARKERS = (
    "unterminated",
    "unbalanced parenthesis",
    "missing )",
    "look-behind",
    "lookbehind",
    "bad escape",
    "character name",
    "nothing to repeat",
    "multiple repeat",
    "bad character range",
    "bad character in group name",
    "missing group name",
    "unknown group name",
    "invalid group name",
    "unknown extension",
    "unsupported extension",
)


def refusal_kind(detail: str) -> str:
    lowered = detail.lower()
    if "unknown tool" in lowered:
        return "unavailable"
    if any(marker in lowered for marker in PATTERN_REFUSAL_MARKERS):
        return "invalid_pattern"
    # A budget that expired is its own outcome. It is not an invalid argument, and
    # it is not a plain refusal: a positive deadline that ran out says the route
    # reached its own limit, which invalid-input refusal does not prove. The two
    # peers word it differently ("exceeded 0.00s timeout" / "exceeded its
    # cooperative timeout"), so the kind is matched on those two words only.
    if "exceeded" in lowered and "timeout" in lowered:
        return "deadline_exceeded"
    return "refused"


def regex_route_norm(result: dict | None) -> dict[str, Any]:
    """Collapse a ``search_source`` result to what that route can actually show."""
    data, payload = tool_envelope(result)
    if result is None:
        return {"outcome": "transport_error", "detail": "no response"}
    if is_refusal(result, payload):
        detail = refusal_text(result, payload)
        return {"outcome": refusal_kind(detail), "detail": detail}
    results = data.get("results")
    if not isinstance(results, list):
        return {"outcome": "unreadable", "detail": json.dumps(payload)[:256]}
    if type(data.get("count")) is not int or data["count"] != len(results) or not all(
        isinstance(row, dict) and isinstance(row.get("file"), str) and type(row.get("line")) is int
        and isinstance(row.get("context"), str) for row in results
    ):
        return {"outcome": "unreadable", "detail": "invalid source row or reported result count"}
    if not results:
        return {"outcome": "no_match", "count": 0}
    first = results[0] if isinstance(results[0], dict) else {}
    return {
        "outcome": "match",
        "count": len(results),
        "rows": [{key: row[key] for key in ("file", "line", "context")} for row in results],
        "line": first.get("line"),
        "context": first.get("context"),
    }


def golden_regex_capability(golden: dict, text: str) -> dict[str, Any]:
    """State which golden facts the line-oriented source route cannot expose."""
    unobserved: list[str] = []
    if golden.get("status") == "match":
        unobserved = ["span", "text", "groups", "groupSpans", "named"]
        if golden.get("text") == "":
            unobserved.append("zero-width match length")
    blockers: list[str] = []
    if lone_surrogate(text) or lone_surrogate(golden.get("text") or ""):
        blockers.append("UNREPRESENTABLE_UTF8_SOURCE")
    if any(character in text for character in "\n\r\u2028\u2029\x85"):
        # The route splits the file into lines, so a pattern that spans a line break
        # cannot be observed there at all; this is a route limit, not a result.
        blockers.append("UNREPRESENTABLE_LINE_ORIENTED")
    return {"unobserved": unobserved, "blockers": blockers}


def regex_case_status(
    golden: dict,
    capability: dict,
    reference: dict,
    candidate: dict,
    expected_file: str | None = None,
) -> tuple[str, list[str]]:
    sides = (("reference", reference), ("candidate", candidate))
    unavailable = [label for label, facts in sides if facts["outcome"] == "unavailable"]
    if unavailable:
        return "UNAVAILABLE", [f"{', '.join(unavailable)} does not advertise search_source"]
    unobserved = [
        f"{label} {facts['outcome']}: {facts.get('detail')}"
        for label, facts in sides
        if facts["outcome"] in ("transport_error", "unreadable")
    ]
    if unobserved:
        return "PARTIAL", ["the route was not observable: " + "; ".join(unobserved)]
    # A row must come from the file the case actually asked for. Comparing the two
    # sides' ``file`` values only proves they agree with each other: a pair of
    # identical answers from another file would still name the wrong case. This is
    # checked before any branch can call the two answers equal.
    if expected_file is not None:
        stray = sorted({
            row.get("file")
            for _, facts in sides
            for row in facts.get("rows") or []
            if isinstance(row, dict) and row.get("file") != expected_file
        }, key=str)
        if stray:
            return "DIVERGENT", [
                "matched rows come from "
                f"{', '.join(map(str, stray))}, not the requested {expected_file}"
            ]
    if capability["blockers"]:
        # Compare the actual file route, not the whole-memory regex result. The
        # latter remains a separate requirement for the installed engine probe.
        if reference["outcome"] in ("match", "no_match") and not differences(reference, candidate):
            return "ROUTE_ONLY", list(capability["blockers"])
        return "DIVERGENT", ["line-oriented search differed or no valid result was observed"]
    expected = {"match": "match", "no_match": "no_match", "invalid": "refused"}[golden["status"]]
    notes: list[str] = []
    if expected == "refused":
        for label, facts in sides:
            if facts["outcome"] not in ("invalid_pattern", "refused"):
                notes.append(f"{label} {facts['outcome']} != golden refused")
        if notes:
            return "DIVERGENT", notes
        kinds = {facts["outcome"] for _, facts in sides}
        if len(kinds) > 1:
            return "PARTIAL", [
                "both refuse, but only one as a pattern error: " + ", ".join(sorted(kinds))
            ]
        if reference["outcome"] != "invalid_pattern":
            return "PARTIAL", ["neither side produced a regex diagnostic"]
        if reference.get("detail") != candidate.get("detail") or golden.get("message") not in (reference.get("detail") or ""):
            return "DIVERGENT", ["public regex reason or offset differs from the released diagnostic"]
        return "AGREE", []
    for label, facts in sides:
        if facts["outcome"] != expected:
            notes.append(f"{label} {facts['outcome']} != golden {expected}")
    if notes:
        return "DIVERGENT", notes
    # The route returns one row per matching line, so the line and the trimmed
    # context are comparable; equality of counts is a route fact, not a golden one.
    for label, facts in sides:
        if facts.get("line") != reference.get("line"):
            notes.append(f"{label} matching line differs")
        if facts.get("context") != reference.get("context"):
            notes.append(f"{label} matched line text differs")
    if reference.get("rows") != candidate.get("rows") or reference.get("count") != candidate.get("count"):
        notes.append("ordered source rows or counts differ")
    if notes:
        return "DIVERGENT", notes
    return "AGREE", []


def tool_facts(result: dict | None) -> dict[str, Any]:
    """Merge the envelope and its ``data`` into one comparable fact dictionary.

    Both sides answer ``{state, next_actions, message, data}`` with the tool payload
    under ``data``, and both place a refusal under a top-level ``error``. Keeping the
    envelope here as well means a refusal stays visible after the merge.

    ``isError`` is the outer transport-level refusal bit. A per-tool ``error`` inside a
    successful result and ``isError: true`` around an otherwise complete payload are
    different claims, and only the latter says the call itself failed. Both are kept.
    """
    data, payload = tool_envelope(result)
    outer = (result or {}).get("isError")
    if outer is None:
        return {**payload, **data}
    return {**payload, **data, "isError": outer is True}


def jsonpath_route_norm(result: dict | None) -> dict[str, Any]:
    """Classify a ``run_runtime_smoke`` file.json observation by public reason."""
    data, payload = tool_envelope(result)
    if result is None:
        return {"outcome": "transport_error", "detail": "no response"}
    content = result.get("content")
    if (result.get("isError") is False and result.get("structuredContent") is None
            and isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "text"
            and set(payload) == {"error", "state", "next_actions", "message"}
            and all(isinstance(payload[k], str) for k in ("error", "state", "message"))
            and isinstance(payload["next_actions"], list) and all(isinstance(a, str) for a in payload["next_actions"])
            and refusal_kind(payload["error"]) != "unavailable"
            and "unpaired Unicode surrogate" not in payload["error"] and "UnicodeEncodeError" not in payload["error"]):
        return {"outcome": "application_error", **payload}
    if is_refusal(result, payload):
        detail = refusal_text(result, payload)
        if ("UnicodeEncodeError" in detail and "surrogates not allowed" in detail) or "unpaired Unicode surrogate" in detail:
            return {"outcome": "unicode_transport_refusal", "detail": detail}
        return {
            "outcome": "unavailable" if refusal_kind(detail) == "unavailable" else "transport_error",
            "detail": detail,
        }
    try:
        probe = data["cases"][0]["transitions"][0]["probes"]["after"][0]
    except (KeyError, IndexError, TypeError):
        status = data.get("status")
        reason = str(data.get("reason") or payload.get("reason") or "")
        if status in ("INVALID_SETUP", "BLOCKED"):
            if "Windows-only" in reason:
                return {"outcome": "unsupported_platform", "detail": reason}
            if "only simple dotted identifier JSONPath" in reason:
                return {"outcome": "unsupported_expression", "detail": reason}
            return {"outcome": "unsupported_expression", "detail": reason}
        return {"outcome": "transport_error", "detail": json.dumps(payload)[:256]}
    status = probe.get("status")
    reason = str(probe.get("reason") or "")
    if status == "PASS":
        return {"outcome": "accepted", "value": probe.get("value")}
    if "unpaired Unicode surrogate" in reason:
        return {"outcome": "unicode_transport_refusal", "detail": reason}
    if "jsonpath evaluation failed" in reason:
        return {"outcome": "invalid_expression", "detail": reason, "error": probe.get("error"), "expression": probe.get("jsonpath")}
    if "only simple dotted identifier JSONPath" in reason:
        return {"outcome": "unsupported_expression", "detail": reason}
    if "Windows-only" in reason or "Windows drive" in reason:
        return {"outcome": "unsupported_platform", "detail": reason}
    if status == "BLOCKED":
        return {"outcome": "unsupported_expression", "detail": reason}
    return {"outcome": "failed", "detail": reason or json.dumps(probe)[:256]}


def jsonpath_reply_norm(reply):
    if "error" not in reply:
        return jsonpath_route_norm(reply.get("result"))
    error = reply["error"]
    code, detail = error.get("code"), error.get("message")
    if code == -32602 and detail == "Runtime smoke input contains an unpaired Unicode surrogate.":
        return {"outcome": "unicode_transport_refusal", "code": code, "detail": detail}
    return {"outcome": "protocol_error", "code": code, "detail": detail}


def windows_or_linux() -> bool:
    return os.name == "nt" or sys.platform == "linux"


# The labels the qualification actually runs on. ``family_empty`` reads only these two,
# so the recorded platform must be one of them: ``sys.platform`` reports ``win32`` and
# ``linux``, which no cleanup check accepts.
PLATFORM_LABELS = {
    ("win32", "AMD64"): "windows-x64",
    ("win32", "x86_64"): "windows-x64",
    ("linux", "x86_64"): "linux-x64",
    ("linux", "AMD64"): "linux-x64",
}


def canonical_platform(label: str | None = None) -> str:
    """Resolve the evidence platform label, refusing an unrecognised explicit one.

    An omitted label is computed from the host so a clean local run is not failed by a
    label nothing reads. An explicit label is validated here, before any server starts,
    rather than after a whole scenario has been observed under a name no check accepts.
    """
    if label is None:
        resolved = PLATFORM_LABELS.get((sys.platform, platform.machine()))
        if resolved is None:
            raise ValueError(
                f"unsupported host for expression qualification: {sys.platform}/{platform.machine()}"
            )
        return resolved
    require(label in set(PLATFORM_LABELS.values()), f"unknown platform label: {label}")
    require(PLATFORM_LABELS.get((sys.platform, platform.machine())) == label,
            f"platform label {label} does not describe this host ({sys.platform}/{platform.machine()})")
    return label


def jsonpath_case_status(
    golden: dict, reference: dict, candidate: dict, platform_supported: bool, case: dict | None = None
) -> tuple[str, list[str]]:
    # A route that is absent, or that refuses because of the platform, is never parity:
    # the golden row describes a selection neither side performed here.
    if case and candidate["outcome"] == "unicode_transport_refusal" and golden["status"] == "selected":
        if (case["id"] == "surrogate-value" and reference["outcome"] == "unicode_transport_refusal"
                and isinstance(golden.get("value"), str) and lone_surrogate(golden["value"])):
            return "ROUTE_ONLY", ["both installed peers explicitly refused to serialize the selected surrogate; compare exact engine value"]
        if (case["id"] == "surrogate-key" and reference["outcome"] == "unanswered_unicode_request"
                and lone_surrogate(case["expression"]) and golden.get("matches") == [7]):
            return "ROUTE_ONLY", ["released peer logged an internal error without replying; native peer explicitly refused the invalid MCP scalar; compare engine selection"]
    if candidate["outcome"] == "unavailable":
        return "UNAVAILABLE", ["candidate does not advertise run_runtime_smoke"]
    if reference["outcome"] == "unavailable":
        return "UNAVAILABLE", ["reference does not advertise run_runtime_smoke"]
    if candidate["outcome"] == "unsupported_platform":
        if platform_supported:
            return "DIVERGENT", ["candidate refused the file.json route on a supported platform"]
        return "CONTROLLED_REFUSAL", [
            "candidate file.json route is Windows-only and refused on this platform"
        ]
    if reference["outcome"] == "unsupported_platform":
        if candidate["outcome"] == "unsupported_platform":
            return "CONTROLLED_REFUSAL", ["both sides refuse file.json on this platform"]
        return "DIVERGENT", ["reference refused the file.json route by platform"]
    if not platform_supported and candidate["outcome"] == "unsupported_expression":
        return "CONTROLLED_REFUSAL", [
            "candidate file.json route is unavailable on this platform"
        ]
    unobserved = [
        f"{label} {facts['outcome']}: {facts.get('detail')}"
        for label, facts in (("reference", reference), ("candidate", candidate))
        if facts["outcome"] in ("transport_error", "protocol_error", "failed")
    ]
    if unobserved:
        return "PARTIAL", ["the route was not observable: " + "; ".join(unobserved)]
    if golden["status"] == "invalid":
        if golden.get("errorType") in {"IndexError", "ValueError", "TypeError", "KeyError", "AttributeError", "NotImplementedError"}:
            # File cases run before any launch. Both peers must return the complete released idle error.
            error = golden["message"]
            expected = {"outcome": "application_error", "error": error, "state": "idle",
                        "next_actions": ["start_debug", "attach_debug", "get_progress"],
                        "message": f"Error: {error}. Try one of the suggested next_actions."}
            if reference == expected and candidate == expected:
                return "AGREE", []
            return "DIVERGENT", ["file evaluation did not return the released idle application error and recovery actions"]
        problems = []
        if reference["outcome"] not in ("invalid_expression", "unsupported_expression"):
            problems.append(f"reference {reference['outcome']} != invalid expression")
        if candidate["outcome"] not in ("invalid_expression", "unsupported_expression"):
            problems.append(f"candidate {candidate['outcome']} != invalid expression")
        if problems:
            return "DIVERGENT", problems
        if candidate["outcome"] == "unsupported_expression":
            # The candidate never parsed the expression, so it cannot confirm the
            # dialect error the golden grammar recorded.
            return "PARTIAL", ["candidate refused the grammar, not the expression"]
        if reference["outcome"] != candidate["outcome"]:
            return "PARTIAL", [
                f"both refuse, as {reference['outcome']} vs {candidate['outcome']}"
            ]
        if reference.get("error") != golden.get("message") or candidate.get("error") != reference.get("error"):
            return "DIVERGENT", ["public JSONPath diagnostic differs from the frozen parser"]
        if case and any(side.get("expression") != case["expression"] for side in (reference, candidate)):
            return "DIVERGENT", ["public error identifies a different JSONPath expression"]
        return "AGREE", []
    notes: list[str] = []
    if reference["outcome"] != "accepted":
        notes.append(f"reference {reference['outcome']} != golden selected")
    if candidate["outcome"] != "accepted":
        notes.append(f"candidate {candidate['outcome']} != golden selected")
    if notes:
        return "DIVERGENT", notes
    if differences(reference.get("value"), golden.get("value")):
        notes.append("reference value differs from golden")
    if differences(candidate.get("value"), golden.get("value")):
        notes.append("candidate value differs from golden")
    if notes:
        return "DIVERGENT", notes
    if golden.get("value") is None:
        return "ROUTE_ONLY", ["the route cannot distinguish no selection from a selected null; compare engine matches"]
    return "AGREE", []


# --------------------------------------------------------------------- case planning


def failed_rows(plan: Iterable[dict], detail: str) -> dict[str, Any]:
    """Rows for every case of a route whose side never became observable."""
    return {
        case["id"]: {
            "request": None,
            "response": None,
            "norm": {"outcome": "unavailable", "detail": detail},
        }
        for case in plan
    }


def sent_pattern(row: dict) -> Any:
    """Return the exact pattern string put on the wire for a source-search case."""
    request = row.get("request")
    if not isinstance(request, dict):
        return None
    params = request.get("params")
    arguments = params.get("arguments") if isinstance(params, dict) else None
    return arguments.get("pattern") if isinstance(arguments, dict) else None


def planned_regex(cases: Iterable[dict]) -> list[dict]:
    plan = []
    for case in cases:
        pattern = case.get("pattern") or ""
        plan.append(
            {
                "id": case["id"],
                "pattern": pattern,
                # The public route has no case-insensitive switch, so the consumer adds
                # the inline flag itself and records that it did.
                "pattern_sent": "(?i)" + pattern if case.get("ignoreCase") else pattern,
                "text": case.get("text") or "",
                "ignore_case_expanded": bool(case.get("ignoreCase")),
            }
        )
    return plan


def case_source_file(case: dict) -> str:
    """The single source file a ``search_source`` case is asked to search.

    The probe writes exactly this name and sends it as ``file_glob``; the same name is
    the only one a matching row may come from.
    """
    return f"{case['id']}.cs"


def write_source_case(project: Path, case: dict) -> Path:
    path = project / case_source_file(case)
    # Invalid source bytes exercise the real reader’s replacement policy. This
    # byte representation is distinct from the in-memory lone-surrogate case.
    path.write_bytes((case["text"] + "\n").encode("utf-8", errors="surrogatepass"))
    return path


def write_json_document(scratch: Path, case: dict) -> Path:
    path = scratch / "documents" / f"{case['id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    # ensure_ascii keeps a lone surrogate as an escape sequence: the file stays valid
    # UTF-8 and the surrogate reaches the parser as data, not as a decode failure.
    path.write_text(json.dumps(case["document"], ensure_ascii=True), encoding="utf-8")
    return path


def file_json_plan(case: dict, document: Path) -> dict:
    return {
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
                                "path": str(document),
                                "jsonpath": case["expression"],
                            }
                        ],
                    }
                ],
            }
        ],
    }


# ------------------------------------------------------------------------- processes


def side_environment(debugger: Path, dotnet_dir: Path) -> dict[str, str]:
    """Retain the stock adapter's profile and runtime, not the runner's tools or tokens."""
    keep = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL")
    environment = {key: os.environ[key] for key in keep if key in os.environ}
    path = [str(dotnet_dir)]
    if os.name == "nt":
        path.append(str(Path(os.environ["SystemRoot"]) / "System32"))
    environment.update(PATH=os.pathsep.join(path), DOTNET_ROOT=str(dotnet_dir), NETCOREDBG_PATH=str(debugger),
                       DOTNET_CLI_TELEMETRY_OPTOUT="1", PYTHONNOUSERSITE="1", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    return environment


def spawn_options() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


async def spawn(
    executable: Path, arguments: list[str], scratch: Path, debugger: Path, fixture: Path
) -> tuple[asyncio.subprocess.Process, Owned]:
    require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp", "installed expression peers require an isolated hosted worker")
    runtime = shutil.which("dotnet")
    require(runtime is not None, "hosted fixture runtime is unavailable")
    owned = Owned(executable.resolve(), debugger.resolve(), fixture.resolve())
    process = await asyncio.create_subprocess_exec(
        str(executable),
        *arguments,
        cwd=str(scratch),
        env=side_environment(debugger, Path(runtime).resolve().parent),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=16 * 1024 * 1024,
        **spawn_options(),
    )
    async def drain_stderr():
        tail = bytearray()
        while block := await process.stderr.read(8192):
            tail.extend(block)
            del tail[:-2048]
        return bytes(tail)

    owned.diagnostics = asyncio.create_task(drain_stderr())
    try:
        owned.bind(process.pid)
        if "--legacy-compat" in arguments:
            require(same_path(psutil.Process(process.pid).exe(), executable), "candidate process is not the installed apphost")
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        await owned.diagnostics
        raise
    return process, owned


async def close(process: asyncio.subprocess.Process, owned: Owned) -> dict:
    # Preserve the identifiable tree before EOF. The separate kernel-family witness
    # also detects late children that sampling never admitted.
    before_exit = owned.observe()
    if process.stdin is not None and not process.stdin.is_closing():
        process.stdin.close()
    forced = False
    try:
        code = await asyncio.wait_for(process.wait(), 20)
    except asyncio.TimeoutError:
        forced = True
        process.kill()
        code = await asyncio.wait_for(process.wait(), 10)
    cleanup = owned.cleanup()
    cleanup["forced_terminations"] += int(forced)
    cleanup["exit_code"] = code
    cleanup["captured_before_exit"] = len(before_exit)
    try:
        cleanup["stderr_tail"] = (await asyncio.wait_for(owned.diagnostics, 10)).decode("utf-8", errors="replace")
        cleanup["stderr_closed"] = True
    except asyncio.TimeoutError:
        cleanup["stderr_closed"] = False
    return cleanup


# Replacement sessions on one side start their ids far apart, so a reply id stays
# unique across the whole side. ``Wire.next_id`` restarts at 1 for every session, and
# an id-keyed reconciliation of late replies would otherwise confuse the second
# session's reply 2 with the first session's reply 2 and accept a forged in-time reply.
SESSION_ID_STRIDE = 1000


async def open_session(
    executable: Path,
    arguments: list[str],
    scratch: Path,
    debugger: Path,
    fixture: Path,
    first_id: int = 1,
) -> tuple[asyncio.subprocess.Process, Owned, Peer, dict]:
    process, owned = await spawn(executable, arguments, scratch, debugger, fixture)
    peer = Peer(process, scratch / "project")
    peer.next_id = first_id
    try:
        initialized = await asyncio.wait_for(peer.initialize(), BOOT_TIMEOUT)
    except BaseException as error:
        error.opening = {"frames": list(peer.frames or []), "cleanup": await close(process, owned)}
        raise
    return process, owned, peer, initialized


# ----------------------------------------------------------------------- route probes


async def probe_source(peer: Peer, project: Path, case: dict) -> dict:
    write_source_case(project, case)
    method, arguments = "tools/call", {
        "name": "search_source",
        "arguments": {
            "pattern": case["pattern_sent"],
            "file_glob": case_source_file(case),
            "max_results": 8,
        },
    }

    # The request is built and sent here, not inside ``call_raw``, so a call whose
    # answer never arrives still carries the exact bytes it put on the wire.
    request_id = await peer.begin(method, arguments)
    request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": arguments}
    try:
        response = await asyncio.wait_for(peer.response(request_id), CALL_TIMEOUT)
    except (asyncio.TimeoutError, ValueError) as error:
        return {
            "request": request,
            "response": None,
            "late": [reply for reply in peer.late_replies if reply.get("id") == request_id],
            "norm": {"outcome": "transport_error", "detail": repr(error)},
        }
    return {
        "request": request,
        "response": response,
        "norm": regex_route_norm(response.get("result")),
    }


async def capture_regex_sources(
    side: "Side", scratch: Path, debugger: Path, fixture: Path, plan: list[dict]
) -> dict[str, Any]:
    rows: dict[str, Any] = {}
    restarts: list[dict[str, Any]] = []
    frames: list[dict] = []
    late: list[dict] = []
    process, owned, peer, initialized = await open_session(
        side.executable, side.arguments, scratch, debugger, fixture
    )
    tools: list[str] | None = None
    try:
        side.initialized = initialized.get("serverInfo") or {}
        await peer.load_tools()
        if not peer.advertises("search_source"):
            # A tool that is not in the catalog is not silently asked and guessed at;
            # the row says the route is absent.
            detail = "search_source is not advertised by this server"
            for case in plan:
                rows[case["id"]] = {
                    "request": None,
                    "response": None,
                    "norm": {"outcome": "unavailable", "detail": detail},
                }
        else:
            index = 0
            while index < len(plan):
                case = plan[index]
                try:
                    rows[case["id"]] = await probe_source(peer, scratch / "project", case)
                except (asyncio.TimeoutError, ValueError) as error:
                    rows[case["id"]] = {
                        "request": None,
                        "response": None,
                        "norm": {"outcome": "transport_error", "detail": repr(error)},
                    }
                if rows[case["id"]]["norm"]["outcome"] != "transport_error":
                    index += 1
                    continue
                if rows[case["id"]].get("response") is None:
                    # The call never answered: either its own wait expired or the peer
                    # replied with something unreadable. A peer that stopped answering
                    # will not answer the next case either, so the rest of the plan moves
                    # to one replacement session, bounded and counted. A refusal the peer
                    # did answer is a real observation and keeps the session.
                    restarts.append(
                        {"case": case["id"], "cleanup": await close(process, owned)}
                    )
                    # The frames of this session are kept even though it is replaced: the
                    # timed-out call's exact bytes are the evidence for that row.
                    frames.extend(peer.frames or [])
                    late.extend(peer.late_replies)
                    process = None
                    index += 1
                    if index >= len(plan) or len(restarts) >= 2:
                        for remaining in plan[index:]:
                            rows[remaining["id"]] = {
                                "request": None,
                                "response": None,
                                "norm": {
                                    "outcome": "transport_error",
                                    "detail": "peer was not restarted again",
                                },
                            }
                        break
                    process, owned, peer, initialized = await open_session(
                        side.executable, side.arguments, scratch, debugger, fixture,
                        first_id=1 + SESSION_ID_STRIDE * len(restarts),
                    )
                    await peer.load_tools()
                    continue
                index += 1
    except asyncio.CancelledError as error:
        error.partial_rows = rows
        if (opening := getattr(error, "opening", None)) is not None:
            rows["_failed_open"] = opening
        raise
    # ``asyncio.TimeoutError`` is not ``OSError`` on Python 3.10, so a replacement
    # server whose ``initialize`` never answered escapes the tuple above. Cancellation
    # stays on its own handler; a reopen timeout only ends the remaining cases, and the
    # rows already observed stay in the archive instead of becoming ``failed_rows``.
    except (OSError, ValueError, EOFError, RuntimeError, asyncio.TimeoutError) as error:
        for case in plan:
            if case["id"] not in rows:
                rows[case["id"]] = {"request": None, "response": None, "norm": {"outcome": "transport_error", "detail": str(error)}}
        if (opening := getattr(error, "opening", None)) is not None:
            rows["_failed_open"] = opening
    finally:
        rows["_tools"] = list(peer.tools or [])
        rows["_frames"] = frames + (list(peer.frames or []) if process is not None else [])
        rows["_server_requests"] = list(peer.server_requests)
        rows["_late_replies"] = late + (list(peer.late_replies) if process is not None else [])
        if process is None:
            rows["_cleanup"] = restarts[-1]["cleanup"]
        else:
            rows["_cleanup"] = await close(process, owned)
        rows["_restarts"] = restarts
    return rows


def interrupted_json_call(case, params, frames, error):
    sent = []
    inbound = []
    for frame in frames:
        message = json.loads(frame["text"])
        if frame["direction"] == "sent" and message.get("method") == "tools/call" and message.get("params") == params:
            sent.append(message)
        elif frame["direction"] == "received":
            inbound.append(message)
    request = sent[0] if len(sent) == 1 else None
    attested = (request is not None and type(request.get("id")) is int and isinstance(error, asyncio.TimeoutError)
        and case["id"] == "surrogate-key" and lone_surrogate(case["expression"])
        and not any(message.get("id") == request["id"] for message in inbound)
        and any(message.get("method") == "notifications/message" and message.get("params") == {
            "level": "error", "logger": "mcp.server.exception_handler", "data": "Internal Server Error"
        } for message in inbound))
    return {"request": request, "response": None, "inbound": inbound,
            "norm": {"outcome": "unanswered_unicode_request" if attested else "transport_error", "detail": repr(error)}}


async def capture_jsonpath_cases(
    side: "Side", scratch: Path, debugger: Path, fixture: Path, cases: list[dict]
) -> dict[str, Any]:
    """Run every ``file.json`` plan over one peer per side.

    The probes are independent read-only plans, so they need one installed server, not
    one launch per case. A transport break (a known reference-side serialization failure
    on a lone surrogate stops its reader) is recorded for that case, the peer is closed
    and one replacement peer continues the remaining cases; that restart is bounded and
    counted in the evidence instead of hiding a per-case relaunch.
    """
    rows: dict[str, Any] = {}
    restarts: list[dict[str, Any]] = []
    frames: list[dict] = []
    late: list[dict] = []
    process, owned, peer, initialized = await open_session(
        side.executable, side.arguments, scratch, debugger, fixture
    )
    tools: list[str] | None = None
    try:
        await peer.load_tools()
        tools = list(peer.tools or [])
        if not peer.advertises("run_runtime_smoke"):
            detail = "run_runtime_smoke is not advertised by this server"
            for case in cases:
                rows[case["id"]] = {
                    "request": None,
                    "response": None,
                    "norm": {"outcome": "unavailable", "detail": detail},
                }
            return rows
        index = 0
        while index < len(cases):
            case = cases[index]
            document = write_json_document(scratch, case)
            plan = file_json_plan(case, document)
            first_frame = len(peer.frames)
            try:
                exchange = await asyncio.wait_for(
                    peer.call_raw("run_runtime_smoke", {"plan": plan}),
                    CALL_TIMEOUT,
                )
            except (asyncio.TimeoutError, ValueError) as error:
                frames.extend(peer.frames)
                rows[case["id"]] = interrupted_json_call(case, {"name": "run_runtime_smoke", "arguments": {"plan": plan}},
                                                         peer.frames[first_frame:], error)
                rows[case["id"]]["late"] = [reply for reply in peer.late_replies
                                            if reply.get("id") == (rows[case["id"]]["request"] or {}).get("id")]
                restarts.append(
                    {
                        "case": case["id"],
                        "reason": repr(error),
                        "cleanup": await close(process, owned),
                    }
                )
                late.extend(peer.late_replies)
                process = None
                index += 1
                if index >= len(cases) or len(restarts) >= 2:
                    for remaining in cases[index:]:
                        rows[remaining["id"]] = {
                            "request": None,
                            "response": None,
                            "norm": {
                                "outcome": "transport_error",
                                "detail": "peer was not restarted again",
                            },
                        }
                    break
                process, owned, peer, initialized = await open_session(
                    side.executable, side.arguments, scratch, debugger, fixture,
                    first_id=1 + SESSION_ID_STRIDE * len(restarts),
                )
                await peer.load_tools()
                continue
            reply = exchange["response"]
            rows[case["id"]] = {
                "request": exchange["request"],
                "response": reply,
                "norm": jsonpath_reply_norm(reply),
            }
            index += 1
    except asyncio.CancelledError as error:
        error.partial_rows = rows
        if (opening := getattr(error, "opening", None)) is not None:
            rows["_failed_open"] = opening
        raise
    # Same reason as the source route: a replacement peer whose ``initialize`` expired
    # raises ``asyncio.TimeoutError``, which is not an ``OSError`` on Python 3.10. The
    # cases already answered are real observations and must survive that timeout.
    except (OSError, ValueError, EOFError, RuntimeError, asyncio.TimeoutError) as error:
        for case in cases:
            if case["id"] not in rows:
                rows[case["id"]] = {"request": None, "response": None, "norm": {"outcome": "transport_error", "detail": str(error)}}
        if (opening := getattr(error, "opening", None)) is not None:
            rows["_failed_open"] = opening
    finally:
        if process is None:
            rows["_cleanup"] = restarts[-1]["cleanup"]
        else:
            frames.extend(peer.frames or [])
            rows["_cleanup"] = await close(process, owned)
        rows["_restarts"] = restarts
        rows["_tools"] = tools or []
        rows["_server"] = initialized.get("serverInfo") or {}
        rows["_frames"] = frames
        # Kept per side, like the source route: a reply that arrived after its wait
        # expired is an independent witness a journal row cannot forge.
        rows["_late_replies"] = late + (list(peer.late_replies) if process is not None else [])
    return rows


async def probe_output_journey(
    executable: Path,
    arguments: list[str],
    scratch: Path,
    debugger: Path,
    fixture: Path,
    stdout_lines: Path,
) -> dict[str, Any]:
    """Real stdout -> checkpoint -> search_output -> assertions on one session."""
    # Do not open a transport if the owned fixture input cannot be prepared.
    timeout_probe = scratch / "project" / TIMEOUT_PROBE_GLOB
    timeout_probe.write_text("\n".join(FIXTURE_STDOUT) + "\n", encoding="utf-8", newline="\n")
    process, owned, peer, initialized = await open_session(
        executable, arguments, scratch, debugger, fixture
    )
    calls: list[dict] = []
    facts: dict[str, Any] = {"server": initialized.get("serverInfo")}
    try:
        await peer.load_tools()
        missing = [name for name in REQUIRED_OUTPUT_TOOLS if not peer.advertises(name)]
        facts["tools"] = list(peer.tools or [])
        if missing:
            facts["available"] = False
            facts["missingTools"] = missing
            facts["calls"] = calls
            facts["frames"] = list(peer.frames or [])
            return facts
        facts["available"] = True

        # The checkpoint is created before launch so the fixture's whole real stdout
        # lands inside the asserted range.
        checkpoint = await asyncio.wait_for(
            peer.call_raw("output_checkpoint", {"name": "parity"}), CALL_TIMEOUT
        )
        calls.append(checkpoint)
        facts["output_checkpoint"] = tool_facts(checkpoint["response"].get("result"))

        started = await asyncio.wait_for(
            peer.call_raw(
                "start_debug",
                {
                    "program": str(fixture),
                    "cwd": str(fixture.parent),
                    "pre_build": False,
                    "args": ["--stdout-lines", str(stdout_lines), "--hold-seconds", "120"],
                },
            ),
            CALL_TIMEOUT,
        )
        calls.append(started)
        start_result = started["response"].get("result")
        facts["start"] = tool_facts(start_result)
        facts["launched"] = (
            isinstance(start_result, dict)
            and start_result.get("isError") is not True
            and facts["start"].get("success") is True
        )

        ready = False
        captured = ""
        deadline = time.monotonic() + 60
        while facts["launched"] and time.monotonic() < deadline:
            poll = await asyncio.wait_for(peer.call_raw("get_output", {}), CALL_TIMEOUT)
            calls.append(poll)
            # The route may answer with the text itself or wrap it; the readiness
            # signal is the actual captured console text, not a substring of a
            # serialized envelope that could be echoed back without the debuggee.
            facts_poll = tool_facts(poll["response"].get("result"))
            text = console_text(facts_poll)
            captured = text
            if all(fragment in text for fragment in (*FIXTURE_STDOUT, "PARITY_READY")):
                ready = True
                break
            await asyncio.sleep(0.2)
        facts["output_ready"] = ready
        facts["capturedLines"] = [
            fragment for fragment in (*FIXTURE_STDOUT, "PARITY_READY") if fragment in captured
        ]

        if ready:
            owned.capture()
            search = await asyncio.wait_for(
                peer.call_raw("search_output", {"pattern": "token", "context_lines": 1}),
                CALL_TIMEOUT,
            )
            calls.append(search)
            facts["search_output"] = tool_facts(search["response"].get("result"))

            broken = await asyncio.wait_for(
                peer.call_raw("search_output", {"pattern": "(", "context_lines": 0}),
                CALL_TIMEOUT,
            )
            calls.append(broken)
            facts["search_output_invalid"] = tool_facts(broken["response"].get("result"))

            for key, payload in (
                (
                    "output_assert_since_required",
                    {
                        "checkpoint": "parity",
                        "required": ["PARITY_READY"],
                        "forbidden": [],
                        "regex": True,
                        "max_matches": 5,
                    },
                ),
                (
                    "output_assert_since_forbidden",
                    {
                        "checkpoint": "parity",
                        "required": [],
                        "forbidden": ["PARITY_FORBIDDEN"],
                        "regex": True,
                        "max_matches": 5,
                    },
                ),
                (
                    "output_assert_since_missing",
                    {
                        "checkpoint": "parity",
                        "required": ["PARITY_ABSENT_XYZ"],
                        "forbidden": [],
                        "regex": True,
                        "max_matches": 5,
                    },
                ),
                (
                    "output_assert_since_invalid",
                    {
                        "checkpoint": "parity",
                        "required": ["("],
                        "forbidden": [],
                        "regex": True,
                        "max_matches": 5,
                    },
                ),
                (
                    "output_assert_since_oversized_matches",
                    {
                        "checkpoint": "parity",
                        "required": ["PARITY_READY"],
                        "forbidden": [],
                        "regex": True,
                        "max_matches": CANDIDATE_ASSERT_MATCH_LIMIT + 1,
                    },
                ),
            ):
                call = await asyncio.wait_for(
                    peer.call_raw("output_assert_since", payload), CALL_TIMEOUT
                )
                calls.append(call)
                facts[key] = tool_facts(call["response"].get("result"))

            facts["ownedProcesses"] = owned.observe()
            for label, name, arguments in (
                ("expression_search", "search_output", {"pattern": EXPRESSION_OUTPUT_PATTERN, "context_lines": 0}),
                ("expression_assert", "output_assert_since", {"checkpoint": "parity", "required": [EXPRESSION_OUTPUT_PATTERN], "regex": True}),
            ):
                exchange = await asyncio.wait_for(peer.call_raw(name, arguments), CALL_TIMEOUT)
                calls.append(exchange)
                facts[label] = tool_facts(exchange["response"].get("result"))
            for mode in ("default", "literal"):
                probe = {"kind": "output.since", "phase": "after", "checkpoint": "parity", "required": [EXPRESSION_OUTPUT_PATTERN]}
                if mode == "literal":
                    probe["regex"] = False
                else:
                    probe["max_matches"] = CANDIDATE_ASSERT_MATCH_LIMIT + 1
                plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "expression-output", "transitions": [{"probes": [probe]}]}]}
                exchange = await asyncio.wait_for(peer.call_raw("run_runtime_smoke", {"plan": plan}), CALL_TIMEOUT)
                calls.append(exchange)
                facts["smoke_" + mode] = tool_facts(exchange["response"].get("result"))

            large = await asyncio.wait_for(
                peer.call_raw(
                    "search_output",
                    {
                        "pattern": "x" * (CANDIDATE_OUTPUT_SEARCH_LIMIT + 1),
                        "context_lines": 0,
                    },
                ),
                CALL_TIMEOUT,
            )
            calls.append(large)
            facts["search_output_oversized"] = tool_facts(large["response"].get("result"))

        if peer.advertises("search_source"):
            zero = await asyncio.wait_for(
                peer.call_raw("search_source", {"pattern": "x", "timeout_seconds": 0}),
                CALL_TIMEOUT,
            )
            calls.append(zero)
            facts["search_source_zero_timeout"] = tool_facts(zero["response"].get("result"))

            # A zero budget only shows the argument is rejected. This probe hands the
            # route a positive budget it cannot meet against ordinary fixture source,
            # so the observed refusal can be read as an expired deadline rather than
            # as invalid input or as a plain no-match. The literal is harmless and
            # absent from the fixture, so a route that ignores the budget answers
            # no_match and is graded on that difference.
            expiry = await asyncio.wait_for(
                peer.call_raw("search_source", timeout_probe_arguments()),
                CALL_TIMEOUT,
            )
            calls.append(expiry)
            facts["search_source_expired_budget"] = tool_facts(expiry["response"].get("result"))
        else:
            facts["search_source_zero_timeout"] = {
                "error": "search_source is not advertised by this server"
            }

        stop = await asyncio.wait_for(peer.call_raw("stop_debug", {}), CALL_TIMEOUT)
        calls.append(stop)
        facts["stop"] = tool_facts(stop["response"].get("result"))
    except Exception as error:
        # A journey that broke halfway is evidence of what the route did before it
        # broke. The partial calls are kept and the scenario stays unfinished: the
        # failure is recorded, never replaced by an empty, passing-looking journey.
        facts["error"] = repr(error)
        facts["complete"] = False
    except BaseException as error:
        # Cancellation still has to hand the partial record to the caller.
        facts.setdefault("calls", calls)
        facts.setdefault("frames", list(peer.frames or []))
        facts["error"] = repr(error)
        facts["complete"] = False
        setattr(error, "journey", facts)
        raise
    finally:
        # Archived before ``close`` so the surviving calls and cleanup report are
        # written even when the scenario above raised.
        facts.setdefault("calls", calls)
        facts.setdefault("frames", list(peer.frames or []))
        facts.setdefault("complete", True)
        facts["cleanup"] = await close(process, owned)
    return facts


def failed_journey_record(error: BaseException) -> dict[str, Any]:
    """Build the archived record for a console journey that raised.

    ``probe_output_journey`` attaches its partial facts to the error; that record is
    kept rather than replaced by an empty journey that would look merely unavailable.
    An ``initialize`` that never answered still produced real frames and a finished
    ``close()``, and those belong in the archive too: without them the run reads as a
    peer that said nothing, not as one that timed out while opening.
    """
    partial = getattr(error, "journey", None)
    record: dict[str, Any] = dict(partial) if isinstance(partial, dict) else {"failedOpen": getattr(error, "opening", None)}
    record.update(
        {
            "available": record.get("available"),
            "launched": record.get("launched", False),
            "output_ready": record.get("output_ready", False),
            "complete": False,
            "error": repr(error),
            "calls": record.get("calls", []),
            "frames": record.get("frames", []),
        }
    )
    opening = record.get("failedOpen")
    if isinstance(opening, dict):
        record["frames"] = [*(opening.get("frames") or []), *record["frames"]]
        record["cleanup"] = opening.get("cleanup") or record.get("cleanup") or {}
    return record


def expired_budget(body: dict) -> dict:
    """Read an expired deadline from the reply the peer actually sent.

    A bare error, the zero-budget argument refusal and a plain no-match all leave a
    route unproven: only a refusal that names an exceeded timeout is evidence that the
    route bounded the search, and only then is the absence of results meaningful.

    The diagnostic alone is not the outcome. A reply that reports success with an
    empty result set is an answer, however its message reads, so a timeout-shaped
    message next to ``success: true`` is never accepted as proof of a bounded route.
    """
    detail = str(body.get("error") or body.get("message") or "")
    results, count = body.get("results"), body.get("count")
    partial = bool(results) or (type(count) is int and count > 0)
    lowered = detail.lower()
    # ``error`` is how both peers mark a refusal; ``success: false`` is the same claim
    # in the other envelope. Either one must be present for the deadline reading.
    refused = body.get("success") is False or bool(str(body.get("error") or "").strip())
    if body.get("success") is True:
        classification = "reported_success"
    elif not detail:
        classification = "no_match"
    elif "must be positive" in lowered:
        classification = "invalid_argument"
    elif refused and "exceeded" in lowered and "timeout" in lowered:
        classification = "deadline_exceeded"
    else:
        classification = "refused"
    return {"classification": classification, "expired": classification == "deadline_exceeded",
            "partial_results": partial, "detail": detail or None}


def console_text(body: dict) -> str:
    text = body.get("output")
    return text if isinstance(text, str) else ""


def output_facts_norm(facts: dict[str, Any]) -> dict[str, Any]:
    """Reduce the output journey to comparable, route-visible facts."""

    def payload(key: str) -> dict:
        value = facts.get(key)
        return value if isinstance(value, dict) else {}

    search = payload("search_output")
    matches = search.get("matches")
    invalid_search = payload("search_output_invalid")
    required = payload("output_assert_since_required")
    forbidden = payload("output_assert_since_forbidden")
    missing = payload("output_assert_since_missing")
    invalid_assert = payload("output_assert_since_invalid")
    oversized_assert = payload("output_assert_since_oversized_matches")
    oversized_search = payload("search_output_oversized")
    zero = payload("search_source_zero_timeout")
    expired = payload("search_source_expired_budget")
    deadline = expired_budget(expired)
    checkpoint = payload("output_checkpoint")
    stop = payload("stop")
    # Calls whose success the comparison depends on, by their raw fact key. A per-tool
    # ``error`` or a FAIL assertion status is a result; the outer ``isError`` is the
    # transport-level refusal, and a reply carrying it cannot certify a successful
    # observation even when its payload still lists the expected line. The calls whose
    # refusal is expected (invalid pattern, zero budget, expired deadline) are omitted
    # and keep their own diagnostic checks.
    must_succeed = (
        "output_checkpoint", "start", "search_output", "expression_search",
        "expression_assert", "output_assert_since_required",
        "output_assert_since_forbidden", "output_assert_since_missing",
        "output_assert_since_oversized_matches", "search_output_oversized",
        "smoke_default", "smoke_literal", "stop",
    )
    def smoke_probe(key):
        try:
            return payload(key)["cases"][0]["transitions"][0]["probes"]["after"][0]
        except (IndexError, KeyError, TypeError):
            return {}
    return {
        "available": facts.get("available"),
        "missingTools": facts.get("missingTools"),
        "complete": facts.get("complete") is not False,
        "error": facts.get("error"),
        "launched": bool(facts.get("launched")),
        "output_ready": bool(facts.get("output_ready")),
        # Which calls that must have succeeded were refused at the envelope level.
        # Sorted and side-independent so two runs compare as data, not as a truthiness.
        "refused_successes": sorted(
            key for key in must_succeed if payload(key).get("isError") is True
        ),
        "stop": {
            "call_observed": bool(stop),
            "success": stop.get("success"),
            "error": stop.get("error"),
        },
        "checkpoint": {"status": checkpoint.get("status")},
        "expression": {
            "search_lines": [m.get("match") for m in payload("expression_search").get("matches", [])],
            # A matching line is not a passing assertion: both facts are kept, so a
            # refusal or a FAIL that still lists the line cannot read as agreement.
            "assert_status": payload("expression_assert").get("status"),
            "assert_lines": [m.get("text") for m in payload("expression_assert").get("matches", [])],
            "smoke_default": smoke_probe("smoke_default").get("status"),
            "smoke_count": (smoke_probe("smoke_default").get("value") or {}).get("matched_line_count"),
            "smoke_literal": smoke_probe("smoke_literal").get("status"),
            "smoke_literal_missing": (smoke_probe("smoke_literal").get("value") or {}).get("missing_required"),
        },
        "search_output": {
            "invalid_error": invalid_search.get("error"),
            "match_count": search.get("match_count"),
            "line_numbers": [
                row.get("line_number") for row in matches or [] if isinstance(row, dict)
            ],
            "refused_invalid": bool(
                invalid_search.get("error") or invalid_search.get("success") is False
            ),
        },
        "assert_required": {
            "status": required.get("status"),
            "matched_line_count": (required.get("summary") or {}).get("matched_line_count"),
            "missing_count": (required.get("summary") or {}).get("missing_count"),
        },
        "assert_forbidden": {
            "status": forbidden.get("status"),
            "forbidden_count": (forbidden.get("summary") or {}).get("forbidden_count"),
        },
        "assert_missing": {
            "status": missing.get("status"),
            "missing_count": (missing.get("summary") or {}).get("missing_count"),
        },
        "assert_invalid": {
            "refused": bool(
                invalid_assert.get("error") or invalid_assert.get("reason") == "invalid regex"
            ),
            "reason": invalid_assert.get("reason") or invalid_assert.get("error"),
            "regex_error": invalid_assert.get("regex_error"),
        },
        "assert_oversized_matches": {
            "refused": bool(oversized_assert.get("error")),
            "error": oversized_assert.get("error"),
            "matched": oversized_assert.get("status") == "PASS" and any(
                isinstance(m, dict) and m.get("pattern") == "PARITY_READY" and "PARITY_READY" in str(m.get("text"))
                for m in oversized_assert.get("matches") or []),
        },
        "search_output_oversized": {
            "refused": bool(oversized_search.get("error") or oversized_search.get("success") is False),
            "error": oversized_search.get("error"),
            "echo_and_no_matches": oversized_search.get("pattern") == "x" * (CANDIDATE_OUTPUT_SEARCH_LIMIT + 1)
            and oversized_search.get("match_count") == 0 and oversized_search.get("matches") == [],
        },
        "search_source_zero_timeout": {
            "refused": bool(zero.get("error")),
            "detail": zero.get("error"),
        },
        "search_source_expired_budget": {
            "outcome": deadline["classification"],
            "expired": deadline["expired"],
            "partial_results": deadline["partial_results"],
            "detail": deadline["detail"],
            "count": expired.get("count"),
        },
    }


# ------------------------------------------------------------------------- comparison


def differences(expected: Any, actual: Any, pointer: str = "") -> list[str]:
    """Return JSON pointers where ``actual`` departs from ``expected``."""
    found: list[str] = []
    if type(expected) is not type(actual):
        return [pointer]
    if isinstance(expected, dict):
        for key in sorted(expected.keys() | actual.keys()):
            child = f"{pointer}/{key.replace('~', '~0').replace('/', '~1')}"
            if key not in expected or key not in actual:
                found.append(child)
            else:
                found.extend(differences(expected[key], actual[key], child))
        return found
    if isinstance(expected, list):
        if len(expected) != len(actual):
            return [pointer]
        for index, (left, right) in enumerate(zip(expected, actual)):
            found.extend(differences(left, right, f"{pointer}/{index}"))
        return found
    return [] if expected == actual else [pointer]


def expected_token_lines(lines: Iterable[str]) -> list[int]:
    """1-based numbers of the fixture stdout lines the route must match."""
    return [
        number
        for number, line in enumerate(lines, 1)
        if "token" in line.lower()
    ]





def output_journey_status(
    reference: dict, candidate: dict, expected_lines: list[int]
) -> tuple[str, list[str], list[dict[str, Any]]]:
    required = {
        "checkpoint.status": "PASS",
        "stop.success": True,
        "expression.search_lines": [EXPRESSION_OUTPUT_LINE],
        "expression.assert_status": "PASS",
        "expression.assert_lines": [EXPRESSION_OUTPUT_LINE],
        "expression.smoke_default": "PASS",
        "expression.smoke_count": 1,
        "expression.smoke_literal": "FAIL",
        "expression.smoke_literal_missing": [EXPRESSION_OUTPUT_PATTERN],
        "search_output.match_count": len(expected_lines),
        "search_output.line_numbers": expected_lines,
        "assert_required.status": "PASS",
        "assert_required.missing_count": 0,
        "assert_forbidden.status": "FAIL",
        "assert_forbidden.forbidden_count": 1,
        "assert_missing.status": "FAIL",
        "assert_missing.missing_count": 1,
        "assert_invalid.refused": True,
        "search_output.refused_invalid": True,
        "search_output.invalid_error": "Invalid regex: missing ), unterminated subpattern at position 0",
        "assert_invalid.regex_error": "missing ), unterminated subpattern at position 0",
        "search_source_zero_timeout.detail": "timeout_seconds must be positive",
        "search_output_oversized.refused": False,
        "search_output_oversized.echo_and_no_matches": True,
        "assert_oversized_matches.refused": False,
        "assert_oversized_matches.matched": True,
        "search_source_zero_timeout.refused": True,
        "search_source_expired_budget.expired": True,
        "search_source_expired_budget.partial_results": False,
        "search_source_expired_budget.outcome": "deadline_exceeded",
    }

    def read(facts: dict, pointer: str) -> Any:
        section, key = pointer.split(".", 1)
        return (facts.get(section) or {}).get(key)

    # A route that is absent, a debuggee that never launched, or an output buffer that
    # never received fixture stdout is not a comparison: the remaining facts belong to
    # a different situation and must not be graded as agreement.
    incomplete = [
        f"{label} journey broke before it finished: {facts.get('error')}"
        for label, facts in (("reference", reference), ("candidate", candidate))
        if facts.get("complete") is False
    ]
    if incomplete:
        return "PARTIAL", incomplete, []
    unavailable = [
        f"{label} does not advertise {', '.join(facts.get('missingTools') or [])}"
        for label, facts in (("reference", reference), ("candidate", candidate))
        if facts.get("available") is False
    ]
    if unavailable:
        return "UNAVAILABLE", unavailable, []
    not_launched = [
        label
        for label, facts in (("reference", reference), ("candidate", candidate))
        if facts.get("launched") is not True
    ]
    if not_launched:
        return "DIVERGENT", ["debuggee did not launch: " + ", ".join(not_launched)], []
    no_output = [
        label
        for label, facts in (("reference", reference), ("candidate", candidate))
        if facts.get("output_ready") is not True
    ]
    if no_output:
        return "DIVERGENT", [
            "fixture stdout never reached the buffer: " + ", ".join(no_output)
        ], []
    unstopped = [
        label
        for label, facts in (("reference", reference), ("candidate", candidate))
        if (facts.get("stop") or {}).get("call_observed") is not True
    ]
    if unstopped:
        return "PARTIAL", ["no stop call was observed for " + ", ".join(unstopped)], []
    # A reply that carries the outer refusal bit cannot certify a successful call,
    # however complete its payload looks. Expected refusals are compared by their own
    # diagnostics below and are not in this list.
    for label, facts in (("reference", reference), ("candidate", candidate)):
        refused = sorted(facts.get("refused_successes") or [])
        if refused:
            return "DIVERGENT", [
                f"{label} refused a call that must succeed: {', '.join(refused)}"
            ], []

    notes: list[str] = []
    for pointer, expected in required.items():
        for label, facts in (("reference", reference), ("candidate", candidate)):
            if read(facts, pointer) != expected:
                notes.append(f"{label} {pointer}={read(facts, pointer)!r} != {expected!r}")
    if notes:
        return "DIVERGENT", notes, []

    return "AGREE", [], []


# ------------------------------------------------------------------------------ driver


@dataclass
class Side:
    name: str
    executable: Path
    arguments: list[str]
    initialized: dict = field(default_factory=dict)


def write_json(path: Path, payload: Any) -> None:
    # ensure_ascii keeps a lone surrogate as a JSON escape sequence: the evidence file
    # stays valid UTF-8 while the exact captured code point remains recoverable.
    path.write_text(
        json.dumps(payload, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=True, sort_keys=True) + "\n")


def remaining_processes(value: Any) -> int:
    """Sum ``remaining`` over a nested cleanup report, whatever its nesting."""
    if isinstance(value, dict):
        total = int(value.get("remaining") or 0) if isinstance(value.get("remaining"), int) else 0
        for item in value.values():
            if isinstance(item, (dict, list)):
                total += remaining_processes(item)
        return total
    if isinstance(value, list):
        return sum(remaining_processes(item) for item in value)
    return 0


def complete_cleanup(sides, reports):
    def clean(record, required):
        scan = record.get("lookalike_scan") if isinstance(record, dict) else None
        suspects = scan.get("suspects") if isinstance(scan, dict) else None
        return (isinstance(record, dict) and record.get("exit_code") == 0
                and record.get("stderr_closed") is True and record.get("forced_terminations") == 0
                and record.get("remaining") == 0 and record.get("remaining_identities") == []
                and required <= set(record.get("roles", []))
                and isinstance(record.get("observed"), list) and len(record["observed"]) == record.get("observed_total")
                # Per-peer sampling explains which images ran; it is not orphan accounting.
                and type(record.get("captured_before_exit")) is int
                and record["captured_before_exit"] >= record.get("observed_total", 0)
                # The passive scan ran and found no unowned image-named process. A
                # suspect is not an ownership claim: it makes the run unconfirmed
                # rather than authorising a signal to something this run never admitted.
                and isinstance(scan, dict) and scan.get("performed") is True
                and record.get("unowned_suspects") == 0
                and isinstance(suspects, list) and suspects == [])
    for name in sides:
        j = reports.get(f"{name}/jsonpath", {})
        s = reports.get(f"{name}/source", {})
        if not (s.get("failedOpen") is None and j.get("failedOpen") is None
                and clean(s, {"server"}) and clean(j.get("cleanup"), {"server"})
                and clean(reports.get(f"{name}/output"), {"server", "debugger", "debuggee"})
                and all(clean(r.get("cleanup"), {"server"}) for r in j.get("restarts", []))
                # A source session replaced after a timed-out call is a session this
                # run started, so its own shutdown has to be proven as well.
                and all(clean(r.get("cleanup"), {"server"}) for r in s.get("restarts", []))):
            return False
    return bool(sides)


def exchange_rows(
    side: str, route: str, rows: dict[str, dict], frames: list[dict] | None = None
) -> list[dict]:
    payload = [
        {
            "side": side,
            "route": route,
            "case": case,
            "request": row.get("request"),
            "response": row.get("response"),
            "norm": row.get("norm"),
            **({"inbound": row["inbound"]} if "inbound" in row else {}),
            # A reply that arrived after its wait expired is archived with the row so
            # the row carries its own witness instead of relying on the frame block.
            # ``sides[<side>/<route>].lateReplies`` remains the independent copy.
            **({"late": row["late"]} if "late" in row else {}),
        }
        for case, row in rows.items()
        if isinstance(row, dict)
    ]
    if frames:
        payload.append({"side": side, "route": route, "case": None, "frames": frames})
    return payload


async def run(arguments: argparse.Namespace, observe_family) -> int:
    # Resolved first: an explicit label no cleanup check accepts must be refused before
    # a server is launched under it, not after a whole scenario has been observed.
    platform_label = canonical_platform(arguments.platform_label)
    reference_executable = arguments.reference.resolve(strict=True)
    candidate_executable = arguments.candidate.resolve(strict=True)
    debugger = arguments.debugger.resolve(strict=True)
    fixture = arguments.fixture.resolve(strict=True)
    corpus_path = arguments.corpus.resolve(strict=True)
    golden_path = arguments.golden.resolve(strict=True)
    for path in (reference_executable, candidate_executable, debugger, fixture):
        require(path.is_file(), f"not a file: {path}")
    scratch = arguments.scratch.resolve()
    output = arguments.output.resolve()
    require(not scratch.exists(), f"scratch must not exist: {scratch}")
    require(not output.exists(), f"output must not exist: {output}")
    scratch.mkdir(parents=True)
    output.mkdir(parents=True)

    corpus = json.loads(corpus_path.read_bytes())
    golden = json.loads(golden_path.read_bytes())
    require(golden.get("sourceSha256"), "golden capture has no corpus digest")
    require(
        golden["sourceSha256"] == sha256(corpus_path),
        "golden capture was produced from a different corpus",
    )

    sides = {
        "reference": Side("reference", reference_executable, []),
        # Only the legacy-compat profile of the native candidate exposes search_source,
        # output_checkpoint, output_assert_since and run_runtime_smoke.
        "candidate": Side("candidate", candidate_executable, ["--legacy-compat"]),
    }
    selected = list(sides) if arguments.side == "both" else [arguments.side]
    sides = {name: sides[name] for name in selected}

    provenance = {
        "schema": SCHEMA,
        "platform": platform_label,
        "osName": os.name,
        "consumerPid": os.getpid(),
        "corpusSha256": sha256(corpus_path),
        "goldenSha256": sha256(golden_path),
        "goldenVersions": golden.get("versions"),
        "goldenSourceSha256": golden.get("sourceSha256"),
        "files": {
            label: {"path": str(path), "sha256": sha256(path)}
            for label, path in (
                ("reference", reference_executable),
                ("candidate", candidate_executable),
                ("debugger", debugger),
                ("fixture", fixture),
                ("corpus", corpus_path),
                ("golden", golden_path),
            )
        },
        "fixture": {
            "program": str(fixture),
            "cwd": str(fixture.parent),
            "project": "tests/fixtures/NativeExpressionApp/NativeExpressionApp.csproj",
        },
        "candidateArguments": sides.get("candidate").arguments if "candidate" in sides else [],
        "filteredEnvironment": sorted(FILTERED_ENVIRONMENT),
        "environmentNote": (
            "The operator environment is inherited for HOME/USERPROFILE and the Windows "
            "system variables, because rewriting HOME makes the stock adapter resolve the "
            "wrong dbgshim and configurationDone fails with 0x80070002. Every name in "
            "filteredEnvironment is removed instead, so no ambient Python search path, "
            "virtualenv, conda prefix or pinned project root can change which server the "
            "reference side is. Isolation comes from the process cwd, the per-side project "
            "tree, the explicit adapter path and the filtered names above."
        ),
    }

    stdout_lines = scratch / "stdout.txt"
    stdout_lines.write_text(
        "\n".join(FIXTURE_STDOUT) + "\n", encoding="utf-8", newline="\n"
    )
    regex_plan = planned_regex(corpus["regex"])

    golden_checks: list[dict] = []
    for case in corpus["regex"]:
        problems = golden_regex_consistency(case, golden["regex"][case["id"]])
        golden_checks.append(
            {"id": case["id"], "family": "regex", "problems": problems}
        )
    for case in corpus["jsonpath"]:
        problems = golden_jsonpath_consistency(golden["jsonpath"][case["id"]])
        golden_checks.append(
            {"id": case["id"], "family": "jsonpath", "problems": problems}
        )
    golden_problems = {row["id"]: row["problems"] for row in golden_checks if row["problems"]}

    source_rows: dict[str, dict] = {}
    jsonpath_rows: dict[str, dict] = {}
    output_rows: dict[str, dict] = {}
    cleanup: dict[str, Any] = {}

    try:
        for name, side in sides.items():
            side_root = scratch / name
            (side_root / "project").mkdir(parents=True)
            route = "source"
            try:
                source_rows[name] = await capture_regex_sources(
                    side, side_root, debugger, fixture, regex_plan
                )
            except Exception as error:  # the side did not boot; that is itself evidence
                source_rows[name] = failed_rows(
                    regex_plan, f"{name} source session failed: {error!r}"
                )
                source_rows[name]["_failed_open"] = getattr(error, "opening", {"error": repr(error)})
            cleanup[f"{name}/source"] = source_rows[name].pop("_cleanup", {})
            cleanup[f"{name}/source"]["failedOpen"] = source_rows[name].pop("_failed_open", None)
            cleanup[f"{name}/source"]["server"] = side.initialized
            cleanup[f"{name}/source"]["restarts"] = source_rows[name].pop("_restarts", [])
            cleanup[f"{name}/source"]["lateReplies"] = source_rows[name].pop("_late_replies", [])
            route = "jsonpath"
            try:
                jsonpath_rows[name] = await capture_jsonpath_cases(
                    side, side_root, debugger, fixture, corpus["jsonpath"]
                )
            except Exception as error:
                jsonpath_rows[name] = failed_rows(
                    corpus["jsonpath"], f"{name} jsonpath session failed: {error!r}"
                )
                jsonpath_rows[name]["_failed_open"] = getattr(error, "opening", {"error": repr(error)})
            cleanup[f"{name}/jsonpath"] = {
                "server": jsonpath_rows[name].pop("_server", {}),
                "cleanup": jsonpath_rows[name].pop("_cleanup", {}),
                "failedOpen": jsonpath_rows[name].pop("_failed_open", None),
                "restarts": jsonpath_rows[name].pop("_restarts", []),
                "tools": jsonpath_rows[name].pop("_tools", []),
                "lateReplies": jsonpath_rows[name].pop("_late_replies", []),
            }
            route = "output"
            try:
                output_rows[name] = await probe_output_journey(
                    side.executable, side.arguments, side_root, debugger, fixture, stdout_lines
                )
            except Exception as error:
                # A journey that broke halfway is evidence of what the route did before it
                # broke; the recorded calls, frames and cleanup are kept.
                output_rows[name] = failed_journey_record(error)
            cleanup[f"{name}/output"] = output_rows[name].get("cleanup", {})
    except asyncio.CancelledError as error:
        write_json(output / "partial.json", {
            "complete": False, "side": name, "route": route, "sources": source_rows, "jsonpath": jsonpath_rows,
            "output": output_rows, "cleanup": cleanup, "active": getattr(error, "partial_rows", None)
            or getattr(error, "journey", None) or getattr(error, "opening", None),
        })
        raise

    cases: list[dict] = []
    for case in corpus["regex"]:
        case_id = case["id"]
        golden_row = golden["regex"][case_id]
        capability = golden_regex_capability(golden_row, case.get("text") or "")
        reference_row = source_rows.get("reference", {}).get(case_id)
        candidate_row = source_rows.get("candidate", {}).get(case_id)
        base = {
            "id": case_id,
            "family": "regex",
            "route": "search_source",
            "pattern": case.get("pattern"),
            "patternsSent": {
                "reference": (
                    sent_pattern(reference_row) if reference_row else None
                ),
                "candidate": (
                    sent_pattern(candidate_row) if candidate_row else None
                ),
            },
            "golden": golden_row,
            "goldenProblems": golden_problems.get(case_id, []),
            "unobservedGoldenFields": capability["unobserved"],
        }
        if reference_row is None or candidate_row is None:
            cases.append({**base, "status": "SKIPPED", "note": ["side not selected"]})
            continue
        if golden_problems.get(case_id):
            cases.append(
                {
                    **base,
                    "reference": reference_row["norm"],
                    "candidate": candidate_row["norm"],
                    "status": "DIVERGENT",
                    "note": ["golden capture is internally inconsistent"],
                }
            )
            continue
        status, notes = regex_case_status(
            golden_row, capability, reference_row["norm"], candidate_row["norm"],
            expected_file=case_source_file(case),
        )
        cases.append(
            {
                **base,
                "reference": reference_row["norm"],
                "candidate": candidate_row["norm"],
                "status": status,
                "note": notes,
            }
        )

    for case in corpus["jsonpath"]:
        case_id = case["id"]
        golden_row = golden["jsonpath"][case_id]
        reference_row = jsonpath_rows.get("reference", {}).get(case_id)
        candidate_row = jsonpath_rows.get("candidate", {}).get(case_id)
        base = {
            "id": case_id,
            "family": "jsonpath",
            "route": "run_runtime_smoke/file.json",
            "expression": case.get("expression"),
            "golden": golden_row,
            "goldenProblems": golden_problems.get(case_id, []),
        }
        if reference_row is None or candidate_row is None:
            cases.append({**base, "status": "SKIPPED", "note": ["side not selected"]})
            continue
        if golden_problems.get(case_id):
            cases.append(
                {
                    **base,
                    "reference": reference_row["norm"],
                    "candidate": candidate_row["norm"],
                    "status": "DIVERGENT",
                    "note": ["golden capture is internally inconsistent"],
                }
            )
            continue
        status, notes = jsonpath_case_status(
            golden_row,
            reference_row["norm"],
            candidate_row["norm"],
            platform_supported=windows_or_linux(), case=case,
        )
        cases.append(
            {
                **base,
                "reference": reference_row["norm"],
                "candidate": candidate_row["norm"],
                "status": status,
                "note": notes,
            }
        )

    if {"reference", "candidate"} <= set(sides):
        reference_facts = output_facts_norm(output_rows["reference"])
        candidate_facts = output_facts_norm(output_rows["candidate"])
        status, notes, guards = output_journey_status(
            reference_facts, candidate_facts, expected_token_lines(FIXTURE_STDOUT)
        )
        cases.append(
            {
                "id": "output-journey",
                "family": "output",
                "route": "get_output/search_output/output_checkpoint/output_assert_since",
                "golden": {
                    "checkpoint": "PASS",
                    "matched token lines": expected_token_lines(FIXTURE_STDOUT),
                    "required assertion": "PASS",
                    "forbidden assertion": "FAIL",
                    "missing assertion": "FAIL",
                    "invalid pattern": "refused",
                    "zero timeout": "refused",
                },
                "reference": reference_facts,
                "candidate": candidate_facts,
                "documentedGuardDeltas": guards,
                "status": status,
                "note": notes,
            }
        )
    else:
        cases.append(
            {
                "id": "output-journey",
                "family": "output",
                "route": "get_output/search_output/output_checkpoint/output_assert_since",
                "status": "SKIPPED",
                "note": ["both sides are required for a comparison"],
            }
        )

    summary = {
        status: sum(1 for row in cases if row["status"] == status) for status in STATUSES
    }
    # Only AGREE is parity. A controlled refusal, a partial observation, an
    # unrepresentable case and a skipped side are each reported as non-parity, so a
    # missing route or a platform-limited route can never read as a green result.
    parity = summary["AGREE"] == len(cases) and bool(cases)

    write_json(output / "provenance.json", provenance)
    write_json(
        output / "cases.json",
        {
            "schema": SCHEMA,
            "goldenChecks": golden_checks,
            "cases": cases,
            "summary": summary,
        },
    )
    for name in sides:
        rows = exchange_rows(
            name,
            "search_source",
            {k: v for k, v in source_rows[name].items() if isinstance(v, dict)},
            source_rows[name].get("_frames"),
        )
        rows += exchange_rows(
            name,
            "run_runtime_smoke/file.json",
            {k: v for k, v in jsonpath_rows[name].items() if isinstance(v, dict)},
            jsonpath_rows[name].get("_frames"),
        )
        rows += [
            {
                "side": name,
                "route": "output-journey",
                "case": None,
                "request": call.get("request"),
                "response": call.get("response"),
            }
            for call in output_rows[name].get("calls", [])
        ]
        if output_rows[name].get("frames"):
            rows.append(
                {
                    "side": name,
                    "route": "output-journey",
                    "case": None,
                    "frames": output_rows[name]["frames"],
                }
            )
        write_jsonl(output / f"{name}.jsonl", rows)

    scratch_removed = False
    scratch_error = None
    try:
        shutil.rmtree(scratch)
        scratch_removed = True
    except OSError as error:  # pragma: no cover - reported, never hidden
        scratch_error = repr(error)

    remaining = remaining_processes(cleanup)
    # The exit code reports whether the evidence is complete (cleanup proven, scratch
    # removed), not whether the two sides agree. Parity is only in manifest["status"],
    # so a caller must reject anything but PASS instead of trusting a zero exit.
    family = observe_family()
    cleanup_complete = (remaining == 0 and scratch_removed and complete_cleanup(sides, cleanup)
                        and family_empty(provenance["platform"], family))
    exit_code = 0 if cleanup_complete else 1

    write_json(
        output / "cleanup.json",
        {
            "schema": SCHEMA,
            "scratch": str(scratch),
            "scratchRemoved": scratch_removed,
            "scratchError": scratch_error,
            "remainingObservedProcesses": remaining,
            "kernelFamily": family,
            "sides": cleanup,
        },
    )
    write_json(
        output / "manifest.json",
        {
            "schema": SCHEMA,
            "platform": provenance["platform"],
            "caseIds": [row["id"] for row in cases],
            "summary": summary,
            "parity": parity,
            "routesComplete": set(sides) == {"reference", "candidate"} and all(row["status"] in ("AGREE", "ROUTE_ONLY") for row in cases),
            "cleanupComplete": cleanup_complete,
            "status": (
                "PASS"
                if parity
                and summary["DIVERGENT"] == 0
                and summary["UNREPRESENTABLE"] == 0
                and summary["SKIPPED"] == 0
                and exit_code == 0
                else "NOT_PARITY"
            ),
            "exitCode": exit_code,
            "program": provenance["fixture"]["program"],
            "cleanup": {
                name: {
                    "remaining": remaining_processes(value),
                    "forced_terminations": value.get("forced_terminations"),
                }
                for name, value in cleanup.items()
                if isinstance(value, dict)
            },
            "serverInfo": {
                name: side.initialized for name, side in sides.items()
            },
        },
    )
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--debugger", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--golden", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=("reference", "candidate", "both"), default="both")
    parser.add_argument("--platform-label", default=None)
    arguments = parser.parse_args(argv)
    try:
        with consumer_family() as observe_family:
            return asyncio.run(asyncio.wait_for(run(arguments, observe_family), SCENARIO_TIMEOUT))
    except asyncio.TimeoutError:
        # The scenario exceeded its own budget. The cancellation above already
        # unwound every session, and whatever ran before the budget expired is on
        # disk; this record says plainly that the run was cut short, so a reader
        # never mistakes a truncated evidence tree for a completed one.
        output = arguments.output.resolve()
        if output.is_dir():
            write_json(
                output / "timeout.json",
                {
                    "schema": SCHEMA,
                    "scenarioTimeoutSeconds": SCENARIO_TIMEOUT,
                    "watchdogGraceSeconds": WATCHDOG_GRACE,
                    "complete": False,
                    "detail": "the consumer exceeded its own scenario budget",
                },
            )
        print(
            f"consumer exceeded its {SCENARIO_TIMEOUT:.0f}s budget; "
            f"partial evidence kept under {output}",
            file=sys.stderr,
            flush=True,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
