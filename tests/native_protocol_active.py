"""Observe one owned active debug session per installed peer, after the idle slice.

This is the active component of AC-043-2: it runs *after* the read-only prompt and
resource content capture on the same already-initialized connection, so the idle
evidence is recorded first and is never replaced by this stage's outcome. It reads
``debug://state``, ``debug://threads`` and ``debug://output`` across a real launch,
a real breakpoint stop, a real continue into the fixture's heartbeat loop, an
acknowledged unsubscribe and a normal stop of the owned console target.

What the stage is built to keep honest:

* The only target is the repository ``NativePauseApp`` console fixture, copied
  into each peer's private scratch and built by that peer's own launch. No GUI, no foreign
  process, no guessed PID: the debuggee identity comes from the peer's own
  ``debug://state`` payload, but is only bound to a process that is a descendant
  of this peer, was created after the launch request was written, and carries the
  staged fixture in its command line. The first successful state read that names a
  PID binds it, so a later failure still allows the stop to be checked.
* A refusal is data. A peer that refuses a launch, a breakpoint or an idle thread
  read keeps its raw request, reply and error in the record; :func:`compare`
  names it as a one-sided or shared refusal and never turns it into a success.
* Notification delivery is bound temporally to the exchange that caused the
  change. A notification outside every window is reported as unbound, and a
  notification after the acknowledged unsubscribe is reported separately.
* Volatile identifiers (thread, process, frame and exit values) are compared by
  relationship only: the projection keeps which value the peer selected relative
  to the values it listed, not the numbers themselves.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import ntpath
import re
import time
from pathlib import Path

import psutil

from .native_protocol_content import encoded, require
from .native_protocol_subscriptions import UPDATED, URI as BREAKPOINTS, resource as breakpoint_resource

CARD = "NCD-043"
SLICE = "owned active console session (AC-043-2 live state, output and thread reads)"
STATE = "debug://state"
OUTPUT = "debug://output"
THREADS = "debug://threads"
STAGE_URIS = (STATE, OUTPUT, THREADS)
FIXTURE = ("Program.cs", "NativePauseApp.csproj")
ASSEMBLY = "NativePauseApp.dll"
READY = "NATIVE_PAUSE_READY"
HEARTBEAT = "NATIVE_PAUSE_HEARTBEAT iteration="
LOOP_CONDITION = "if (iteration % 20 == 0)"
MARKER = 'Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={iteration}");'
GUARD_WINDOW = 4
BIRTH_TOLERANCE = 1.0
WINDOWS = ("start", "breakpoint", "continue", "stop")
SETTLE_ATTEMPTS = 60
SETTLE_INTERVAL = 0.2
CLEANUP_TIMEOUT = 15.0

# What this component does not establish. The idle content module keeps its own
# list; this stage adds no claim that belongs to another component.
LIMITATIONS = (
    "Covers one owned console session per installed peer: idle state, launch, a breakpoint "
    "stop, a continue into the fixture's own heartbeat loop, live debug://state, "
    "debug://threads and debug://output reads, subscribe/unsubscribe with the deliveries "
    "those changes caused, and a normal stop. Two-session mux authority, cancellation, "
    "and roots callbacks are not observed here. Launch progress and build logs are recorded separately "
    "from debugger state; silence is not evidence that a client received an update.",
    "The target is the repository NativePauseApp console fixture, copied into this run's "
    "scratch and built by that peer. It proves these reads against one owned ordinary "
    "console program, not against a GUI, a foreign process or an attached target.",
    "Volatile identifiers are compared by relationship: whether an observed thread is one "
    "the peer listed, not which number it chose. Two peers can agree here while using "
    "different thread and process numbers, and this stage does not compare them.",
    "A notification is bound to the change whose exchange window contains it. Output that "
    "the fixture writes while the peer is not asked about it is not a notification claim, "
    "and a delivery outside every recorded window is reported as unbound, never credited.",
    "Both sides are compared as observations; neither is declared correct. A read both "
    "peers refused is a shared characteristic of the session, and a one-sided refusal is "
    "reported as that peer's own refusal rather than as a candidate regression.",
    "The debuggee identity comes from the peer's own state payload and is bound to one of this "
    "peer's own descendants, born after the launch request and carrying the staged fixture in "
    "its command line. A launch whose process is never reported, or is reported but does not "
    "match that binding, is recorded as a gap instead of being assumed away.",
)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


# ── the owned fixture ────────────────────────────────────────────────────


def source_line(text: str) -> int:
    """The breakpoint line: the fixture's own heartbeat ``Console.WriteLine``.

    The stop must land on the write, not on the loop condition that guards it. A
    stop at the condition re-hits on the next iteration before any heartbeat is
    written, so a resume from it never advances the output this stage reads. The
    guard may sit several lines above the write, so the search skips blank lines
    and lone braces rather than requiring an adjacent one-line ``if``.
    """
    lines = text.splitlines()
    found = [index for index, line in enumerate(lines, 1) if MARKER in line]
    require(len(found) == 1, f"the owned fixture must contain exactly one {MARKER!r} line")
    above = [
        line
        for line in lines[max(0, found[0] - 1 - GUARD_WINDOW) : found[0] - 1]
        if line.strip() not in ("", "{", "}")
    ]
    require(
        bool(above) and LOOP_CONDITION in above[-1],
        f"the heartbeat write must be guarded by the fixture's {LOOP_CONDITION!r} condition",
    )
    return found[0]


def prepare(checkout: Path, work: Path) -> dict:
    """Stage only inputs: this peer's own start_debug must produce its assembly."""
    fixture = checkout / "tests" / "fixtures" / "NativePauseApp"
    work.mkdir()
    sources = {}
    for name in FIXTURE:
        data = (fixture / name).read_bytes()
        (work / name).write_bytes(data)
        sources[name] = hashlib.sha256(data).hexdigest()
    source = work / "Program.cs"
    text = source.read_text(encoding="utf-8-sig")
    breakpoint_line = source_line(text)
    lines = text.splitlines()
    trace_lines = [number for number, line in enumerate(lines, 1)
                   if line.strip() == "iteration = unchecked(iteration + 1);"]
    require(len(trace_lines) == 1 and trace_lines[0] + 1 < breakpoint_line
            and lines[trace_lines[0]].strip() == LOOP_CONDITION,
            "the fixture must increment iteration immediately before the heartbeat condition")
    trace_line = trace_lines[0]
    return {
        "sources": sources, "source": str(source), "buildProject": str(work / "NativePauseApp.csproj"),
        "program": str(work / "bin" / "Debug" / "net8.0" / ASSEMBLY),
        "breakpointLine": breakpoint_line, "traceLine": trace_line, "resumedBreakpointLine": trace_line + 1,
    }


