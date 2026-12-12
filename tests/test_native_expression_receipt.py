"""Refusal controls for the archived NCD-008 receipt.

Every test changes one thing a reader of the receipt would act on - a captured engine
row, a per-case reply, a surviving process, a packaged byte - and requires that the
replay stops. None of them assembles a passing run: a fixture that already passes would
also pass with the defect still in place.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import re
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from .native_expression_consumer import MAX_LATE_REPLIES, SCHEMA, Peer
from .native_expression_receipt import (
    JOURNEY_ID,
    SIDES,
    Measured,
    correlate,
    expired_budget,
    grouped_side,
    interrupted_cases,
    main,
    package_members,
    pin_paths,
    reconcile_late_replies,
    require_bounded_search,
    sha256,
    sha256_bytes,
    stream_digest,
    transactions,
    verify_cleanup,
    verify_semantics,
)


def recorded_red() -> Path:
    """Locate the retained red run without assuming a working directory."""
    tail = Path(".work/runs/NCD-008/47007371055-1/expression-observations-windows-x64-47007371055-1")
    for root in (Path.cwd(), *Path(__file__).resolve().parents):
        if (root / tail).is_dir():
            return root / tail
    return tail


RED = recorded_red()
VERSIONS = {
    "interpreter": "cpython",
    "jsonpath-ng": "1.8.0",
    "python": "3.12.12",
    "unicode": "15.0.0",
}
ASSEMBLIES = {
    "core": {"name": "NetCoreDbg.Mcp.CodeSearch.Core.dll", "sha256": "a" * 64},
    "stateless": {"name": "NetCoreDbg.Mcp.Stateless.dll", "sha256": "b" * 64},
}
CORPUS = {
    "regex": [{"id": "plain", "pattern": "token", "text": "two token values"}],
    "jsonpath": [{"id": "index", "expression": "$[0]", "document": '{"a":1}'}],
}
ROWS = {
    "regex": {
        "plain": {
            "status": "match",
            "text": "token",
            "span": [4, 9],
            "groups": ["token"],
            "groupSpans": [[4, 9]],
            "named": {},
        }
    },
    "jsonpath": {"index": {"status": "selected", "matches": [0], "value": 1}},
}


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def clone(value):
    return json.loads(canonical(value))


def measured(**overrides) -> Measured:
    evidence = Measured(
        evidence=Path("."),
        inputs={},
        provenance={},
        cases={},
        manifest={},
        cleanup={},
        corpus={},
        corpus_bytes=b"",
        golden={},
        engine={},
        sided={},
        package=None,
        members={},
    )
    for name, value in overrides.items():
        setattr(evidence, name, value)
    return evidence


def capture(corpus, rows, assemblies=ASSEMBLIES) -> Measured:
    """Build a self-consistent corpus, golden capture and engine capture."""
    corpus_bytes = canonical(corpus) + b"\n"
    corpus_sha = sha256_bytes(corpus_bytes)
    golden = {"versions": VERSIONS, "sourceSha256": corpus_sha, **clone(rows)}
    engine = {"sourceSha256": corpus_sha, "assemblies": clone(assemblies), **clone(rows)}
    return measured(
        corpus=clone(corpus),
        corpus_bytes=corpus_bytes,
        golden=golden,
        engine=engine,
        provenance={"goldenSourceSha256": corpus_sha},
    )


ADAPTER = "C:/scratch/stock/netcoredbg/netcoredbg.exe"
HOST = "C:/scratch/installed/NetCoreDbg.Mcp.Stateless.exe"
DEBUGGER = {"path": ADAPTER, "sha256": "d" * 64}


def process(role, pid, executable):
    return {"role": role, "pid": pid, "create_time": 1700000000, "executable": executable}


def clean_row(roles, observed, suspects=()):
    return {
        "exit_code": 0,
        "stderr_closed": True,
        "forced_terminations": 0,
        "remaining": 0,
        "remaining_identities": [],
        "roles": roles,
        "observed": observed,
        "observed_total": len(observed),
        # Accounting happened while the server was alive, and the passive scan for
        # unowned lookalikes ran; complete_cleanup requires both facts on every record.
        "captured_before_exit": len(observed),
        "lookalike_scan": {"performed": True, "error": None, "suspects": list(suspects)},
        "unowned_suspects": len(suspects),
    }


def cleanup_evidence(candidate_executable=HOST):
    sides = {}
    for side in ("reference", "candidate"):
        host = HOST if side == "reference" else candidate_executable
        sides[f"{side}/source"] = clean_row(["server"], [process("server", 11, host)])
        sides[f"{side}/source"]["restarts"] = []
        sides[f"{side}/source"]["lateReplies"] = []
        output = [
            process("server", 12, host),
            process("debugger", 13, ADAPTER),
            process("debuggee", 14, host),
        ]
        sides[f"{side}/output"] = clean_row(["server", "debugger", "debuggee"], output)
        sides[f"{side}/jsonpath"] = {
            "cleanup": clean_row(["server"], [process("server", 15, host)]),
            "restarts": [],
            "lateReplies": [],
        }
    return {
        "schema": SCHEMA,
        "scratch": "C:/scratch/journeys",
        "scratchRemoved": True,
        "scratchError": None,
        "kernelFamily": {"kind": "private-self-job", "observerPid": 10, "activeProcesses": 1, "totalProcesses": 8},
        "remainingObservedProcesses": 0,
        "sides": sides,
    }


def frame(direction, message):
    return {"direction": direction, "text": json.dumps(message, sort_keys=True)}


class _ScriptedPeer(Peer):
    """A real ``Peer`` whose inbound lines are a fixed script; no process is started."""

    def __init__(self, script):
        self.script = list(script)
        self.roots = Path(".")
        self.server_requests = []
        self.tools = None
        self.late_replies = []
        self.frames = []
        self.next_id = 1

    async def receive(self):
        return self.script.pop(0)

    async def send(self, **fields):
        self.frames.append({"direction": "sent", "text": json.dumps(fields, ensure_ascii=True)})

    async def begin(self, method, params):
        request_id = self.next_id
        self.next_id += 1
        return request_id


CALL = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "search_source", "arguments": {}}}
REPLY = {"jsonrpc": "2.0", "id": 7, "result": {"content": [{"type": "text", "text": "{}"}], "isError": False}}


class SemanticsTests(unittest.TestCase):
    """The engine capture is the only evidence for AC-008-1; editing it must stop the receipt."""

    def test_equal_captures_are_read_as_the_shared_corpus(self):
        result = verify_semantics(capture(CORPUS, ROWS))
        self.assertEqual(result["ids"], {"regex": ["plain"], "jsonpath": ["index"]})
        self.assertEqual(result["versions"]["unicode"], "15.0.0")

    def test_a_capture_of_another_corpus_is_not_evidence_for_this_one(self):
        evidence = capture(CORPUS, ROWS)
        evidence.engine["sourceSha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "engine capture names a different corpus"):
            verify_semantics(evidence)

    def test_a_golden_capture_of_another_corpus_is_refused(self):
        evidence = capture(CORPUS, ROWS)
        evidence.golden["sourceSha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "golden capture was produced from a different corpus"):
            verify_semantics(evidence)

    def test_a_reference_build_other_than_the_pinned_one_is_refused(self):
        evidence = capture(CORPUS, ROWS)
        evidence.golden["versions"] = {**VERSIONS, "python": "3.13.0"}
        with self.assertRaisesRegex(ValueError, "golden capture is not the pinned CPython build"):
            verify_semantics(evidence)

    def test_an_engine_that_reports_a_different_capture_slot_list_is_refused(self):
        evidence = capture(CORPUS, ROWS)
        evidence.engine["regex"]["plain"]["groups"] = ["token", "extra"]
        with self.assertRaisesRegex(ValueError, "engine row differs from CPython for regex/plain"):
            verify_semantics(evidence)

    def test_an_engine_that_reports_another_span_is_refused(self):
        evidence = capture(CORPUS, ROWS)
        evidence.engine["regex"]["plain"]["span"] = [4, 10]
        with self.assertRaisesRegex(ValueError, "engine row differs from CPython for regex/plain"):
            verify_semantics(evidence)

    def test_an_engine_that_reports_another_selection_is_refused(self):
        evidence = capture(CORPUS, ROWS)
        evidence.engine["jsonpath"]["index"]["value"] = 2
        with self.assertRaisesRegex(ValueError, "engine row differs from CPython for jsonpath/index"):
            verify_semantics(evidence)

    def test_an_engine_that_omits_a_case_is_refused(self):
        evidence = capture(CORPUS, ROWS)
        del evidence.engine["jsonpath"]["index"]
        with self.assertRaisesRegex(ValueError, "engine jsonpath id set differs from the corpus"):
            verify_semantics(evidence)

    def test_an_engine_that_invents_a_case_is_refused(self):
        evidence = capture(CORPUS, ROWS)
        evidence.engine["regex"]["invented"] = {"status": "no_match"}
        with self.assertRaisesRegex(ValueError, "engine regex id set differs from the corpus"):
            verify_semantics(evidence)

    def test_an_engine_capture_of_the_wrong_families_is_refused(self):
        evidence = capture(CORPUS, ROWS)
        del evidence.engine["jsonpath"]
        with self.assertRaisesRegex(ValueError, "different families|unexpected families"):
            verify_semantics(evidence)

    def test_a_golden_error_without_its_position_is_not_a_comparable_row(self):
        corpus = {"regex": [{"id": "broken", "pattern": "(", "text": ""}], "jsonpath": CORPUS["jsonpath"]}
        rows = {
            "regex": {"broken": {"status": "invalid", "message": "missing )"}},
            "jsonpath": ROWS["jsonpath"],
        }
        with self.assertRaisesRegex(ValueError, "has no message and position"):
            verify_semantics(capture(corpus, rows))

    def test_a_duplicate_corpus_id_cannot_stand_for_two_cases(self):
        corpus = {"regex": CORPUS["regex"] * 2, "jsonpath": CORPUS["jsonpath"]}
        with self.assertRaisesRegex(ValueError, "duplicate corpus identifiers"):
            verify_semantics(capture(corpus, ROWS))

    def test_an_empty_family_is_refused_instead_of_being_skipped(self):
        with self.assertRaisesRegex(ValueError, "expected a nonempty corpus list"):
            verify_semantics(capture({"regex": CORPUS["regex"], "jsonpath": []}, ROWS))


class WireTests(unittest.TestCase):
    """Per-case rows must be the actual exchanges, not a restatement of intent."""

    def test_a_row_that_substitutes_a_reply_for_the_actual_one_is_refused(self):
        wire = {"request": CALL, "response": None}
        row = {"request": clone(CALL), "response": clone(REPLY)}
        with self.assertRaisesRegex(ValueError, "differs from the actual wire exchange"):
            correlate(row, wire)

    def test_a_row_that_edits_the_actual_reply_is_refused(self):
        actual = clone(REPLY)
        row = {"request": clone(CALL), "response": clone(actual)}
        row["response"]["result"]["isError"] = True
        with self.assertRaisesRegex(ValueError, "differs from the actual wire exchange"):
            correlate(row, {"request": clone(CALL), "response": actual})

    def test_a_row_that_names_another_request_is_refused(self):
        other = clone(CALL)
        other["params"]["name"] = "search_output"
        with self.assertRaisesRegex(ValueError, "differs from the actual wire exchange"):
            correlate({"request": other, "response": clone(REPLY)}, {"request": CALL, "response": REPLY})

    def test_an_identical_row_is_bound_to_its_exchange(self):
        correlate({"request": clone(CALL), "response": clone(REPLY)}, {"request": CALL, "response": REPLY})

    def test_request_ids_reused_after_a_reconnect_stay_separate_transactions(self):
        frames = [
            frame("sent", CALL),
            frame("received", REPLY),
            frame("sent", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            frame("sent", CALL),
            frame("received", REPLY),
        ]
        found = transactions(frames)
        self.assertEqual(len(found), 2)
        self.assertEqual([row["response"] for row in found], [REPLY, REPLY])

    def test_an_unanswered_call_keeps_its_absence_instead_of_gaining_a_reply(self):
        (exchange,) = transactions([frame("sent", CALL)])
        self.assertIsNone(exchange["response"])

    def test_a_float_reply_id_is_not_the_reply_the_client_accepted(self):
        """7.0 equals 7 in Python, but Peer.response requires an exact int id."""
        float_reply = {**clone(REPLY), "id": 7.0}
        with self.assertRaisesRegex(ValueError, "tool reply id is not an integer"):
            transactions([frame("sent", CALL), frame("received", float_reply)])

    def test_a_string_reply_id_is_refused_even_when_it_renders_the_request_id(self):
        string_reply = {**clone(REPLY), "id": "7"}
        with self.assertRaisesRegex(ValueError, "tool reply id is not an integer"):
            transactions([frame("sent", CALL), frame("received", string_reply)])

    def test_an_int_reply_id_still_binds_to_its_request(self):
        (exchange,) = transactions([frame("sent", CALL), frame("received", REPLY)])
        self.assertEqual(exchange["response"], REPLY)

    def test_an_initialize_after_the_first_console_call_cannot_certify_that_call(self):
        opening = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        with self.assertRaisesRegex(ValueError, "precedes initialize"):
            transactions([frame("sent", CALL), frame("received", REPLY), frame("sent", opening)], single_session=True)

    def test_a_console_call_needs_a_successful_initialize_reply(self):
        """The live client holds an ``initialize`` result before any call is sent."""
        opening = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        frames = [
            frame("sent", opening),
            frame("sent", {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
            frame("sent", CALL),
            frame("received", REPLY),
        ]
        with self.assertRaisesRegex(ValueError, "completed initialize handshake"):
            transactions(frames, single_session=True)

    def test_a_console_call_needs_the_initialized_notification(self):
        opening = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        frames = [
            frame("sent", opening),
            frame("received", {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25"}}),
            frame("sent", CALL),
            frame("received", REPLY),
        ]
        with self.assertRaisesRegex(ValueError, "completed initialize handshake"):
            transactions(frames, single_session=True)

    def test_an_initialize_error_reply_does_not_open_the_session(self):
        opening = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        frames = [
            frame("sent", opening),
            frame("received", {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "failed"}}),
            frame("sent", {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
            frame("sent", CALL),
            frame("received", REPLY),
        ]
        with self.assertRaisesRegex(ValueError, "completed initialize handshake"):
            transactions(frames, single_session=True)

    def test_initialized_notification_cannot_precede_the_initialize_response(self):
        frames = [
            frame("sent", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            frame("sent", {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
            frame("received", {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25"}}),
            frame("sent", CALL),
            frame("received", REPLY),
        ]
        with self.assertRaisesRegex(ValueError, "completed initialize handshake"):
            transactions(frames, single_session=True)

    def test_the_completed_handshake_admits_the_console_call(self):
        opening = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        frames = [
            frame("sent", opening),
            frame("received", {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25"}}),
            frame("sent", {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
            frame("sent", CALL),
            frame("received", REPLY),
        ]
        (exchange,) = transactions(frames, single_session=True)
        self.assertEqual(exchange["response"], REPLY)

    def test_a_replaced_route_still_reopens_without_the_handshake_gate(self):
        """Only the single-session console journey is gated; replaced routes may reopen."""
        frames = [
            frame("sent", CALL),
            frame("sent", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            frame("sent", CALL),
            frame("received", REPLY),
        ]
        found = transactions(frames)
        self.assertEqual([row["response"] for row in found], [None, REPLY])

    def test_a_future_reply_id_stops_the_replay_like_the_live_client(self):
        """``Peer.response`` refuses an id above the waiting one instead of skipping it."""
        future = {**clone(REPLY), "id": 8}
        with self.assertRaisesRegex(ValueError, "unexpected response to 7"):
            transactions([frame("sent", CALL), frame("received", future), frame("received", REPLY)])

    def test_a_lower_reply_id_is_a_drained_late_reply_and_still_allows_the_answer(self):
        """A smaller id is the late reply the live client drains and keeps."""
        late = {**clone(REPLY), "id": 5}
        (exchange,) = transactions(
            [frame("sent", CALL), frame("received", late), frame("received", REPLY)]
        )
        self.assertEqual(exchange["response"], REPLY)

    def test_late_replies_are_bounded_by_the_live_client_budget(self):
        """Eight drained replies are accepted; the ninth stops the request, as live."""
        drained = [{"jsonrpc": "2.0", "id": 1, "result": {"early": n}} for n in range(1, 9)]
        frames = [frame("sent", CALL), *(frame("received", reply) for reply in drained),
                  frame("received", REPLY)]
        (exchange,) = transactions(frames)
        self.assertEqual(exchange["response"], REPLY)
        with self.assertRaisesRegex(ValueError, "too many unanswered replies before response to 7"):
            transactions([
                *frames[:-1],
                frame("received", {"jsonrpc": "2.0", "id": 2, "result": {}}),
                frame("received", REPLY),
            ])

    def test_the_late_reply_budget_counts_the_whole_session_not_one_wait(self):
        """The live peer never empties ``late_replies``, so two waits share one budget."""
        drained = [{"jsonrpc": "2.0", "id": 1, "result": {"early": n}} for n in range(1, 5)]
        first = {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                 "params": {"name": "search_source", "arguments": {}}}
        frames = [
            frame("sent", first),
            *(frame("received", reply) for reply in drained),
            frame("received", {"jsonrpc": "2.0", "id": 6, "result": {}}),
            frame("sent", CALL),
            *(frame("received", {"jsonrpc": "2.0", "id": 2, "result": {}}) for _ in range(5)),
            frame("received", REPLY),
        ]
        with self.assertRaisesRegex(ValueError, "too many unanswered replies before response to 7"):
            transactions(frames)

    def test_a_replacement_peer_starts_with_an_empty_late_reply_budget(self):
        """A new process has its own empty ``late_replies``; the old session's are gone."""
        opening = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        drained = [{"jsonrpc": "2.0", "id": 1, "result": {}} for _ in range(8)]
        frames = [
            frame("sent", CALL),
            *(frame("received", reply) for reply in drained),
            frame("sent", opening),
            frame("sent", CALL),
            *(frame("received", {"jsonrpc": "2.0", "id": 2, "result": {}}) for _ in range(8)),
            frame("received", REPLY),
        ]
        found = transactions(frames)
        self.assertEqual([row["response"] for row in found], [None, REPLY])

    def test_a_reply_buffered_between_calls_is_counted_when_the_next_wait_reads_it(self):
        """The live peer reads a stray line only inside a wait, and counts it then."""
        drained = [{"jsonrpc": "2.0", "id": 1, "result": {}} for _ in range(8)]
        frames = [
            frame("sent", CALL),
            frame("received", REPLY),
            *(frame("received", reply) for reply in drained),
            frame("sent", {**CALL, "id": 8}),
            frame("received", {"jsonrpc": "2.0", "id": 2, "result": {}}),
            frame("received", {**REPLY, "id": 8}),
        ]
        with self.assertRaisesRegex(ValueError, "too many unanswered replies before response to 8"):
            transactions(frames)

    def test_the_buffered_replies_alone_stay_within_the_budget(self):
        """Eight lines held between calls are the eight the live peer would drain."""
        drained = [{"jsonrpc": "2.0", "id": 1, "result": {}} for _ in range(8)]
        frames = [
            frame("sent", CALL),
            frame("received", REPLY),
            *(frame("received", reply) for reply in drained),
            frame("sent", {**CALL, "id": 8}),
            frame("received", {**REPLY, "id": 8}),
        ]
        found = transactions(frames)
        self.assertEqual([row["response"] for row in found], [REPLY, {**REPLY, "id": 8}])

    def test_the_replay_budget_is_the_live_client_budget(self):
        """Drive the real ``Peer.response`` and the replay over the same replies."""
        for count in range(0, MAX_LATE_REPLIES + 2):
            late = [{"jsonrpc": "2.0", "id": 1, "result": {"early": n}} for n in range(count)]
            frames = [frame("sent", CALL), *(frame("received", m) for m in late),
                      frame("received", REPLY)]
            scripted = _ScriptedPeer([*late, REPLY])
            live, live_error = None, None
            try:
                live = asyncio.run(scripted.response(7))
            except ValueError as error:
                live_error = str(error)
            self.assertEqual(live, None if live_error else REPLY, f"{count} late replies")
            if live_error is None:
                (exchange,) = transactions(frames)
                self.assertEqual(exchange["response"], REPLY, f"{count} late replies")
            else:
                with self.assertRaisesRegex(ValueError, re.escape(live_error)):
                    transactions(frames)

    def test_the_replay_budget_does_not_reset_between_calls_like_the_live_peer(self):
        """``Peer.late_replies`` lives as long as the peer, so two waits share it."""
        drained = [{"jsonrpc": "2.0", "id": 1, "result": {}} for _ in range(MAX_LATE_REPLIES)]
        second = {**CALL, "id": 8}
        frames = [
            frame("sent", CALL),
            *(frame("received", reply) for reply in drained),
            frame("received", REPLY),
            frame("sent", second),
            frame("received", {"jsonrpc": "2.0", "id": 2, "result": {}}),
            frame("received", {**REPLY, "id": 8}),
        ]
        scripted = _ScriptedPeer([*drained, REPLY, {"jsonrpc": "2.0", "id": 2, "result": {}},
                                  {**REPLY, "id": 8}])
        self.assertEqual(asyncio.run(scripted.response(7)), REPLY)
        with self.assertRaisesRegex(ValueError, "too many unanswered replies before response to 8"):
            asyncio.run(scripted.response(8))
        with self.assertRaisesRegex(ValueError, "too many unanswered replies before response to 8"):
            transactions(frames)

    def test_a_console_journey_that_reopens_a_session_is_refused(self):
        """The live journey is one session; only the replaced routes may reinitialize."""
        opening = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        initialized = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        frames = [
            frame("sent", opening),
            frame("received", {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25"}}),
            frame("sent", initialized),
            frame("sent", CALL),
            frame("received", REPLY),
            frame("sent", {**opening, "id": 2}),
            frame("sent", CALL),
            frame("received", REPLY),
        ]
        with self.assertRaisesRegex(ValueError, "console journey block spans more than one session"):
            transactions(frames, single_session=True)

    def test_a_replaced_route_may_reopen_its_peer(self):
        frames = [
            frame("sent", CALL),
            frame("sent", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            frame("sent", CALL),
            frame("received", REPLY),
        ]
        found = transactions(frames)
        self.assertEqual([row["response"] for row in found], [None, REPLY])

    def test_the_search_glob_is_compared_as_sent_not_by_its_basename(self):
        """plain.cs and alternate/plain.cs are different search arguments."""
        sent = {"pattern": "token", "file_glob": "alternate/plain.cs", "max_results": 8}
        pinned = pin_paths(sent)
        self.assertEqual(pinned["file_glob"], "alternate/plain.cs")
        self.assertNotEqual(pinned["file_glob"], "plain.cs")

    def test_a_stdout_line_that_is_not_protocol_stops_the_replay(self):
        with self.assertRaises(ValueError):
            transactions([{"direction": "received", "text": "Traceback (most recent call last):"}])

    def test_a_side_that_repeats_a_case_cannot_be_read_as_two_observations(self):
        row = {"side": "reference", "route": "search_source", "case": "plain", "request": {}, "response": {}}
        with self.assertRaisesRegex(ValueError, "missing or duplicate raw case"):
            grouped_side([row, clone(row)], "reference")

    def test_a_missing_route_frame_block_is_refused(self):
        row = {"side": "reference", "route": "search_source", "case": "plain", "request": {}, "response": {}}
        with self.assertRaisesRegex(ValueError, "missing route frame block"):
            grouped_side([row], "reference")

    def test_a_row_that_belongs_to_the_other_peer_is_refused(self):
        row = {"side": "candidate", "route": "search_source", "case": "plain", "request": {}, "response": {}}
        with self.assertRaisesRegex(ValueError, "wrong peer in wire file"):
            grouped_side([row], "reference")


class LateReplyTests(unittest.TestCase):
    """A reply drained after its wait expired is not the answer, however it reads on the wire.

    The raw frames cannot settle this: an answer and a drained late reply are both a
    ``sent`` call followed by a ``received`` line. The session record is the witness.
    """

    CASES = [{"id": "plain"}]

    def build(self, late_ids, response_for_row=None):
        """One route over both sides, with the given ids recorded as drained late."""
        frames = {
            "search_source": [{"request": CALL, "response": REPLY, "frames": []}],
            "run_runtime_smoke/file.json": [],
            JOURNEY_ID: [],
        }
        row = {"side": "reference", "route": "search_source", "case": "plain",
               "request": clone(CALL), "response": response_for_row}
        sides = {}
        for side in SIDES:
            sides[side] = ({"plain": clone(row)}, [], frames)
        cleanup = {"schema": SCHEMA, "sides": {}}
        for side in SIDES:
            cleanup["sides"][f"{side}/source"] = {
                "lateReplies": [{**clone(REPLY), "id": reply_id} for reply_id in late_ids]
            }
        return measured(cleanup=cleanup), sides

    def test_a_case_that_records_the_drained_reply_as_its_answer_is_refused(self):
        evidence, sides = self.build([CALL["id"]], response_for_row=clone(REPLY))
        with self.assertRaisesRegex(ValueError, "drained after its wait expired"):
            reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_a_case_that_records_no_answer_is_accepted_even_when_the_reply_arrived_late(self):
        evidence, sides = self.build([CALL["id"]], response_for_row=None)
        timed = reconcile_late_replies(evidence, "search_source", sides, self.CASES)
        for side in SIDES:
            self.assertIsNone(timed[side][0]["response"])
            self.assertEqual(sides[side][2]["search_source"][0]["response"], REPLY)

    def test_a_session_witness_cannot_substitute_other_bytes_for_a_late_reply(self):
        evidence, sides = self.build([CALL["id"]], response_for_row=None)
        evidence.cleanup["sides"]["candidate/source"]["lateReplies"][0]["result"] = {"different": True}
        with self.assertRaisesRegex(ValueError, "late reply differs from the wire"):
            reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_a_case_whose_reply_was_in_time_is_accepted(self):
        evidence, sides = self.build([], response_for_row=clone(REPLY))
        reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_a_late_reply_answering_no_call_of_this_route_is_refused(self):
        evidence, sides = self.build([999], response_for_row=clone(REPLY))
        with self.assertRaisesRegex(ValueError, "answers no call this route made"):
            reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_the_same_late_reply_recorded_twice_is_refused(self):
        evidence, sides = self.build([CALL["id"], CALL["id"]], response_for_row=None)
        with self.assertRaisesRegex(ValueError, "recorded twice"):
            reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_a_late_reply_without_an_integer_id_is_refused(self):
        evidence, sides = self.build(["7"], response_for_row=None)
        with self.assertRaisesRegex(ValueError, "no integer request id"):
            reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_a_side_that_does_not_record_its_late_replies_is_refused(self):
        evidence, sides = self.build([], response_for_row=clone(REPLY))
        del evidence.cleanup["sides"]["reference/source"]["lateReplies"]
        with self.assertRaisesRegex(ValueError, "does not record the replies it drained late"):
            reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_late_replies_that_are_not_a_list_are_refused(self):
        evidence, sides = self.build([], response_for_row=clone(REPLY))
        evidence.cleanup["sides"]["reference/source"]["lateReplies"] = None
        with self.assertRaisesRegex(ValueError, "not recorded as a list"):
            reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_an_older_run_cannot_certify_the_new_timing_witness(self):
        evidence, sides = self.build([], response_for_row=clone(REPLY))
        evidence.cleanup["schema"] = "netcoredbg.native_expression_consumer.v1"
        for side in SIDES:
            del evidence.cleanup["sides"][f"{side}/source"]["lateReplies"]
        with self.assertRaisesRegex(ValueError, "missing current cleanup schema"):
            reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_a_run_declaring_the_current_schema_must_record_the_witness(self):
        evidence, sides = self.build([], response_for_row=clone(REPLY))
        self.assertEqual(evidence.cleanup["schema"], SCHEMA)
        del evidence.cleanup["sides"]["candidate/source"]["lateReplies"]
        with self.assertRaisesRegex(ValueError, "does not record the replies it drained late"):
            reconcile_late_replies(evidence, "search_source", sides, self.CASES)

    def test_a_side_that_reuses_a_request_id_across_sessions_is_refused(self):
        # Retained archives do this: reference run_runtime_smoke/file.json sends 15
        # calls over two sessions with only 13 distinct ids, restarting at 3 and 4.
        # The id then names two calls, so a late reply cannot be attributed to one.
        evidence, sides = self.build([], response_for_row=clone(REPLY))
        second = {"request": clone(CALL), "response": clone(REPLY), "frames": []}
        sides["reference"][2]["search_source"].append(second)
        with self.assertRaisesRegex(ValueError, "reused across sessions"):
            reconcile_late_replies(evidence, "search_source", sides, [{"id": "plain"}, {"id": "again"}])

    def test_a_forged_row_in_a_second_session_cannot_borrow_the_first_sessions_late_reply(self):
        # The exact case the peer raised: session 1's reply id 2 is late; session 2
        # reuses id 2 and claims its own answer. With ids unique this shape is refused
        # before any row is read, so the forgery cannot be confirmed by the wrong reply.
        evidence, sides = self.build([CALL["id"]], response_for_row=None)
        forged = {"request": clone(CALL), "response": clone(REPLY), "frames": []}
        sides["reference"][2]["search_source"].append(forged)
        sides["reference"][0]["plain"]["response"] = None
        sides["reference"][0]["again"] = {"request": clone(CALL), "response": clone(REPLY)}
        with self.assertRaisesRegex(ValueError, "reused across sessions"):
            reconcile_late_replies(evidence, "search_source", sides, [{"id": "plain"}, {"id": "again"}])


class CleanupTests(unittest.TestCase):
    """AC-008-2 claims owned cleanup; a survivor or a borrowed peer must stop it."""

    def check(self, report, jsonpath=None, source=None):
        return verify_cleanup(
            measured(cleanup=report, provenance={"files": {"debugger": DEBUGGER}, "platform": "windows-x64", "consumerPid": 10}),
            {
                "source": source if source is not None else {"reference": [], "candidate": []},
                "jsonpath": jsonpath if jsonpath is not None else {"reference": [], "candidate": []},
            },
        )

    def test_complete_cleanup_is_read_from_the_observed_processes(self):
        result = self.check(cleanup_evidence())
        self.assertEqual(result["candidate"]["remaining"], 0)

    def test_a_surviving_process_on_a_peer_is_refused(self):
        report = cleanup_evidence()
        report["sides"]["reference/output"]["remaining"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report)

    def test_a_survivor_the_archive_does_not_admit_at_all_is_refused(self):
        report = cleanup_evidence()
        report["remainingObservedProcesses"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report)

    def test_a_clean_sample_cannot_hide_an_unseen_kernel_job_member(self):
        report = cleanup_evidence()
        report["kernelFamily"]["activeProcesses"] = 2
        with self.assertRaisesRegex(ValueError, "kernel family"):
            self.check(report)

    def test_linux_requires_the_kernel_to_report_no_children(self):
        from .native_expression_family import family_empty
        row = {"kind": "child-subreaper", "observerPid": 10, "waitStatus": "child-live"}
        self.assertFalse(family_empty("linux-x64", row))
        row["waitStatus"] = "ECHILD"
        self.assertTrue(family_empty("linux-x64", row))
        self.assertFalse(family_empty("windows-x64", row))

    def test_another_observers_empty_job_is_not_our_evidence(self):
        report = cleanup_evidence()
        report["kernelFamily"]["observerPid"] += 1
        with self.assertRaisesRegex(ValueError, "kernel family"):
            self.check(report)

    def test_a_peer_that_had_to_be_killed_is_not_an_owned_shutdown(self):
        report = cleanup_evidence()
        report["sides"]["candidate/source"]["forced_terminations"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report)

    def test_a_restart_that_left_a_server_behind_is_refused(self):
        report = cleanup_evidence()
        restart = {"case": "surrogate-key", "cleanup": clean_row(["server"], [process("server", 16, HOST)])}
        restart["cleanup"]["remaining"] = 1
        report["sides"]["reference/jsonpath"]["restarts"] = [restart]
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report, jsonpath={"reference": ["surrogate-key"], "candidate": []})

    def test_an_interrupted_session_without_its_restart_record_is_unproven_cleanup(self):
        """Dropping the restart record must not turn an abandoned session into a clean one."""
        report = cleanup_evidence()
        report["sides"]["reference/jsonpath"]["restarts"] = []
        with self.assertRaisesRegex(ValueError, "do not match the interrupted calls"):
            self.check(report, jsonpath={"reference": ["surrogate-key"], "candidate": []})

    def test_a_restart_record_without_an_interrupted_call_describes_nothing(self):
        report = cleanup_evidence()
        report["sides"]["reference/jsonpath"]["restarts"] = [
            {"case": "surrogate-key", "cleanup": clean_row(["server"], [process("server", 16, HOST)])}
        ]
        with self.assertRaisesRegex(ValueError, "do not match the interrupted calls"):
            self.check(report)

    def test_a_source_session_that_lost_its_reply_needs_its_own_restart_record(self):
        with self.assertRaisesRegex(ValueError, "source: restarted sessions"):
            self.check(cleanup_evidence(), source={"reference": ["plain"], "candidate": []})

    def test_a_source_restart_record_matches_the_case_that_lost_its_reply(self):
        """The record is keyed by corpus case id, so a matching pair is accepted."""
        report = cleanup_evidence()
        report["sides"]["reference/source"]["restarts"] = [
            {"case": "plain", "cleanup": clean_row(["server"], [process("server", 17, HOST)])}
        ]
        result = self.check(report, source={"reference": ["plain"], "candidate": []})
        self.assertEqual(result["reference"]["remaining"], 0)

    def test_a_source_restart_record_for_another_case_is_refused(self):
        report = cleanup_evidence()
        report["sides"]["reference/source"]["restarts"] = [
            {"case": "dotted", "cleanup": clean_row(["server"], [process("server", 18, HOST)])}
        ]
        with self.assertRaisesRegex(ValueError, "source: restarted sessions"):
            self.check(report, source={"reference": ["plain"], "candidate": []})

    def test_an_interrupted_source_call_is_reduced_to_the_restart_record_key(self):
        """The wire says `plain.cs`; the restart record is keyed `plain`."""
        sent = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "search_source",
                           "arguments": {"pattern": "x", "file_glob": "plain.cs", "max_results": 8}}}
        (exchange,) = transactions([frame("sent", sent)])
        self.assertEqual(interrupted_cases([exchange]), ["plain"])

    def test_a_replied_case_is_not_required_to_carry_a_restart(self):
        result = self.check(cleanup_evidence())
        self.assertEqual(result["reference"]["restarts"], [])

    def test_a_native_session_that_launched_python_is_not_the_native_peer(self):
        with self.assertRaisesRegex(ValueError, "native session launched Python"):
            self.check(cleanup_evidence(candidate_executable="C:/Python312/python.exe"))

    def test_a_journey_that_never_observed_the_stock_adapter_proves_nothing(self):
        report = cleanup_evidence()
        for row in report["sides"]["reference/output"]["observed"]:
            if row["role"] == "debugger":
                row["executable"] = "C:/scratch/other/netcoredbg.exe"
        with self.assertRaisesRegex(ValueError, "stock adapter not observed"):
            self.check(report)

    def test_a_scratch_that_was_not_removed_is_refused(self):
        report = cleanup_evidence()
        report["scratchRemoved"] = False
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report)

    def test_a_passive_scan_that_did_not_run_leaves_the_run_unconfirmed(self):
        """Scanning is passive: it never signals, and not running it proves nothing."""
        report = cleanup_evidence()
        report["sides"]["candidate/output"]["lookalike_scan"]["performed"] = False
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report)

    def test_an_unowned_lookalike_makes_the_run_unconfirmed_not_cleaned(self):
        """A suspect is passive evidence: it is refused, never treated as our cleanup."""
        report = cleanup_evidence()
        suspect = {"pid": 9001, "create_time": 1700000123.5, "role": "debuggee", "signal_sent": False}
        report["sides"]["candidate/output"]["lookalike_scan"]["suspects"] = [suspect]
        report["sides"]["candidate/output"]["unowned_suspects"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report)

    def test_an_unowned_suspect_alone_refuses_the_run_while_nothing_is_forced(self):
        """The two zero-claims are independent: the suspect, not a kill, is what refuses."""
        report = cleanup_evidence()
        suspect = {"pid": 9002, "create_time": 1700000124.5, "role": "debugger", "signal_sent": False}
        report["sides"]["candidate/source"]["lookalike_scan"]["suspects"] = [suspect]
        report["sides"]["candidate/source"]["unowned_suspects"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report)
        # Same report with the suspect withdrawn passes, and no termination was ever
        # recorded: the refusal came from the unowned process, not from a kill.
        report["sides"]["candidate/source"]["lookalike_scan"]["suspects"] = []
        report["sides"]["candidate/source"]["unowned_suspects"] = 0
        self.assertEqual(report["sides"]["candidate/source"]["forced_terminations"], 0)
        self.assertEqual(self.check(report)["candidate"]["remaining"], 0)

    def test_a_suspect_count_that_contradicts_the_scan_is_refused(self):
        report = cleanup_evidence()
        report["sides"]["candidate/output"]["lookalike_scan"]["suspects"] = [
            {"pid": 9003, "create_time": 1700000125.5, "role": "debuggee", "signal_sent": False}
        ]
        report["sides"]["candidate/output"]["unowned_suspects"] = 0
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report)

    def test_a_cleanup_that_accounted_no_descendants_before_exit_is_unproven(self):
        report = cleanup_evidence()
        report["sides"]["candidate/output"]["captured_before_exit"] = 0
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            self.check(report)


