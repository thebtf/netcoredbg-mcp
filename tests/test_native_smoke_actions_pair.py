import pytest

from .native_smoke_actions_pair import (
    CLEANUP_PROFILE_CASE,
    CUE_NAMES,
    CUE_SOURCE,
    CUE_TARGET,
    PROFILE_TEARDOWN,
    check_cleanup_contamination,
    check_cue_effect,
    check_profile_refusal,
    check_wait_refusal,
)


def test_cancelled_drag_rejects_range_selection_even_with_unchanged_order():
    from .native_smoke_actions_pair import require_cancelled_selection

    probes = {phase: [{"value": {"selected_rows": [{"identity": CUE_SOURCE}]}}] for phase in ("before", "after")}
    require_cancelled_selection(probes)
    probes["after"][0]["value"]["selected_rows"].extend({"identity": name} for name in CUE_NAMES[2:5])
    with pytest.raises(ValueError, match="selected payload"):
        require_cancelled_selection(probes)


@pytest.mark.parametrize("note", ["", "Item: Virtual row 0, Column Display Index: 1"])
def test_original_empty_note_row_keeps_its_own_value(note):
    from . import native_smoke_actions_pair as actions

    row = {"index": 0, "cells": {"Name": "Virtual row 0", "Note": note}}
    assert actions.grid_window([row], [0]) == [(0, "Virtual row 0", note)]


@pytest.mark.parametrize("index, note", [
    (1, "Note 1"), (3, ""), (3, "Item: Virtual row 3, Column Display Index: 1"),
])
def test_original_note_rows_keep_their_own_text(index, note):
    from . import native_smoke_actions_pair as actions

    row = {"index": index, "cells": {"Name": f"Virtual row {index}", "Note": note}}
    assert actions.grid_window([row], [index]) == [(index, f"Virtual row {index}", note)]


@pytest.mark.parametrize("index, note", [
    (0, "Note 0"), (1, ""), (1, "Note 2"),
    (3, "Item: Virtual row 0, Column Display Index: 1"),
    (0, "Item: Virtual row 0, Column Display Index: 2"),
])
def test_note_must_be_the_original_rows_value(index, note):
    from . import native_smoke_actions_pair as actions

    row = {"index": index, "cells": {"Name": f"Virtual row {index}", "Note": note}}
    with pytest.raises(ValueError, match="Grid data"):
        actions.grid_window([row], [index])


def held_desktop(held):
    from types import SimpleNamespace

    return SimpleNamespace(
        user=SimpleNamespace(GetAsyncKeyState=lambda key: -1 if held else 0),
        foreground=lambda: 42,
    )


@pytest.mark.parametrize("held", [True, False])
def test_release_evidence_failure_never_hides_or_invents_a_release(tmp_path, monkeypatch, held):
    from types import SimpleNamespace
    from . import native_smoke_actions_pair as actions

    def refuse(path, value):
        raise OSError("evidence is unwritable")

    monkeypatch.setattr(actions.install, "save", refuse)
    peer = SimpleNamespace(next_id=1)
    if held:
        with pytest.raises(actions.smoke.InputReleaseUnconfirmed):
            actions.check_released(held_desktop(True), tmp_path, "lane", peer)
    else:
        with pytest.raises(OSError, match="evidence is unwritable"):
            actions.check_released(held_desktop(False), tmp_path, "lane", peer)


def test_release_scope_reports_a_lost_release_instead_of_the_scenario_error(tmp_path):
    from types import SimpleNamespace
    from . import native_smoke_actions_pair as actions

    peer = SimpleNamespace(next_id=1)
    with pytest.raises(actions.smoke.InputReleaseUnconfirmed) as error:
        with actions.released(held_desktop(True), tmp_path, "lane", peer):
            raise ValueError("scenario failed")
    assert isinstance(error.value.__context__, ValueError)


def test_release_scope_keeps_the_scenario_error_when_input_is_released(tmp_path):
    import json
    from types import SimpleNamespace
    from . import native_smoke_actions_pair as actions

    peer = SimpleNamespace(next_id=7)
    with pytest.raises(ValueError, match="scenario failed"):
        with actions.released(held_desktop(False), tmp_path, "lane", peer):
            raise ValueError("scenario failed")
    record = json.loads((tmp_path / "lane-desktop.json").read_bytes())
    assert record == {"heldKeys": [], "foregroundHwnd": 42,
                      "monotonicNs": record["monotonicNs"], "nextRequest": 7}


