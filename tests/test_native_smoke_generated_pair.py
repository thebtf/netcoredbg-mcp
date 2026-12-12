from copy import deepcopy
from json import dumps
from pathlib import PureWindowsPath

import pytest

from netcoredbg_mcp.session.runtime_smoke_v2.generate import expand_generated_cases

from .installed_python_reference import DIGEST, RELEASE
from .native_smoke_generated_pair import (
    JOURNAL,
    TEMPLATES,
    check_journal,
    check_terminal,
    compare_generated,
    generated_plan,
)

PROJECT = PureWindowsPath("C:/reservation/generated/candidate/project")
READY = {
    "cause": "ready",
    "mode": 0,
    "selected": [True, False, False],
    "toggle": 0,
    "consumer": "0",
    "row": 0,
    "effect": "disabled",
    "applyCount": 0,
}


def journal(*states):
    return {
        "sequence": len(states) - 1,
        "states": list(states),
        "applyCount": states[-1]["applyCount"],
    }


@pytest.mark.parametrize(
    ("template", "ids", "route"),
    [
        ("radio-group-set", ["mode.1", "mode.2", "mode.0"], "ui.key_sequence"),
        ("toggle-setting-ab", ["setting.1", "setting.0"], "ui.key_sequence"),
        ("setting-ab-row-effect", ["row.row-0.1", "row.row-0.0", "notify.row-0.1", "notify.row-0.0"], "ui.key_sequence"),
        ("novascript-action-oracle", ["apply"], "ui.invoke"),
    ],
)
def test_original_plans_expand_into_real_named_cases(template, ids, route):
    plan = generated_plan(template, PROJECT / JOURNAL)
    cases, errors = expand_generated_cases(plan)
    assert (
        errors,
        [case["id"] for case in cases],
        [case["transitions"][0]["action"]["kind"] for case in cases],
    ) == ([], ids, [route] * len(ids))


def test_radio_rejects_an_unchanged_sibling_that_remained_selected():
    template = "radio-group-set"
    matrix = generated_plan(template, PROJECT / JOURNAL)["generate"]["matrix"]
    scanning = {**READY, "cause": "radio", "mode": 1, "selected": [False, True, False]}
    transcribe = {**READY, "cause": "radio", "mode": 2, "selected": [False, False, True]}
    generic = {**READY, "cause": "radio"}
    check_journal(template, matrix, journal(READY), journal(READY, scanning, transcribe, generic))
    with pytest.raises(ValueError, match="unrelated receiver state"):
        check_journal(
            template,
            matrix,
            journal(READY),
            journal(READY, {**scanning, "selected": [True, True, False]}, transcribe, generic),
        )


def test_toggle_round_trip_rejects_an_unrelated_profile_change():
    template = "toggle-setting-ab"
    matrix = generated_plan(template, PROJECT / JOURNAL)["generate"]["matrix"]
    enabled = {**READY, "cause": "toggle", "toggle": 1, "consumer": "1"}
    disabled = {**READY, "cause": "toggle"}
    check_journal(template, matrix, journal(READY), journal(READY, enabled, disabled))
    with pytest.raises(ValueError, match="unrelated receiver state"):
        check_journal(
            template, matrix, journal(READY), journal(READY, {**enabled, "row": 1}, disabled)
        )


def test_novascript_refuses_a_true_value_that_predates_its_invoke():
    template = "novascript-action-oracle"
    matrix = generated_plan(template, PROJECT / JOURNAL)["generate"]["matrix"]
    applied = {**READY, "cause": "apply", "applyCount": 1}
    check_journal(template, matrix, journal(READY), journal(READY, applied))
    with pytest.raises(ValueError, match="already-true"):
        check_journal(
            template, matrix, journal(applied), journal(applied, {**applied, "applyCount": 2})
        )


