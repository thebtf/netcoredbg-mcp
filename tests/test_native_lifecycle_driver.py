"""Data-only checks for the NCD-037 hosted launch diagnostic driver.

No build, no client and no peer process: the observer and the shared pair are replaced
by fakes that write the files the driver would see, so its packaging, its per-side
freshness rule and its no-receipt reporting are exercised on a developer workstation.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests import native_lifecycle_driver as driver

SHA = "a" * 40
STAMP = {
    "card": "NCD-037",
    "platform": "linux-x64",
    "sourceSha": SHA,
    "runnerImage": "ubuntu24:20261203.1",
    "runId": 77,
    "attempt": 2,
    "ownedChildren": 2,
}
HASHES = {
    "sourceSha": SHA,
    "package": "netcoredbg-mcp-native-linux-x64.zip",
    "packageSha256": "b" * 64,
    "hostSha256": "c" * 64,
    "wheelSha256": "d" * 64,
    "stockAdapterSha256": "e" * 64,
    "fixtureAssemblySha256": "f" * 64,
}


def passed(label: str) -> dict:
    return {
        "label": label,
        "peer": "native" if label == "candidate" else "python",
        "entry": f"/install/{label}",
        "entrySha256": "1" * 64,
        "install": "/install",
        "arguments": [],
        "command": ["python", "-m", driver.OBSERVER],
        "identity": HASHES,
        "outcome": {"passed": True, "exitCode": 0, "timedOut": False, "error": None},
        "evidence": {"observation.json": "2" * 64},
        "streams": {},
    }


def test_observation_only_summary_cannot_credit_unrequested_restarts():
    sides = {name: passed(name) for name in ("candidate", "reference")}
    for side in sides.values():
        side["restarts"] = {"launches": 1, "restarts": [], "complete": True}
    summary = driver.summarize(STAMP, {**HASHES, "journey": "observations"}, sides)
    assert summary["slice"].startswith("one owned lifetime")
    for name in sides:
        assert summary["sides"][name]["launches"] == 1
        assert summary["restart"]["covered"][name] == {
            "rebuild=false": False, "rebuild=true": False,
        }


def test_attach_memory_diagnostic_keeps_its_own_card_without_qualification():
    stamp = {**STAMP, "card": "NCD-044"}
    hashes = {**HASHES, "journey": "attach-metric"}
    sides = {name: passed(name) for name in ("candidate", "reference")}
    success = driver.summarize(stamp, hashes, sides)
    gap = driver.gap_summary(stamp, hashes, TimeoutError("hosted deadline"))
    assert success["complete"] is True and gap["complete"] is False
    for summary in (success, gap):
        assert summary["card"] == "NCD-044"
        assert summary["receipt"] is None
        assert summary["productStatus"] == "NOT_QUALIFIED"


def test_the_diagnostic_has_no_receipt_and_no_product_claim():
    summary = driver.summarize(
        STAMP, HASHES, {"candidate": passed("candidate"), "reference": passed("reference")}
    )
    assert summary["diagnostic"] is True
    assert summary["receipt"] is None
    assert summary["productStatus"] == "NOT_QUALIFIED"
    assert "PRODUCT_WORKS" not in json.dumps(summary)
    assert summary["complete"] is True
    assert set(summary["sides"]) == {"candidate", "reference"}


@pytest.mark.parametrize(
    "records",
    [
        {"candidate": passed("candidate")},
        {
            "candidate": passed("candidate"),
            "reference": {
                **passed("reference"),
                "outcome": {"passed": False, "exitCode": 1, "timedOut": False, "error": "x"},
            },
        },
    ],
)
def test_one_missing_or_failed_consumer_is_never_a_passing_outcome(records):
    summary = driver.summarize(STAMP, HASHES, records)
    assert summary["complete"] is False
    assert summary["receipt"] is None
    assert summary["productStatus"] == "NOT_QUALIFIED"


def test_a_run_that_stops_early_archives_the_gap_and_no_receipt():
    summary = driver.gap_summary(STAMP, HASHES, ValueError("the candidate build produced no host"))
    assert summary["complete"] is False
    assert summary["receipt"] is None
    assert summary["productStatus"] == "NOT_QUALIFIED"
    assert summary["gap"]["error"].startswith("ValueError: the candidate build produced no host")
    assert "PRODUCT_WORKS" not in json.dumps(summary)


def test_each_peer_gets_its_own_fresh_root_and_output(tmp_path):
    entries = {"candidate": tmp_path / "candidate", "reference": tmp_path / "reference"}
    planned = driver.plans(entries, tmp_path / "work")
    assert set(planned) == {"candidate", "reference"}
    roots = [plan["root"] for plan in planned.values()]
    outputs = [plan["output"] for plan in planned.values()]
    assert len(set(roots + outputs)) == 4
    for plan in planned.values():
        assert not plan["root"].exists() and not plan["output"].exists()
        assert plan["root"].parent == plan["output"].parent
    assert planned["candidate"]["peer"] == "native"
    assert planned["candidate"]["arguments"] == ["--legacy-compat"]
    assert planned["reference"]["peer"] == "python"
    assert planned["reference"]["arguments"] == []


def one_peer(tmp_path, entry: Path, label: str) -> dict:
    entries = {"candidate": tmp_path / "candidate", "reference": tmp_path / "reference"}
    entries[label] = entry
    return driver.plans(entries, tmp_path / "work")[label]


def test_the_native_peer_is_invoked_after_the_double_dash(tmp_path):
    plan = one_peer(tmp_path, tmp_path / "host", "candidate")
    argv = driver.observer_command(
        plan, "linux-x64", tmp_path / "netcoredbg", tmp_path / "a.dll", SHA
    )
    assert argv[1:3] == ["-m", driver.OBSERVER]
    assert argv[-2:] == ["--", "--legacy-compat"]
    assert argv[argv.index("--peer") + 1] == "native"
    assert argv[argv.index("--sha") + 1] == SHA


def test_the_python_peer_takes_no_native_host_flags(tmp_path):
    plan = one_peer(tmp_path, tmp_path / "netcoredbg-mcp", "reference")
    argv = driver.observer_command(
        plan, "windows-x64", tmp_path / "netcoredbg.exe", tmp_path / "a.dll", SHA
    )
    assert "--" not in argv
    assert "--legacy-compat" not in argv
    assert argv[argv.index("--peer") + 1] == "python"


def test_preserve_copies_every_file_and_hashes_it_where_it_lands(tmp_path):
    source = tmp_path / "output"
    (source / "nested").mkdir(parents=True)
    (source / "observation.json").write_text('{"a":1}\n', encoding="utf-8")
    (source / "nested" / "cleanup.json").write_text("{}\n", encoding="utf-8")
    kept = driver.preserve(source, tmp_path / "archive" / "raw" / "candidate")
    assert set(kept) == {"observation.json", "nested/cleanup.json"}
    for name, digest in kept.items():
        assert driver.pair.sha256(tmp_path / "archive" / "raw" / "candidate" / name) == digest


def test_a_side_that_fails_does_not_skip_the_other_side(monkeypatch, tmp_path):
    """Both peers are attempted; the failing one keeps its own record and gaps."""
    attempted = []

    def fake_side(label, plan, **kwargs):
        attempted.append(label)
        if label == "candidate":
            raise ValueError("the peer never started")
        return passed(label)

    monkeypatch.setattr(driver, "observe_side", fake_side)
    planned = driver.plans(
        {"candidate": tmp_path / "host", "reference": tmp_path / "server"}, tmp_path / "work"
    )
    records = driver.run_sides(
        planned,
        platform_key="linux-x64",
        adapter=tmp_path / "netcoredbg",
        program=tmp_path / "a.dll",
        source_sha=SHA,
        identity=HASHES,
        checkout=tmp_path,
        logs=tmp_path / "logs",
        archive=tmp_path / "archive",
    )
    assert attempted == ["candidate", "reference"]
    assert records["reference"]["outcome"]["passed"] is True
    failed = records["candidate"]
    assert failed["outcome"]["passed"] is False
    assert failed["outcome"]["error"].startswith("ValueError: the peer never started")
    assert failed["identity"] == HASHES
    assert failed["evidence"] == {}


def test_observe_side_refuses_a_directory_it_does_not_own(monkeypatch, tmp_path):
    plan = {
        "peer": "native",
        "arguments": ["--legacy-compat"],
        "entry": tmp_path / "host",
        "root": tmp_path / "root",
        "output": tmp_path / "output",
        "journey": "full",
    }
    plan["root"].mkdir()
    (plan["root"] / "prior").write_bytes(b"another run")
    called = []
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k: called.append(a))
    with pytest.raises(ValueError, match="already exists"):
        driver.observe_side(
            "candidate",
            plan,
            platform_key="linux-x64",
            adapter=tmp_path / "netcoredbg",
            program=tmp_path / "a.dll",
            source_sha=SHA,
            identity=HASHES,
            checkout=tmp_path,
            logs=tmp_path / "logs",
            archive=tmp_path / "archive",
        )
    assert called == []
    assert (plan["root"] / "prior").read_bytes() == b"another run"


def test_observe_side_keeps_the_evidence_of_a_failed_observer(monkeypatch, tmp_path):
    """A non-zero observer still leaves its recorded frames in the archive."""
    logs = tmp_path / "logs"
    logs.mkdir()
    plan = {
        "peer": "native",
        "arguments": ["--legacy-compat"],
        "entry": tmp_path / "host",
        "root": tmp_path / "root",
        "output": tmp_path / "output",
        "journey": "full",
    }

    def fake_run(argv, cwd, stdout, stderr, timeout, check):
        (plan["output"] / "frames.json").write_text("[]\n", encoding="utf-8")
        stderr.write(b"peer failed\n")
        return type("Done", (), {"returncode": 3})()

    monkeypatch.setattr(driver.subprocess, "run", fake_run)
    record = driver.observe_side(
        "candidate",
        plan,
        platform_key="linux-x64",
        adapter=tmp_path / "netcoredbg",
        program=tmp_path / "a.dll",
        source_sha=SHA,
        identity=HASHES,
        checkout=tmp_path,
        logs=logs,
        archive=tmp_path / "archive",
    )
    assert record["outcome"] == {
        "passed": False,
        "exitCode": 3,
        "timedOut": False,
        "error": "the observer exited with 3",
    }
    assert set(record["evidence"]) == {"frames.json"}
    assert record["streams"]["stderr"]["tail"] == "peer failed\n"
    preserved = tmp_path / "archive" / "raw" / "candidate" / "frames.json"
    assert preserved.read_text(encoding="utf-8") == "[]\n"


def test_a_timed_out_observer_is_recorded_as_a_failure(monkeypatch, tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    plan = {
        "peer": "python",
        "arguments": [],
        "entry": tmp_path / "server",
        "root": tmp_path / "root",
        "output": tmp_path / "output",
        "journey": "full",
    }

    def fake_run(*argv, **kwargs):
        raise driver.subprocess.TimeoutExpired(cmd="observer", timeout=driver.OBSERVER_TIMEOUT)

    monkeypatch.setattr(driver.subprocess, "run", fake_run)
    record = driver.observe_side(
        "reference",
        plan,
        platform_key="linux-x64",
        adapter=tmp_path / "netcoredbg",
        program=tmp_path / "a.dll",
        source_sha=SHA,
        identity=HASHES,
        checkout=tmp_path,
        logs=logs,
        archive=tmp_path / "archive",
    )
    assert record["outcome"]["timedOut"] is True
    assert record["outcome"]["exitCode"] is None
    assert record["outcome"]["passed"] is False


def test_the_owned_fixture_is_built_once_inside_the_run(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    fixture = checkout / "tests" / "fixtures" / "NativePauseApp"
    fixture.mkdir(parents=True)
    for name in driver.FIXTURE_SOURCES:
        (fixture / name).write_bytes(f"// {name}\n".encode())
    work = tmp_path / "scratch" / "fixture"
    calls = []

    def fake_command(argv, cwd, timeout):
        calls.append(argv)
        output = work / "bin" / "Debug" / "net8.0"
        output.mkdir(parents=True)
        (output / driver.ASSEMBLY).write_bytes(b"assembly")
        (output / driver.ASSEMBLY).with_suffix(".runtimeconfig.json").write_text(
            "{}", encoding="utf-8"
        )

    monkeypatch.setattr(driver.pair, "command", fake_command)
    program, sources = driver.build_fixture(checkout, work)
    assert len(calls) == 1
    assert program.is_file()
    assert set(sources) == set(driver.FIXTURE_SOURCES)
    assert (work / "Program.cs").is_file()


def test_the_owned_fixture_build_must_produce_the_assembly(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    fixture = checkout / "tests" / "fixtures" / "NativePauseApp"
    fixture.mkdir(parents=True)
    for name in driver.FIXTURE_SOURCES:
        (fixture / name).write_bytes(b"// fixture\n")
    monkeypatch.setattr(driver.pair, "command", lambda argv, cwd, timeout: None)
    with pytest.raises(ValueError, match="produced no"):
        driver.build_fixture(checkout, tmp_path / "work")


def test_the_archive_path_is_outside_the_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    checkout = Path(driver.__file__).resolve().parent.parent
    archive = driver.pair.owned_evidence(driver.LABEL, "windows-x64", 5, 1)
    assert not archive.is_relative_to(checkout)
    assert archive.name == "ncd-037-lifecycle-evidence-windows-x64-5-1"


# ── restart evidence ─────────────────────────────────────────────────────


def restart(rebuild: bool, *, pid: int, replaced: int, build: bool, changed: bool) -> dict:
    return {
        "label": f"g2-{'built' if rebuild else 'kept'}",
        "rebuild": rebuild,
        "pid": pid,
        "birth": float(pid),
        "startedUnixMs": pid * 1000,
        "replacedPid": replaced,
        "replacedBirth": float(replaced),
        "build": {
            "before": {"available": False},
            "after": {"available": build, "projectPath": "/p/NativePauseApp.csproj"},
        },
        "artifact": {
            "before": {"sha256": "a" * 64},
            "after": {"sha256": ("b" if changed else "a") * 64},
        },
        "metadata": {"available": False, "reason": "no launch metadata on a restart reply"},
    }


def test_restart_evidence_reads_both_routes_from_one_observation():
    observation = {
        "launches": [{"pid": 1}, {"pid": 2}],
        "restarts": [
            restart(False, pid=3, replaced=2, build=False, changed=False),
            restart(True, pid=4, replaced=3, build=True, changed=True),
        ],
        "stops": [{"generation": "g2-built"}],
    }
    evidence = driver.restart_evidence(observation)
    assert evidence["launches"] == 2
    assert evidence["complete"] is True
    assert [item["rebuild"] for item in evidence["restarts"]] == [False, True]
    assert [item["assemblyChanged"] for item in evidence["restarts"]] == [False, True]
    assert driver.restart_coverage(evidence) == {"rebuild=false": True, "rebuild=true": True}


def test_a_rebuild_that_reports_no_build_is_not_coverage():
    evidence = driver.restart_evidence(
        {"restarts": [restart(True, pid=4, replaced=3, build=False, changed=False)]}
    )
    assert driver.restart_coverage(evidence) == {"rebuild=false": False, "rebuild=true": False}


def test_a_rebuild_that_left_identical_bytes_is_not_coverage():
    evidence = driver.restart_evidence(
        {"restarts": [restart(True, pid=4, replaced=3, build=True, changed=False)]}
    )
    coverage = driver.restart_coverage(evidence)
    assert coverage["rebuild=true"] is False


def test_a_no_rebuild_restart_that_built_is_not_coverage():
    evidence = driver.restart_evidence(
        {"restarts": [restart(False, pid=3, replaced=2, build=True, changed=True)]}
    )
    coverage = driver.restart_coverage(evidence)
    assert coverage["rebuild=false"] is False


@pytest.mark.parametrize("after", [{"sha256": "c" * 64}, {}])
def test_a_no_rebuild_restart_requires_observed_unchanged_bytes(after):
    row = restart(False, pid=3, replaced=2, build=False, changed=False)
    row["artifact"]["after"] = after
    evidence = driver.restart_evidence({"restarts": [row]})
    assert driver.restart_coverage(evidence)["rebuild=false"] is False


def test_same_numeric_pid_with_an_observed_new_birth_can_prove_restart():
    row = restart(False, pid=2, replaced=2, build=False, changed=False)
    row["birth"] = 3.0
    evidence = driver.restart_evidence({"restarts": [row]})
    assert driver.restart_coverage(evidence)["rebuild=false"] is True


def test_a_restart_that_reused_the_replaced_identity_is_not_coverage():
    evidence = driver.restart_evidence(
        {"restarts": [restart(False, pid=2, replaced=2, build=False, changed=False)]}
    )
    assert driver.restart_coverage(evidence)["rebuild=false"] is False


def test_a_side_with_no_observation_claims_no_restart_coverage():
    assert driver.restart_coverage(None) == {"rebuild=false": False, "rebuild=true": False}
    assert driver.restart_coverage({}) == {"rebuild=false": False, "rebuild=true": False}


def test_a_refused_restart_keeps_its_own_reason_and_build_state():
    observation = {
        "launches": [{"pid": 1}, {"pid": 2}],
        "restarts": [restart(False, pid=3, replaced=2, build=False, changed=False)],
        "refusals": [
            {"case": "profile", "tool": "start_debug", "refusal": "not found"},
            {
                "case": "g2-built",
                "tool": "restart_debug",
                "rebuild": True,
                "refusal": "Restore failed: 0 errors",
                "build": {"available": True, "success": False, "projectPath": "/p/x.csproj"},
            },
        ],
        "complete": False,
    }
    evidence = driver.restart_evidence(observation)
    assert evidence["refusedRestarts"] == [
        {
            "case": "g2-built",
            "rebuild": True,
            "refusal": "Restore failed: 0 errors",
            "build": {"available": True, "success": False, "projectPath": "/p/x.csproj"},
        }
    ]
    # A refusal is not coverage: the route stays unproven for that side.
    assert driver.restart_coverage(evidence) == {"rebuild=false": True, "rebuild=true": False}
    assert evidence["complete"] is False


def test_partial_stages_survive_a_failed_observer(monkeypatch, tmp_path):
    """The starts a side proved before its failure stay in that side's record."""
    logs = tmp_path / "logs"
    logs.mkdir()
    plan = {
        "peer": "native",
        "arguments": ["--legacy-compat"],
        "entry": tmp_path / "host",
        "root": tmp_path / "root",
        "output": tmp_path / "output",
        "journey": "full",
    }

    def fake_run(argv, cwd, stdout, stderr, timeout, check):
        (plan["output"] / "observation.json").write_text(
            json.dumps(
                {
                    "complete": False,
                    "stages": {
                        "launches": [{"pid": 1}],
                        "restarts": [],
                        "stops": [],
                        "inspection": None,
                        "observations": None,
                        "stopped": None,
                    },
                    "failure": "ValueError: the restart was refused",
                }
            ),
            encoding="utf-8",
        )
        return type("Done", (), {"returncode": 1})()

    monkeypatch.setattr(driver.subprocess, "run", fake_run)
    record = driver.observe_side(
        "candidate",
        plan,
        platform_key="linux-x64",
        adapter=tmp_path / "netcoredbg",
        program=tmp_path / "a.dll",
        source_sha=SHA,
        identity=HASHES,
        checkout=tmp_path,
        logs=logs,
        archive=tmp_path / "archive",
    )
    assert record["outcome"]["passed"] is False
    assert record["restarts"] == {
        "launches": 1,
        "restarts": [],
        "refusedRestarts": [],
        "complete": False,
    }
    assert driver.restart_coverage(record["restarts"]) == {
        "rebuild=false": False,
        "rebuild=true": False,
    }