def test_stop_error_still_checks_the_fixture_debugger_state(monkeypatch):
    import asyncio
    from . import native_smoke_actions_pair as actions

    calls = []

    async def exchange(_, tool, **kwargs):
        calls.append(tool)
        if tool == "stop_debug":
            raise ValueError("stop refused")
        return len(calls), {"success": True}

    async def idle(_):
        calls.append("idle")
        return {"state": "running"}

    async def use():
        async with actions.started_fixture(None, {}):
            calls.append("body")

    monkeypatch.setattr(actions, "tool", exchange)
    monkeypatch.setattr(actions.smoke, "idle", idle)
    with pytest.raises(ValueError, match="stop refused"):
        asyncio.run(use())
    assert calls == ["start_debug", "body", "stop_debug", "idle"]


@pytest.mark.parametrize("fault", ["caret_index", "selection", "focus_within", "text"])
def test_editor_state_requires_the_receivers_actual_caret_selection_and_focus(fault):
    from . import native_smoke_actions_pair as actions

    case = next(cell for cell in actions.keyboard_cells() if cell.name == "text-read-state")
    assert isinstance(case.expected, dict)
    value = case.expected["state"]
    end = len(value.encode("utf-16-le")) // 2
    sample = {"keyboard": {"text": value, "focus": actions.EDITOR, "caretIndex": end,
                           "selectionStart": end, "selectionLength": 0}}
    row = {"name": "state", "kind": "ui.text", "value": value, "caret_index": end,
           "selection": {"start": end, "end": end}, "focus_within": True}
    transition = {"probes": {"after": [row]}}
    actions.check_probe_values(case, transition, sample, sample)
    if fault == "text":
        sample["keyboard"]["text"] = "other"
    else:
        row[fault] = {"caret_index": 0, "selection": {"start": 0, "end": end}, "focus_within": False}[fault]
    with pytest.raises(ValueError, match="editor|caret"):
        actions.check_probe_values(case, transition, sample, sample)


@pytest.mark.parametrize("failure", ["bind", "geometry"])
def test_confirmed_launch_retires_on_readiness_or_geometry_failure(monkeypatch, failure):
    import asyncio
    from types import SimpleNamespace
    from . import native_smoke_actions_pair as actions

    calls = []

    async def exchange(_, tool, **kwargs):
        calls.append(tool)
        return len(calls), {"success": True}

    async def idle(_):
        calls.append("idle")
        return {"state": "idle"}

    async def bind(_):
        if failure == "bind":
            raise ValueError("bind")
        return {"pid": 10}

    async def exercise():
        target = SimpleNamespace(peer=None, launch={}, bind=bind, identity=None)
        async with actions.bound_receiver(target, None, {}, "drag"):
            raise ValueError("geometry")

    monkeypatch.setattr(actions, "tool", exchange)
    monkeypatch.setattr(actions.smoke, "idle", idle)
    with pytest.raises(ValueError, match=failure):
        asyncio.run(exercise())
    assert calls == ["start_debug", "stop_debug", "idle"]


@pytest.mark.parametrize("pressed", [True, False])
def test_held_action_checks_release_even_when_no_terminal_can_be_read(tmp_path, monkeypatch, pressed):
    import asyncio
    from types import SimpleNamespace
    from . import native_smoke_actions_pair as actions

    desktop = SimpleNamespace(user=SimpleNamespace(GetAsyncKeyState=lambda key: -1 if pressed and key == 1 else 0),
                              owner=lambda _: 32, left_down=lambda: pressed, foreground=lambda: 42)
    monkeypatch.setattr(actions.Owned, "live", lambda _: True)
    monkeypatch.setattr(actions, "observe_capture", lambda *_: {"capture": 42})

    async def failed():
        raise ValueError("lost terminal")

    async def observe():
        await actions.held_action(failed(), desktop, (32, 1), 42, tmp_path, "cancel")

    if pressed:
        with pytest.raises(actions.smoke.InputReleaseUnconfirmed) as error:
            asyncio.run(observe())
        assert str(error.value.__context__) == "lost terminal"
    else:
        with pytest.raises(ValueError, match="lost terminal"):
            asyncio.run(observe())