# ── projections: volatile identifiers only by relationship ───────────────


def project_state(text: str) -> dict:
    """Facts about one ``debug://state`` value that two peers can share.

    ``currentThreadId``, ``debuggeePid`` and friends are volatile, so only the
    relationship is kept: whether the selected thread is one the payload lists.
    A peer that is not stopped may report no thread list at all, since there is no
    thread set to report; a *stopped* payload without one is refused, because a
    stop is exactly when the thread list has to be there.
    """
    payload = json.loads(text)
    require(isinstance(payload, dict), "debug://state is not a JSON object")
    threads = payload.get("threads")
    require(
        isinstance(threads, list) or (threads is None and payload.get("state") != "stopped"),
        "a stopped debug://state carries no thread list",
    )
    rows = threads or []
    ids = [row.get("id") for row in rows if isinstance(row, dict)]
    require(
        len(ids) == len(rows) and all(type(value) is int for value in ids),
        "debug://state lists a thread without an integer id",
    )
    current = payload.get("currentThreadId")
    return {
        "state": payload.get("state"),
        "execState": payload.get("execState"),
        "stopReason": payload.get("stopReason"),
        "threadCountNonZero": len(ids) > 0,
        "threadIdsDistinct": len(set(ids)) == len(ids),
        "selectedThreadListed": current is None or current in ids,
        "threadSelected": current is not None,
        "debuggeePidIsInteger": type(payload.get("debuggeePid")) is int,
        "exitCodeIsAbsent": payload.get("exitCode") is None,
    }


def project_threads(text: str) -> dict:
    """Facts about one ``debug://threads`` value, without the thread numbers."""
    payload = json.loads(text)
    require(isinstance(payload, list), "debug://threads is not a JSON array")
    rows = [row for row in payload if isinstance(row, dict)]
    require(len(rows) == len(payload), "debug://threads carries a non-object entry")
    ids = [row.get("id") for row in rows]
    return {
        "countNonZero": len(rows) > 0,
        "integerIds": all(type(value) is int for value in ids),
        "idsDistinct": len(set(ids)) == len(ids),
        "namesNonEmpty": all(
            isinstance(row.get("name"), str) and bool(row["name"].strip()) for row in rows
        ),
    }


def project_output(text: str) -> dict:
    """Facts about one ``debug://output`` value: the fixture's own real writes.

    The heartbeat is counted by distinct iteration number, so two reads cannot
    agree merely because the fixture's ready line and its first heartbeat were
    already buffered when the earlier read was taken.
    """
    iterations = sorted(
        {
            int(match.group(1))
            for match in re.finditer(re.escape(HEARTBEAT) + r"(\d+)", text)
        }
    )
    return {
        "ready": READY in text,
        "heartbeats": len(iterations),
        "latest": iterations[-1] if iterations else None,
        "empty": text == "",
    }


def project(uri: str, text: str) -> dict:
    if uri == STATE:
        return project_state(text)
    if uri == THREADS:
        return project_threads(text)
    if uri == OUTPUT:
        return project_output(text)
    raise ValueError(f"no projection for {uri}")


# ── notification delivery bound to a change ──────────────────────────────


def updates(frames: list[dict], start: int, end: int) -> list[dict]:
    found = []
    for row in frames[start:end]:
        if row["direction"] != "received":
            continue
        message = json.loads(row["text"])
        if message.get("method") != UPDATED or "id" in message:
            continue
        params = message.get("params")
        if isinstance(params, dict):
            found.append(params)
    return found


def position(frames: list[dict], direction: str, message: dict) -> int:
    hits = [
        index
        for index, row in enumerate(frames)
        if row["direction"] == direction and json.loads(row["text"]) == message
    ]
    require(len(hits) == 1, "an exchange does not identify exactly one wire frame")
    return hits[0]


def window(frames: list[dict], exchange: dict) -> tuple[int, int]:
    start = position(frames, "sent", exchange["request"])
    end = position(frames, "received", exchange["response"])
    require(start < end, "a reply precedes its own request on the wire")
    return start, end


def launch_feedback(frames: list[dict], exchange: dict | None) -> dict | None:
    if exchange is None:
        return None
    token = exchange['request']['params'].get('_meta', {}).get('progressToken')
    if token is None:
        return None  # An older recording did not ask for progress.
    start, end = window(frames, exchange)
    received, violations = [], []
    def number(value):
        return type(value) is int or (type(value) is float and math.isfinite(value))
    for i, row in enumerate(frames):
        if row['direction'] != 'received':
            continue
        msg = json.loads(row['text'])
        if msg.get('method') != 'notifications/progress':
            continue
        params = msg.get('params')
        if ('id' in msg or not start < i < end or not isinstance(params, dict)
                or params.get('progressToken') != token or not number(params.get('progress'))
                or ('total' in params and not number(params['total']))
                or ('message' in params and not isinstance(params['message'], str))
                or (received and params['progress'] <= received[-1]['progress'])):
            violations.append(i)
        else:
            received.append(params)
    return {'received': received, 'violations': violations}