def test_the_summary_carries_restart_evidence_and_still_no_receipt():
    candidate = {**passed("candidate"), "restarts": driver.restart_evidence(
        {
            "launches": [{"pid": 1}, {"pid": 2}],
            "restarts": [
                restart(False, pid=3, replaced=2, build=False, changed=False),
                restart(True, pid=4, replaced=3, build=True, changed=True),
            ],
        }
    )}
    summary = driver.summarize(
        STAMP, HASHES, {"candidate": candidate, "reference": passed("reference")}
    )
    assert summary["receipt"] is None
    assert summary["productStatus"] == "NOT_QUALIFIED"
    assert summary["restart"]["covered"]["candidate"] == {
        "rebuild=false": True,
        "rebuild=true": True,
    }
    assert summary["restart"]["covered"]["reference"] == {
        "rebuild=false": False,
        "rebuild=true": False,
    }
    assert summary["sides"]["candidate"]["restartCovered"]["rebuild=true"] is True
    assert len(summary["sides"]["candidate"]["restarts"]) == 2
    assert "PRODUCT_WORKS" not in json.dumps(summary)


# ── the three ordinary observations ─────────────────────────────────────


def observed(**overrides) -> dict:
    """One side's observation evidence, shaped as the observer writes it."""
    evidence = {
        "inspection": {
            "verdict": "compatible",
            "program": "/run/project/bin/Debug/net8.0/NativePauseApp.dll",
            "compatible": True,
            "mutationPerformed": False,
            "targetRuntime": {"version": "8.0.34", "major": 8, "status": "known"},
            "activeDbgshim": {"version": "8.0.1", "major": 8, "status": "known"},
            "cachedCandidate": {"status": "no_match", "selection": "no_match"},
            "warning": None,
        },
        "entry": {
            "pid": 4242,
            "birth": 1796304523.88,
            "state": {
                "state": "stopped",
                "execState": "stopped-at-breakpoint",
                "stopReason": "entry",
                "threadId": 7,
                "debuggeePid": 4242,
                "debuggeeAlive": True,
                "program": "/run/project/bin/Debug/net8.0/NativePauseApp.dll",
            },
        },
        "resume": {
            "pid": 4242,
            "call": {"state": "running", "timedOut": True, "reason": None, "exitCode": None},
            "state": {
                "state": "running",
                "execState": "running",
                "debuggeePid": 4242,
                "debuggeeAlive": True,
                "program": "/run/project/bin/Debug/net8.0/NativePauseApp.dll",
            },
        },
        "running": {
            "pid": 4242,
            "freshness": {
                "status": "PASS",
                "processId": 4242,
                "workspaceMatched": True,
                "moduleNamed": True,
                "artifactPresent": True,
                "mismatches": [],
                "warnings": [],
            },
            "mismatchedFreshness": {
                "status": "FAIL",
                "processId": 4242,
                "mismatches": ["process_name_mismatch"],
            },
            "activity": {
                "windowMs": 2500,
                "elapsedMs": 2503.0,
                "observedActivity": True,
                "activitySignals": ["outputEvents"],
                "deltas": {"outputEvents": 2},
            },
            "heartbeat": {"before": 1, "after": 3, "new": 2},
        },
        "stopped": {
            "state": {"state": "idle", "debuggeePid": None, "debuggeeAlive": False},
            "freshness": {
                "status": "WARN",
                "processId": None,
                "warnings": ["process_id_unavailable"],
            },
            "activity": {
                "refusal": "debuggee_activity requires state RUNNING",
                "state": "idle",
            },
        },
    }
    evidence.update(overrides)
    return evidence