@pytest.mark.parametrize("cover, hidden", [(42, False), (77, False), (77, True)])
def test_capture_owner_cannot_stand_in_for_z_order(monkeypatch, cover, hidden):
    import ctypes
    from types import SimpleNamespace
    from unittest.mock import Mock
    from . import native_smoke_actions_pair as actions

    user = Mock()
    user.GetTopWindow.return_value = cover
    user.GetWindow.return_value = 42
    user.IsWindowVisible.return_value = not hidden
    user.GetWindowThreadProcessId.return_value = 10

    def rect(hwnd, pointer):
        pointer._obj.right = pointer._obj.bottom = 200
        return True

    user.GetWindowRect.side_effect = rect
    dwm = Mock()
    dwm.DwmGetWindowAttribute.return_value = 0
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: dwm, raising=False)
    desk = SimpleNamespace(user=user, owner=lambda handle: 4)
    record = actions.covering_window(desk, 42, actions.wintypes.POINT(50, 50))
    if cover == 42 or hidden:
        assert record is None
    else:
        assert record["hwnd"] == cover and record["thread"] == 10 and record["pid"] == 4


@pytest.mark.parametrize("fault", [None, "unreleased", "changed", "failure"])
def test_held_bracket_captures_release_last_even_on_failure(tmp_path, monkeypatch, fault):
    import asyncio
    from types import SimpleNamespace
    from . import native_smoke_actions_pair as actions

    order = []
    peer = SimpleNamespace(next_id=52)
    mutable = tmp_path / "original"
    mutable.write_text("original", encoding="utf-8")
    identity = (7, 123)
    desktop = SimpleNamespace(left_down=lambda: fault == "unreleased", owner=lambda hwnd: 7)
    monkeypatch.setattr(actions.Owned, "live", lambda key: key == identity or None)
    monkeypatch.setattr(actions.install, "save", lambda path, value: order.append(path.name))
    monkeypatch.setattr(actions, "unchanged_decoy", lambda *_: order.append("checked"))

    async def foreign(_, evidence, label, client):
        order.append(label + "-decoy")

    async def execute():
        if fault == "changed":
            desktop.owner = lambda hwnd: 8
        if fault == "failure":
            raise ValueError("no terminal")
        return "terminal"

    async def action(operation, *args):
        return await operation, [1, 2]

    def release(*args):
        order.append("release")
        if desktop.left_down():
            raise actions.smoke.InputReleaseUnconfirmed("unreleased")

    monkeypatch.setattr(actions, "foreign_sample", foreign)
    monkeypatch.setattr(actions, "held_action", action)
    monkeypatch.setattr(actions, "check_released", release)
    run = actions.held_bracket(peer, desktop, None, tmp_path, "drag", identity, 23, mutable, execute)
    if fault is None:
        assert asyncio.run(run) == ("terminal", "original", "original", [1, 2])
        assert order == ["drag-before.json", "drag-before-decoy", "drag-after.json", "drag-after-decoy", "checked", "release"]
    else:
        with pytest.raises(actions.smoke.InputReleaseUnconfirmed if fault == "unreleased" else ValueError):
            asyncio.run(run)
        assert order[-1] == "release"


@pytest.mark.parametrize("idle", [True, False])
def test_bad_relaunch_never_skips_the_final_debugger_check(monkeypatch, tmp_path, idle):
    import asyncio
    from . import native_smoke_actions_pair as actions

    async def execute(*args):
        return {"completed_steps": [], "status": "FAIL"}, "first"

    async def state(_):
        return {"requestId": 17, "state": "idle" if idle else "running"}

    monkeypatch.setattr(actions, "execute", execute)
    monkeypatch.setattr(actions.smoke, "idle", state)
    report = {"issues": [], "rows": {}}
    run = actions.observe_relaunch(None, tmp_path / "provider", tmp_path / "wpf", tmp_path, tmp_path, tmp_path, report)
    if idle:
        asyncio.run(run)
        assert report["issues"] and not report["rows"][actions.RELAUNCH]["observed"]
    else:
        with pytest.raises(ValueError, match="return to idle"):
            asyncio.run(run)
    assert report["rows"][actions.RELAUNCH]["idleRequest"] == 17