def build_feedback(frames: list[dict], exchange: dict | None) -> dict | None:
    """Look for the SDK's own project -> assembly line on this call's receiving wire."""
    if exchange is None:
        return None
    args = exchange["request"]["params"]["arguments"]
    if not args.get("pre_build"):
        return None
    start, end = window(frames, exchange)
    expected = args["program"]
    windows = bool(ntpath.splitdrive(expected)[0])
    normalize = ntpath.normcase if windows else (lambda path: path)
    received, outside, wrong_level = [], [], []
    for index, row in enumerate(frames):
        if row["direction"] != "received":
            continue
        msg = json.loads(row["text"])
        if msg.get("method") != "notifications/message":
            continue
        params = msg.get("params") or {}
        text = params.get("data") if isinstance(params, dict) else None
        if not isinstance(text, str):
            continue
        project, arrow, path = text.strip().partition(" -> ")
        if not arrow or project != "NativePauseApp" or normalize(path) != normalize(expected):
            continue
        if not start < index < end or "id" in msg:
            outside.append(index)
        elif params.get("level") != "info":
            wrong_level.append(index)
        else:
            received.append(index)
    return {"assemblyLines": received, "outsideRequest": outside, "wrongLevel": wrong_level,
            "observed": bool(received) and not outside and not wrong_level}


def compare_launch_feedback(reference: dict, candidate: dict) -> dict:
    """Compare progress for the selected owned start, not active resources."""
    def complete(record: dict) -> bool:
        feedback = record.get("launchProgress")
        args = (record.get("calls", {}).get("start", {}).get("request", {})
                .get("params", {}).get("arguments", {}))
        expected = [0, 50, 60, 70, 80, 100] if args.get("pre_build") else [0, 60, 70, 80, 100]
        if not feedback or feedback.get("violations") != []:
            return False
        rows = feedback.get("received", [])
        return (
            [row.get("progress") for row in rows] == expected
            and all(row.get("total") == 100 and isinstance(row.get("message"), str)
                    and row["message"] for row in rows)
        )

    left, right = reference.get("launchProgress"), candidate.get("launchProgress")
    left_ok, right_ok = complete(reference), complete(candidate)
    return {"referenceComplete": left_ok, "candidateComplete": right_ok,
            "matchesReference": left_ok and right_ok and left["received"] == right["received"]}


def mutation_points(frames: list[dict], calls: dict, labels=WINDOWS) -> list[tuple[int, str]]:
    """Frame index of every change request, in wire order."""
    points = []
    for label in labels:
        if label in calls:
            request = calls[label]["request"]
            points.append((position(frames, "sent", request), label))
    return sorted(points)


def silence_points(frames: list[dict], calls: dict, uris=STAGE_URIS) -> list[tuple[int, str]]:
    """Frame index after which a URI's subscription is known to be gone.

    The acknowledged unsubscribe alone is not enough: a peer may have queued a
    delivery before it processed the unsubscribe. ``drain`` is a barrier sent after
    every unsubscribe, so a delivery past *its* reply is unambiguous. Without the
    barrier the ack is used and the ambiguity is recorded by :func:`bind`.
    """
    acked = {}
    for uri in uris:
        label = f"unsubscribe-{uri.rsplit('/', 1)[1]}"
        if label in calls:
            acked[uri] = position(frames, "received", calls[label]["response"])
    if not acked:
        return []
    drained = position(frames, "received", calls["drain"]["response"]) if "drain" in calls else None
    floor = max(acked.values()) if drained is None else max([drained, *acked.values()])
    return [(floor, f"unsubscribe-{uri.rsplit('/', 1)[1]}") for uri in acked]


def bind(frames: list[dict], calls: dict) -> dict:
    """Attribute every delivery to the change before it, unless an unsubscribe intervened.

    A peer may dispatch its update asynchronously, so the delivery is not required
    to fall between its own request and reply: it belongs to the last change whose
    request precedes it. An update that follows an acknowledged unsubscribe of its
    own URI is never attributed to a change, because that subscription was gone.
    """
    changes = mutation_points(frames, calls)
    silences = silence_points(frames, calls)
    credited = {label: [] for _, label in changes}
    unbound, silenced = [], {}
    for index, row in enumerate(frames):
        if row["direction"] != "received":
            continue
        message = json.loads(row["text"])
        if message.get("method") != UPDATED or "id" in message:
            continue
        params = message.get("params")
        if not isinstance(params, dict):
            continue
        uri = params.get("uri")
        before = [label for at, label in changes if at < index]
        closed = [
            label
            for at, label in silences
            if at < index
            and label == f"unsubscribe-{str(uri).rsplit('/', 1)[1]}"
        ]
        if closed:
            silenced.setdefault(uri, []).append(index)
            continue
        if not before:
            unbound.append({"index": index, "uri": uri})
            continue
        credited[before[-1]].append(uri)
    return {"credited": credited, "unbound": unbound, "silenced": silenced}


def delivered(frames: list[dict], calls: dict, labels=WINDOWS) -> dict:
    """URIs credited to each change that caused them."""
    return bind(frames, calls)["credited"]


def unbound(frames: list[dict], calls: dict, labels=WINDOWS) -> list[dict]:
    """Updates before any recorded change; they are never claimed by this stage."""
    return bind(frames, calls)["unbound"]