def test_all_three_observations_count_from_one_sides_own_evidence():
    assert driver.observation_coverage(observed()) == {
        "inspection": True,
        "entry": True,
        "resumed": True,
        "freshness": True,
        "mismatch": True,
        "activity": True,
        "stopped": True,
    }


def test_an_inspection_that_mutated_is_not_coverage():
    evidence = observed()
    evidence["inspection"] = {**evidence["inspection"], "mutationPerformed": True}
    assert driver.observation_coverage(evidence)["inspection"] is False


def test_a_side_with_no_observation_claims_nothing():
    assert driver.observation_coverage(None) == {
        "inspection": False,
        "entry": False,
        "resumed": False,
        "freshness": False,
        "mismatch": False,
        "activity": False,
        "stopped": False,
    }


def test_a_counter_without_a_new_output_line_is_not_activity():
    evidence = observed()
    evidence["running"] = {
        **evidence["running"],
        "heartbeat": {"before": 2, "after": 2, "new": 0},
    }
    assert driver.observation_coverage(evidence)["activity"] is False


def test_a_stopped_state_that_still_names_a_pid_is_not_coverage():
    evidence = observed()
    evidence["stopped"] = {
        **evidence["stopped"],
        "state": {"state": "idle", "debuggeePid": 4242, "debuggeeAlive": False},
    }
    assert driver.observation_coverage(evidence)["stopped"] is False