def test_grid_matrix_preserves_collection_replacement_and_notification():
    plan = generated_plan(TEMPLATES[2], PROJECT / JOURNAL)
    items = plan["generate"]["matrix"]
    assert [(item["control"], item["value"]) for item in items] == [
        ("GeneratedRowToggle", "1"), ("GeneratedRowToggle", "0"),
        ("GeneratedRowNotify", "1"), ("GeneratedRowNotify", "0"),
    ]
    states = [{**READY, "cause": cause, "row": value, "effect": "enabled" if value else "disabled"}
              for cause in ("row", "notify") for value in (1, 0)]
    assert len(check_journal(TEMPLATES[2], items, journal(READY), journal(READY, *states))) == 4
    states[-1]["cause"] = "row"
    with pytest.raises(ValueError, match="wrong or an unrelated"):
        check_journal(TEMPLATES[2], items, journal(READY), journal(READY, *states))


def test_grid_replay_rejects_stale_visible_cells_despite_pass_and_new_dap_value():
    template = "setting-ab-row-effect"
    plan = generated_plan(template, PROJECT / JOURNAL)
    enabled = {**READY, "cause": "row", "row": 1, "effect": "enabled"}
    disabled = {**READY, "cause": "row"}
    matrix = plan["generate"]["matrix"]
    states = [enabled, disabled, {**enabled, "cause": "notify"}, {**disabled, "cause": "notify"}]
    pairs = check_journal(template, matrix, journal(READY), journal(READY, *states))

    def probes(state):
        return [
            {
                "name": "setting",
                "kind": "debug.evaluate",
                "status": "PASS",
                "value": str(state["row"]),
            },
            {
                "name": "row_effect",
                "kind": "ui.grid",
                "status": "PASS",
                "value": [
                    {"index": 0, "cells": {"Identity": "target", "Effect": state["effect"]}},
                    {"index": 1, "cells": {"Identity": "decoy", "Effect": "unchanged"}},
                ],
            },
        ]

    action = {
        "kind": "ui.key_sequence",
        "route": "key_sequence",
        "status": "PASS",
        "keys": "{SPACE}",
        "selector": {"automation_id": "GeneratedRowToggle"},
    }
    result = {
        "status": "PASS",
        "generated_case_count": 4,
        "action_count": 4,
        "cleanup": {"status": "PASS", "attempted": ["ui.disconnect"], "failures": []},
        "cases": [
            {
                "id": f"{record['id']}.row-0.{record['value']}",
                "status": "PASS",
                "rendered_from": record,
                "actions": [{**action, "selector": {"automation_id": record["control"]}}],
                "transitions": [
                    {
                        "status": "PASS",
                        "actions": [{**action, "selector": {"automation_id": record["control"]}}],
                        "probes": {"before": probes(before), "after": probes(after)},
                    }
                ],
            }
            for record, (before, after) in zip(matrix, pairs, strict=True)
        ],
    }
    check_terminal(plan, result, pairs, PROJECT / JOURNAL, reference=False)
    detached = deepcopy(result)
    detached["cases"][1]["transitions"][0]["probes"]["after"][1]["value"][0]["row_index"] = -1
    with pytest.raises(ValueError, match="row index"):
        check_terminal(plan, detached, pairs, PROJECT / JOURNAL, reference=False)
    duplicate = deepcopy(result)
    rows = duplicate["cases"][0]["transitions"][0]["probes"]["after"][1]["value"]
    rows.insert(0, {"index": 0, "cells": {"Identity": "target", "Effect": "stale"}})
    with pytest.raises(ValueError, match="duplicate"):
        check_terminal(plan, duplicate, pairs, PROJECT / JOURNAL, reference=False)
    stale = deepcopy(result)
    stale["cases"][0]["transitions"][0]["probes"]["after"][1] = probes(READY)[1]
    with pytest.raises(ValueError, match="missed the independently observed row effect"):
        check_terminal(plan, stale, pairs, PROJECT / JOURNAL, reference=False)