def afterwards(frames: list[dict], calls: dict, label: str, uri: str) -> list:
    """Updates of ``uri`` observed after its unsubscribe is known to have taken effect.

    The floor is the drain barrier sent after every unsubscribe, so a delivery the
    peer queued before it processed the unsubscribe does not count as a violation
    of it. Without a barrier the unsubscribe's own acknowledged reply is the floor.
    """
    if label not in calls:
        return []
    floor = window(frames, calls[label])[1]
    if "drain" in calls:
        floor = max(floor, window(frames, calls["drain"])[1])
    return [
        params.get("uri")
        for params in updates(frames, floor + 1, len(frames))
        if params.get("uri") == uri
    ]


# ── binding a record to the wire the peer actually saw ───────────────────


def verify(record: dict, exchanges: list[dict]) -> dict:
    """Refuse a stored call that is not byte-equal to a frame the peer recorded."""
    by_id = {}
    for exchange in exchanges:
        key = exchange["request"].get("id")
        require(type(key) is int, "an active wire exchange has no integer request id")
        require(key not in by_id, "the active wire repeats a request id")
        by_id[key] = exchange
    require(bool(by_id), "the peer recorded no active exchanges")
    seen = set()
    for label, exchange in record["calls"].items():
        request, response = exchange["request"], exchange["response"]
        key = request.get("id")
        require(type(key) is int, f"{label} has no integer request id")
        require(key not in seen, f"{label} reuses request id {key}")
        seen.add(key)
        require(key in by_id, f"{label} is missing from the raw wire")
        require(
            encoded(request) == encoded(by_id[key]["request"]),
            f"{label} request is not the raw wire request",
        )
        require(
            encoded(response) == encoded(by_id[key]["response"]),
            f"{label} reply is not the raw wire reply",
        )
        require(
            type(response.get("id")) is int and response["id"] == key,
            f"{label} answers a different request",
        )
    return {"calls": len(seen), "reads": len(record["reads"])}


# ── the owned debuggee identity ──────────────────────────────────────────


def candidate_pid(payload: dict) -> int | None:
    """The debuggee PID a state value names, or ``None`` when it names none."""
    pid = payload.get("debuggeePid") or payload.get("processId")
    return pid if type(pid) is int else None


def born_after(created: float | None, launched_at: float) -> bool:
    """Whether a process was created at or after the launch request was written."""
    return created is not None and created >= launched_at - BIRTH_TOLERANCE


def fixture_command(argv, prepared: dict) -> bool:
    """Whether a command line names the staged fixture program, not another binary."""
    stem = Path(prepared["program"]).stem.lower()
    for raw in argv or ():
        text = str(raw).strip().strip('"')
        if not text:
            continue
        if Path(text.replace("\\", "/")).name.rsplit(".", 1)[0].lower() == stem:
            return True
    return False


def bind_identity(payload: dict, peer, prepared: dict, launched_at: float) -> dict:
    """Bind the reported PID to this peer's own descendant running the staged fixture.

    The PID in a state value is only an observation until it is checked: it must be
    one of the peer's live descendants, created no earlier than the launch request,
    whose command line names the staged program. A PID that fails any of those is
    reported as a gap and never opened or signalled on its own.
    """
    pid = candidate_pid(payload)
    if pid is None:
        return {"pid": None, "createTime": None, "error": "the state carried no integer pid"}
    try:
        descended = {child.pid for child in peer.children(recursive=True)}
    except psutil.Error as error:
        return {"pid": pid, "createTime": None, "error": f"{type(error).__name__}: {error}"}
    if pid not in descended:
        return {
            "pid": pid,
            "createTime": None,
            "error": f"pid {pid} is not a descendant of the peer's own process tree",
        }
    try:
        process = psutil.Process(pid)
        created, argv = process.create_time(), process.cmdline()
        alive = process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.Error as error:
        return {"pid": pid, "createTime": None, "error": f"{type(error).__name__}: {error}"}
    if not alive:
        return {"pid": pid, "createTime": created, "error": "the reported process is already gone"}
    if not born_after(created, launched_at):
        return {
            "pid": pid,
            "createTime": None,
            "observedBirth": created,
            "error": "the reported process predates the launch request",
        }
    if not fixture_command(argv, prepared):
        return {
            "pid": pid,
            "createTime": None,
            "observedBirth": created,
            "error": "the reported process does not run the staged fixture",
        }
    return {"pid": pid, "createTime": created, "error": None}


async def termination(identity: dict | None) -> dict:
    """Re-observe the pinned identity after the stop; a reused PID is not it."""
    if not identity or identity.get("createTime") is None:
        return {
            "pid": (identity or {}).get("pid"),
            "terminated": None,
            "observed": "no pinned identity",
            "error": (identity or {}).get("error") or "no debuggee identity was captured",
        }
    pid, created = identity["pid"], identity["createTime"]
    deadline = asyncio.get_running_loop().time() + CLEANUP_TIMEOUT
    while True:
        try:
            process = psutil.Process(pid)
            if (
                process.create_time() != created
                or process.status() == psutil.STATUS_ZOMBIE
                or not process.is_running()
            ):
                return {
                    "pid": pid,
                    "terminated": True,
                    "observed": "the pinned identity is gone",
                    "error": None,
                }
        except psutil.NoSuchProcess:
            return {"pid": pid, "terminated": True, "observed": "PID absent", "error": None}
        except psutil.Error as error:
            return {
                "pid": pid,
                "terminated": None,
                "observed": "the identity could not be re-read",
                "error": f"{type(error).__name__}: {error}",
            }
        if asyncio.get_running_loop().time() >= deadline:
            return {
                "pid": pid,
                "terminated": False,
                "observed": "the pinned identity was still alive",
                "error": None,
            }
        await asyncio.sleep(0.1)


# ── one active stage on one peer ─────────────────────────────────────────