def test_stopped_freshness_without_the_missing_process_is_not_coverage():
    evidence = observed()
    evidence["stopped"] = {
        **evidence["stopped"],
        "freshness": {"status": "WARN", "processId": None, "warnings": []},
    }
    assert driver.observation_coverage(evidence)["stopped"] is False


def test_the_summary_carries_the_observations_and_still_no_receipt():
    candidate = {**passed("candidate"), "observations": observed()}
    reference = {**passed("reference"), "observations": driver.observation_evidence({})}
    summary = driver.summarize(
        STAMP, HASHES, {"candidate": candidate, "reference": reference}
    )
    assert summary["observations"]["covered"]["candidate"] == {
        "inspection": True,
        "entry": True,
        "resumed": True,
        "freshness": True,
        "mismatch": True,
        "activity": True,
        "stopped": True,
    }
    assert summary["sides"]["candidate"]["observations"]["activity"] is True
    # A side that reached nothing keeps its own gap instead of borrowing the other's.
    assert summary["observations"]["covered"]["reference"] == {
        "inspection": False,
        "entry": False,
        "resumed": False,
        "freshness": False,
        "mismatch": False,
        "activity": False,
        "stopped": False,
    }
    assert summary["productStatus"] == "NOT_QUALIFIED"
    assert summary["receipt"] is None
    assert "PRODUCT_WORKS" not in json.dumps(summary)