def test_generated_reference_timeout_requires_the_original_action_and_both_observations():
    plan = generated_plan(TEMPLATES[1], PROJECT / JOURNAL)
    record = plan["generate"]["matrix"][0]
    toggled = {**READY, "cause": "toggle", "toggle": 1, "consumer": "1"}
    pairs = [(READY, toggled)]
    action = dict(route="key_sequence", keys="{SPACE}", selector={"automation_id": "GeneratedToggle"}, status="PASS")
    reason = "Program did not pause within 5 seconds"
    phases = {phase: [dict(kind="debug.evaluate", name="setting", status="BLOCKED", value=None, reason=reason),
                      dict(kind="ui.property", name="consumer", status="PASS", value=value)]
              for phase, value in (("before", "0"), ("after", "1"))}
    transition = dict(status="BLOCKED", reason=reason, probes=phases, actions=[action])
    case = dict(id="setting.1", status="BLOCKED", reason=reason, rendered_from=record,
                transitions=[transition], actions=[action])
    result = dict(status="BLOCKED", reason=reason, generated_case_count=2, action_count=1, cases=[case],
                  cleanup=dict(status="PASS", attempted=["ui.disconnect"], failures=[]))
    assert check_terminal(plan, result, pairs, PROJECT / JOURNAL, reference=True) == "HISTORICAL_RUNNING_EVALUATE_TIMEOUT"
    with pytest.raises(ValueError):
        check_terminal(plan, result, pairs, PROJECT / JOURNAL, reference=False)
    for probe, drift in ((0, {"value": "1"}), (0, {"reason": "timeout"}), (1, {"value": "0"})):
        changed = deepcopy(result)
        changed["cases"][0]["transitions"][0]["probes"]["after"][probe].update(drift)
        with pytest.raises(ValueError):
            check_terminal(plan, changed, pairs, PROJECT / JOURNAL, reference=True)
    for drift in (dict(action_count=2), dict(reason="other"), dict(cases=[case, case]), dict(status="IMPASSE")):
        with pytest.raises(ValueError):
            check_terminal(plan, {**result, **drift}, pairs, PROJECT / JOURNAL, reference=True)


def test_state_only_uses_the_existing_replay():
    assert "state-only-file-json" not in TEMPLATES
    with pytest.raises(ValueError, match="foreign generated template"):
        generated_plan("state-only-file-json", PROJECT / JOURNAL)


@pytest.mark.parametrize("held", [False, True])
def test_release_observation_bounds_shared_input_before_the_next_lifetime(tmp_path, held):
    import json
    from types import SimpleNamespace

    from . import native_smoke_generated_pair as generated

    desktop = SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=lambda key: -32767 if held and key == 0x20 else 0),
        foreground=lambda: 7,
        owner=lambda hwnd: 128 if hwnd == 7 else 0,
    )
    peer = SimpleNamespace(next_id=41)
    if held:
        with pytest.raises(generated.smoke.InputReleaseUnconfirmed):
            generated.release_observation(desktop, tmp_path, TEMPLATES[0], peer)
    else:
        generated.release_observation(desktop, tmp_path, TEMPLATES[0], peer)
    observed = json.loads((tmp_path / f"{TEMPLATES[0]}-release.json").read_text(encoding="utf-8"))
    assert observed == {
        "desktopAccessible": True,
        "heldKeys": [0x20] if held else [],
        "foregroundHwnd": 7,
        "monotonicNs": observed["monotonicNs"],
        "nextRequest": 41,
    }
    assert type(observed["monotonicNs"]) is int and observed["monotonicNs"] > 0


@pytest.mark.parametrize(
    ("foreground", "owner"),
    [(0, 0), (7, 0)],
    ids=["zero-foreground", "foreground-without-owner"],
)
def test_a_desktop_that_cannot_be_read_never_confirms_release(tmp_path, foreground, owner):
    import json
    from types import SimpleNamespace

    from . import native_smoke_generated_pair as generated

    reads = []

    def key_state(key):
        reads.append(key)
        return 0

    desktop = SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=key_state),
        foreground=lambda: foreground,
        owner=lambda hwnd: owner,
    )
    with pytest.raises(generated.smoke.InputReleaseUnconfirmed) as problem:
        generated.release_observation(desktop, tmp_path, TEMPLATES[3], SimpleNamespace(next_id=1))
    assert problem.value.__cause__ is None
    assert problem.value.__notes__ == [f"{TEMPLATES[3]}: desktop inaccessible"]
    assert reads == []
    observed = json.loads((tmp_path / f"{TEMPLATES[3]}-release.json").read_text(encoding="utf-8"))
    assert (observed["desktopAccessible"], observed["heldKeys"]) == (False, None)