def payload(reply: dict) -> dict:
    """The tool payload a peer returned, without deciding that it succeeded."""
    if "error" in reply:
        raise ValueError(f"the peer refused the call: {json.dumps(reply['error'])}")
    result = reply.get("result")
    if not isinstance(result, dict):
        raise ValueError("a tool reply carries no result object")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content")
    if not (isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)):
        raise ValueError("a tool reply carries no single content item")
    text = content[0].get("text")
    if not isinstance(text, str):
        raise ValueError("a tool reply carries no text payload")
    return json.loads(text)


def named_errors(reply: dict | None, payload_value: dict) -> list:
    """Every error name a tool reply carries, from each channel that can carry one.

    A native tool can answer a failed call inside a transport-successful reply with
    ``isError`` false, so the structured content and the text item are both read.
    """
    found = []
    named = payload_value.get("error")
    if isinstance(named, str) and named.strip():
        found.append(named)
    elif isinstance(named, dict):
        found.append(named.get("message") or named.get("code") or "no reason given")
    item = ((reply or {}).get("result") or {}).get("content")
    if isinstance(item, list) and len(item) == 1 and isinstance(item[0], dict):
        text = item[0].get("text")
        if isinstance(text, str):
            try:
                inner = json.loads(text)
            except ValueError:
                inner = None
            if isinstance(inner, dict):
                named = inner.get("error")
                if isinstance(named, str) and named.strip() and named not in found:
                    found.append(named)
    return found


def refusal(payload_value: dict, label: str, reply: dict | None = None) -> None:
    """Stop on a refusal the peer returned inside a successful transport reply.

    A native tool reports a failure as a top-level ``error`` with ``isError`` false,
    so every channel is inspected: the payload's own ``error``, its ``success`` and
    ``isError`` fields, the text item's ``error``, and the outer MCP ``isError``
    flag. The refusal keeps the error name it carried instead of being read as a
    successful call.
    """
    result = (reply or {}).get("result")
    outer = result.get("isError") is True if isinstance(result, dict) else False
    names = named_errors(reply, payload_value)
    stopped = (
        outer
        or payload_value.get("success") is False
        or payload_value.get("isError") is True
        or bool(names)
    )
    if not stopped:
        return
    reason = names[0] if names else (payload_value.get("message") or "no reason given")
    raise ValueError(
        f"{label} was refused: {reason} ({json.dumps(payload_value, sort_keys=True)[:400]})"
    )


def peer_process(wire):
    """The peer's own process handle, the only tree the debuggee may come from."""
    pid = getattr(getattr(wire, "process", None), "pid", None)
    if type(pid) is not int:
        return None
    try:
        return psutil.Process(pid)
    except psutil.Error:
        return None


def live_breakpoint_evidence(frames: list[dict], calls: dict, prepared: dict) -> dict:
    source, line = prepared["source"], prepared["breakpointLine"]
    normalize = ntpath.normcase if ntpath.splitdrive(source)[0] else lambda path: path

    def entries(label):
        return breakpoint_resource(calls[label]["response"])

    def shows_fixture(label):
        observed = entries(label)
        if not isinstance(observed, dict) or len(observed) != 1:
            return False
        path, rows = next(iter(observed.items()))
        return (normalize(path) == normalize(source) and isinstance(rows, list) and len(rows) == 1
                and isinstance(rows[0], dict) and rows[0].get("line") == line)

    def deliveries_between(change, next_change):
        left = window(frames, calls[change])[0]
        right = window(frames, calls[next_change])[0]
        require(left < right, "breakpoint mutation windows overlap or run backwards")
        return sum(row.get("uri") == BREAKPOINTS for row in updates(frames, left + 1, right))

    drain = window(frames, calls["drain"])[1]
    require(window(frames, calls["unsubscribe-breakpoints"])[1] < drain
            < window(frames, calls["breakpoint-silent"])[0], "missing unsubscribe barrier before new mutation")
    return {
        "initiallyEmpty": entries("breakpoints-initial") == {},
        "observedAdded": shows_fixture("breakpoints-added"),
        "observedCleared": entries("breakpoints-cleared") == {},
        "observedAfterUnsubscribe": shows_fixture("breakpoints-after-unsubscribe"),
        "addDeliveries": deliveries_between("breakpoint-added", "breakpoint-cleared"),
        "clearDeliveries": deliveries_between("breakpoint-cleared", "unsubscribe-breakpoints"),
        "deliveriesAfterDrain": sum(row.get("uri") == BREAKPOINTS for row in updates(frames, drain + 1, len(frames))),
    }


async def wait_breakpoint_update(wire, start: int, change: str) -> None:
    if any(row.get("uri") == BREAKPOINTS for row in updates(wire.frames, start, len(wire.frames))):
        return
    try:
        async with asyncio.timeout(3):
            while True:
                message = await wire.receive()
                require("id" not in message and "method" in message, "unexpected message awaiting breakpoint update")
                if message["method"] == UPDATED and (message.get("params") or {}).get("uri") == BREAKPOINTS:
                    return
    except TimeoutError as error:
        raise ValueError(f"no breakpoint resource update after {change}") from error