class ExpiryTests(unittest.TestCase):
    """A bounded search must be read from what the peer said, not from the absence of rows."""

    def test_an_expired_deadline_is_recognised_in_either_peer_wording(self):
        for detail in (
            "search_source exceeded 0.00s timeout",
            "search_source exceeded its cooperative timeout",
        ):
            with self.subTest(detail=detail):
                found = expired_budget({"error": detail})
                self.assertEqual(found["classification"], "deadline_exceeded")
                self.assertTrue(found["expired"])
                self.assertFalse(found["partial_results"])

    def test_the_zero_budget_refusal_is_not_an_expired_deadline(self):
        found = expired_budget({"error": "timeout_seconds must be positive"})
        self.assertEqual(found["classification"], "invalid_argument")
        self.assertFalse(found["expired"])

    def test_a_plain_no_match_does_not_prove_the_route_bounded_itself(self):
        found = expired_budget({"results": [], "count": 0})
        self.assertEqual(found["classification"], "no_match")
        self.assertFalse(found["expired"])

    def test_a_bare_unrelated_error_is_not_counted_as_a_timeout(self):
        found = expired_budget({"error": "project root is not configured"})
        self.assertEqual(found["classification"], "refused")
        self.assertFalse(found["expired"])

    def test_rows_returned_with_a_timeout_are_visible_as_partial_results(self):
        found = expired_budget({"error": "search_source exceeded 0.00s timeout",
                                "results": [{"file": "a.cs", "line": 1, "context": "x"}], "count": 1})
        self.assertTrue(found["expired"])
        self.assertTrue(found["partial_results"])

    def test_an_expired_deadline_is_required_by_the_journey_gate(self):
        require_bounded_search({"error": "search_source exceeded its cooperative timeout"})

    def test_the_journey_gate_refuses_a_route_that_answered_no_match(self):
        """A route that ignores the budget answers no_match; that is not a bounded route."""
        with self.assertRaisesRegex(ValueError, "was not reported as an expired deadline"):
            require_bounded_search({"results": [], "count": 0})

    def test_the_journey_gate_refuses_the_zero_budget_refusal_as_evidence(self):
        with self.assertRaisesRegex(ValueError, "invalid_argument"):
            require_bounded_search({"error": "timeout_seconds must be positive"})

    def test_the_journey_gate_refuses_an_unrelated_error(self):
        with self.assertRaisesRegex(ValueError, "refused"):
            require_bounded_search({"error": "search backend unavailable"})

    def test_the_journey_gate_refuses_a_timeout_that_returned_rows(self):
        with self.assertRaisesRegex(ValueError, "returned partial results"):
            require_bounded_search({"error": "search_source exceeded 0.00s timeout",
                                    "results": [{"file": "a.cs", "line": 1, "context": "x"}], "count": 1})