def test_an_unreadable_input_desktop_cannot_look_released(tmp_path):
    from types import SimpleNamespace

    from . import native_smoke_generated_pair as generated

    def lost(key):
        raise OSError("the input desktop is gone")

    desktop = SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=lost),
        foreground=lambda: 7,
        owner=lambda hwnd: 128,
    )
    with pytest.raises(generated.smoke.InputReleaseUnconfirmed) as problem:
        generated.release_observation(desktop, tmp_path, TEMPLATES[3], SimpleNamespace(next_id=1))
    assert isinstance(problem.value.__cause__, OSError)
    assert problem.value.__notes__ == [f"{TEMPLATES[3]}: desktop read: OSError"]
    assert not (tmp_path / f"{TEMPLATES[3]}-release.json").exists()


def test_unconfirmed_release_retains_the_primary_failure(tmp_path):
    from types import SimpleNamespace

    from . import native_smoke_generated_pair as generated

    desktop = SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=lambda key: -32767),
        foreground=lambda: 7,
        owner=lambda hwnd: 128,
    )
    with pytest.raises(generated.smoke.InputReleaseUnconfirmed) as problem:
        try:
            raise ValueError("observation budget")
        finally:
            peer = SimpleNamespace(next_id=3)
            generated.release_observation(desktop, tmp_path, TEMPLATES[1], peer)
    assert isinstance(problem.value.__cause__, ValueError)
    assert problem.value.__notes__ == [
        f"{TEMPLATES[1]}: ValueError preceded the unconfirmed release"
    ]


def test_a_release_report_write_error_after_held_input_still_stops_the_run(tmp_path):
    from types import SimpleNamespace

    from . import native_smoke_generated_pair as generated

    def refuse_write(path, value):
        raise OSError("no space left on device")

    desktop = SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=lambda key: -32767 if key == 0x10 else 0),
        foreground=lambda: 7,
        owner=lambda hwnd: 128,
    )
    original = generated.install.save
    generated.install.save = refuse_write
    try:
        with pytest.raises(generated.smoke.InputReleaseUnconfirmed) as problem:
            generated.release_observation(desktop, tmp_path, TEMPLATES[1], SimpleNamespace(next_id=3))
    finally:
        generated.install.save = original
    assert isinstance(problem.value.__cause__, OSError)
    assert problem.value.__notes__ == [f"{TEMPLATES[1]}: release report: OSError"]


def test_a_release_report_write_error_after_held_input_retains_the_primary(tmp_path):
    from types import SimpleNamespace

    from . import native_smoke_generated_pair as generated

    desktop = SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=lambda key: -32767 if key == 0x10 else 0),
        foreground=lambda: 7,
        owner=lambda hwnd: 128,
    )
    original = generated.install.save
    generated.install.save = lambda path, value: (_ for _ in ()).throw(OSError("no space"))
    try:
        with pytest.raises(generated.smoke.InputReleaseUnconfirmed) as problem:
            try:
                raise TimeoutError("observation budget")
            finally:
                generated.release_observation(
                    desktop, tmp_path, TEMPLATES[2], SimpleNamespace(next_id=4)
                )
    finally:
        generated.install.save = original
    assert isinstance(problem.value.__cause__, TimeoutError)
    assert problem.value.__notes__ == [
        f"{TEMPLATES[2]}: TimeoutError preceded the unconfirmed release",
        f"{TEMPLATES[2]}: release report: OSError",
    ]