async def observe(wire, prepared: dict, *, breakpoints_only: bool = False) -> dict:
    """Drive the owned fixture over one peer's own wire and record what it did.

    Every exchange is kept as the peer recorded it, so a refusal or a partial run
    stays diagnosable. Only the peer's transport failing escapes as an error the
    caller cannot inspect; a protocol refusal is recorded and the stage stops.

    The debuggee identity is bound while the target is still alive: the first
    successful ``debug://state`` read that names a PID binds it, so a failure in
    any later step still leaves the stop checkable instead of orphaned.
    """
    record = {
        "card": CARD,
        "slice": SLICE,
        "prepared": prepared,
        "calls": {},
        "reads": {},
        "payloads": {},
        "deliveries": {},
        "unbound": [],
        "afterUnsubscribe": [],
        "settled": {},
        "silenced": {},
        "identity": None,
        "cleanup": None,
        "cleanupStop": None,
        "error": None,
        "binding": None,
    }
    calls = record["calls"]
    launched_at = None
    peer = peer_process(wire)

    async def call(label: str, name: str, arguments: dict) -> dict:
        params = {"name": name, "arguments": arguments}
        if label == "start":
            params["_meta"] = {"progressToken": "owned-console-start"}
        exchange = await wire.call("tools/call", params)
        calls[label] = exchange
        value = payload(exchange["response"])
        refusal(value, label, exchange["response"])
        return value

    async def method(label: str, name: str, params: dict) -> dict:
        """A protocol method that is not a tool call; a JSON-RPC error is a refusal."""
        exchange = await wire.call(name, params)
        calls[label] = exchange
        request = exchange["request"]
        require(
            request.get("method") == name,
            f"{label} was not sent as {name}",
        )
        reply = exchange["response"]
        if "error" in reply:
            raise ValueError(f"{label} was refused: {json.dumps(reply['error'])[:400]}")
        result = reply.get("result")
        if not isinstance(result, dict):
            raise ValueError(f"{label} returned no result object")
        return result

    def bind_state(label: str) -> None:
        """Bind the reported PID once, from the first state value that names one."""
        if record["identity"] is not None or launched_at is None:
            return
        text = record["payloads"].get(label)
        if text is None:
            return
        value = json.loads(text)
        if candidate_pid(value) is None:
            return
        if peer is not None:
            bound = bind_identity(value, peer, prepared, launched_at)
        else:
            bound = {
                "pid": candidate_pid(value),
                "createTime": None,
                "error": "the peer process tree is unknown, so the pid cannot be bound",
            }
        bound["from"] = label
        record["identity"] = bound

    async def read(label: str, uri: str) -> dict:
        exchange = await wire.call("resources/read", {"uri": uri})
        calls[label] = exchange
        reply = exchange["response"]
        item = {"uri": uri, "error": reply.get("error"), "facts": None}
        if "error" not in reply:
            result = reply.get("result")
            contents = result.get("contents") if isinstance(result, dict) else None
            if not (
                isinstance(contents, list)
                and len(contents) == 1
                and isinstance(contents[0], dict)
            ):
                raise ValueError(f"{uri} did not return one content item")
            text = contents[0].get("text")
            if not isinstance(text, str):
                raise ValueError(f"{uri} returned no text")
            record["payloads"][label] = text
            item["facts"] = project(uri, text)
            if uri == STATE:
                bind_state(label)
        record["reads"][label] = item
        return item

    async def until(prefix: str, uri: str, predicate, description: str) -> dict:
        """Poll one resource until its real value satisfies ``predicate``."""
        for attempt in range(1, SETTLE_ATTEMPTS + 1):
            label = f"{prefix}-{attempt}"
            item = await read(label, uri)
            facts = item["facts"]
            if facts is not None and predicate(facts):
                record["settled"][prefix] = label
                return item
            await asyncio.sleep(SETTLE_INTERVAL)
        raise ValueError(f"{prefix}: the peer never reported {description}")

    def state_is(*names: str):
        return lambda facts: facts["state"] in names

    started = False
    try:
        if not breakpoints_only:
            await read("state-idle", STATE)
            await read("threads-idle", THREADS)
            await read("output-idle", OUTPUT)
            for uri in STAGE_URIS:
                slug = uri.rsplit("/", 1)[1]
                await method(f"subscribe-{slug}", "resources/subscribe", {"uri": uri})
                await method(f"subscribe-{slug}-again", "resources/subscribe", {"uri": uri})
        launched_at = time.time()
        project_file = prepared.get("buildProject")
        args = {"program": prepared["program"], "cwd": str(Path(project_file or prepared["program"]).parent),
                "pre_build": project_file is not None}
        if project_file is not None:
            args.update(build_project=project_file, build_configuration="Debug")
        await call("start", "start_debug", args)
        started = True
        if project_file is not None:
            record["builtProgramSha256"] = sha256(Path(prepared["program"]))
        await until("state-running", STATE, state_is("running"), "the target running")
        if breakpoints_only:
            identity = record["identity"] or {}
            require(identity.get("createTime") is not None and not identity.get("error"),
                    "the live breakpoint observer did not bind the owned console")
            uri = {"uri": BREAKPOINTS}
            target = {"file": prepared["source"], "line": prepared["breakpointLine"]}
            await method("breakpoints-initial", "resources/read", uri)
            await method("subscribe-breakpoints", "resources/subscribe", uri)
            start = len(wire.frames)
            await call("breakpoint-added", "add_breakpoint", target)
            await method("breakpoints-added", "resources/read", uri)
            await wait_breakpoint_update(wire, start, "add")
            await method("breakpoint-add-barrier", "ping", {})
            start = len(wire.frames)
            await call("breakpoint-cleared", "clear_breakpoints", {"file": prepared["source"]})
            await method("breakpoints-cleared", "resources/read", uri)
            await wait_breakpoint_update(wire, start, "clear")
            await method("unsubscribe-breakpoints", "resources/unsubscribe", uri)
            await method("drain", "ping", {})
            await call("breakpoint-silent", "add_breakpoint", target)
            await method("breakpoints-after-unsubscribe", "resources/read", uri)
        else:
            await until("output-ready", OUTPUT, lambda facts: facts["ready"], "the fixture's own ready line")
            await call(
                "breakpoint",
                "add_breakpoint",
                {"file": prepared["source"], "line": prepared["breakpointLine"]},
            )
            await until("state-breakpoint", STATE, state_is("stopped"), "the breakpoint stop")
            stopped_threads = await read("threads-live", THREADS)
            require(
                (stopped_threads["facts"] or {}).get("countNonZero") is True,
                "the stopped session reported no live thread",
            )
            live = await read("output-live", OUTPUT)
            stopped_at = (live["facts"] or {}).get("latest") or 0
            await call("continue", "continue_execution", {})
            await until(
                "output-heartbeat",
                OUTPUT,
                lambda facts: (facts["latest"] or 0) > stopped_at,
                "the fixture advance past the stop it was resumed from",
            )
            await read("threads-heartbeat", THREADS)
            for uri in STAGE_URIS:
                await method(f"unsubscribe-{uri.rsplit('/', 1)[1]}", "resources/unsubscribe", {"uri": uri})
            await method("drain", "ping", {})
        await call("stop", "stop_debug", {})
        started = False
        await until("state-idle-after", STATE, state_is("idle", "terminated"), "the target gone")
        if not breakpoints_only:
            await read("threads-idle-after", THREADS)
            await read("output-idle-after", OUTPUT)
        await method("barrier", "ping", {})
    except Exception as error:
        record["error"] = f"{type(error).__name__}: {error}"
    finally:
        if started:
            try:
                await call("stop-cleanup", "stop_debug", {})
            except Exception as error:
                record["cleanupStop"] = f"{type(error).__name__}: {error}"
        frames = getattr(wire, "frames", None) or []
        if frames:
            try:
                record["launchProgress"] = launch_feedback(frames, calls.get("start"))
                record["buildFeedback"] = build_feedback(frames, calls.get("start"))
                record["deliveries"] = delivered(frames, calls)
                record["unbound"] = unbound(frames, calls)
                record["afterUnsubscribe"] = {
                    uri: afterwards(
                        frames, calls, f"unsubscribe-{uri.rsplit('/', 1)[1]}", uri
                    )
                    for uri in STAGE_URIS
                }
                record["silenced"] = bind(frames, calls)["silenced"]
            except Exception as error:
                record["deliveryError"] = f"{type(error).__name__}: {error}"
            try:
                record["binding"] = verify(record, list(getattr(wire, "exchanges", [])))
                if breakpoints_only and record["error"] is None:
                    record["breakpoints"] = live_breakpoint_evidence(frames, calls, prepared)
            except Exception as error:
                record["bindingError"] = f"{type(error).__name__}: {error}"
        record["cleanup"] = await termination(record["identity"])
    return record