def test_two_launch_plan_uses_the_released_stop_adapter(tmp_path):
    from netcoredbg_mcp.session.runtime_smoke_schema import validate_plan
    from .native_smoke_actions_pair import relaunch_plan

    plan = relaunch_plan(tmp_path / "ProviderAttachFixture.dll", tmp_path / "WpfSmokeApp.dll", tmp_path)
    assert validate_plan(plan) == []
    plan["steps"][1] = {"op": "debug.stop"}
    assert "steps[1].op is not accepted: debug.stop" in validate_plan(plan)


def test_relaunch_does_not_accept_the_previous_window_or_an_unconfirmed_stop():
    from .native_smoke_actions_pair import check_relaunch

    names = ["launch", "ui.ensure_connected", "ui.text.assert", "debug.stop", "launch", "ui.text.assert"]
    steps = [{"name": name, "status": "PASS"} for name in names]
    steps[2]["result"] = {"matched": True, "text": "Pointer target"}
    steps[5]["result"] = {"matched": True, "text": "Invoke Me"}
    result = {"status": "PASS", "cleanup": {"status": "PASS"}, "failed_assertions": [], "completed_steps": steps}
    check_relaunch(result)
    steps[3]["status"] = "BLOCKED"
    with pytest.raises(ValueError, match="stop and relaunch"):
        check_relaunch(result)
    steps[3]["status"] = "PASS"
    steps[5]["result"] = steps[2]["result"]
    with pytest.raises(ValueError, match="different launch"):
        check_relaunch(result)


def test_baseline_publishes_one_settled_observation(tmp_path):
    import asyncio
    import json
    from types import SimpleNamespace
    from .native_smoke_actions_pair import Receiver

    class ReceiverHistory(Receiver):
        async def sample(self, label, *, command=None):
            assert label is None
            return {"pointer": {"buttonClicks": next(self.counts)}}

    receiver = ReceiverHistory.__new__(ReceiverHistory)
    receiver.counts = iter((0, 0, 1))
    receiver.peer = SimpleNamespace(next_id=12)
    receiver.evidence = tmp_path
    running = SimpleNamespace(done=lambda: False)
    result = asyncio.run(receiver.observe_invoke("baseline", running))
    saved = json.loads((tmp_path / "baseline-after.json").read_bytes())
    assert saved["observation"] == result == {"pointer": {"buttonClicks": 1}}
    assert saved["nextRequest"] == 12
    receiver.counts = iter((2,))
    with pytest.raises(ValueError, match="more than once"):
        asyncio.run(receiver.observe_invoke("duplicate", running))
    assert not (tmp_path / "duplicate-after.json").exists()


def held_observations():
    order = list(CUE_NAMES)
    order.remove(CUE_SOURCE)
    order.insert(order.index(CUE_TARGET) + 1, CUE_SOURCE)
    order = ">".join(order)
    file = f"drag-reorder={CUE_SOURCE}->{CUE_TARGET};selected={CUE_SOURCE};order={order}"
    receipt = (
        f"WpfWorkflow DragReorder sourceIdentity={CUE_SOURCE} targetIdentity={CUE_TARGET} "
        f"edgeScrollDirection=down dropOriginTarget={CUE_TARGET} dropBoundsTarget={CUE_TARGET} "
        f"orderFingerprint={order}"
    )
    action = {
        "result": {
            "dispatch_outcome": "dropped",
            "route_evidence": {"target_identity": CUE_TARGET, "resolved_direction": "down"},
            "drop_ensure_visible_result": {"already_visible": False, "attempts": [{"step": 0}]},
            "selected_payload": {"before": [CUE_SOURCE], "after": [CUE_SOURCE], "preserved": True},
            "cleanup": {"pointer_cleanup": {"left_button_released": True}},
        }
    }
    probes = {
        "before": [{"value": {"visible_rows": [{"identity": CUE_SOURCE}]}}],
        "after": [{}, {"value": receipt}],
    }
    return action, probes, file


def test_held_drag_rejects_success_when_the_real_receiver_did_not_reorder():
    action, probes, file = held_observations()
    with pytest.raises(ValueError, match="fixture did not publish its own drop"):
        check_cue_effect("drag-held-grid-reveal", action, probes, file, "unmodified", [1])


def test_held_drag_can_confirm_exact_original_receiver_and_row_order():
    action, probes, file = held_observations()
    check_cue_effect("drag-held-grid-reveal", action, probes, "unmodified", file, [1])


