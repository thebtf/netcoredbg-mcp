"""Refusal controls for the archived NCD-008 receipt.

Every test changes one thing a reader of the receipt would act on - a captured engine
row, a per-case reply, a surviving process, a packaged byte - and requires that the
replay stops. None of them assembles a passing run: a fixture that already passes would
also pass with the defect still in place.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from .native_expression_receipt import (
    Measured,
    correlate,
    grouped_side,
    main,
    package_members,
    sha256_bytes,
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


def clean_row(roles, observed):
    return {
        "exit_code": 0,
        "stderr_closed": True,
        "forced_terminations": 0,
        "remaining": 0,
        "remaining_identities": [],
        "roles": roles,
        "observed": observed,
        "observed_total": len(observed),
    }


def cleanup_evidence(candidate_executable=HOST):
    sides = {}
    for side in ("reference", "candidate"):
        host = HOST if side == "reference" else candidate_executable
        sides[f"{side}/source"] = clean_row(["server"], [process("server", 11, host)])
        output = [
            process("server", 12, host),
            process("debugger", 13, ADAPTER),
            process("debuggee", 14, host),
        ]
        sides[f"{side}/output"] = clean_row(["server", "debugger", "debuggee"], output)
        sides[f"{side}/jsonpath"] = {
            "cleanup": clean_row(["server"], [process("server", 15, host)]),
            "restarts": [],
        }
    return {
        "schema": "netcoredbg.native_expression_consumer.v1",
        "scratch": "C:/scratch/journeys",
        "scratchRemoved": True,
        "scratchError": None,
        "remainingObservedProcesses": 0,
        "sides": sides,
    }


def frame(direction, message):
    return {"direction": direction, "text": json.dumps(message, sort_keys=True)}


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


class CleanupTests(unittest.TestCase):
    """AC-008-2 claims owned cleanup; a survivor or a borrowed peer must stop it."""

    def evidence(self, **overrides):
        return measured(cleanup=cleanup_evidence(**overrides), provenance={"files": {"debugger": DEBUGGER}})

    def test_complete_cleanup_is_read_from_the_observed_processes(self):
        result = verify_cleanup(self.evidence())
        self.assertEqual(result["candidate"]["remaining"], 0)

    def test_a_surviving_process_on_a_peer_is_refused(self):
        report = cleanup_evidence()
        report["sides"]["reference/output"]["remaining"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            verify_cleanup(measured(cleanup=report, provenance={"files": {"debugger": DEBUGGER}}))

    def test_a_survivor_the_archive_does_not_admit_at_all_is_refused(self):
        report = cleanup_evidence()
        report["remainingObservedProcesses"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            verify_cleanup(measured(cleanup=report, provenance={"files": {"debugger": DEBUGGER}}))

    def test_a_peer_that_had_to_be_killed_is_not_an_owned_shutdown(self):
        report = cleanup_evidence()
        report["sides"]["candidate/source"]["forced_terminations"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            verify_cleanup(measured(cleanup=report, provenance={"files": {"debugger": DEBUGGER}}))

    def test_a_restart_that_left_a_server_behind_is_refused(self):
        report = cleanup_evidence()
        restart = {"case": "surrogate-key", "cleanup": clean_row(["server"], [process("server", 16, HOST)])}
        restart["cleanup"]["remaining"] = 1
        report["sides"]["reference/jsonpath"]["restarts"] = [restart]
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            verify_cleanup(measured(cleanup=report, provenance={"files": {"debugger": DEBUGGER}}))

    def test_a_native_session_that_launched_python_is_not_the_native_peer(self):
        with self.assertRaisesRegex(ValueError, "native session launched Python"):
            verify_cleanup(self.evidence(candidate_executable="C:/Python312/python.exe"))

    def test_a_journey_that_never_observed_the_stock_adapter_proves_nothing(self):
        report = cleanup_evidence()
        for row in report["sides"]["reference/output"]["observed"]:
            if row["role"] == "debugger":
                row["executable"] = "C:/scratch/other/netcoredbg.exe"
        with self.assertRaisesRegex(ValueError, "stock adapter not observed"):
            verify_cleanup(measured(cleanup=report, provenance={"files": {"debugger": DEBUGGER}}))

    def test_a_scratch_that_was_not_removed_is_refused(self):
        report = cleanup_evidence()
        report["scratchRemoved"] = False
        with self.assertRaisesRegex(ValueError, "incomplete owned process cleanup"):
            verify_cleanup(measured(cleanup=report, provenance={"files": {"debugger": DEBUGGER}}))


class PackageTests(unittest.TestCase):
    """The measured package must be the bytes the archive holds."""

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
        self.assertIn("EVIDENCE_REJECTED", output.getvalue())
        self.assertNotIn("NATIVE_REPLACEMENT_EVIDENCE", output.getvalue())

    def test_the_recorded_red_rows_are_not_a_passing_capture(self):
        summary_path = RED / "consumer/cases.json"
        if not summary_path.is_file():
            self.skipTest(f"the recorded red run is not retained at {RED}")
        summary = json.loads(summary_path.read_text(encoding="utf-8"))["summary"]
        self.assertGreater(summary.get("DIVERGENT", 0) + summary.get("PARTIAL", 0), 0)


if __name__ == "__main__":
    unittest.main()