def test_an_entry_stop_is_only_coverage_on_the_stopped_pid():
    evidence = observed()
    evidence["entry"] = {
        **evidence["entry"],
        "pid": 4242,
        "state": {**evidence["entry"]["state"], "debuggeePid": 99},
    }
    assert driver.observation_coverage(evidence)["entry"] is False


def test_a_breakpoint_stop_is_not_an_entry_stop():
    evidence = observed()
    evidence["entry"] = {
        **evidence["entry"],
        "state": {**evidence["entry"]["state"], "stopReason": "breakpoint"},
    }
    assert driver.observation_coverage(evidence)["entry"] is False


def test_a_resume_that_replaced_the_lifetime_is_not_coverage():
    evidence = observed()
    evidence["resume"] = {
        **evidence["resume"],
        "state": {**evidence["resume"]["state"], "debuggeePid": 99},
    }
    assert driver.observation_coverage(evidence)["resumed"] is False


def test_a_null_liveness_on_the_entry_stop_is_not_coverage():
    """Run 47140543404-1: the old native entry stop reported debuggeeAlive null."""
    evidence = observed()
    evidence["entry"] = {
        **evidence["entry"],
        "state": {**evidence["entry"]["state"], "debuggeeAlive": None},
    }
    assert driver.observation_coverage(evidence)["entry"] is False


