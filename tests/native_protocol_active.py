"""Observe one owned active debug session per installed peer, after the idle slice.

This is the active component of AC-043-2: it runs *after* the read-only prompt and
resource content capture on the same already-initialized connection, so the idle
evidence is recorded first and is never replaced by this stage's outcome. It reads
``debug://state``, ``debug://threads`` and ``debug://output`` across a real launch,
a real breakpoint stop, a real continue into the fixture's heartbeat loop, an
acknowledged unsubscribe and a normal stop of the owned console target.

What the stage is built to keep honest:

* The only target is the repository ``NativePauseApp`` console fixture, copied
  into this run's scratch directory and compiled once there. No GUI, no foreign
  process, no guessed PID: the debuggee identity comes from the peer's own
  ``debug://state`` payload and is pinned by PID *and* creation time before the
  stop, then re-observed after it.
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
import re
import subprocess
from pathlib import Path

import psutil

from .native_protocol_content import encoded, require
from .native_protocol_subscriptions import UPDATED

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
MARKER = "if (iteration % 20 == 0)"
WINDOWS = ("start", "breakpoint", "continue", "stop")
BUILD_TIMEOUT = 1800
SETTLE_ATTEMPTS = 60
SETTLE_INTERVAL = 0.2
CLEANUP_TIMEOUT = 15.0
TAIL_BYTES = 2048

# What this component does not establish. The idle content module keeps its own
# list; this stage adds no claim that belongs to another component.
LIMITATIONS = (
    "Covers one owned console session per installed peer: idle state, launch, a breakpoint "
    "stop, a continue into the fixture's own heartbeat loop, live debug://state, "
    "debug://threads and debug://output reads, subscribe/unsubscribe with the deliveries "
    "those changes caused, and a normal stop. Two-session mux authority, cancellation, "
    "progress and roots callbacks are not observed here and stay unqualified.",
    "The target is the repository NativePauseApp console fixture, copied into this run's "
    "scratch and compiled once there. It proves these reads against one owned ordinary "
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
    "The debuggee identity comes from the peer's own state payload and is pinned by PID and "
    "creation time. A process that a peer launched and never reported cannot be re-observed "
    "here, and that gap is recorded instead of being assumed away.",
)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tail(data: bytes) -> str:
    return data[-TAIL_BYTES:].decode("utf-8", errors="replace")


# ── the owned fixture ────────────────────────────────────────────────────


def source_line(text: str) -> int:
    """The one line the breakpoint is requested at, taken from the copied source."""
    lines = text.splitlines()
    found = [index for index, line in enumerate(lines, 1) if MARKER in line]
    require(len(found) == 1, f"the owned fixture must contain exactly one {MARKER!r} line")
    require(
        f'Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={{iteration}}");'
        in "\n".join(lines[found[0] - 1 : found[0] + 3]),
        "the breakpoint line must be followed by the fixture's own heartbeat write",
    )
    return found[0]


def prepare(checkout: Path, work: Path) -> dict:
    """Copy the repository console fixture into this run's scratch and build it once."""
    fixture = checkout / "tests" / "fixtures" / "NativePauseApp"
    work.mkdir()
    sources = {}
    for name in FIXTURE:
        data = (fixture / name).read_bytes()
        (work / name).write_bytes(data)
        sources[name] = hashlib.sha256(data).hexdigest()
    project = work / "NativePauseApp.csproj"
    argv = ["dotnet", "build", str(project), "-c", "Debug", "--disable-build-servers", "-nologo"]
    result = subprocess.run(argv, cwd=work, capture_output=True, timeout=BUILD_TIMEOUT)
    require(
        result.returncode == 0,
        "the owned active fixture did not build: " + tail(result.stdout + result.stderr),
    )
    program = work / "bin" / "Debug" / "net8.0" / ASSEMBLY
    require(program.is_file(), f"the owned active fixture produced no {ASSEMBLY}")
    source = work / "Program.cs"
    return {
        "card": CARD,
        "slice": SLICE,
        "delivery": "owned scratch copy of the repository NativePauseApp console fixture",
        "sources": sources,
        "program": str(program),
        "programSha256": sha256(program),
        "source": str(source),
        "breakpointLine": source_line(source.read_text(encoding="utf-8-sig")),
        "build": {
            "argv": argv,
            "cwd": str(work),
            "stdout": tail(result.stdout),
            "stderr": tail(result.stderr),
        },
    }