@pytest.mark.parametrize("primary", [False, True])
def test_a_release_report_write_error_after_a_healthy_handoff_marks_it_incomplete(tmp_path, primary):
    from types import SimpleNamespace

    from . import native_smoke_generated_pair as generated

    desktop = SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=lambda key: 0),
        foreground=lambda: 7,
        owner=lambda hwnd: 128,
    )
    original = generated.install.save
    generated.install.save = lambda path, value: (_ for _ in ()).throw(OSError("no space"))
    try:
        with pytest.raises(OSError if primary is False else TimeoutError) as problem:
            try:
                if primary:
                    raise TimeoutError("observation budget")
                generated.release_observation(
                    desktop, tmp_path, TEMPLATES[0], SimpleNamespace(next_id=5)
                )
            finally:
                if primary:
                    generated.release_observation(
                        desktop, tmp_path, TEMPLATES[0], SimpleNamespace(next_id=5)
                    )
    finally:
        generated.install.save = original
    if primary:
        assert problem.value.__notes__ == [f"{TEMPLATES[0]}: release report: OSError"]
    assert not (tmp_path / f"{TEMPLATES[0]}-release.json").exists()


@pytest.mark.parametrize("holding", [True, False])
def test_cleanly_retired_failure_does_not_stop_independent_observations(holding):
    import asyncio

    from . import native_smoke_generated_pair as generated

    started = []
    entries = (("candidate", "candidate-host", "candidate-bridge"),
               ("reference", "reference-entry", "reference-bridge"))

    async def observe(side, executable, provider, template):
        started.append((side, template))
        if holding:
            raise generated.smoke.InputReleaseUnconfirmed("the shared desktop could not be read")
        report = {}
        generated.capture_failure(report, ValueError("one lifetime's semantic failure"))
        assert report == {
            "error": "ValueError: one lifetime's semantic failure",
            "cleanupNotes": [],
        }

    if holding:
        with pytest.raises(generated.smoke.InputReleaseUnconfirmed):
            asyncio.run(generated.observe_lifetimes(entries, observe))
        assert started == [(entries[0][0], TEMPLATES[0])]
        return
    asyncio.run(generated.observe_lifetimes(entries, observe))
    assert started == [(side, template) for side, *_ in entries for template in TEMPLATES]


def test_a_wrapped_timeout_is_a_cleanly_retired_failure_not_a_held_input():
    import asyncio

    from . import native_smoke_generated_pair as generated

    report = {}
    try:
        raise ValueError("observation budget")
    except ValueError:
        try:
            raise TimeoutError from asyncio.CancelledError()
        except TimeoutError as timeout:
            generated.capture_failure(report, timeout)
    assert report["error"] == "TimeoutError: "


def test_release_failure_never_becomes_a_recorded_lifetime_failure():
    from . import native_smoke_generated_pair as generated

    report = {}
    with pytest.raises(generated.smoke.InputReleaseUnconfirmed):
        generated.capture_failure(report, generated.smoke.InputReleaseUnconfirmed("held input"))
    assert report == {}


def test_release_read_failure_also_retains_the_primary_failure(tmp_path):
    from types import SimpleNamespace

    from . import native_smoke_generated_pair as generated

    def lost(*_):
        raise OSError("the input desktop is gone")

    desktop = SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=lost),
        foreground=lambda: 7,
        owner=lambda hwnd: 128,
    )
    with pytest.raises(generated.smoke.InputReleaseUnconfirmed) as problem:
        try:
            raise TimeoutError("observation budget")
        finally:
            generated.release_observation(
                desktop, tmp_path, TEMPLATES[2], SimpleNamespace(next_id=9)
            )
    assert isinstance(problem.value.__cause__, TimeoutError)
    assert problem.value.__notes__ == [f"{TEMPLATES[2]}: desktop read: OSError"]
    assert not (tmp_path / f"{TEMPLATES[2]}-release.json").exists()


def test_a_lost_desktop_interrupts_the_whole_joined_runner(monkeypatch):
    from . import native_smoke_generated_pair as generated

    class Lost:
        def __enter__(self):
            raise OSError("the input desktop is unavailable")

        def __exit__(self, *exception):
            return False

    monkeypatch.setattr(generated.actions, "DesktopWitness", Lost)
    with pytest.raises(generated.smoke.InputReleaseUnconfirmed):
        with generated.DesktopLifetime():
            pytest.fail("the runner continued without its desktop")