# ── comparison ───────────────────────────────────────────────────────────


def comparable(record: dict) -> dict:
    """The reads two peers can be compared on, without settle-attempt counts.

    A peer may need a different number of polls before it reports a state, so the
    settled read of each prefix stands for the whole poll sequence; every other
    read keeps its own label.
    """
    reads = record.get("reads") or {}
    settled = record.get("settled") or {}
    chosen = {}
    for prefix, label in settled.items():
        if label in reads:
            chosen[prefix] = reads[label]
    for label, item in reads.items():
        prefix, _, attempt = label.rpartition("-")
        if settled.get(prefix) in reads and attempt.isdecimal() and item.get("error") is None:
            continue  # The successful poll sequence is represented by its settled read.
        chosen[label] = item
    return chosen


def counts(record: dict) -> dict:
    """The facts of every thread read that returned a list, settled polls collapsed."""
    facts = {}
    for label, item in comparable(record).items():
        if item.get("error") is not None:
            continue
        data = item.get("facts") or {}
        if item["uri"] == THREADS:
            facts[label] = data
    return facts


def shapes(uris: list) -> dict:
    """How one change's deliveries are shaped, keeping counts and order as data.

    Two peers can deliver the same URIs a different number of times or in a
    different order without disagreeing about *what* the change published, and the
    repeat count depends on how many intermediate stops the peer reported. The set
    is the claim; the counts and the first-seen order are observations beside it.
    """
    order, seen = [], set()
    for uri in uris:
        if uri not in seen:
            seen.add(uri)
            order.append(uri)
    return {
        "set": sorted(seen),
        "order": order,
        "counts": {uri: uris.count(uri) for uri in sorted(seen)},
    }


def barriers(record: dict) -> dict:
    """Whether the wire carried the unsubscribe acknowledgement and its barriers."""
    calls = record.get("calls") or {}
    return {
        "unsubscribed": sorted(
            label for label in calls if label.startswith("unsubscribe-") and "again" not in label
        ),
        "drain": "drain" in calls,
        "barrier": "barrier" in calls,
    }


def post_stop(record: dict) -> dict:
    """The reads taken after the stop, and whether each still produced valid data.

    ``observed`` is true only when the post-stop state value itself was read and
    projected: an absent read is ``None``, never a satisfied condition.
    """
    rows = comparable(record)
    state = rows.get("state-idle-after") or {}
    facts = state.get("facts")
    reads = {}
    for label in ("state-idle-after", "threads-idle-after", "output-idle-after"):
        item = rows.get(label)
        if item is None:
            reads[label] = "absent"
        elif item.get("error") is not None:
            reads[label] = "refused"
        elif item.get("facts") is not None:
            reads[label] = "valid"
        else:
            reads[label] = "unreadable"
    return {
        "observed": facts is not None,
        "state": (facts or {}).get("state"),
        "gone": None if facts is None else (facts or {}).get("state") in ("idle", "terminated"),
        "reads": reads,
    }


def requirements(record: dict) -> dict:
    """What this stage must actually have observed, named so a gap cannot pass.

    Every entry is an observation the run made. ``False`` (or ``None``) means the
    stage did not see it, which is reported instead of being counted as a pass.
    """
    settled = record.get("settled") or {}
    threads = counts(record)
    stop = post_stop(record)
    shape = barriers(record)
    cleanup = record.get("cleanup") or {}
    return {
        "launched": "state-running" in settled,
        "stopped": "state-breakpoint" in settled,
        "liveThreadsNonEmpty": any(
            (facts or {}).get("countNonZero") is True for facts in threads.values()
        ),
        "laterOutput": "output-heartbeat" in settled,
        "unsubscribeBarrier": bool(shape["unsubscribed"]) and shape["drain"],
        "cleanupTerminated": cleanup.get("terminated") is True,
        "postStopStateObserved": stop["observed"],
        "postStopDataValid": stop["observed"] and stop["reads"]["state-idle-after"] == "valid",
        "finalBarrier": shape["barrier"],
    }