def test_a_null_liveness_after_resume_is_not_coverage():
    evidence = observed()
    evidence["resume"] = {
        **evidence["resume"],
        "state": {**evidence["resume"]["state"], "debuggeeAlive": None},
    }
    assert driver.observation_coverage(evidence)["resumed"] is False


def test_an_unknown_resume_reply_is_not_coverage():
    """The old native answer reported unknown with the stale stopped thread."""
    evidence = observed()
    evidence["resume"] = {
        **evidence["resume"],
        "call": {"state": "unknown", "timedOut": True, "reason": None, "exitCode": None},
    }
    assert driver.observation_coverage(evidence)["resumed"] is False


def test_a_resume_reply_that_did_not_pass_its_wait_is_not_coverage():
    evidence = observed()
    evidence["resume"] = {
        **evidence["resume"],
        "call": {"state": "running", "timedOut": False, "reason": None, "exitCode": None},
    }
    assert driver.observation_coverage(evidence)["resumed"] is False


def test_a_resume_back_to_a_stop_is_not_coverage():
    evidence = observed()
    evidence["resume"] = {
        **evidence["resume"],
        "state": {**evidence["resume"]["state"], "state": "stopped"},
    }
    assert driver.observation_coverage(evidence)["resumed"] is False


def test_the_observation_evidence_reads_named_or_partial_stages():
    from_stages = driver.observation_evidence(
        {"stages": {"inspection": {"verdict": "unknown"}, "observations": None}}
    )
    assert from_stages["inspection"]["verdict"] == "unknown"
    assert from_stages["running"] is None
    named = driver.observation_evidence({"inspection": {"verdict": "compatible"}})
    assert named["inspection"]["verdict"] == "compatible"


