"""Observe the composed WPF smoke group on an already admitted native installation.

The coordinator authenticates the inputs and owns runner admission. Raw fixture and
wire originals stay under scratch/private; evidence contains checked smoke replies.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from . import native_installed_pair as pair
from . import native_smoke_plan_files as plans
from . import wpf_media_consumer as media
from .native_expression_consumer import Owned, Peer, same_path, spawn_options
from .native_file_open_clock import creation_filetime, process_filetimes
from .native_inspection_runner import tool_body
from .native_media_publication import LABELS, validate_publication, watch_publications
from .native_smoke_qualification_capture import wire_message
from .native_window_discovery_runner import installed_entry

MARK = "runtime_smoke_mark_event_cursor"
DELTA = "runtime_smoke_get_event_delta"
TAIL = "runtime_smoke_tail_events"
BUNDLE = "runtime_smoke_evidence_bundle"
WAIT = "runtime_smoke_wait_for_result"
STOP = "runtime_smoke_stop"
RECOVER = "runtime_smoke_cleanup_contract"
PUBLIC = {plans.VALIDATE, plans.RUN, plans.RESULT, MARK, DELTA, TAIL, BUNDLE, WAIT, STOP, RECOVER}
SOURCES = ("play-action", "engine-state", "play-handler", "app-state")
RAW_FIELDS = {"media_engine_id", "media_instance_id"}
CLEANUP = {"kind": "debug.tracepoint.remove"}
REDACTED = "<redacted correlation identity>"
OWNER = "ncd009-media"
FOREIGN = "ncd009-media-foreign"
HOLD_MS = 20_000
MISSING = "absent-source"
ESCAPE = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])')


class EvidenceError(ValueError):
    pass


def require(condition, reason: str) -> None:
    if not condition:
        raise EvidenceError(reason)


def members(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from members(item)
    elif isinstance(value, list):
        for item in value:
            yield from members(item)


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate object key in public wire")
    return result


def check_public_text(wire: str, tokens: set[str]) -> None:
    """Check original JSON bytes and nested JSON/text including keys and escapes."""
    sensitive = tokens | RAW_FIELDS
    require(not any(token in wire for token in sensitive), "raw identity in public wire")

    def check(value):
        if isinstance(value, dict):
            for key, item in value.items():
                check(key)
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
        elif isinstance(value, str):
            if value.startswith(("{", "[", '"')):
                try:
                    nested = json.loads(value, object_pairs_hook=unique_object)
                except json.JSONDecodeError:
                    pass
                else:
                    check(nested)
            while True:
                require(
                    not any(token in value for token in sensitive), "raw identity in decoded wire"
                )
                decoded = ESCAPE.sub(lambda hit: json.loads(f'"{hit[0]}"'), value)
                if decoded == value:
                    break
                value = decoded

    check(json.loads(wire, object_pairs_hook=unique_object))


def public_replies(frames: list[dict], calls: dict[int, dict], tokens: set[str]) -> list[dict]:
    """Bind one original response to every recorded public request before publication."""
    sent = set()
    replied = set()
    output = []
    for index, frame in enumerate(frames):
        direction, message = wire_message(frame)
        request = message.get("id")
        if type(request) is not int or request not in calls:
            continue
        call = calls[request]
        if call["tool"] not in PUBLIC or (direction == "received" and "method" in message):
            continue
        if direction == "sent" and message.get("method") == "tools/call":
            params = message["params"]
            require(
                request not in sent and params["name"] == call["tool"], "wrong MCP request binding"
            )
            for key in ("run_id", "cursor"):
                if key in params["arguments"]:
                    value = params["arguments"][key]
                    run_id = value["run_id"] if key == "cursor" else value
                    require(run_id == call["runId"], "wrong MCP request run binding")
            sent.add(request)
        elif direction == "received":
            require(
                request in sent and request not in replied, "missing or duplicate MCP reply binding"
            )
            check_public_text(frame["text"], tokens)
            replied.add(request)
            output.append({"frameIndex": index, "requestId": request, **call, **frame})
    require(
        bool(output)
        and sent == replied == {i for i, row in calls.items() if row["tool"] in PUBLIC},
        "missing expected public MCP exchange",
    )
    return output


def identity_digests(identity: tuple[str, str]) -> dict[str, str]:
    return {
        f"media_{name}_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest()
        for name, value in zip(("engine", "instance"), identity, strict=True)
    }


@dataclass(frozen=True)
class MediaCase:
    name: str
    run_id: str
    pid: int
    identity: tuple[str, str]
    thread: int
    session_id: str
    conflict: tuple[str, str] | None = None


def assert_comparison(result: dict, case: MediaCase) -> None:
    """Check the four-source projection against independently observed expectations."""
    (row,) = result["cases"]
    (transition,) = row["transitions"]
    (action,) = transition["actions"]
    require(
        result.get("run_id") == case.run_id
        and row.get("id") == case.name
        and transition.get("id") == "play"
        and action.get("status") == "PASS",
        "missing the original successful measured action",
    )
    if case.name == "plain":
        require(
            result["status"] == transition["status"] == "PASS"
            and not {"correlation", "correlation_source", "correlations", "receipt"}
            & set(members(result)),
            "ordinary action changed its public contract",
        )
        return
    sources = list(SOURCES) + ([MISSING] if case.name == "missing" else [])
    summary = transition.get("correlation")
    require(isinstance(summary, dict), "missing transition correlation envelope")
    common = {"schema": media.CORRELATION_SCHEMA, "scope": "media_instance", "sources": sources}
    require(
        all(summary.get(key) == value for key, value in common.items()),
        "missing correlation summary",
    )
    require(
        result["correlations"]
        == [dict(summary, case_id=case.name, transition_id="play", transition_index=0)],
        "top-level correlation differs from its original transition",
    )
    samples = [action, *transition["probes"]["after"]]
    selected = [sample for sample in samples if sample.get("correlation_source") in SOURCES]
    require(
        [sample["correlation_source"] for sample in selected] == list(SOURCES),
        "missing, reordered or duplicate measured source",
    )
    generation = None
    for sample, label in zip(selected, SOURCES, strict=True):
        observed = sample.get("correlation")
        require(isinstance(observed, dict), "missing selected source envelope")
        require(observed.get("schema") == media.CORRELATION_SCHEMA, "missing sample envelope")
        if case.name == "stale" and label == "app-state":
            require(
                observed["status"] == "NOT_COMPARABLE" and observed.get("media_identity") is None,
                "unchanged startup diagnostic was accepted",
            )
            continue
        expected = case.conflict if label == "app-state" and case.conflict else case.identity
        require(
            sample.get("status") == "PASS" and observed["status"] == "OBSERVED"
            and observed["media_identity"] == identity_digests(expected),
            f"wrong identity or eligibility for {label}",
        )
        origin = observed["provenance"]
        debuggee = origin["debuggee"]
        require(
            origin.get("session_id") == case.session_id
            and debuggee.get("pid") == case.pid
            and debuggee.get("generation") is not None
            and origin.get("run")
            == {
                "id": case.run_id,
                "case_id": case.name,
                "transition_id": "play",
                "transition_index": 0,
                "action": {"id": "play-action", "kind": "ui.invoke"},
            },
            f"foreign run, debugger or action provenance for {label}",
        )
        if generation is None:
            generation = debuggee["generation"]
        require(generation == debuggee["generation"], "sources crossed debugger generations")
        if label == "engine-state":
            require(
                origin.get("thread_id") == case.thread and type(origin.get("frame_id")) is int,
                "the media evaluation did not use a single app-owned worker frame",
            )
    if case.name in {"positive", "fresh", "ordinary-fail"}:
        expected_status = "FAIL" if case.name == "ordinary-fail" else "PASS"
        require(
            result["status"] == transition["status"] == expected_status
            and summary["status"] == "PASS"
            and summary["comparison"] == "SAME_MEDIA_INSTANCE"
            and summary["identity"] == identity_digests(case.identity),
            "incorrect agreement or ordinary verdict",
        )
        if case.name == "ordinary-fail":
            require(
                any(
                    probe.get("name") == "ordinary-false" and probe.get("status") == "FAIL"
                    for probe in samples
                ),
                "missing false ordinary oracle",
            )
        return
    require(
        result["status"] == transition["status"] == summary["status"] == "BLOCKED"
        and summary["comparison"] == "NOT_COMPARABLE"
        and summary.get("identity") is None,
        "unavailable correlation was not a typed refusal",
    )
    if case.name == "conflict":
        require(
            summary.get("reason") == "correlation tuples are unequal",
            "fresh conflict was not compared",
        )
    else:
        field, row = (
            ("missing_sources", MISSING)
            if case.name == "missing"
            else ("invalid_sources", "app-state")
        )
        require(summary.get(field) == [row], "wrong correlation refusal discriminator")


# continue_execution observes the next stop for up to 30 seconds. Its own
# observation window is separate from the transport's ordinary reply deadline.
CONTINUE_OBSERVATION_SECONDS = 30
# The installed receiver answers this action through the owned WPF window, which
# is slower than the inline reference path the 2 s default was measured on.
INSTALLED_RECEIPT_MS = 5000
RETIREMENT_WAIT_SECONDS = 10
# Cleanup steps run in reverse declaration order and registry assertions run last.
TEARDOWN_STEPS = ("process.registry.assert_empty", "debug.stop", "debug.trace_log.clear", "ui.disconnect")
TEARDOWN_ATTEMPTED = (
    "ui.disconnect",
    "debug.trace_log.clear",
    "debug.stop:graceful",
    "process.registry.assert_empty",
)


class MediaPeer(Peer):
    async def call_raw(self, name: str, arguments: dict) -> dict:
        transport = self.response_timeout
        if name == "continue_execution":
            self.response_timeout += CONTINUE_OBSERVATION_SECONDS
        try:
            return await self.call(
                "tools/call", {"name": name, "arguments": arguments, "_meta": {"muxSessionId": OWNER}}
            )
        finally:
            self.response_timeout = transport


class MediaOwned(Owned):
    MAX = 512

    def debugger_resources(self, target):
        return self.debugger_tree(target)[1]

    def debugger_tree(self, target):
        live = {key for key in self.rows if self.live(key) is not None}
        adapters = [
            key for key in live
            if (image := Path(self.rows[key]["executable"])).name.lower() == self.debugger.name.lower()
            and (same_path(image, self.debugger) or pair.sha256(image) == pair.sha256(self.debugger))
        ]
        require(len(adapters) == 1, "one live stock adapter was not observed")
        tree = set(adapters)
        for key, row in self.rows.items():
            if row["parent"] in tree:
                tree.add(key)
        require(target in live and target in tree, "original WPF is not owned by the live adapter")
        return adapters[0], sorted(tree & live)


@contextmanager
def publication_lifetimes(identities, path):
    import _winapi

    handles = {}
    with ExitStack() as stack:
        for role, identity in identities.items():
            handle = _winapi.OpenProcess(0x00100000 | 0x1000, False, identity[0])
            stack.callback(_winapi.CloseHandle, handle)
            require(Owned.live(identity) is not None and _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT,
                    "publication owner changed before observation")
            handles[role] = handle
        try:
            yield
        finally:
            with plans.cleanup_step("retain publication lifetimes"):
                observed = {}
                for role, handle in handles.items():
                    status = _winapi.WaitForSingleObject(handle, 0)
                    require(status in (_winapi.WAIT_OBJECT_0, _winapi.WAIT_TIMEOUT), "unknown publication owner state")
                    birth, exit_time = process_filetimes(handle)
                    exited = status == _winapi.WAIT_OBJECT_0
                    observed[role] = {
                        "pid": identities[role][0], "birthFileTime": birth,
                        "exitFileTime": exit_time if exited else 0,
                        "exitCode": _winapi.GetExitCodeProcess(handle) if exited else None,
                    }
                pair.save(path, observed)
                require(all(item["exitCode"] is None for item in observed.values()),
                        "a publication owner exited before authorized teardown")


class Capture:
    def __init__(self, peer: MediaPeer, project: Path, private: Path):
        self.peer, self.project, self.private = peer, project, private
        self.tokens: set[str] = set()
        self.calls: dict[int, dict] = {}
        self.case_runs: dict[str, str] = {}
        self.case = "setup"
        self.active: str | None = None
        self.gaps: list[str] = []

    @contextmanager
    def proof(self, phase):
        try:
            yield
        except (AssertionError, KeyError, TypeError, ValueError) as error:
            problem = str(error) if isinstance(error, EvidenceError) else type(error).__name__
            self.gaps.append(f"{self.case}/{phase}: {problem}")
            pair.save(self.private / f"{self.case}-{phase}-error.json", {"error": str(error)})

    async def call(self, tool: str, phase: str, *, refused=False, run=None, **arguments):
        request = self.peer.next_id
        self.calls[request] = {
            "case": self.case,
            "phase": phase,
            "runId": run or self.case_runs.get(self.case),
            "tool": tool,
        }
        if refused:
            exchange = await self.peer.call(
                "tools/call",
                {"name": tool, "arguments": arguments, "_meta": {"muxSessionId": FOREIGN}},
            )
            envelope = tool_body(exchange["response"])
            require(
                envelope.get("error") == "Debug session is owned by another agent."
                and "data" not in envelope,
                "foreign logical owner was not explicitly refused",
            )
            return envelope
        actual, data, envelope = await plans.call(self.peer, tool, arguments)
        require(
            actual == request and "error" not in envelope and bool(envelope),
            f"{tool} failed: {phase}",
        )
        return data

    async def validate(self, plan: dict):
        path = self.project / f"{self.case}.json"
        pair.save(path, plan)
        (self.private / f"{self.case}.plan.json").write_bytes(path.read_bytes())
        args = {"plan_path": str(path)}
        source = plans.plan_source(path, "json")
        validated = await self.call(plans.VALIDATE, "validate", plan_path=str(path))
        error = plans.validation_error(validated, source)
        require(error is None, error or "")
        return args, source

    async def start(self, args, source):
        admitted = await self.call(plans.RUN, "admit", **args)
        run = plans.run_id_of(admitted)
        self.calls[self.peer.next_id - 1]["runId"] = run
        self.active = run
        if (
            run is None
            or run in self.case_runs.values()
            or admitted.get("status") != "RUNNING"
            or admitted.get("final") is not False
        ):
            raise EvidenceError("plan_path did not admit a fresh original durable run")
        require(
            plans.validation_error(admitted.get("validation", {}), source) is None,
            "run admission lost its original plan_source",
        )
        self.case_runs[self.case] = run
        for call in self.calls.values():
            if call["case"] == self.case and call["runId"] is None:
                call["runId"] = run
        return run

    def admission_delivery(self) -> str:
        """Classify how this case's admission ended: admitted, refused or unknown.

        A reply is the only evidence of an outcome. Without one the run may already own
        this shutdown, so its delivery stays unknown and is never retried.
        """
        (request,) = [key for key, row in self.calls.items()
                      if row["case"] == self.case and row["phase"] == "admit"]
        answered = any(
            direction == "received" and message.get("id") == request and "method" not in message
            for direction, message in (wire_message(frame) for frame in self.peer.frames or [])
        )
        if not answered:
            return "unknown"
        return "admitted" if self.calls[request]["runId"] else "refused"

    async def read(self, tool, run, phase, **arguments):
        if tool != DELTA:
            arguments["run_id"] = run
        data = await self.call(tool, phase, run=run, **arguments)
        require(data.get("run_id") == run, f"{tool} lost the original run ID")
        return data

    async def final(self, run, *, stopped=False):
        waited = await self.read(WAIT, run, "wait-final", timeout_ms=15_000)
        result = await self.read(plans.RESULT, run, "full-final")
        same = await self.read(plans.RESULT, run, "full-repeat")
        bundle = await self.read(BUNDLE, run, "bundle-final")
        tail = await self.read(TAIL, run, "tail-final", limit=8)
        require(
            same == result
            and all(row.get("final") is True for row in (waited, result, bundle, tail)),
            "unstable or incomplete final public reads",
        )
        require(
            bundle.get("result") == waited.get("result")
            and bool(bundle.get("result"))
            and bundle["result"].get("status") == result.get("status")
            and bundle["result"].get("compact") == result.get("compact")
            and (not stopped or waited["cleanup"] == bundle["cleanup"] == result["cleanup"]),
            "wait and final bundle lost the original compact result",
        )
        self.active = None
        expected = ["started", "stop_requested", "stopped"] if stopped else ["started", "completed"]
        require(
            [event["kind"] for event in tail["events"]] == expected
            and all(event["run_id"] == run for event in tail["events"]),
            "wrong original lifecycle events",
        )
        return result

    async def mark(self, run, phase):
        body = await self.read(MARK, run, phase, agent_mode=True)
        cursor = body["cursor"]
        require(
            body["status"] == "PASS"
            and cursor["run_id"] == run
            and set(cursor["sources"]) == {"debug_output", "trace_source", "app_diagnostics"},
            "missing original three-source cursor",
        )
        return cursor


@dataclass
class Fixture:
    capture: Capture
    owned: MediaOwned
    source: Path
    process: tuple[int, float]
    hwnd: int
    files: dict[str, Path]
    publisher: Path
    publisher_birth: int
    hits: list[dict] = field(default_factory=list, init=False)
    thread: int = 0
    stop_requested: bool = False
    seed: tuple[str, str] = ("", "")

    def window(self):
        import ctypes
        from ctypes import wintypes

        from .native_physical_click_consumer import DesktopWitness

        require(Owned.live(self.process) is not None, "original WPF fixture lifetime retired")
        desktop = DesktopWitness()
        match = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        enum = desktop.user.EnumWindows
        enum.argtypes, enum.restype = (callback_type, wintypes.LPARAM), wintypes.BOOL
        title = desktop.user.GetWindowTextW
        title.argtypes, title.restype = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int), ctypes.c_int

        @callback_type
        def visit(hwnd, _):
            if desktop.owner(hwnd) == self.process[0]:
                value = ctypes.create_unicode_buffer(128)
                title(hwnd, value, len(value))
                if value.value == "WPF Smoke Test":
                    match.append(hwnd)
            return True

        require(enum(visit, 0), "independent window enumeration failed")
        require(Owned.live(self.process) is not None, "fixture changed during window read")
        return match

    async def receipt(self, phase):
        require(self.window() == [self.hwnd], "original WPF recipient changed before receipt read")
        data = await self.capture.call(
            "ui_text", phase, action="read", automation_id="mediaReceipt"
        )
        require(self.window() == [self.hwnd], "original WPF recipient changed during receipt read")
        receipt = json.loads(data["text"])
        identity = media_identity(receipt)
        self.capture.tokens.update(identity)
        require(
            type(receipt.get("sequence")) is int and receipt.get("state") in {"Playing", "Paused"},
            "fixture did not publish its typed handler receipt",
        )
        return receipt

    def snapshot(self, phase):
        result = {}
        for label, path in self.files.items():
            with path.open("rb") as sample:
                before = os.fstat(sample.fileno())
                original = sample.read()
                after = os.fstat(sample.fileno())
            named = path.stat()
            require(
                (before.st_mtime_ns, before.st_ino) == (after.st_mtime_ns, after.st_ino)
                == (named.st_mtime_ns, named.st_ino),
                "diagnostic artifact changed during independent sampling",
            )
            document = json.loads(original)
            require(
                document.get("status") == "PASS" and document.get("app") == {"name": "WpfSmokeApp"},
                "fixture did not publish successful WPF diagnostics",
            )
            self.capture.tokens.update(media_identity(document["correlation"]))
            output = self.capture.private / f"{self.capture.case}-{phase}-{label}.json"
            output.write_bytes(original)
            result[label] = {
                "mtimeNs": after.st_mtime_ns,
                "inode": after.st_ino,
                "sha256": pair.sha256(output),
                "file": output.name,
            }
        return result

    @asynccontextmanager
    async def publication(self):
        phase = self.capture.case
        self.owned.capture()
        adapter, _ = self.owned.debugger_tree(self.process)
        identities = {"adapter": adapter, "receiver": self.process}
        with publication_lifetimes(identities, self.capture.private / f"{phase}-lifetimes.json"):
            async with watch_publications(
                self.publisher, self.process[0], self.publisher_birth, self.hwnd, phase,
                {label: self.files[label] for label in LABELS},
                self.capture.private / f"{phase}-publication.stderr",
            ) as finish:
                yield finish

    async def finish_publication(self, finish, snapshots, record):
        with self.capture.proof("publication"):
            witness = await finish()
            phase = self.capture.case
            pair.save(self.capture.private / f"{phase}-publication.json", witness)
            validate_publication(witness, self.process[0], self.publisher_birth, phase,
                                 {label: self.files[label] for label in LABELS}, snapshots)
            record["publisherBirthFileTime"] = self.publisher_birth

    async def rendezvous(self):
        captured = self.capture
        line = media.rendezvous_line_for(self.source)
        before = await self.receipt("worker-before")
        point = await captured.call(
            "add_breakpoint", "worker-arm", file=str(self.source), line=line
        )
        require(point.get("line") == line, "wrong app-owned worker breakpoint")
        try:
            async with asyncio.timeout(media.RENDEZVOUS_TIMEOUT_SECONDS):
                while (state := await captured.call(plans.STATE, "worker-poll")).get(
                    "state"
                ) != "stopped":
                    await asyncio.sleep(media.RENDEZVOUS_POLL_SECONDS)
            self.thread = state["currentThreadId"]
            require(type(self.thread) is int and self.thread > 0, "no stopped worker thread")
            stack = await captured.call("get_call_stack", "worker-stack", levels=32)
            (frame,) = [
                frame for frame in stack["frames"] if frame.get("name") == media.WORKER_FRAME_NAME
            ]
            require(
                same_path(frame["source"], self.source) and frame["line"] == line,
                "stopped DAP frame does not identify the maintained worker site",
            )
            evaluated = await captured.call(
                "evaluate_expression",
                "worker-private-pair",
                frame_id=frame["id"],
                expression=media.COMPOSITE_EXPRESSION,
            )
        finally:
            with plans.cleanup_step("remove worker breakpoint"):
                await captured.call(
                    "remove_breakpoint", "worker-disarm", file=str(self.source), line=line
                )
        resumed = await captured.call("continue_execution", "worker-resume", thread_id=self.thread)
        require(resumed.get("state") == "running", "worker did not resume the original application")
        async with asyncio.timeout(media.RENDEZVOUS_TIMEOUT_SECONDS):
            while (await captured.call(plans.STATE, "worker-resumed")).get("state") != "running":
                await asyncio.sleep(media.RENDEZVOUS_POLL_SECONDS)
        after = await self.receipt("worker-after")
        require(before == after and media_identity(after) == self.seed,
                "worker observation changed the original receiver receipt")
        require(
            media._decode_string_scalar(str(media._result_value(evaluated))) == "|".join(self.seed),
            "the stopped worker did not evaluate the original receiver pair in one frame",
        )


async def launch(capture, owned, program, source, publisher):
    files = {
        label: capture.project / f"{capture.case}-{label}.json"
        for label in ("live", "conflict", "baseline")
    }
    env = {
        f"WPF_SMOKE_MEDIA_{key}": str(files[label])
        for key, label in (
            ("DIAGNOSTICS", "live"),
            ("CONFLICT", "conflict"),
            ("BASELINE", "baseline"),
        )
    }
    require(not any(path.exists() for path in files.values()), "fixture output path was not fresh")
    started = await capture.call(
        "start_debug",
        "launch",
        program=str(program),
        cwd=str(program.parent),
        pre_build=False,
        stop_at_entry=False,
        env={**env, "WPF_SMOKE_MEDIA_SEED": "1", "WPF_SMOKE_MEDIA_WORKER": "1"},
    )
    require(started.get("success") is True, "installed candidate did not launch WPF")
    fixture = None
    async with asyncio.timeout(media.BRIDGE_READINESS_TIMEOUT_SECONDS):
        while True:
            owned.capture()
            targets = [
                key
                for key, row in owned.rows.items()
                if row["role"] == "debuggee" and Owned.live(key)
            ]
            require(len(targets) <= 1, "multiple owned WPF debugger targets")
            if targets and all(path.is_file() for path in files.values()):
                fixture = Fixture(capture, owned, source, targets[0], 0, files,
                                  publisher, creation_filetime(targets[0][0]))
                windows = fixture.window()
                require(len(windows) <= 1, "multiple original WPF windows")
                if windows:
                    try:
                        tree = await capture.call(
                            "ui_get_window_tree", "ready", max_depth=8, max_children=200
                        )
                    except EvidenceError:
                        await asyncio.sleep(media.READINESS_POLL_SECONDS)
                        continue
                    if all(
                        media._tree_has_automation_id(tree, control)
                        for control in ("mainWindow", "mediaPlayPause", "mediaReceipt")
                    ):
                        fixture.hwnd = windows[0]
                        break
            await asyncio.sleep(media.READINESS_POLL_SECONDS)
    receipt = await fixture.receipt("seed")
    require(receipt["sequence"] == media.RECEIPT_SEQUENCE, "missing original WPF seed receipt")
    fixture.seed = media_identity(receipt)
    fixture.snapshot("seed")
    return fixture


def media_identity(document):
    engine, instance = (document.get(f"media_{name}_id") for name in ("engine", "instance"))
    require(
        document.get("schema") == media.CORRELATION_SCHEMA
        and all(isinstance(value, str) and value for value in (engine, instance)),
        "fixture identity was missing or malformed",
    )
    return engine, instance


def media_plan(fixture: Fixture, name: str) -> dict:
    line = media.tracepoint_line_for(fixture.source)
    path = fixture.files[{"conflict": "conflict", "stale": "baseline"}.get(name, "live")]
    plan = media._plan(
        diagnostics_path=path,
        diagnostics_timeout_ms=1000 if name == "stale" else 5000,
        tracepoint_file=fixture.source,
        tracepoint_line=line,
        worker_thread=fixture.thread,
        receipt_timeout_ms=INSTALLED_RECEIPT_MS,
    )
    (case,) = plan["cases"]
    case["id"] = name
    plan.update(name=f"installed media {name}", input_policy={"no_global_input": True})
    (transition,) = case["transitions"]
    if name == "plain":
        transition.pop("correlation")
        transition.pop("probes")
        transition["action"].pop("receipt")
        transition["action"].pop("correlation_source")
        return plan
    case["cleanup"] = [{**CLEANUP, "file": str(fixture.source), "line": line}]
    if name == "missing":
        transition["correlation"]["required_sources"].append(MISSING)
    elif name == "ordinary-fail":
        transition["probes"].append(
            {
                "kind": "file.json",
                "name": "ordinary-false",
                "phase": "after",
                "path": str(path),
                "jsonpath": "$.status",
                "expected": "FAIL",
            }
        )
    elif name == "held":
        case["cleanup"][0]["id"] = f"held-cleanup:{fixture.seed[1]}"
        case["transitions"].insert(
            0,
            {
                "id": "mark-before-invoke",
                "settle": {"idle_ms": 0},
                "action": {"kind": "wait", "idle_ms": 2000},
            },
        )
        pending = dict(transition["probes"][-1], name="held-diagnostic")
        pending.pop("correlation_source")
        pending["wait_json"] = {
            "path": str(fixture.capture.project / "never-published.json"),
            "timeout_ms": HOLD_MS,
            "poll_interval_ms": 40,
        }
        transition["probes"].append(pending)
    return plan


def after_diagnostic_slot(plan, case_name, transition_name, probe_name):
    (case_index, case), = (
        (index, case) for index, case in enumerate(plan["cases"]) if case["id"] == case_name
    )
    (transition_index, transition), = (
        (index, transition)
        for index, transition in enumerate(case["transitions"])
        if transition["id"] == transition_name
    )
    after = [probe for probe in transition["probes"] if probe["phase"] in {"after", "both"}]
    (probe_index,) = (
        index for index, probe in enumerate(after)
        if probe["kind"] == "app_diagnostics" and probe["name"] == probe_name
    )
    return case_index, transition_index, probe_index


def diagnostic_at(row, slot, status):
    indices = tuple(row.get(key) for key in ("case_index", "transition_index", "probe_index"))
    return (
        all(type(index) is int for index in indices)
        and indices == slot
        and row.get("kind") == "app_diagnostics"
        and row.get("phase") == "after"
        and row.get("status") == status
        and not {"case_id", "probe", "evidence_ref", "value"} & row.keys()
    )


async def check_effect(fixture, before, original):
    async with asyncio.timeout(5):
        while (after := await fixture.receipt("receiver-after"))["sequence"] == before["sequence"]:
            await asyncio.sleep(0.04)
    require(
        after["sequence"] == before["sequence"] + 1
        and after["state"] != before["state"]
        and media_identity(after) == media_identity(before),
        "wrong receiver, toggle or invocation count",
    )
    async with asyncio.timeout(5):
        while any(
            fixture.files[key].stat().st_mtime_ns <= original[key]["mtimeNs"]
            for key in ("live", "conflict")
        ):
            await asyncio.sleep(0.04)
    changed = fixture.snapshot("after")
    require(
        changed["baseline"]["sha256"] == original["baseline"]["sha256"]
        and changed["baseline"]["mtimeNs"] == original["baseline"]["mtimeNs"],
        "startup-only diagnostic changed",
    )
    return after, changed


async def trace_effect(fixture, trace_cursor, identity):
    captured = fixture.capture
    trace = await captured.call("get_trace_delta", "private-handler-trace", cursor=trace_cursor)
    (hit,) = trace["entries"]
    require(
        same_path(hit["file"], fixture.source)
        and hit["line"] == media.tracepoint_line_for(fixture.source)
        and hit["expression"] == media.TRACEPOINT_EXPRESSION
        and isinstance(hit.get("tracepoint_id"), str)
        and bool(hit["tracepoint_id"])
        and not trace.get("stale_cursor")
        and not trace.get("truncated")
        and media._decode_string_scalar(hit["value"]) == "|".join(identity),
        "wrong original handler trace hit",
    )
    fixture.hits.append(hit)
    return hit


def trace_cleanup(result, name):
    cleanup = result["cleanup"]
    label = f"held-cleanup:{REDACTED}" if name == "held" else ""
    attempted = f"case:{name}:debug.tracepoint.remove:{label}"
    require(
        cleanup.get("status") == "PASS"
        and cleanup.get("failures") == []
        and cleanup.get("tracepoints_removed") == 1
        and cleanup.get("attempted") == [attempted],
        "case-owned handler tracepoint was not removed exactly once",
    )


def require_retired_trace(source, data):
    require(data == {source: []}, "a measured fixture breakpoint remained or the source was not observed")


async def check_trace_retired(fixture):
    source = str(fixture.source)
    data = await fixture.capture.call("list_breakpoints", "no-handler-breakpoint", file=source)
    require_retired_trace(source, data)


async def measure(fixture, name, record):
    capture = fixture.capture
    capture.case = name
    before = await fixture.receipt("receiver-before-validation")
    original = fixture.snapshot("before")
    plan = media_plan(fixture, name)
    args, source = await capture.validate(plan)
    require(
        await fixture.receipt("receiver-after-validation") == before
        and all(
            fixture.files[key].stat().st_mtime_ns == row["mtimeNs"] for key, row in original.items()
        ),
        "validate-only changed the original receiver or its files",
    )
    trace = (await capture.call("mark_trace_cursor", "private-before-handler"))["cursor"]
    async with fixture.publication() as finish_publication:
        run = await capture.start(args, source)
        result = await capture.final(run)
        after, files = await check_effect(fixture, before, original)
        await fixture.finish_publication(finish_publication, files, record)
    record.update(
        runId=run,
        process=fixture.process,
        hwnd=fixture.hwnd,
        beforeSequence=before["sequence"],
        afterSequence=after["sequence"],
        before=original,
        after=files,
        verdict=result.get("status"),
    )
    identity = media_identity(before)
    confirmed = media_identity(
        json.loads((capture.private / files["live"]["file"]).read_bytes())["correlation"]
    )
    require(
        confirmed == identity,
        "fresh independent runtime diagnostic belonged to a different fixture",
    )
    if name == "plain":
        require(result["cleanup"]["status"] == "PASS", "ordinary cleanup did not pass")
        with capture.proof("ordinary"):
            require(
                (await capture.call("get_trace_delta", "plain-no-lingering-trace", cursor=trace))["entries"] == [],
                "ordinary invoke unexpectedly evaluated a tracepoint",
            )
            assert_comparison(result, MediaCase(name, run, fixture.process[0], identity, 0, ""))
        return
    trace_cleanup(result, name)
    await check_trace_retired(fixture)
    probes = media._transition(result)["probes"]
    with capture.proof("trace"):
        hit = await trace_effect(fixture, trace, identity)
        (armed,) = [probe for probe in probes["before"] if probe.get("name") == "play-handler"]
        (observed,) = [probe for probe in probes["after"] if probe.get("name") == "play-handler"]
        require(
            armed.get("status") == "PASS"
            and armed["value"]["hit_count"] == 0
            and observed.get("status") == "PASS"
            and observed["value"]["hit_count"] == 1
            and armed.get("evidence_ref")
            == observed.get("evidence_ref")
            == f"tracepoint:{hit['tracepoint_id']}",
            "case did not arm the same handler point before the observed hit",
        )
        record["tracepointId"] = hit["tracepoint_id"]
    cursor = await capture.mark(run, "mark-retained")
    session = cursor["sources"]["trace_source"]["session"]["session_id"]
    with capture.proof("retained-diagnostic"):
        slot = after_diagnostic_slot(plan, name, "play", "app-state")
        (app_state,) = [probe for probe in probes["after"] if probe.get("name") == "app-state"]
        while True:
            delta = await capture.read(DELTA, run, "retained-sources", cursor=cursor, event_limit=4)
            diagnostic = delta["source_deltas"]["app_diagnostics"]
            rows = diagnostic["entries"]
            require(
                diagnostic.get("stale_cursor") is False and 0 < len(rows) <= 4,
                "retained public diagnostic completion row was missing",
            )
            if any(diagnostic_at(row, slot, app_state["status"]) for row in rows):
                break
            next_cursor = delta["cursor"]
            require(
                next_cursor["sources"]["app_diagnostics"]["after_index"]
                > cursor["sources"]["app_diagnostics"]["after_index"],
                "diagnostic page did not advance",
            )
            cursor = next_cursor
    conflict = None
    if name == "conflict":
        conflict = media_identity(
            json.loads((capture.private / files["conflict"]["file"]).read_bytes())["correlation"]
        )
        require(
            conflict[0] == identity[0] and conflict[1] != identity[1],
            "conflict producer was not contradictory",
        )
    with capture.proof("comparison"):
        assert_comparison(
            result,
            MediaCase(name, run, fixture.process[0], identity, fixture.thread, session, conflict),
        )


async def stop_held(fixture, record):
    capture = fixture.capture
    capture.case = "held"
    before = await fixture.receipt("receiver-before")
    original = fixture.snapshot("before")
    plan = media_plan(fixture, "held")
    measured = after_diagnostic_slot(plan, "held", "play", "app-state")
    held = after_diagnostic_slot(plan, "held", "play", "held-diagnostic")
    args, source = await capture.validate(plan)
    trace = (await capture.call("mark_trace_cursor", "private-before-handler"))["cursor"]
    async with fixture.publication() as finish_publication:
        run = await capture.start(args, source)
        cursor = await capture.mark(run, "mark-live-before-invoke")
        require(
            cursor["sources"]["app_diagnostics"]["entry_count"] == 0,
            "first mark missed the pre-effect window",
        )
        pending = capture.project / "never-published.json"
        page_cursor = cursor
        public_hits = []
        measured_completed = False
        async with asyncio.timeout(12):
            while True:
                bundle = await capture.read(BUNDLE, run, "bundle-live", event_limit=2)
                require(
                    bundle.get("final") is False
                    and bundle.get("lifecycle_status") == "RUNNING"
                    and not pending.exists(),
                    "did not reach a live after-probe hold",
                )
                delta = await capture.read(
                    DELTA, run, "delta-live", cursor=page_cursor, event_limit=4
                )
                sources = delta["source_deltas"]
                page_cursor = delta["cursor"]
                public_hits.extend(sources["trace_source"]["entries"])
                require(
                    delta.get("final") is False
                    and all(page["stale_cursor"] is False for page in sources.values()),
                    "live source cursor did not resume its own run",
                )
                for row in sources["app_diagnostics"]["entries"]:
                    if diagnostic_at(row, measured, "PASS"):
                        measured_completed = True
                    if diagnostic_at(row, held, "RUNNING"):
                        require(
                            measured_completed
                            and row.get("progress") == {"field": "wait_json", "metadata": {}},
                            "held probe did not wait after the declared media file observation",
                        )
                        break
                else:
                    await asyncio.sleep(0.04)
                    continue
                hit = await trace_effect(fixture, trace, media_identity(before))
                locator = ("tracepoint_id", "line", "thread_id", "timestamp")
                require(
                    any(
                        all(row.get(key) == hit[key] for key in locator)
                        and all(
                            row.get(key) in {None, REDACTED}
                            for key in ("file", "expression", "value")
                        )
                        for row in public_hits
                    ),
                    "live trace lost the independently observed hit or exposed its text",
                )
                break
        after, files = await check_effect(fixture, before, original)
        await fixture.finish_publication(finish_publication, files, record)
    await capture.call(DELTA, "foreign-live-cursor", refused=True, run=run, cursor=cursor)
    timed = await capture.read(WAIT, run, "zero-time-live-wait", timeout_ms=0)
    require(
        timed["final"] is False and timed.get("reason") == "runtime smoke wait timed out",
        "wait was not read-only",
    )
    first = await capture.read(STOP, run, "stop-once")
    repeated = await capture.read(STOP, run, "stop-repeat")
    final = await capture.final(run, stopped=True)
    require(
        first == repeated == final
        and final.get("status") == "IMPASSE"
        and final.get("stopped") is True
        and final.get("lifecycle_status") == "STOPPED"
        and "SAME_MEDIA_INSTANCE" not in json.dumps(final),
        "stop promoted or changed the held result",
    )
    trace_cleanup(final, "held")
    await check_trace_retired(fixture)
    require(
        await fixture.receipt("no-replay-after-stop") == after and not pending.exists(),
        "stop or readback replayed the original effect",
    )
    record.update(
        runId=run,
        process=fixture.process,
        hwnd=fixture.hwnd,
        beforeSequence=before["sequence"],
        afterSequence=after["sequence"],
        before=original,
        after=files,
        verdict=final["status"],
        tracepointId=hit["tracepoint_id"],
        cursor=cursor,
    )
    return cursor


def require_trace_history(history, expected):
    require(history.get("entries") == expected and history.get("total") == len(expected)
            and history.get("truncated") is False,
            "retired trace history differs from the original handler hits")


def retirement_resources(fixture):
    """Bind the owned adapter subtree once, or report why it cannot be trusted."""
    try:
        fixture.owned.capture()
        return fixture.owned.debugger_resources(fixture.process), None
    except psutil.AccessDenied:
        # A denied read is an unverified inventory, not a reason to leave the session
        # running: the caller still sends its one authorised stop and credits nothing.
        return None, "process inventory is unverified"
    except (ValueError, OSError) as error:
        return None, str(error) if isinstance(error, EvidenceError) else type(error).__name__


async def stop_owner(fixture, record, cleanup_plan):
    """Send the one authorised stop for this MCP session, before any accounting."""
    capture = fixture.capture
    if fixture.stop_requested:
        return
    if not cleanup_plan:
        # One authorised signal: a stop whose delivery is unknown is never replayed.
        fixture.stop_requested = True
        stopped = await capture.call("stop_debug", "retire-owned-debugger")
        require(stopped.get("success") is True, "the original debugger did not confirm stop")
        return
    capture.case = "teardown"
    plan = {
        "schema": "netcoredbg.runtime_smoke.v2",
        "name": "retire composed WPF smoke owner",
        "cases": [
            {"id": "teardown", "transitions": [{"id": "no-effect", "action": {"kind": "noop"}}]}
        ],
        "cleanup": {"steps": [{"kind": kind} for kind in TEARDOWN_STEPS]},
    }
    try:
        args, source = await capture.validate(plan)
    except (AssertionError, KeyError, TypeError, ValueError):
        # No run identity exists yet, so no cleanup can own this shutdown. Stop the
        # launched owner once and keep the observation's retirement unproven.
        capture.case = "teardown-setup"
        fixture.stop_requested = True
        with plans.cleanup_step("fallback stop"):
            stopped = await capture.call("stop_debug", "retire-fallback-stop")
            require(stopped.get("success") is True, "the fallback stop did not confirm")
        raise
    # From admission onward the run owns its own cleanup. The dispatch is recorded
    # before its reply exists, so a reply that never arrives leaves retirement
    # unproven instead of authorising a second stop on a possibly retired session.
    fixture.stop_requested = True
    record["teardownDelivery"] = "dispatched"
    try:
        started = await capture.start(args, source)
    except (AssertionError, KeyError, TypeError, ValueError, asyncio.TimeoutError):
        if capture.admission_delivery() == "refused":
            # An answered refusal named no run, so the launched session is still this
            # caller's to stop once. Any other outcome leaves retirement unproven.
            fixture.stop_requested = False
            record.pop("teardownDelivery", None)
        raise
    record["teardownDelivery"] = "admitted"
    stopped = await capture.final(started)
    cleanup = stopped["cleanup"]
    require(
        stopped.get("status") == "PASS"
        and cleanup.get("status") == "PASS"
        and cleanup.get("attempted") == list(TEARDOWN_ATTEMPTED)
        and cleanup.get("failures") == []
        and cleanup.get("process_registry_after") == 0
        and cleanup.get("debug_stop", {}).get("status") == "PASS",
        "runtime teardown did not clear the exact owned UI/debugger and registry",
    )
    record["teardownRunId"] = stopped["run_id"]


async def retire(fixture, record, *, cleanup_plan=False):
    capture = fixture.capture
    resources, gap = retirement_resources(fixture)
    await stop_owner(fixture, record, cleanup_plan)
    if resources is not None:
        try:
            async with asyncio.timeout(RETIREMENT_WAIT_SECONDS):
                while any(Owned.live(identity) is not None for identity in resources):
                    await asyncio.sleep(0.04)
        except psutil.AccessDenied:
            # Unconfirmed identities are not polled and never become a retirement claim.
            gap = "process inventory is unverified"
        except TimeoutError:
            gap = "owned adapter subtree did not exit"
    state = await capture.call(plans.STATE, "retired-debugger-state")
    require(state.get("state") == "idle", "old debugger was not idle")
    if not cleanup_plan:
        history = await capture.call("get_trace_log", "retained-handler-history")
        require_trace_history(history, fixture.hits)
        cleared = await capture.call("clear_trace_log", "clear-retired-history")
        require(cleared.get("cleared") == len(fixture.hits), "wrong number of retired trace entries cleared")
    require_trace_history(await capture.call("get_trace_log", "retired-trace-log"), [])
    require(
        gap is None and resources is not None,
        f"retirement is unproven: {gap or 'no owned adapter subtree was admitted'}",
    )
    record["retiredProcesses"] = resources


async def recover(fixture, old_cursor, record):
    capture = fixture.capture
    capture.case = "recovery"
    old_run = old_cursor["run_id"]
    stale = await capture.read(
        DELTA, old_run, "original-cursor-after-replacement", cursor=old_cursor, event_limit=8
    )
    require(
        stale.get("final") is True
        and all(
            stale["source_deltas"][source]["stale_cursor"] is True
            and stale["source_deltas"][source]["entries"] == []
            for source in ("debug_output", "trace_source")
        ),
        "old source cursor disclosed replacement debugger data",
    )
    marker = capture.project / "registry-proof.json"
    pair.save(marker, {"witness": "live-owned-replacement"})
    plan = {
        "schema": "netcoredbg.runtime_smoke.v2",
        "name": "media registry refusal",
        "cases": [
            {
                "id": "recovery",
                "transitions": [
                    {
                        "id": "read",
                        "probes": [
                            {
                                "kind": "file.json",
                                "phase": "after",
                                "path": str(marker),
                                "jsonpath": "$.witness",
                                "expected": "live-owned-replacement",
                            }
                        ],
                    }
                ],
            }
        ],
        "cleanup": {"steps": [{"kind": "process.registry.assert_empty"}]},
    }
    before = await fixture.receipt("before-recovery")
    args, source = await capture.validate(plan)
    run = await capture.start(args, source)
    result = await capture.final(run)
    failures = result["cleanup"]["failures"]
    require(
        result.get("status") == "FAIL"
        and result.get("contaminated") is True
        and result["cleanup"]["status"] == "FAIL"
        and any(
            row.get("kind") == "process.registry.assert_empty" and row["result"]["count"] > 0
            for row in failures
        ),
        "live registry did not issue a genuine cleanup refusal",
    )
    await capture.call(RECOVER, "foreign-recovery", refused=True, run=run)
    recovered = await capture.call(RECOVER, "original-owner-recovery", run=run)
    require(
        recovered.get("status") == "PASS"
        and recovered.get("contaminated") is False
        and recovered["cleanup_contract"].get("required_before") is True
        and await fixture.receipt("replacement-survived-recovery") == before,
        "cleanup did not recover the original contract while preserving the replacement",
    )
    cleared = await capture.read(plans.RESULT, run, "failure-retained-after-recovery")
    require(
        cleared.get("status") == "FAIL"
        and cleared.get("cleanup") == result["cleanup"]
        and not cleared.get("contaminated"),
        "recovery erased the actual cleanup failure",
    )
    record.update(
        runId=run,
        process=fixture.process,
        hwnd=fixture.hwnd,
        previousRunId=old_run,
        verdict=result["status"],
        priorCursorRejected=True,
    )


async def observe_media(
    candidate: Path,
    stock: Path,
    program: Path,
    source: Path,
    scratch: Path,
    evidence: Path,
    *,
    publisher: Path,
    environment: dict[str, str] | None = None,
) -> dict:
    """Run once in the coordinator's Windows reservation; return terminal observer evidence."""
    require(
        sys.platform == "win32"
        and os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp",
        "the installed media observer requires its hosted Windows executor",
    )
    candidate, stock, program, source, publisher = (
        path.resolve(strict=True) for path in (candidate, stock, program, source, publisher)
    )
    require(
        all(path.is_file() for path in (candidate, stock, program, source, publisher))
        and len({candidate, stock, program, source, publisher}) == 5
        and publisher.is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve(strict=True))
        and source.name == media.TRACEPOINT_FILE_NAME,
        "expected separate authenticated host, stock adapter, WPF program and matching source",
    )
    scratch, evidence = scratch.resolve(), evidence.resolve()
    require(
        scratch != evidence
        and not scratch.is_relative_to(evidence)
        and not evidence.is_relative_to(scratch)
        and not scratch.exists()
        and not evidence.exists(),
        "scratch and public evidence must be new separate roots",
    )
    scratch.mkdir()
    evidence.mkdir()
    private, project = scratch / "private", scratch / "project"
    private.mkdir()
    project.mkdir()
    env = (
        dict(environment)
        if environment is not None
        else pair.environment(scratch, candidate, stock)
    )
    env["NETCOREDBG_PATH"] = str(stock)
    env["LOG_LEVEL"] = "DEBUG"
    env["NETCOREDBG_MCP_ARTIFACT_ROOT"] = str(scratch / "artifacts")
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONEXECUTABLE"):
        env.pop(key, None)
    record = {
        "status": "UNPROVEN",
        "cases": {},
        "issues": [],
        "cleanup": {},
        "inputs": {
            name: {"path": str(path), "sha256": pair.sha256(path)}
            for name, path in (
                ("candidate", candidate),
                ("stock", stock),
                ("program", program),
                ("source", source),
                ("publisher", publisher),
            )
        },
    }
    bridge = (candidate.parent / "bridge" / "FlaUIBridge.exe").resolve(strict=True)
    owned = MediaOwned(candidate, stock, program)
    capture = None
    fixture = None
    try:
        command, env = installed_entry(candidate, env, program, bridge, evidence / "media-setup.json")
        record["command"] = command
        record["pythonFreePath"] = pair.require_no_python(env)
        with (private / "stderr.txt").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=project,
                env=env,
                stdin=-1,
                stdout=-1,
                stderr=stderr,
                limit=4 * 1024 * 1024,
                **spawn_options(),
            )
            capture = Capture(MediaPeer(process, project), project, private)
            sampler = None
            try:
                owned.bind(process.pid)
                (server,) = owned.rows.values()
                require(
                    same_path(server["executable"], candidate),
                    "MCP process was not the installed candidate",
                )
                record["host"] = server
                sampler = asyncio.create_task(plans.sample(owned))
                capture.peer.response_timeout = 25
                initialized = await capture.peer.initialize()
                require(
                    initialized.get("protocolVersion") == plans.PROTOCOL, "MCP negotiation failed"
                )
                tools = await capture.peer.load_tools()
                require(PUBLIC <= set(tools), "missing advertised smoke routes")
                async with asyncio.timeout(160 + 2 * CONTINUE_OBSERVATION_SECONDS):
                    capture.case = "original"
                    fixture = await launch(capture, owned, program, source, publisher)
                    await measure(fixture, "plain", record["cases"].setdefault("plain", {}))
                    capture.case = "worker"
                    await fixture.rendezvous()
                    for case in ("positive", "stale", "missing", "conflict", "ordinary-fail"):
                        await measure(fixture, case, record["cases"].setdefault(case, {}))
                    old_cursor = await stop_held(fixture, record["cases"].setdefault("held", {}))
                    original = fixture.process
                    original_identity = fixture.seed
                    await retire(fixture, record["cases"]["held"])
                    fixture = None
                    capture.case = "replacement"
                    fixture = await launch(capture, owned, program, source, publisher)
                    require(
                        fixture.process != original
                        and fixture.seed[0] == original_identity[0]
                        and fixture.seed[1] != original_identity[1],
                        "replacement did not produce a fresh process and media identity",
                    )
                    await recover(fixture, old_cursor, record["cases"].setdefault("recovery", {}))
                    capture.case = "replacement-worker"
                    await fixture.rendezvous()
                    await measure(fixture, "fresh", record["cases"].setdefault("fresh", {}))
                    await retire(fixture, record["cases"]["fresh"], cleanup_plan=True)
                    fixture = None
                require(not capture.peer.late_replies, "uncorrelated late MCP reply")
            finally:
                try:
                    try:
                        with plans.cleanup_step("stop run"):
                            if capture.active is not None:
                                await capture.read(STOP, capture.active, "failure-cleanup-stop")
                    finally:
                        with plans.cleanup_step("retire debugger"):
                            if fixture is not None and not fixture.stop_requested:
                                with capture.proof("retirement"):
                                    await retire(fixture, record.setdefault("failedRetirement", {}))
                finally:
                    try:
                        await plans.close_peer(process, owned, record["cleanup"])
                    finally:
                        if sampler is not None:
                            sampler.cancel()
                            try:
                                await sampler
                            except asyncio.CancelledError:
                                pass
    except (AssertionError, OSError, RuntimeError, TypeError, ValueError, KeyError, asyncio.TimeoutError) as exc:
        problem = str(exc) if isinstance(exc, EvidenceError) else type(exc).__name__
        record["issues"].append(f"{capture.case if capture else 'setup'}: {problem}")
        pair.save(private / "failure.json", {"error": str(exc), "notes": getattr(exc, "__notes__", [])})
    finally:
        if capture is not None:
            record["issues"].extend(capture.gaps)
            pair.save(private / "frames.json", capture.peer.frames)
            pair.save(private / "requests.json", capture.calls)
            try:
                replies = public_replies(capture.peer.frames or [], capture.calls, capture.tokens)
                pair.save(evidence / "public-replies.json", replies)
            except (KeyError, TypeError, ValueError) as exc:
                record["issues"].append(f"public wire rejected: {exc}")
        cleanup = record["cleanup"]
        if len(owned.rows) >= owned.MAX:
            record["issues"].append("process inventory reached its bound")
        if (
            cleanup.get("exitCode") != 0
            or cleanup.get("stdoutTail") != ""
            or not cleanup.get("lookalike_scan", {}).get("performed")
            or any(
                cleanup.get(key) != 0
                for key in ("remaining", "forced_terminations", "unowned_suspects")
            )
        ):
            record["issues"].append("natural MCP EOF and exact owned cleanup were not confirmed")
        cleanup.pop("stdoutTail", None)
        record["status"] = "OBSERVED" if not record["issues"] else "UNPROVEN"
        pair.save(evidence / "media-observations.json", record)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("candidate", "stock", "program", "source", "scratch", "evidence", "publisher"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    report = asyncio.run(observe_media(**vars(parser.parse_args())))
    return int(report["status"] != "OBSERVED")


if __name__ == "__main__":
    raise SystemExit(main())