# ── projections: volatile identifiers only by relationship ───────────────


def project_state(text: str) -> dict:
    """Facts about one ``debug://state`` value that two peers can share.

    ``currentThreadId``, ``debuggeePid`` and friends are volatile, so only the
    relationship is kept: whether the selected thread is one the payload lists.
    """
    payload = json.loads(text)
    require(isinstance(payload, dict), "debug://state is not a JSON object")
    threads = payload.get("threads")
    require(isinstance(threads, list), "debug://state carries no thread list")
    ids = [row.get("id") for row in threads if isinstance(row, dict)]
    require(
        len(ids) == len(threads) and all(type(value) is int for value in ids),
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


def identify(payload: dict) -> dict:
    """Pin the debuggee by PID and creation time, from the peer's own state value."""
    pid = payload.get("debuggeePid") or payload.get("processId")
    if type(pid) is not int:
        return {"pid": None, "createTime": None, "error": "the state carried no integer pid"}
    try:
        return {"pid": pid, "createTime": psutil.Process(pid).create_time(), "error": None}
    except psutil.Error as error:
        return {"pid": pid, "createTime": None, "error": f"{type(error).__name__}: {error}"}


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


def refusal(payload_value: dict, label: str) -> None:
    if payload_value.get("success") is False or payload_value.get("isError") is True:
        raise ValueError(f"{label} was refused: {json.dumps(payload_value, sort_keys=True)[:400]}")


async def observe(wire, prepared: dict) -> dict:
    """Drive the owned fixture over one peer's own wire and record what it did.

    Every exchange is kept as the peer recorded it, so a refusal or a partial run
    stays diagnosable. Only the peer's transport failing escapes as an error the
    caller cannot inspect; a protocol refusal is recorded and the stage stops.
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
        "error": None,
        "binding": None,
    }
    calls = record["calls"]

    async def call(label: str, name: str, arguments: dict) -> dict:
        exchange = await wire.call("tools/call", {"name": name, "arguments": arguments})
        calls[label] = exchange
        value = payload(exchange["response"])
        refusal(value, label)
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
        await read("state-idle", STATE)
        await read("threads-idle", THREADS)
        await read("output-idle", OUTPUT)
        for uri in STAGE_URIS:
            slug = uri.rsplit("/", 1)[1]
            await method(f"subscribe-{slug}", "resources/subscribe", {"uri": uri})
            await method(f"subscribe-{slug}-again", "resources/subscribe", {"uri": uri})
        await call(
            "start",
            "start_debug",
            {
                "program": prepared["program"],
                "cwd": str(Path(prepared["program"]).parent),
                "pre_build": False,
            },
        )
        started = True
        await until("state-running", STATE, state_is("running"), "the target running")
        await until("output-ready", OUTPUT, lambda facts: facts["ready"], "the fixture's own ready line")
        await call(
            "breakpoint",
            "add_breakpoint",
            {"file": prepared["source"], "line": prepared["breakpointLine"]},
        )
        await until("state-breakpoint", STATE, state_is("stopped"), "the breakpoint stop")
        await read("threads-live", THREADS)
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
        record["identity"] = record["identity"] or identify(
            json.loads(record["payloads"][record["settled"]["state-breakpoint"]])
        )
        for uri in STAGE_URIS:
            await method(f"unsubscribe-{uri.rsplit('/', 1)[1]}", "resources/unsubscribe", {"uri": uri})
        await method("drain", "ping", {})
        await call("stop", "stop_debug", {})
        started = False
        await until("state-idle-after", STATE, state_is("idle", "terminated"), "the target gone")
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
            except Exception as error:
                record["bindingError"] = f"{type(error).__name__}: {error}"
        record["cleanup"] = await termination(record["identity"])
    return record


# ── comparison ───────────────────────────────────────────────────────────


def counts(record: dict) -> dict:
    facts = {}
    for label, item in record.get("reads", {}).items():
        if item.get("error") is not None:
            continue
        data = item.get("facts") or {}
        if item["uri"] == THREADS:
            facts[label] = data.get("countNonZero")
    return facts


def compare(reference: dict, candidate: dict) -> dict:
    """Name the active-stage differences from the two peers' own records.

    A read both peers refused is a shared characteristic of their state, not a
    candidate regression; a read refused by one side is reported as that side's
    refusal. No field here is a qualification of the product.
    """
    reads = {side: record.get("reads") or {} for side, record in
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
        return {
            "launched": "state-entry" in (record.get("settled") or {}),
            "error": record.get("error"),
            "settled": dict(record.get("settled") or {}),
            "liveThreads": counts(record),
            "output": {
                label: item.get("facts")
                for label, item in (record.get("reads") or {}).items()
                if item["uri"] == OUTPUT and item.get("facts") is not None
            },
            "postStopState": {
                label: item.get("facts")
                for label, item in (record.get("reads") or {}).items()
                if item["uri"] == STATE and label.startswith("state-stopped")
                and item.get("facts") is not None
            },
            "deliveries": record.get("deliveries"),
            "unbound": record.get("unbound"),
            "afterUnsubscribe": record.get("afterUnsubscribe"),
            "silenced": record.get("silenced"),
            "binding": record.get("binding"),
            "bindingError": record.get("bindingError"),
            "deliveryError": record.get("deliveryError"),
            "refusedReads": sorted(
                label for label, item in (record.get("reads") or {}).items()
                if item.get("error") is not None
            ),
            "cleanup": record.get("cleanup"),
        }

    delivery = {name: dict(record.get("deliveries") or {}) for name, record in
                (("reference", reference), ("candidate", candidate))}
    delivery_differences = sorted(
        label
        for label in set(delivery["reference"]) | set(delivery["candidate"])
        if set(delivery["reference"].get(label) or []) != set(delivery["candidate"].get(label) or [])
    )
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
        "deliveries": delivery,
        "deliveryDifferences": delivery_differences,
        "state": {"reference": side(reference), "candidate": side(candidate)},
        "complete": reference.get("error") is None and candidate.get("error") is None,
        "limits": list(LIMITATIONS),
        "note": (
            "An active-stage difference is an observation of this owned session, not a "
            "qualification of NCD-043; a refusal is reported where it was observed."
        ),
    }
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
    used = set(settled.values())
    for label, item in reads.items():
        if label not in used:
            chosen[label] = item
    return chosen


def counts(record: dict) -> dict:
    """Whether each live thread read held a nonempty, well-formed list."""
    facts = {}
    for label, item in comparable(record).items():
        if item.get("error") is not None:
            continue
        data = item.get("facts") or {}
        if item["uri"] == THREADS:
            facts[label] = data.get("countNonZero")
    return facts


def compare(reference: dict, candidate: dict) -> dict:
    """Name the active-stage differences from the two peers' own records.

    A read both peers refused is a shared characteristic of their state, not a
    candidate regression; a read refused by one side is reported as that side's
    refusal. No field here is a qualification of the product.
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
            "launched": "state-entry" in (record.get("settled") or {}),
            "error": record.get("error"),
            "settled": sorted(record.get("settled") or {}),
            "liveThreads": {
                label: item.get("facts")
                for label, item in rows.items()
                if item["uri"] == THREADS and item.get("facts") is not None
            },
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
            "postStopIdle": all(
                (item.get("facts") or {}).get("state") == "idle"
                for label, item in rows.items()
                if label == "state-stopped" and item.get("facts") is not None
            ),
            "deliveries": record.get("deliveries"),
            "unbound": record.get("unbound"),
            "afterUnsubscribe": record.get("afterUnsubscribe"),
            "silenced": record.get("silenced"),
            "binding": record.get("binding"),
            "bindingError": record.get("bindingError"),
            "deliveryError": record.get("deliveryError"),
            "refusedReads": sorted(
                label for label, item in rows.items() if item.get("error") is not None
            ),
            "cleanup": record.get("cleanup"),
        }

    delivery = {name: dict(record.get("deliveries") or {}) for name, record in
                (("reference", reference), ("candidate", candidate))}
    delivery_differences = sorted(
        label
        for label in set(delivery["reference"]) | set(delivery["candidate"])
        if set(delivery["reference"].get(label) or []) != set(delivery["candidate"].get(label) or [])
    )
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
        "deliveries": delivery,
        "deliveryDifferences": delivery_differences,
        "state": {"reference": side(reference), "candidate": side(candidate)},
        "complete": reference.get("error") is None and candidate.get("error") is None,
        "limits": list(LIMITATIONS),
        "note": (
            "An active-stage difference is an observation of this owned session, not a "
            "qualification of NCD-043; a refusal is reported where it was observed."
        ),
    }