@pytest.mark.parametrize(("label", "exit_code", "gap"), [
    ("candidate", 0, None),
    ("reference", 0, "missing-wire"),
    ("candidate", 0, "reordered-wire"),
    ("reference", 0, "different-refusal"),
    ("candidate", 0, "no-eof"),
    ("reference", 1, "missing-observation"),
])
def test_mux_summary_preserves_its_own_raw_capture_and_eof_gap(
    monkeypatch, tmp_path, label, exit_code, gap,
):
    entries = {name: tmp_path / name for name in ("candidate", "reference")}
    plan = driver.plans(entries, tmp_path / "work", "mux")[label]
    logs = tmp_path / "logs"
    logs.mkdir()
    target = {"pid": 47, "birth": 1234.5}
    denial = "Debug session is owned by another agent."
    frames = []

    def exchange(tool, session, arguments, body):
        request_id = len(frames) // 2 + 3
        frames.extend([
            {"direction": "sent", "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
             "params": {"name": tool, "arguments": arguments, "_meta": {"muxSessionId": session}}},
            {"direction": "received", "jsonrpc": "2.0", "id": request_id,
             "result": {"structuredContent": dict(body)}},
        ])
        return {"requestId": request_id, "isError": False, "body": body}

    args = {"program": str(tmp_path / "fixture.dll")}
    owner_launch = exchange("start_debug", "agent-A", args, {"state": "running"})
    attempts = []
    for tool, arguments in (("attach_debug", {"process_id": 47}), ("terminate_debug", {}),
                            ("cleanup_processes", {"force": True})):
        attempt = exchange(tool, "agent-B", arguments, {"error": denial, "state": "running"})
        attempts.append({**attempt, "tool": tool, "before": target, "after": target,
                         "refusal": denial})
    state = exchange("get_debug_state", "agent-A", {}, {"state": "running", "debuggeePid": 47})
    stop = exchange("stop_debug", "agent-A", {}, {"state": "idle", "success": True})
    proof = {"launch": {**owner_launch, "arguments": args, "lifetime": target},
             "attempts": attempts, "ownerState": state, "ownerStop": {**stop, "before": target,
                 "targetExitedBeforeEof": True, "exitedIdentity": target}}
    cleanup = {"eof": {"exit_code": 0, "escalated": False, "stdout_eof": gap != "no-eof",
                       "residual_stdout": ""}, "remaining": [], "stages": {"mux": proof}}
    if gap == "reordered-wire":
        frames[2:6] = frames[4:6] + frames[2:4]
    elif gap == "different-refusal":
        frames[3]["result"]["structuredContent"]["error"] = "Not the refusal in the proof."

    def simulate_observer(argv, **_options):
        assert argv[argv.index("--journey") + 1] == "mux"
        output = plan["output"]
        if gap != "missing-wire":
            (output / "frames.json").write_text(json.dumps(frames), encoding="utf-8")
        (output / "cleanup.json").write_text(json.dumps(cleanup), encoding="utf-8")
        if gap != "missing-observation":
            observation = {"journey": "mux", "mux": proof, "eof": {"exit_code": 0, "remaining": 0}}
            (output / "observation.json").write_text(json.dumps(observation), encoding="utf-8")
        return type("Done", (), {"returncode": exit_code})()

    monkeypatch.setattr(driver.subprocess, "run", simulate_observer)
    record = driver.observe_side(
        label, plan, platform_key="linux-x64", adapter=tmp_path / "netcoredbg", program=tmp_path / "a.dll",
        source_sha=SHA, identity=HASHES, checkout=tmp_path, logs=logs, archive=tmp_path / "archive",
    )
    summary = driver.summarize(STAMP, {**HASHES, "journey": "mux"}, {label: record})
    assert summary["sides"][label]["passed"] is (gap is None)
    assert summary["sides"][label]["mux"] == proof
    assert summary["complete"] is False and summary["receipt"] is None