def test_held_drag_rejects_wrong_drop_origin_even_with_the_right_file_order():
    action, probes, file = held_observations()
    receipt = probes["after"][1]
    receipt["value"] = receipt["value"].replace(
        f"dropOriginTarget={CUE_TARGET}", "dropOriginTarget=neighbor"
    )
    with pytest.raises(ValueError, match="receiver status and persisted file"):
        check_cue_effect("drag-held-grid-reveal", action, probes, "unmodified", file, [1])


def test_profile_cleanup_must_attempt_explicit_and_default_on_the_same_run():
    reason = f"adapter unavailable: {PROFILE_TEARDOWN}"
    failure = {
        "kind": PROFILE_TEARDOWN,
        "reason": reason,
        "result": {
            "status": "BLOCKED",
            "reason": reason,
            "requested": {"adapter": PROFILE_TEARDOWN},
        },
    }
    transition = {
        "id": CLEANUP_PROFILE_CASE,
        "status": "PASS",
        "actions": [{"status": "PASS", "kind": "ui.noop"}],
    }
    result = {
        "run_id": "cleanup-run",
        "status": "FAIL",
        "cases": [
            {"id": CLEANUP_PROFILE_CASE, "status": "PASS", "transitions": [transition]},
        ],
        "cleanup": {
            "status": "FAIL",
            "isolated_profiles_torn_down": 0,
            "attempted": [f"{PROFILE_TEARDOWN}:isolated", f"{PROFILE_TEARDOWN}:auto"],
            "failures": [failure, failure],
        },
    }
    check_profile_refusal(result, "cleanup-run")
    result["cleanup"]["attempted"].reverse()
    with pytest.raises(ValueError, match="reverse order"):
        check_profile_refusal(result, "cleanup-run")


@pytest.mark.parametrize("request_ms", ["600", 600.0])
def test_wait_requires_matching_operand_and_independent_elapsed_time(request_ms):
    from .native_smoke_actions_pair import check_wait_duration

    operands = {"kind": "wait", "idle_ms": request_ms}
    reported = {"idle_ms": 600, "duration_ms": 593}
    check_wait_duration("timed", reported, operands, 605_000_000)
    for wrong in ({"idle_ms": "600"}, {"idle_ms": 0}, {"duration_ms": 62}, {"duration_ms": True}):
        with pytest.raises(ValueError):
            check_wait_duration("timed", {**reported, **wrong}, operands, 605_000_000, reference=True)
    for elapsed in (None, True, 40_000_000):
        with pytest.raises(ValueError, match="execution interval"):
            check_wait_duration("timed", reported, operands, elapsed, reference=True)
    with pytest.raises(ValueError, match="execution interval"):
        check_wait_duration("timed", reported, operands, 588_000_000)
    check_wait_duration("timed", reported, operands, 588_000_000, reference=True)


@pytest.mark.parametrize("duration", [46, 47])
def test_short_reference_wait_is_not_accepted_on_wall_time_alone(duration):
    from .native_smoke_actions_pair import check_wait_duration

    with pytest.raises(ValueError, match="below 50 ms"):
        check_wait_duration("short", {"idle_ms": 60, "duration_ms": duration}, {"idle_ms": "60"},
                            62_000_000, reference=True)


def test_oversized_wait_must_expire_without_completing_an_action():
    result = {
        "run_id": "same",
        "status": "IMPASSE",
        "reason": "elapsed time budget exhausted",
        "action_count": 0,
        "cleanup": {"status": "PASS"},
        "cases": [],
    }
    check_wait_refusal("wait-refuses-ceiling", result, "same", deadline=True)
    result["action_count"] = 1
    with pytest.raises(ValueError, match="expire before completing"):
        check_wait_refusal("wait-refuses-ceiling", result, "same", deadline=True)


def test_cleanup_hold_does_not_count_an_old_run_as_a_new_refusal():
    result = {
        "status": "BLOCKED",
        "contaminated": True,
        "run_created": False,
        "run_id": "old",
        "reason": "runtime smoke cleanup is unconfirmed",
    }
    with pytest.raises(ValueError, match="before allocating a run"):
        check_cleanup_contamination(result, None, {}, "cleanup-profile-teardown-following-noop")