def compare(reference: dict, candidate: dict) -> dict:
    """Name the active-stage differences from the two peers' own records.

    A read both peers refused is a shared characteristic of their state, not a
    candidate regression; a read refused by one side is reported as that side's
    refusal. ``complete`` is true only when both sides observed every live fact in
    :func:`requirements`; an absent read never satisfies one. No field here is a
    qualification of the product.
    """
    reads = {side: comparable(record) for side, record in
             (("reference", reference), ("candidate", candidate))}
    labels = sorted(set(reads["reference"]) | set(reads["candidate"]))
    differing, refusals, missing = [], {}, {}
    for label in labels:
        left, right = reads["reference"].get(label), reads["candidate"].get(label)
        if left is None or right is None:
            missing[label] = {"reference": left is not None, "candidate": right is not None}
            differing.append(label)
            continue
        left_refused, right_refused = left.get("error") is not None, right.get("error") is not None
        if left_refused or right_refused:
            if left_refused != right_refused:
                differing.append(label)
            refusals[label] = {"reference": left.get("error"), "candidate": right.get("error")}
            continue
        if left.get("facts") != right.get("facts"):
            differing.append(label)

    def side(record: dict) -> dict:
        rows = comparable(record)
        return {
            "requirements": requirements(record),
            "error": record.get("error"),
            "settled": sorted(record.get("settled") or {}),
            "liveThreads": counts(record),
            "launchProgress": record.get("launchProgress"),
            "buildFeedback": record.get("buildFeedback"),
            "builtProgramSha256": record.get("builtProgramSha256"),
            "output": {
                label: item.get("facts")
                for label, item in rows.items()
                if item["uri"] == OUTPUT and item.get("facts") is not None
            },
            "state": {
                label: item.get("facts")
                for label, item in rows.items()
                if item["uri"] == STATE and item.get("facts") is not None
            },
            "postStop": post_stop(record),
            "deliveries": record.get("deliveries"),
            "unbound": record.get("unbound"),
            "afterUnsubscribe": record.get("afterUnsubscribe"),
            "silenced": record.get("silenced"),
            "barriers": barriers(record),
            "binding": record.get("binding"),
            "bindingError": record.get("bindingError"),
            "deliveryError": record.get("deliveryError"),
            "refusedReads": sorted(
                label for label, item in rows.items() if item.get("error") is not None
            ),
            "cleanup": record.get("cleanup"),
        }

    shaped = {name: {label: shapes(uris) for label, uris in (record.get("deliveries") or {}).items()}
              for name, record in (("reference", reference), ("candidate", candidate))}
    common = sorted(set(shaped["reference"]) | set(shaped["candidate"]))
    delivery_differences = [
        label for label in common
        if set(shaped["reference"].get(label, {}).get("set") or [])
        != set(shaped["candidate"].get(label, {}).get("set") or [])
    ]
    order_differences = {
        label: {
            "reference": shaped["reference"].get(label, {}).get("order"),
            "candidate": shaped["candidate"].get(label, {}).get("order"),
        }
        for label in common
        if label not in delivery_differences
        and shaped["reference"].get(label, {}).get("order")
        != shaped["candidate"].get(label, {}).get("order")
    }
    count_differences = {
        label: {
            "reference": shaped["reference"].get(label, {}).get("counts"),
            "candidate": shaped["candidate"].get(label, {}).get("counts"),
        }
        for label in common
        if label not in delivery_differences
        and shaped["reference"].get(label, {}).get("counts")
        != shaped["candidate"].get(label, {}).get("counts")
    }
    observed = {name: requirements(record) for name, record in
                (("reference", reference), ("candidate", candidate))}
    return {
        "supported": {
            "reference": reference.get("error") is None,
            "candidate": candidate.get("error") is None,
        },
        "errors": {
            "reference": reference.get("error"),
            "candidate": candidate.get("error"),
        },
        "readLabels": labels,
        "readDifferences": differing,
        "readsMissing": missing,
        "refusals": refusals,
        "deliveries": {name: dict(record.get("deliveries") or {}) for name, record in
                       (("reference", reference), ("candidate", candidate))},
        "deliveryDifferences": delivery_differences,
        "deliveryOrderDifferences": order_differences,
        "deliveryCountDifferences": count_differences,
        "launchFeedback": compare_launch_feedback(reference, candidate),
        "buildLogObserved": {
            name: (bool((record.get("buildFeedback") or {}).get("observed"))
                   and bool(re.fullmatch(r"[0-9a-f]{64}", record.get("builtProgramSha256") or "")))
            if record.get("buildFeedback") is not None else None
            for name, record in (("reference", reference), ("candidate", candidate))
        },
        "requirements": observed,
        "unmet": {name: sorted(key for key, held in held.items() if not held)
                  for name, held in observed.items()},
        "state": {"reference": side(reference), "candidate": side(candidate)},
        "complete": all(
            record.get("error") is None and all(held.values())
            for record, held in ((reference, observed["reference"]),
                                 (candidate, observed["candidate"]))
        ),
        "limits": list(LIMITATIONS),
        "note": (
            "An active-stage difference is an observation of this owned session, not a "
            "qualification of NCD-043; a refusal is reported where it was observed. "
            "Delivery counts and first-seen order are recorded beside the delivered set "
            "because how many intermediate stops a peer reported is not a contract."
        ),
    }