def compound_records():
    identity = {**STAMP, **HASHES, "journey": "compound", "jobId": 42, "referenceEntrySha256": "2" * 64}
    scopes = {}
    scope_names = ("full", "launch-options", "attach", "mux", "owner-tools", "cleanup",
                   "startup-failure", "stop-overlap")
    for index, scope in enumerate(scope_names):
        scopes[scope] = {
            label: {
                **passed(label),
                "identity": dict(identity),
                "entrySha256": identity[hash_name],
                "capture": {
                    "peerIdentity": {"pid": 100 + 2 * index + offset, "birth": 1234.0},
                    "eof": {"exit_code": 0, "stdout_eof": True, "residual_stdout": "", "escalated": False},
                },
            }
            for offset, (label, hash_name) in enumerate(
                (("candidate", "hostSha256"), ("reference", "referenceEntrySha256"))
            )
        }
    return identity, scopes


@pytest.mark.parametrize("gap", [
    None, "missing-scope", "old-capture", "other-package", "other-host", "missing-eof", "replayed-eof",
])
def test_compound_requires_every_scope_on_the_same_install(gap):
    identity, scopes = compound_records()
    side = scopes["stop-overlap"]["candidate"]
    if gap == "missing-scope":
        del scopes["cleanup"]
    elif gap == "old-capture":
        side["identity"]["runId"] -= 1
    elif gap == "other-package":
        side["identity"]["packageSha256"] = "4" * 64
    elif gap == "other-host":
        side["entrySha256"] = "5" * 64
    elif gap == "missing-eof":
        del side["capture"]["eof"]
    elif gap == "replayed-eof":
        side["capture"] = scopes["full"]["candidate"]["capture"]
    summary = driver.summarize_compound(identity, scopes)
    assert summary["complete"] is (gap is None)
    assert summary["scopeOrder"][-1] == "stop-overlap"
    assert summary["scopes"]["attach"]["adapter"] == "stock"
    assert summary["scopes"]["stop-overlap"]["adapter"] == "controlled"
    assert summary["productStatus"] == "NOT_QUALIFIED" and summary["receipt"] is None


@pytest.mark.parametrize("console_only", [False, True])
def test_windows_compound_cannot_omit_alternate_shim_scope(console_only):
    identity, scopes = compound_records()
    identity["platform"] = "windows-x64"
    if console_only:
        identity["card"] = "NCD-007"
    for records in scopes.values():
        for record in records.values():
            record["identity"].update(platform="windows-x64", card=identity["card"])
    summary = driver.summarize_compound(identity, scopes, console_only=console_only)
    assert summary["complete"] is False
    assert summary["scopes"]["shim-alternate"] == {"adapter": "stock", "sides": {}}
    assert all(side["passed"] for scope, row in summary["scopes"].items()
               if scope != "shim-alternate" for side in row["sides"].values())


def test_shim_observer_gets_both_archives_before_peer_options(tmp_path):
    entries = {name: tmp_path / name for name in ("candidate", "reference")}
    shim = (tmp_path / "stock.zip", tmp_path / "alternate.nupkg")
    plan = driver.plans(entries, tmp_path, "shim-alternate", shim_inputs=shim)["candidate"]
    command = driver.observer_command(plan, "windows-x64", tmp_path / "adapter", tmp_path / "fixture", SHA)
    assert command[-5:] == ["--shim-inputs", *map(str, shim), "--", "--legacy-compat"]


def test_compound_retains_failed_attach_witness_and_its_own_eof(tmp_path):
    identity, scopes = compound_records()
    record = scopes["attach"]["candidate"]
    record["outcome"].update(passed=False, exitCode=1, error="attach was refused")
    root = tmp_path / "root"
    archive = tmp_path / "archive"
    witness = root / "attach-oracle" / "sample-1.json"
    raw = archive / "raw" / "candidate"
    eof = {"exit_code": 0, "stdout_eof": True, "residual_stdout": "", "escalated": False}
    driver.pair.save(witness, {"sequence": 1, "pid": 401})
    peer = {"role": "peer", "pid": 402, "birth": 1000.0, "parent": [403, 999.0]}
    proxy = {"role": "peer", "pid": 404, "birth": 1001.0, "parent": [402, 1000.0]}
    driver.pair.save(raw / "cleanup.json", {"eof": eof, "peerIdentity": peer, "observedProcesses": [peer, proxy]})

    driver.retain_compound_capture("attach", {"root": root}, archive, record)
    summary = driver.summarize_compound(identity, scopes)

    kept = "witnesses/attach-oracle/sample-1.json"
    assert (raw / kept).read_bytes() == witness.read_bytes()
    assert record["evidence"][kept] == driver.pair.sha256(witness)
    failed = summary["scopes"]["attach"]["sides"]["candidate"]
    assert (failed["passed"], failed["error"], failed["capture"]["eof"]) == (False, "attach was refused", eof)
    assert failed["capture"]["peerIdentity"] == {"pid": 402, "birth": 1000.0}
    assert summary["scopes"]["stop-overlap"]["sides"]["candidate"]["passed"] is True
    assert summary["complete"] is False and summary["receipt"] is None
