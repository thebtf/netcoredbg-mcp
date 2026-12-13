"""Ordinary MCP SDK consumer for a separately admitted macOS guest."""
from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable, Sequence
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

from mcp import ClientSession, types
from mcp.shared.message import SessionMessage
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS

from .native_expression_consumer import file_json_plan, tool_envelope
from .native_install_runner import require
from .native_smoke_plan_files import EXPRESSION, plan_source, restore_v2_result_error, validation_error
from .native_smoke_state_matrix import stopped_result

if sys.version_info < (3, 11):
    from anyio import fail_after

    @asynccontextmanager
    async def _timeout(seconds):
        with fail_after(seconds):
            yield
else:
    from asyncio import timeout as _timeout

SOURCE = "get_source_context"
START = "start_debug"
ATTACH = "attach_debug"
STOP_DEBUG = "stop_debug"
STATE = "get_debug_state"
OUTPUT = "get_output_tail"
RUN = "runtime_smoke_run_plan"
EVIDENCE = "runtime_smoke_evidence_bundle"
STOP = "runtime_smoke_stop"
RESULT = "runtime_smoke_get_result"
TAIL = "runtime_smoke_tail_events"
WAIT = "runtime_smoke_wait_for_result"
TOOLS = {SOURCE, START, ATTACH, STOP_DEBUG, STATE, OUTPUT, RUN, EVIDENCE, STOP, RESULT, TAIL, WAIT}
MARKER = "MacGuestMarker.cs"
MISSING = "never-published.json"
HELD = "held.json"
EFFECT = "effect.json"
BASELINE = "baseline.json"
DESTINATION = "restored.json"
FACTS = "NCD037_FACTS"
CANCEL_REASON = "Cancel the active source lookup while waiting for roots"


@dataclass(frozen=True)
class GuestProject:
    """Two names for the same private, writable guest project directory."""

    outside: Path
    inside: PurePosixPath


@dataclass(frozen=True)
class ConsolePaths:
    """Absolute guest paths for the prepared NativePauseApp DLL and its working directory."""

    program: PurePosixPath
    cwd: PurePosixPath


@dataclass(frozen=True)
class LifecycleHooks:
    """Supply original observations, not values synthesized from MCP replies.

    launch(pid, live) samples the launched process and its adapter. After stop,
    both identities must have retired. Each JSON sample has pid, startedUnixMs,
    alive, serverPid, adapterPid, adapterStartedUnixMs and adapterAlive.

    attach(sequence) returns the original NativePauseApp sample-N.json bytes.
    Sequence 1 is before admission, 2 while attached and 3 after passive stop
    and adapter retirement. The caller must retain the adapter/process audit.
    target_exit(pid) releases only that original target by its normal fixture
    signal and returns its observed pid, startedUnixMs, code and forced fields.
    peer_exit() waits for the receiver's own exit after stdin EOF and returns
    original JSON with pid, code, forced and remaining (the surviving owned PIDs).
    The caller owns cleanup if a hook or a product request fails.
    """

    launch: Callable[[int, bool], Awaitable[bytes]]
    attach: Callable[[int], Awaitable[bytes]]
    target_exit: Callable[[int], Awaitable[bytes]]
    peer_exit: Callable[[], Awaitable[bytes]]