class PackageTests(unittest.TestCase):
    """The measured package must be the bytes the archive holds."""

    def test_the_stream_digest_matches_the_bytes_it_hashed(self):
        """The chunked helper replaces hashlib.file_digest, which needs Python 3.11."""
        payload = b"host" * 700_000
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "host.bin"
            path.write_bytes(payload)
            with path.open("rb") as stream:
                self.assertEqual(stream_digest(stream), hashlib.sha256(payload).hexdigest())
            self.assertEqual(sha256(path), hashlib.sha256(payload).hexdigest())

    def test_a_zip_yields_the_digest_of_each_member_it_carries(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "candidate.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("NetCoreDbg.Mcp.Stateless.exe", b"host")
                archive.writestr("NetCoreDbg.Mcp.CodeSearch.Core.dll", b"engine")
                archive.writestr("coreclr.dll", b"clr")
            members = package_members(path)
        self.assertEqual(members["NetCoreDbg.Mcp.Stateless.exe"], hashlib.sha256(b"host").hexdigest())
        self.assertEqual(members["NetCoreDbg.Mcp.CodeSearch.Core.dll"], hashlib.sha256(b"engine").hexdigest())
        self.assertEqual(len(members), 3)

    def test_a_tarball_yields_the_same_member_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            staged = Path(folder) / "staged"
            staged.mkdir()
            (staged / "NetCoreDbg.Mcp.Stateless").write_bytes(b"host")
            path = Path(folder) / "candidate.tar.gz"
            with tarfile.open(path, "w:gz") as archive:
                archive.add(staged / "NetCoreDbg.Mcp.Stateless", arcname="NetCoreDbg.Mcp.Stateless")
            members = package_members(path)
        self.assertEqual(members["NetCoreDbg.Mcp.Stateless"], hashlib.sha256(b"host").hexdigest())

    def test_two_members_with_one_product_name_cannot_be_told_apart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "candidate.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("NetCoreDbg.Mcp.Stateless.exe", b"first")
                archive.writestr("NetCoreDbg.Mcp.Stateless.exe", b"second")
            with self.assertRaisesRegex(ValueError, "duplicate product member"):
                package_members(path)

    def test_a_package_of_an_unrecognised_form_is_not_read_as_the_candidate(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "candidate.7z"
            path.write_bytes(b"not an archive this receipt accepts")
            with self.assertRaises((ValueError, tarfile.TarError)):
                package_members(path)


class ArchivedRunTests(unittest.TestCase):
    """The recorded red run stays red: its own archive cannot be replayed into a receipt."""

    def test_the_recorded_red_archive_cannot_be_replayed_into_a_receipt(self):
        if not (RED / "consumer/cases.json").is_file():
            self.skipTest(f"the recorded red run is not retained at {RED}")
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / "candidate.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("NetCoreDbg.Mcp.Stateless.exe", b"host")
            arguments = [
                "receipt",
                "--evidence",
                str(RED),
                "--package",
                str(package),
                "--platform",
                "windows-x64",
                "--source-sha",
                "fbabef68d65b72843af7ce95b641b477d5882da6",
                "--runner-image",
                "20261123.321.1",
                "--run-id",
                "47007371055",
                "--attempt",
                "1",
                "--job-id",
                "1",
                "--archive-sha256",
                "e" * 64,
            ]
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                status = main(arguments)
        self.assertEqual(status, 1)
        self.assertNotIn("NATIVE_REPLACEMENT_EVIDENCE", output.getvalue())
        # This retained archive predates the corpus and engine captures, so it is refused
        # for that missing member. Naming the reason keeps the test honest: any
        # EVIDENCE_REJECTED would also be produced with every later check disabled.
        self.assertIn(
            "EVIDENCE_REJECTED: missing archived evidence member: corpus.json",
            output.getvalue(),
        )

    def test_the_recorded_red_rows_are_not_a_passing_capture(self):
        summary_path = RED / "consumer/cases.json"
        if not summary_path.is_file():
            self.skipTest(f"the recorded red run is not retained at {RED}")
        summary = json.loads(summary_path.read_text(encoding="utf-8"))["summary"]
        self.assertGreater(summary.get("DIVERGENT", 0) + summary.get("PARTIAL", 0), 0)


if __name__ == "__main__":
    unittest.main()