def test_a_desktop_lost_on_exit_is_not_a_clean_retirement(monkeypatch):
    from . import native_smoke_generated_pair as generated

    class Dropping:
        def __enter__(self):
            return object()

        def __exit__(self, *exception):
            raise OSError("coordinate context could not be restored")

    monkeypatch.setattr(generated.actions, "DesktopWitness", Dropping)
    with pytest.raises(generated.smoke.InputReleaseUnconfirmed):
        with generated.DesktopLifetime():
            pass
    with pytest.raises(generated.smoke.InputReleaseUnconfirmed):
        with generated.DesktopLifetime():
            raise ValueError("primary refusal")


@pytest.mark.parametrize("failure", ["journal", "timeout", "wrong-birth"])
def test_launch_owns_cleanup_before_a_receiver_is_trusted(tmp_path, monkeypatch, failure):
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace
    from . import native_smoke_generated_pair as generated

    events = []
    report = {"row": {}, "decoyCleanup": {}}
    desktop = SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=lambda key: 0),
        foreground=lambda: 7,
        owner=lambda hwnd: 128,
    )
    owned = SimpleNamespace(capture=lambda: None, rows={(42, 20.0): {"pid": 42, "role": "debuggee"}})

    async def exchange(peer, tool, **args):
        events.append(tool)
        if tool == "stop_debug" and failure == "timeout":
            raise OSError("do not expose this message")
        return len(events), {"success": True}

    async def idle(peer):
        events.append("idle")
        return {"state": "idle"}

    async def ready(_):
        if failure == "journal":
            (tmp_path / JOURNAL).write_text("{")
        if failure == "wrong-birth":
            (tmp_path / JOURNAL).write_text(dumps({"pid": 42, "birthTicks": "1", "hwnd": "99"}))

    async def observe():
        async with asyncio.timeout(0 if failure == "timeout" else None):
            await generated.capture(None, owned, tmp_path / "app.dll", tmp_path / "decoy.dll", tmp_path,
                                    tmp_path, tmp_path, {}, report, TEMPLATES[0])

    monkeypatch.setattr(generated, "managed", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(generated, "decoy_observation", ready)
    monkeypatch.setattr(generated, "tick_seconds", lambda _: 0.0)
    monkeypatch.setattr(generated.Owned, "live", lambda key: object())
    monkeypatch.setattr(generated.actions, "DesktopWitness", lambda: nullcontext(desktop))
    monkeypatch.setattr(generated.actions, "check_released", lambda *_: events.append("release"))
    monkeypatch.setattr(generated.actions, "tool", exchange)
    monkeypatch.setattr(generated.smoke, "idle", idle)
    with pytest.raises(TimeoutError if failure == "timeout" else ValueError) as problem:
        asyncio.run(observe())
    assert events == ["idle", "start_debug", "release", "stop_debug", "idle"]
    assert "retirement" not in report and report["final"] == {"state": "idle"}
    if failure == "timeout":
        assert generated.smoke.cleanup_notes(problem.value) == ["stop generated debugger: OSError"]


@pytest.mark.parametrize("failed", [None, "runtime_smoke_stop", "stop_debug", "release", "retire"])
def test_exhausted_wait_cancels_only_the_admitted_run_and_observes_input_and_exit(tmp_path, monkeypatch, failed):
    import asyncio
    from types import SimpleNamespace
    from . import native_smoke_generated_pair as generated

    calls = []
    process = object()
    report = {"row": {"runId": "active", "waitRequests": [3, 4]}}

    async def exchange(peer, tool, **args):
        calls.append((tool, args))
        if failed == tool:
            raise OSError("sensitive stop failure")
        if tool == "runtime_smoke_stop":
            return 5, {"run_id": "active", "final": True}
        return 6, {"success": True}

    def release(*_):
        calls.append(("release", {}))
        if failed == "release":
            raise ValueError("sensitive input failure")

    async def retire(processes, identities):
        assert processes == [process] and identities == {process: {"pid": 42, "birth": 12.5}}
        calls.append(("retire", {}))
        return ([process], []) if failed == "retire" else ([], [{"exitCode": 0}])

    async def idle(_):
        return {"state": "idle"}

    async def observe():
        try:
            raise ValueError("observation budget")
        finally:
            desktop = SimpleNamespace(user=SimpleNamespace(GetAsyncKeyState=lambda key: 0))
            await generated.finish_generated(None, desktop, tmp_path, TEMPLATES[0], report, process, (42, 12.5))

    monkeypatch.setattr(generated.actions, "tool", exchange)
    monkeypatch.setattr(generated.actions, "check_released", release)
    monkeypatch.setattr(generated, "wait_windows_processes", retire)
    monkeypatch.setattr(generated.smoke, "idle", idle)
    with pytest.raises(ValueError, match="observation budget") as problem:
        asyncio.run(observe())
    assert calls == [("runtime_smoke_stop", {"run_id": "active"}), ("release", {}), ("stop_debug", {}), ("retire", {})]
    if failed:
        assert len(problem.value.__notes__) == 1 and "sensitive" not in problem.value.__notes__[0]
    else:
        assert report["retirement"] == {"exitCode": 0} and report["final"]["state"] == "idle"


@pytest.mark.parametrize("waits", [1, 2])
def test_generated_run_waits_for_one_admission_and_one_terminal_result(tmp_path, monkeypatch, waits):
    import asyncio

    from . import native_smoke_generated_pair as generated

    project, evidence = tmp_path / "project", tmp_path / "evidence"
    project.mkdir()
    evidence.mkdir()
    replies = [(generated.smoke.VALIDATE, {"can_run": True}),
               (generated.smoke.RUN, {"run_id": "active", "status": "RUNNING", "final": False})]
    if waits == 2:
        replies.append((generated.actions.WAIT, {"run_id": "active", "final": False, "status": "BLOCKED",
                                                 "reason": "runtime smoke wait timed out"}))
    replies.extend([(generated.actions.WAIT, {"run_id": "active", "final": True, "result": {"status": "PASS"}}),
                    (generated.smoke.RESULT, {"run_id": "active", "final": True, "status": "PASS"})])
    replies = iter(enumerate(replies, 1))

    async def exchange(_peer, name, **args):
        key, (tool, answer) = next(replies)
        assert name == tool
        if name == generated.actions.WAIT:
            assert args == {"run_id": "active", "timeout_ms": 30_000}
        return key, answer

    monkeypatch.setattr(generated.actions, "tool", exchange)
    row = {}
    asyncio.run(generated.execute(None, project, evidence, TEMPLATES[0], row))
    assert row["waitRequests"] == list(range(3, 3 + waits))
    assert row["resultRequest"] == 3 + waits


@pytest.mark.parametrize("invalid", [
    {"run_id": "other", "final": True},
    {"run_id": "active", "status": "BLOCKED", "reason": "cleanup failed", "final": False},
    {"run_id": "active", "status": "BLOCKED", "reason": "runtime smoke wait timed out", "final": False,
     "contaminated": True},
])
def test_generated_wait_refuses_unknown_or_foreign_outcomes(invalid):
    from . import native_smoke_generated_pair as generated

    with pytest.raises(ValueError, match="wait"):
        generated.actions.wait_finished(invalid, "active")


def test_pinned_release_identity_without_original_peers_cannot_count_as_coverage(tmp_path):
    (tmp_path / "identity.json").write_text(
        dumps(
            {
                "referenceReleaseCommit": RELEASE,
                "referenceWheel": {"sha256": DIGEST},
                "referenceInstallation": {"version": "0.23.17", "sha256": DIGEST},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "comparison.json").write_text(
        dumps({"status": "OBSERVED", "rows": dict.fromkeys(TEMPLATES)}), encoding="utf-8"
    )
    result = compare_generated(tmp_path)
    assert (result["status"], result["rows"], set(result["errors"])) == (
        "UNPROVEN",
        {},
        {f"{side}/{template}" for side in ("candidate", "reference") for template in TEMPLATES},
    )