def _json_bytes(value):
    return (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")


def _inputs(root, nonce):
    held = {
        "schema": "netcoredbg.runtime_smoke.v2", "name": "held", "input_policy": {"no_global_input": True},
        "cases": [{"id": "held", "transitions": [{
            "id": "wait-for-file", "settle": {"idle_ms": 0}, "probes": [{
                "kind": "app_diagnostics", "phase": "after", "schema": "netcoredbg.runtime_smoke.diagnostics.v1",
                "app": {"name": "CleanMacGuest"}, "status": "PASS", "observations": [],
                "redaction": {"omit_fields": []},
                "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32768},
                "wait_json": {"path": str(root / MISSING), "timeout_ms": 14000, "poll_interval_ms": 40},
            }],
        }]}],
    }
    value = f"restored-{nonce}-é"
    effect = file_json_plan({"id": "effect", "expression": EXPRESSION}, root / DESTINATION)
    effect.update(name="effect", input_policy={"no_global_input": True}, baseline={"steps": [{
        "id": "effect", "kind": "fixture.restore", "path": str(root / DESTINATION),
        "baseline_file": str(root / BASELINE),
    }]})
    transition, = effect["cases"][0]["transitions"]
    transition["settle"] = {"idle_ms": 0}
    transition["probes"][0]["expected"] = value
    return {MARKER: f"class Marker_{nonce} {{ }}\n".encode(), HELD: _json_bytes(held), EFFECT: _json_bytes(effect),
            BASELINE: _json_bytes({"run_id": value}), DESTINATION: _json_bytes({"run_id": f"before-{nonce}"})}


class _Wire:
    def __init__(self, source, sink, incoming, outgoing, ledger):
        self.source, self.sink = source, sink
        self.incoming, self.outgoing, self.ledger = incoming, outgoing, ledger
        self.first_lookup = None
        self.held_roots = None
        self.roots_released = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    def event(self, *row):
        self.ledger.write(json.dumps(row) + "\n")
        self.ledger.flush()

    def _record(self, direction, raw):
        log = self.incoming if direction == "rx" else self.outgoing
        log.write(raw)
        log.flush()
        self.event(direction, len(raw))

    async def __aiter__(self):
        while raw := await self.source.readline():
            self._record("rx", raw)
            require(raw.endswith(b"\n"), "Incomplete SDK stdout frame")
            yield SessionMessage(types.JSONRPCMessage.model_validate_json(raw))

    async def send(self, item):
        message = item.message.root
        if (self.first_lookup is None and isinstance(message, types.JSONRPCRequest)
                and message.method == "tools/call" and message.params["name"] == SOURCE):
            self.first_lookup = message.id
        raw = (item.message.model_dump_json(by_alias=True, exclude_none=True) + "\n").encode()
        self.sink.write(raw)
        self._record("tx", raw)
        await self.sink.drain()
        if isinstance(message, types.JSONRPCError) and message.id == self.held_roots:
            self.roots_released.set()

    async def finish(self):
        self.sink.write_eof()
        self.event("stdin-eof")
        while raw := await self.source.readline():
            self._record("rx", raw)
        self.event("stdout-eof")


def _note(error, note):
    add_note = getattr(error, "add_note", None)
    if add_note is not None:
        add_note(note)
        return
    notes = getattr(error, "__notes__", None)
    if notes is None:
        notes = []
        error.__notes__ = notes
    notes.append(note)


class _Cleanup:
    def __init__(self):
        self.errors = []

    @contextmanager
    def step(self, description):
        try:
            yield
        except BaseException as error:
            self.errors.append((description, error))

    def finish(self, primary):
        first = primary
        for description, error in self.errors:
            if first is None:
                first = error
                _note(first, description)
            else:
                _note(first, f"{description}: {error!r}")
        if primary is None and first is not None:
            raise first


async def _drain_connector(stdout):
    # A blocked pipe can delay asyncio's subprocess exit notification.
    while await stdout.read(65536):
        pass


async def _kill_connector(process, cleanup, label):
    if process.returncode is not None:
        return process.returncode
    with cleanup.step(f"{label} local kill failed"):
        with suppress(ProcessLookupError):
            process.kill()
    with cleanup.step(f"{label} exit after kill was not confirmed"):
        async with _timeout(5):
            if process.stdout is None:
                return await process.wait()
            drain = asyncio.ensure_future(_drain_connector(process.stdout))
            try:
                code = await process.wait()
                await drain
                return code
            finally:
                drain.cancel()
                with suppress(asyncio.CancelledError):
                    await drain
    return None


def _positive(value):
    return type(value) is int and value > 0


def _launch_witness(raw, pid, started, live, original=None):
    record = json.loads(raw)
    identity = record.get("serverPid"), record["adapterPid"], record["adapterStartedUnixMs"]
    server, adapter, _ = identity
    resolution = record.get("birthResolutionMs", 1)
    require(type(resolution) is int and resolution in (1, 1000)
            and type(record["pid"]) is int and record["pid"] == pid
            and record["startedUnixMs"] == started // resolution * resolution
            and record["alive"] is live and record["adapterAlive"] is live
            and all(map(_positive, identity)) and len({pid, server, adapter}) == 3,
            "Launch witness did not identify the live or retired fixture, adapter and peer")
    require(original is None or identity == original, "Launch adapter or peer changed to a different lifetime")
    return identity


def _attach_sample(raw, sequence, attached, original=None):
    row = json.loads(raw)
    identity = row["pid"], row["startedUnixMs"]
    require(type(row["sequence"]) is int and row["sequence"] == sequence
            and row["debuggerAttached"] is attached and all(map(_positive, identity)),
            "Original CLR did not report the expected attachment state")
    require(original is None or identity == original, "Original CLR sample came from a different lifetime")
    return identity


def _natural_exit(raw, pid, *, started=None):
    row = json.loads(raw)
    role = "peer" if started is None else "target"
    require(type(row.get("pid")) is int and row["pid"] == pid, f"Different original {role} retired")
    require(type(row["code"]) is int and row["code"] == 0 and row["forced"] is False, "Process did not exit naturally")
    if started is None:
        require(row["remaining"] == [], "Owned guest processes survived EOF")
    else:
        require(row["startedUnixMs"] == started, "Different original target retired")


def _initialized_peer(ready):
    require(ready.protocolVersion in SUPPORTED_PROTOCOL_VERSIONS and ready.capabilities.tools is not None
            and ready.serverInfo.name == "netcoredbg-mcp-stateless" and bool(ready.serverInfo.version),
            "Invalid original initialize negotiation")


def _attached(data, pid):
    require(data.keys() == {"success", "processId"} and data["success"] is True
            and type(data["processId"]) is int and data["processId"] == pid,
            "Original attach did not bind the independent fixture")


def _state(data, pid=None):
    if pid is None:
        require(data["state"] == "idle" and data["debuggeePid"] is None and data["debuggeeAlive"] is False,
                "Installed host was not idle")
    else:
        require(type(data["debuggeePid"]) is int and data["debuggeePid"] == pid and data["debuggeeAlive"] is True,
                "Installed debugger state did not identify the attested live PID")


def _clean(data):
    cleanup = data["cleanup"]
    require(cleanup["status"] == "PASS" and cleanup["failures"] == cleanup["failed_case_cleanups"] == []
            and not cleanup.get("pending_file_worker") and data.get("contaminated", False) is False,
            "File plan has unresolved cleanup")


def _console_sample(lines, marker, nonce, *, program, cwd):
    samples = [json.loads(line.removeprefix(FACTS + " ")) for line in lines if line.startswith(FACTS + " ")]
    require(lines.count(marker) == len(samples) == 1, "Original console marker or generation sample is missing or repeated")
    sample, = samples
    pid, birth = sample["pid"], sample["startedUnixMs"]
    require(sample["generation"] == nonce and all(map(_positive, (pid, birth))) and
            sample["argv"][0] == program and sample["cwd"] == cwd,
            "Launch did not return the fresh console marker and exact guest paths")
    return pid, birth


def _admission(data, path):
    run = data["run_id"]
    require(data["final"] is False and isinstance(run, str) and run, f"{path} did not start a durable run")
    error = validation_error(data["validation"], plan_source(path, "json"))
    require(error is None, error)
    return run


def _observing_file(data):
    return data["event_cursor"]["sources"].get("app_diagnostics", {}).get("entry_count", 0) > 0


def _stopped_tail(tail, run):
    require(tail["run_id"] == run and tail["final"] is True and tail["dropped_count"] == 0 and
            [(event["run_id"], event["kind"]) for event in tail["events"]] ==
            [(run, "started"), (run, "stop_requested"), (run, "stopped")],
            "Original plan did not retain its stop lifecycle")


def _waited(data, run):
    require(data["run_id"] == run and data["final"] is True and data["status"] == "PASS",
            "Publication did not reach a successful terminal wait")
    _clean(data)


def _published(data, run, root, original):
    error = restore_v2_result_error(data, run, "effect", root / DESTINATION, original, outside=False)
    require(error is None, error)
    _clean(data)


async def _exercise(wire, project, console, evidence, hooks, marker, nonce, inputs):
    held = asyncio.Event()
    cancelled = asyncio.Event()
    root = project.inside

    async def roots(context):
        if not held.is_set():
            wire.held_roots = context.request_id
            held.set()
            await cancelled.wait()
            # The SDK services callbacks serially. Release its callback without granting a root.
            return types.ErrorData(code=0, message="Request cancelled")
        return types.ListRootsResult(roots=[types.Root(uri=root.as_uri())])

    def retain(name, raw):
        with (evidence / name).open("xb") as output:
            output.write(raw)
        wire.event("fact", name)
        return raw

    def absent(stage):
        missing = project.outside / MISSING
        require(not missing.exists() and not missing.is_symlink(), "Held diagnostic file unexpectedly exists")
        retain(stage + ".json", _json_bytes({"absent": str(root / MISSING)}))

    async with ClientSession(wire, wire, list_roots_callback=roots) as peer:
        _initialized_peer(await peer.initialize())
        catalog = await peer.list_tools()
        names = [tool.name for tool in catalog.tools]
        require(all(names.count(tool) == 1 for tool in TOOLS), "Installed catalog did not admit the journey")

        async def call(tool, **arguments):
            reply = await peer.call_tool(tool, arguments)
            require(reply.isError is False, f"{tool} did not return a successful tool result: {reply.content}")
            data, body = tool_envelope(reply.model_dump(mode="json", by_alias=True, exclude_none=True))
            require("error" not in body and isinstance(body.get("data"), dict), f"{tool} did not return data: {body}")
            return data

        lookup = {"file": MARKER, "line": 1, "radius": 0}
        request = asyncio.ensure_future(peer.call_tool(SOURCE, lookup))
        try:
            await held.wait()
            require(not request.done() and type(wire.first_lookup) in (str, int), "Source lookup was not held on roots")
            await peer.send_notification(types.ClientNotification(types.CancelledNotification(
                params=types.CancelledNotificationParams(requestId=wire.first_lookup, reason=CANCEL_REASON))))
            request.cancel()
        finally:
            cancelled.set()
            if not request.done():
                request.cancel()
            with suppress(asyncio.CancelledError):
                await request
        await wire.roots_released.wait()
        recovered = await call(SOURCE, **lookup)
        require(recovered["project_root"] == str(root) and
                [line["text"] for line in recovered["lines"]] == [inputs[MARKER].decode().rstrip("\n")],
                "Recovery did not return the exact private source marker")

        started = await call(START, program=str(console.program), cwd=str(console.cwd), stop_at_entry=False,
                             pre_build=False, env={FACTS: nonce})
        require(started["success"] is True, "Installed host did not start the console fixture")
        async with _timeout(15):
            while True:
                lines = (await call(OUTPUT, lines=30))["output"].splitlines()
                if marker in lines and any(line.startswith(FACTS + " ") for line in lines):
                    break
                await asyncio.sleep(.2)
        pid, birth = _console_sample(lines, marker, nonce, program=str(console.program), cwd=str(console.cwd))
        _state(await call(STATE), pid)
        launch = _launch_witness(retain("launch-live.json", await hooks.launch(pid, True)), pid, birth, True)
        server_pid = launch[0]
        require((await call(STOP_DEBUG))["success"] is True, "Installed host did not stop its own launch")
        _launch_witness(retain("launch-stopped.json", await hooks.launch(pid, False)), pid, birth, False, launch)
        _state(await call(STATE))

        original = _attach_sample(retain("attach-before.json", await hooks.attach(1)), 1, False)
        require(original[0] not in (pid, server_pid), "Attach fixture reused the launch or peer PID")
        _attached(await call(ATTACH, process_id=original[0]), original[0])
        _state(await call(STATE), original[0])
        _attach_sample(retain("attach-during.json", await hooks.attach(2)), 2, True, original)
        require((await call(STOP_DEBUG))["success"] is True, "Installed host did not passively stop the attach")
        _attach_sample(retain("attach-after.json", await hooks.attach(3)), 3, False, original)
        _state(await call(STATE))
        _natural_exit(retain("target-exit.json", await hooks.target_exit(original[0])), original[0], started=original[1])

        async def begin(name):
            path = root / name
            return _admission(await call(RUN, plan_path=str(path)), path)

        first = await begin(HELD)
        async with _timeout(7):
            while True:
                live = await call(EVIDENCE, run_id=first)
                require(live["run_id"] == first and live["final"] is False, "Held plan no longer active before stop")
                if _observing_file(live):
                    break
                await asyncio.sleep(.05)
        absent("held-waiting")
        for tool in (STOP, RESULT):
            require(stopped_result(await call(tool, run_id=first), first), "Held plan did not stop and clean up")
        _stopped_tail(await call(TAIL, run_id=first), first)
        absent("held-stopped")
        before = retain("publication-before.json", (project.outside / DESTINATION).read_bytes())
        require(before == inputs[DESTINATION], "Held plan changed the publication destination")

        second = await begin(EFFECT)
        require(second != first, "Recovery plan reused the held run ID")
        _waited(await call(WAIT, run_id=second, timeout_ms=10000), second)
        _published(await call(RESULT, run_id=second), second, root, inputs[BASELINE])
        restored = retain("publication-after.json", (project.outside / DESTINATION).read_bytes())
        require(restored == inputs[BASELINE], "Actual publication bytes differ from the original baseline")
        absent("held-after-publication")
        require(stopped_result(await call(RESULT, run_id=first), first), "Publication changed the retained stopped plan")
        _state(await call(STATE))
        return server_pid


def _replay_wire(evidence, project):
    filenames = {"tx": "stdio.client-to-server.jsonl", "rx": "stdio.server-to-client.jsonl"}
    frames = []
    eofs = {}
    facts = {}
    with ExitStack() as stack:
        logs = {key: stack.enter_context((evidence / name).open("rb")) for key, name in filenames.items()}
        with (evidence / "wire-order.jsonl").open(encoding="utf-8") as order:
            for position, line in enumerate(order):
                direction, *entry = json.loads(line)
                if direction == "fact":
                    name, = entry
                    require(name not in facts and ((tuple(eofs) == ("stdin-eof", "stdout-eof"))
                            if name == "peer-exit.json" else not eofs), "Fact recorded outside its lifecycle phase")
                    facts[name] = position
                    continue
                if direction not in logs:
                    require(direction not in eofs, "Repeated MCP transport boundary")
                    eofs[direction] = position
                    continue
                length, = entry
                require(_positive(length), "Invalid SDK frame size")
                raw = logs[direction].read(length)
                require(len(raw) == length and raw.endswith(b"\n") and b"\n" not in raw[:-1], "Invalid raw SDK frame boundary")
                frame = json.loads(raw)
                require(frame["jsonrpc"] == "2.0" and "stdout-eof" not in eofs
                        and not (direction == "tx" and eofs), "SDK frame outside the live transport")
                frames.append((position, direction, frame))
        require(not any(log.read(1) for log in logs.values()), "SDK trace omitted original bytes")
    require(tuple(eofs) == ("stdin-eof", "stdout-eof"), "MCP stdin close and stdout EOF were not observed")

    requests = {}
    replies = {}
    callbacks = {}
    answered = {}
    calls = []
    sent_methods = []
    initialize = initialized = catalog_key = None
    cancellation = None
    root_uri = project.as_uri()
    for index, direction, frame in frames:
        method, key = frame.get("method"), frame.get("id")
        if method is not None and direction == "tx":
            sent_methods.append(method)
            if method == "initialize":
                initialize = index, key, frame.get("params")
            elif method == "notifications/initialized":
                require("id" not in frame, "Original initialized notification carried a request ID")
                initialized = index
            elif method == "tools/list":
                catalog_key = key
            elif method == "notifications/cancelled":
                require(key is None and cancellation is None and frame["params"]["reason"] == CANCEL_REASON,
                        "Unexpected SDK cancellation notification")
                cancellation = index, frame["params"]["requestId"]
            if key is not None:
                require(type(key) in (int, str) and key not in requests, "Repeated SDK request ID")
                requests[key] = index, method
                if method == "tools/call":
                    calls.append((key, frame["params"]["name"], frame["params"]["arguments"]))
        elif method is not None and key is not None:
            require(method == "roots/list" and type(key) in (int, str) and key not in callbacks,
                    "Unexpected or repeated server callback")
            callbacks[key] = index
        elif method is None:
            require(type(key) in (int, str) and (("error" in frame) != ("result" in frame)), "Malformed SDK reply")
            if direction == "rx":
                require(key in requests and key not in replies, "Unknown or repeated server reply")
                replies[key] = index, frame
            else:
                require(key in callbacks and key not in answered, "Unknown or repeated callback response")
                answered[key] = index
                if key == next(iter(callbacks)):
                    require(cancellation is not None and frame.get("error") == {"code": 0, "message": "Request cancelled"},
                            "Held roots request granted a usable root")
                else:
                    root, = frame["result"]["roots"]
                    require(root["uri"] == root_uri, "SDK roots granted a different guest directory")

    lookup = {"file": MARKER, "line": 1, "radius": 0}
    require(len(calls) >= 2 and len(callbacks) >= 2, "Missing original held lookup and recovery")
    first, recovery = calls[:2]
    require(sent_methods[:3] == ["initialize", "notifications/initialized", "tools/list"] and
            first[1:] == recovery[1:] == (SOURCE, lookup) and
            cancellation is not None and type(cancellation[1]) is type(first[0]) and cancellation[1] == first[0],
            "SDK did not cancel its original marker lookup and then issue recovery")
    hold, resolved = list(callbacks)[:2]
    require(set(answered) == set(callbacks) and recovery[0] in replies and
            requests[first[0]][0] < callbacks[hold] < cancellation[0] < answered[hold] < requests[recovery[0]][0]
            < callbacks[resolved] < answered[resolved] < replies[recovery[0]][0],
            "Roots callbacks do not belong to the cancelled and recovering requests")
    first_reply = replies.get(first[0])
    cancelled = {"code": 0, "message": "Request cancelled"}
    require(all(key in replies and "result" in replies[key][1] for key in requests if key != first[0]) and
            (first_reply is None or (first_reply[1].get("error") == cancelled
                                     and cancellation[0] < first_reply[0])),
            "Original SDK replies are absent, mismatched or incorrectly accepted after cancellation")
    # The cancelled lookup has no waiter, so its reply may be recorded while draining stdout.
    require(all(replied < eofs["stdin-eof"] for key, (replied, _) in replies.items() if key != first[0]),
            "Original awaited SDK reply was recorded after stdin EOF")
    require(sent_methods.count("initialize") == sent_methods.count("tools/list") == 1
            and sent_methods.count("notifications/initialized") == 1
            and set(sent_methods) <= {"initialize", "notifications/initialized", "tools/list", "tools/call", "notifications/cancelled"}
            and all(name in TOOLS for _, name, _ in calls), "Extra SDK request in the original journey")
    offered_at, initialize_id, offered = initialize
    require(initialize_id in replies and catalog_key in replies, "Missing original initialize or catalog reply")
    accepted_at, acknowledgement = replies[initialize_id]
    require(offered_at < accepted_at < initialized < requests[catalog_key][0] < replies[catalog_key][0]
            < requests[first[0]][0], "Original initialize reply or catalog was out of order")
    try:
        request = types.InitializeRequestParams.model_validate(offered)
        ready = types.InitializeResult.model_validate(acknowledgement["result"])
    except ValueError as error:
        raise ValueError("Invalid original initialize request or result") from error
    require(request.protocolVersion in SUPPORTED_PROTOCOL_VERSIONS and request.capabilities.roots is not None,
            "Invalid original initialize offer")
    _initialized_peer(ready)
    return requests, replies, calls, facts, list(callbacks)


def replay_session(evidence: Path) -> dict:
    """Recheck the original wire, fixture samples and publication without contacting the guest."""
    config = json.loads((evidence / "session-inputs.json").read_bytes())
    root = PurePosixPath(config["guestProject"])
    nonce = config["nonce"]
    generation = UUID(hex=nonce)
    require(generation.version == 4 and generation.hex == nonce, "Invalid fixture generation")
    inputs = _inputs(root, nonce)
    require(all((evidence / name).read_bytes() == raw for name, raw in inputs.items()), "Staged fixture or plan changed")
    requests, replies, calls, facts, roots = _replay_wire(evidence, root)
    catalog, = [replies[key][1]["result"]["tools"] for key, (_, method) in requests.items() if method == "tools/list"]
    catalog_names = [tool["name"] for tool in catalog]
    require(all(catalog_names.count(name) == 1 for name in TOOLS), "Original catalog did not admit the journey")
    remaining = iter(calls[1:])
    pending = next(remaining)
    previous_reply = -1
    expected_facts = set()

    def take(name, **arguments):
        nonlocal pending, previous_reply
        require(pending is not None, f"Original {name} call was missing")
        key, actual, args = pending
        sent, replied = requests[key][0], replies[key][0]
        require((actual, args) == (name, arguments) and previous_reply < sent < replied
                and all(type(args[key]) is type(value) for key, value in arguments.items()),
                f"Wrong arguments or position for original {name} call")
        result = replies[key][1]["result"]
        data, body = tool_envelope(result)
        require(result.get("isError", False) is False and "error" not in body and isinstance(body.get("data"), dict),
                f"Original {name} did not return data")
        pending = next(remaining, None)
        previous_reply = replied
        return data

    def fact(name):
        expected_facts.add(name)
        boundary = requests[pending[0]][0] if pending is not None else float("inf")
        require(name in facts and previous_reply < facts[name] < boundary, "Original fact occurred outside its request window")
        return (evidence / name).read_bytes()

    recovered = take(SOURCE, file=MARKER, line=1, radius=0)
    require(recovered["project_root"] == str(root) and
            [row["text"] for row in recovered["lines"]] == [inputs[MARKER].decode().rstrip("\n")],
            "Original recovery did not observe the staged marker")
    console = {name: config[name] for name in ("program", "cwd")}
    require(take(START, **console, stop_at_entry=False, pre_build=False, env={FACTS: nonce})["success"] is True,
            "Original launch failed")
    lines = []
    while pending and pending[1] == OUTPUT:
        lines = take(OUTPUT, lines=30)["output"].splitlines()
    marker = config["launchMarker"]
    pid, birth = _console_sample(lines, marker, nonce, **console)
    _state(take(STATE), pid)
    launch = _launch_witness(fact("launch-live.json"), pid, birth, True)
    server_pid = launch[0]
    require(take(STOP_DEBUG)["success"] is True, "Original launch stop failed")
    _launch_witness(fact("launch-stopped.json"), pid, birth, False, launch)
    _state(take(STATE))

    original = _attach_sample(fact("attach-before.json"), 1, False)
    require(original[0] not in (pid, server_pid), "Attach fixture reused the launch or peer PID")
    _attached(take(ATTACH, process_id=original[0]), original[0])
    _state(take(STATE), original[0])
    _attach_sample(fact("attach-during.json"), 2, True, original)
    require(take(STOP_DEBUG)["success"] is True, "Original passive stop failed")
    _attach_sample(fact("attach-after.json"), 3, False, original)
    _state(take(STATE))
    _natural_exit(fact("target-exit.json"), original[0], started=original[1])

    def admission(name):
        path = root / name
        return _admission(take(RUN, plan_path=str(path)), path)

    def absent(stage):
        require(json.loads(fact(stage + ".json")) == {"absent": str(root / MISSING)}, "Wrong held file observation")

    first = admission(HELD)
    last = None
    while pending and pending[1] == EVIDENCE:
        last = take(EVIDENCE, run_id=first)
        require(last["run_id"] == first and last["final"] is False, "Original held run did not remain active")
    require(last is not None and _observing_file(last), "Original run was not observed waiting for its file")
    absent("held-waiting")
    for tool in (STOP, RESULT):
        require(stopped_result(take(tool, run_id=first), first), "Original held plan did not stop and clean up")
    _stopped_tail(take(TAIL, run_id=first), first)
    absent("held-stopped")
    require(fact("publication-before.json") == inputs[DESTINATION], "Held plan changed the publication destination")
    second = admission(EFFECT)
    require(first != second, "Original file plans reused a run ID")
    _waited(take(WAIT, run_id=second, timeout_ms=10000), second)
    _published(take(RESULT, run_id=second), second, root, inputs[BASELINE])
    require(fact("publication-after.json") == inputs[BASELINE], "Original publication did not match its baseline bytes")
    absent("held-after-publication")
    require(stopped_result(take(RESULT, run_id=first), first), "Published run changed the retained stopped plan")
    _state(take(STATE))
    _natural_exit(fact("peer-exit.json"), server_pid)
    require(pending is None and facts.keys() == expected_facts, "Extra SDK call or fact in the original journey")
    return {"serverPid": server_pid, "launchPid": pid, "originalPid": original[0], "heldRunId": first, "publishedRunId": second,
            "cancelRequestId": calls[0][0], "cancelReplyObserved": calls[0][0] in replies, "rootsCallbacks": roots}


async def run_session(
    *, project: GuestProject, console: ConsolePaths, evidence: Path, hooks: LifecycleHooks, launch_marker: str,
    streams: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None, argv: Sequence[str] | None = None,
) -> dict:
    """Drive one installed peer, half-close its stdin and preserve the original exchange.

    Pass either borrowed binary asyncio streams with a write_eof-capable writer,
    or the exact stdio connector argv for the admitted guest. The caller closes
    borrowed streams and retires their connector. Startup must permit MCP roots,
    and the caller must independently verify the guest and installed files.
    A transport or product failure never resends a mutation.
    """
    require((streams is None) != (argv is None) and (argv is None or bool(argv)), "Provide one MCP transport")
    require(project.outside.is_absolute() and project.outside.is_dir() and not project.outside.is_symlink()
            and all(path.is_absolute() and ".." not in path.parts for path in (project.inside, console.program, console.cwd))
            and project.inside != PurePosixPath("/") and launch_marker and launch_marker.splitlines() == [launch_marker],
            "Invalid project, console paths or launch marker")
    require(streams is None or streams[1].can_write_eof(), "MCP connector must support half-close")
    require(all(not (project.outside / name).exists() and not (project.outside / name).is_symlink()
                for name in (MARKER, HELD, EFFECT, BASELINE, DESTINATION, MISSING)), "Guest project already contains journey data")
    evidence.mkdir()
    nonce = uuid4().hex
    inputs = _inputs(project.inside, nonce)
    for name, content in inputs.items():
        with (project.outside / name).open("xb") as output:
            output.write(content)
        (evidence / name).write_bytes(content)
    (evidence / "session-inputs.json").write_bytes(_json_bytes({
        "guestProject": str(project.inside), "program": str(console.program), "cwd": str(console.cwd),
        "launchMarker": launch_marker, "nonce": nonce,
    }))

    with ((evidence / "stdio.server-to-client.jsonl").open("xb") as incoming,
          (evidence / "stdio.client-to-server.jsonl").open("xb") as outgoing,
          (evidence / "wire-order.jsonl").open("x", encoding="utf-8") as ledger):
        process = None
        if argv is not None:
            with (evidence / "stdio.stderr").open("xb") as stderr:
                process = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=stderr, limit=4 * 1024 * 1024)
            streams = process.stdout, process.stdin
        wire = _Wire(*streams, incoming, outgoing, ledger)
        journey_error = None
        try:
            async with _timeout(90):
                server_pid = await _exercise(wire, project, console, evidence, hooks, launch_marker, nonce, inputs)
        except BaseException as error:
            journey_error = error
            raise
        finally:
            cleanup, code = _Cleanup(), None
            with cleanup.step("MCP EOF cleanup failed"):
                async with _timeout(15):
                    await wire.finish()
                    if process is not None:
                        code = await process.wait()
            if process is not None:
                with cleanup.step("MCP stdin close failed"):
                    wire.sink.close()
                if code is None:
                    code = await _kill_connector(process, cleanup, "MCP stdio connector")
                if code is not None:
                    with cleanup.step("MCP connector exit could not be retained"):
                        (evidence / "connector-exit.json").write_bytes(_json_bytes({"code": code}))
                    with cleanup.step("MCP connector reported a failed exit"):
                        require(code == 0, "MCP stdio connector did not exit successfully")
            cleanup.finish(journey_error)
        raw_exit = await asyncio.wait_for(hooks.peer_exit(), 15)
        (evidence / "peer-exit.json").write_bytes(raw_exit)
        wire.event("fact", "peer-exit.json")
        _natural_exit(raw_exit, server_pid)
    return replay_session(evidence)
