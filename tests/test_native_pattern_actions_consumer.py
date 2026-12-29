import pytest

from .native_pattern_actions_consumer import FALLBACK_SELECTION_ERROR, NATIVE_SELECTION_ERROR, require_effect, require_receiver, selection_refusal
from .native_window_discovery_consumer import ObservationError

BASE = {
    "checked": False, "invokeCount": 0, "buttonPointerCount": 0, "replacementInvokeCount": 0,
    "expanded": False,
    "checkedCount": 0,
    "uncheckedCount": 0,
    "expandedCount": 0,
    "collapsedCount": 0, "value": 0, "valueChangedCount": 0, "selected": [], "selectionChangedCount": 0,
}


def test_owned_named_toggle_fixture_can_be_armed_and_restored(tmp_path):
    import json

    from .native_pattern_actions_consumer import PatternOracle

    oracle = PatternOracle(tmp_path, "wpf", edges=True)
    destination = tmp_path / "command.json"
    assert oracle.send("share-toggle-name") == 1
    assert json.loads(destination.read_text(encoding="utf-8")) == {"seq": 1, "action": "share-toggle-name"}
    assert oracle.send("restore-toggle-name") == 2
    assert json.loads(destination.read_text(encoding="utf-8")) == {"seq": 2, "action": "restore-toggle-name"}


@pytest.mark.asyncio
async def test_avalonia_fallback_toggles_by_name_and_type_inside_its_scope(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from . import native_pattern_actions_consumer as patterns

    oracle = patterns.PatternOracle(tmp_path, "avalonia", edges=True)
    selected = {**BASE, "selected": [2]}
    observed = selected.copy()
    requests = []

    async def call(_wire, tool, args):
        requests.append((tool, args))
        if tool != "ui_toggle" or "xpath" in args:
            error = patterns.UNSUPPORTED if tool != "ui_toggle" else patterns.NO_XPATH
            return SimpleNamespace(error=error, envelope={"state": "running", "error": error})
        observed["checked"] = not observed["checked"]
        observed["checkedCount" if observed["checked"] else "uncheckedCount"] += 1
        return SimpleNamespace(error=None, body={"toggled": True, "name": "Pattern option", "controlType": "CheckBox",
            "automationId": "PatternToggle", "newState": "On" if observed["checked"] else "Off"})

    async def sample(_bound, _next_request):
        return observed.copy()

    monkeypatch.setattr(patterns, "call", call)
    monkeypatch.setattr(oracle, "sample", sample)
    calls = {tool: [] for tool in ("ui_toggle", "ui_expand", "ui_collapse")}
    facts = {tool: [] for tool in calls}
    after = await patterns.observe_patterns(SimpleNamespace(next_id=1), oracle, {}, selected, calls, facts, True,
                                            lambda *_args, **_kwargs: None, named_toggle=True)
    assert requests[0] == ("ui_toggle", {"name": "Pattern option", "control_type": "CheckBox", "root_id": "PatternToggleScope"})
    assert facts["ui_toggle"][0]["before"] is False and facts["ui_toggle"][0]["after"] is True
    assert after == {**selected, "checked": True, "checkedCount": 2, "uncheckedCount": 1}


@pytest.mark.parametrize(("card", "mode", "dispatch", "layout", "owner", "accepted"), [
    ("NCD-006", "qualification", "qualification", "integrated", "current", True),
    ("NCD-006", "qualification", "diagnostic", "integrated", "current", True),
    ("NCD-006", "qualification", "diagnostic", "integrated", "other-run", False),
    ("NCD-030", "qualification", "qualification", "standalone", "current", True),
    ("NCD-030", "owned-reads", "", "standalone", "current", True),
    ("NCD-006", "qualification", "qualification", "standalone", "current", False),
    ("NCD-030", "qualification", "qualification", "integrated", "current", False),
    ("NCD-006", "qualification", "qualification", "integrated", "other-run", False),
    ("NCD-006", "preflight", "qualification", "integrated", "current", False),
    ("NCD-006", "qualification", "preflight", "integrated", "current", False),
    ("NCD-029", "qualification", "qualification", "standalone", "current", False),
])
def test_fallback_witness_admits_only_its_routes_frozen_site(tmp_path, card, mode, dispatch, layout, owner, accepted):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from .native_ui_qualification_pair import WORK_NAME

    scratch = tmp_path / "native-replacement-17-1"
    base = scratch if owner == "current" else tmp_path / "native-replacement-18-1"
    site = (base / (WORK_NAME if layout == "integrated" else "installed-read")
            / "released/env/Lib/site-packages")
    site.mkdir(parents=True)
    scratch.mkdir(exist_ok=True)
    witness = Path(__file__).with_name("native_pywinauto_invoke_witness.py")
    env = dict(os.environ, GITHUB_ACTIONS="true", GITHUB_REPOSITORY="thebtf/netcoredbg-mcp",
               GITHUB_SHA="c" * 40, GITHUB_RUN_ID="17", GITHUB_RUN_ATTEMPT="1",
               RUNNER_ENVIRONMENT="github-hosted", RUNNER_OS="Windows", RUNNER_ARCH="X64",
               RUNNER_TEMP=str(tmp_path), PARITY_SCRATCH=str(scratch), PARITY_CARD=card, PARITY_MODE=mode,
               PARITY_DISPATCH_MODE=dispatch, CANDIDATE_MODE=dispatch,
               CANDIDATE_SCOPE="candidate-ui" if dispatch == "diagnostic" else "",
               CANDIDATE_RUN="123/1" if dispatch == "diagnostic" else "",
               PARITY_RUN_TITLE=("Candidate diagnostic / candidate-ui / windows-x64"
                                 if dispatch == "diagnostic" else "Native replacement / NCD-006"))
    probe = """
import runpy, sys
from pathlib import Path
check = runpy.run_path(sys.argv[1])['require_reference_site']
sys.platform = 'win32'
try:
    admitted = check(sys.argv[2])
except ValueError as exc:
    print(exc)
    sys.exit(3)
assert admitted == Path(sys.argv[2]).resolve(strict=True)
"""
    result = subprocess.run([sys._base_executable, "-I", "-S", "-c", probe, str(witness), str(site)],
                            env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == (0 if accepted else 3), result.stdout + result.stderr


def test_assembled_witness_rejects_replayed_or_relabelled_reference(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from .test_native_ui_qualification_pair import assembly_inputs

    env = assembly_inputs(tmp_path)
    scratch = Path(env["PARITY_SCRATCH"])
    site = scratch / "installed-ui-qualification/released/env/Lib/site-packages"
    site.mkdir(parents=True)
    witness = Path(__file__).with_name("native_pywinauto_invoke_witness.py")
    probe = """
import runpy, sys
sys.platform = 'win32'
runpy.run_path(sys.argv[1])['require_reference_site'](sys.argv[2])
"""
    for overrides, code in (({}, 0), ({"CANDIDATE_RUN": "76/1"}, 1), ({"CANDIDATE_SCOPE": ""}, 1),
                            ({"PARITY_RUN_TITLE": "Native replacement / NCD-006"}, 1)):
        result = subprocess.run(
            [sys._base_executable, "-I", "-S", "-B", "-c", probe, str(witness), str(site)],
            env={**os.environ, **env, **overrides}, capture_output=True, text=True, timeout=5,
        )
        assert result.returncode == code, result.stdout + result.stderr
        if code:
            assert "ValueError:" in result.stderr


def test_fallback_witness_processes_reference_site_pth_before_uia_import(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    site = tmp_path / "site-packages"
    (site / "win32").mkdir(parents=True)
    (site / "pywin32.pth").write_text("win32\n", encoding="ascii")
    (site / "win32/win32api.py").write_text("PTH_SENTINEL = 'pinned pywin32'\n", encoding="ascii")
    (site / "pywinauto.py").write_text("from win32api import PTH_SENTINEL\nraise RuntimeError(PTH_SENTINEL)\n", encoding="ascii")
    witness = Path(__file__).with_name("native_pywinauto_invoke_witness.py")
    probe = """
import runpy, sys
from pathlib import Path
witness, site_packages = sys.argv[1:]
main = runpy.run_path(witness)['main']
main.__globals__['require_reference_site'] = lambda _: Path(site_packages)
sys.argv = [witness, site_packages, '47', '200', '500', '{"automation_id":"PatternInvoke"}']
try:
    main()
except RuntimeError as exc:
    assert str(exc) == 'pinned pywin32'
else:
    raise AssertionError('witness did not enter the pinned UIA import')
"""
    result = subprocess.run([sys._base_executable, "-I", "-S", "-c", probe, str(witness), str(site)],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_retained_observer_owns_replies_and_does_not_outlive_the_journey(monkeypatch, cancel):
    import asyncio
    import sys

    from . import native_pattern_actions_consumer as patterns

    child_code = """
import json, os, sys, time
for i, command in enumerate(sys.stdin, 1):
    assert command.strip() == 'read'
    print(json.dumps({'readerPid': os.getpid(), 'sequence': i}), flush=True)
if sys.argv[1] == 'True':
    time.sleep(60)
"""
    # Launch the real interpreter directly, not the Windows venv redirector.
    command = [sys._base_executable, "-I", "-c", child_code, str(cancel)]
    monkeypatch.setattr(patterns, "owned_pattern_command", lambda *_: command)
    spawn = asyncio.create_subprocess_exec
    draining = asyncio.Event()
    child = None

    async def track(*args, **kwargs):
        nonlocal child
        child = await spawn(*args, **kwargs)
        communicate = child.communicate

        async def mark_drain():
            draining.set()
            return await communicate()

        child.communicate = mark_drain
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", track)

    async def journey():
        async with patterns.retained_selector_observer({}) as read:
            replies = [await read() for _ in range(3)]
            assert replies == [{"readerPid": child.pid, "sequence": seq} for seq in range(1, 4)]

    task = asyncio.create_task(journey())
    try:
        await asyncio.wait_for(draining.wait(), 5)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert child.returncode is not None, "the cancelled journey leaked its observer"
        else:
            await task
            assert child.returncode == 0
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if child is not None and child.returncode is None:
            child.kill()
            await child.communicate()


@pytest.mark.parametrize("integrated", [False, True])
def test_paired_winforms_keeps_false_reference_success_distinct_from_a_real_replacement(monkeypatch, integrated):
    import asyncio
    from types import SimpleNamespace

    from . import native_pattern_actions_consumer as patterns

    if integrated:
        monkeypatch.setenv("PARITY_CARD", "NCD-006")
        monkeypatch.setenv("PARITY_MODE", "qualification")
        monkeypatch.delenv("PROVIDER_SLICE", raising=False)
    else:
        monkeypatch.setenv("PROVIDER_SLICE", "selection-removal")
    before = {**BASE, "selected": [2]}
    samples = iter((before, {**before, "selected": [0, 2], "selectionChangedCount": 1},
                    {**before, "selected": [0, 2], "selectionChangedCount": 1},
                    {**before, "selected": [0, 2], "selectionChangedCount": 1},
                    {**before, "selected": [0, 1, 2], "selectionChangedCount": 2},
                    {**before, "selected": [0, 1, 2], "selectionChangedCount": 2}))
    observed = []

    async def snapshot(*_args, **_kwargs):
        controls = next(samples)
        return {"patternControls": controls, "nativeListSelection": controls["selected"], "winFormsAssemblyMajor": 10}

    async def list_patterns(*_args):
        observed.append("pattern admitted")

    async def call(_wire, _tool, args):
        indices = args["indices"]
        if 99 in indices:
            return SimpleNamespace(error="Index 99 out of range (0..2)")
        body = dict(selected=len(indices), selected_count=len(indices), automationId=patterns.LIST,
                    indices=indices, mode=args.get("mode", "replace").lower(), method="SelectionItemPattern")
        return SimpleNamespace(error=None, body=body, envelope=body)

    monkeypatch.setattr(patterns, "require_list_patterns", list_patterns)
    monkeypatch.setattr(patterns, "call", call)
    recorder = SimpleNamespace(side="reference", record=lambda _key, _message, facts, _calls: observed.append(facts))
    variant = {"winforms10": True} if integrated else {}
    asyncio.run(patterns.observe_winforms_list_replacement(SimpleNamespace(next_id=1), recorder,
                SimpleNamespace(snapshot=snapshot), {}, before, lambda *_: None, **variant))
    assert observed[0] == "pattern admitted"
    assert observed[1]["cases"][0] == {"before": [2], "after": [0, 2],
        "request": {"automation_id": patterns.LIST, "indices": [0]},
        "difference": "released-provider-kept-old-selection"}
    assert observed[1]["cases"][-1]["after"] == [0, 1, 2]


@pytest.mark.asyncio
async def test_refused_sibling_switch_never_dispatches_invoke(monkeypatch):
    from types import SimpleNamespace

    from . import native_pattern_actions_consumer as patterns

    calls, brackets = [], []
    sibling = {"handle": "2220", "controls": BASE}

    async def sample(_oracle, action, *_args, original_visible):
        assert action == "show-pattern-sibling" and original_visible
        return BASE, sibling

    async def call(_wire, name, args):
        calls.append((name, args))
        return SimpleNamespace(error="No top-level window matches", body={})

    async def bracket():
        return 1, {}

    monkeypatch.setattr(patterns, "read_observation", lambda _directory: {"seq": 1})
    monkeypatch.setattr(patterns, "pattern_sibling_sample", sample)
    monkeypatch.setattr(patterns, "call", call)
    monkeypatch.setattr(patterns, "require_fresh_pair", lambda _before, after, _bound: after[1])
    monkeypatch.setattr(patterns, "witness_log", lambda _path, stage, _sample, **_ctx: brackets.append(stage))
    recorder = SimpleNamespace(framework="winforms", cell="primary")
    with pytest.raises(ObservationError, match="stock provider did not select"):
        await patterns.observe_selected_sibling(SimpleNamespace(next_id=2), recorder, None, {},
                SimpleNamespace(directory=None, bracket=bracket))
    assert calls == [("ui_switch_window", {"name": "Pattern sibling"})]
    assert brackets == ["before-selected-sibling", "after-selected-sibling"]


def test_idless_observation_requires_explicit_empty_id_and_independent_nonphysical_receiver():
    from .native_pattern_actions_consumer import IDLESS_NAME, named_receiver
    row = dict(name=IDLESS_NAME, automationId="", supportsInvoke=True, hitTestVisible=False, focusable=False,
               activations=0, replacementActivations=0, duplicateActivations=0, replaced=False, pointerDown=0, keyDown=0)
    assert named_receiver({"namedButton": row})["automationId"] == ""
    for key, value in (("automationId", None), ("automationId", "generated-id"), ("supportsInvoke", False),
                       ("hitTestVisible", True), ("focusable", True), ("activations", True)):
        with pytest.raises(ObservationError):
            named_receiver({"namedButton": {**row, key: value}})
    with pytest.raises(ObservationError):
        named_receiver({"namedButton": {k: v for k, v in row.items() if k != "automationId"}})


def test_duplicate_action_requires_the_ambiguity_error_and_both_unchanged_receivers():
    from .native_pattern_actions_consumer import AMBIGUOUS, require_duplicate_refusal
    source = {"patternControls": BASE, "otherPatternControls": dict(BASE)}
    require_duplicate_refusal(source, source, AMBIGUOUS)
    for label in source:
        with pytest.raises(ObservationError):
            require_duplicate_refusal(source, {**source, label: {**BASE, "checkedCount": 1}}, AMBIGUOUS)
    for error in (None, "not found", "result unknown"):
        with pytest.raises(ObservationError):
            require_duplicate_refusal(source, source, error)
    with pytest.raises(ObservationError):
        require_duplicate_refusal(source, {"patternControls": BASE}, AMBIGUOUS)


@pytest.mark.parametrize("tool,arguments,before,bad", [
    ("ui_select_items", {"indices": [0]}, {"selected": [1]}, {"selected": [0]}),
    ("ui_collapse", {}, {"expanded": True}, {"expanded": False}),
    ("ui_expand", {}, {"expanded": False}, {"expanded": True}),
    ("ui_set_value", {"value": 3}, {"value": 3.5}, {"value": 3}),
])
def test_a_no_op_cannot_demonstrate_a_duplicate_refusal(tool, arguments, before, bad):
    from .native_pattern_actions_consumer import require_observable_duplicate_attempt

    receiver = {**BASE, **before}
    controls = {"patternControls": receiver, "otherPatternControls": dict(receiver)}
    require_observable_duplicate_attempt(controls, tool, arguments)
    for key in controls:
        with pytest.raises(ObservationError, match=f"would be a no-op on {key}"):
            require_observable_duplicate_attempt({**controls, key: {**receiver, **bad}}, tool, arguments)


@pytest.mark.parametrize("gap", [None, "already-present", "reset", "input", "stale"])
def test_adding_a_duplicate_preserves_the_original_lifetime_counters(gap):
    from .native_pattern_actions_consumer import require_late_duplicate

    original = {**BASE, "invokeCount": 3, "checkedCount": 1, "checked": True}
    before = {"seq": 10, "patternControls": original, "input": {"mainPointer": 0}}
    after = {**before, "seq": 11, "otherPatternControls": dict(BASE)}
    if gap == "already-present":
        before["otherPatternControls"] = dict(BASE)
    elif gap == "reset":
        after["patternControls"] = dict(BASE)
    elif gap == "input":
        after["input"] = {"mainPointer": 1}
    elif gap == "stale":
        after["seq"] = 10
    if gap is None:
        require_late_duplicate(before, after)
    else:
        with pytest.raises(ObservationError):
            require_late_duplicate(before, after)


def test_three_state_result_requires_one_real_transition_and_no_sibling_effect():
    from .native_pattern_actions_consumer import require_tri_transition
    old = {**BASE, "edges": {"triState": "On", "triTransitions": 0, "readOnlyValue": 4}}
    changed = {**old, "edges": {**old["edges"], "triState": "Indeterminate", "triTransitions": 1}}
    reply = {"automationId": "PatternTriState", "controlType": "CheckBox", "toggled": True, "newState": "Indeterminate"}
    require_tri_transition(old, changed, reply)
    for bad in (old, {**changed, "checked": True}, {**changed, "edges": {**changed["edges"], "triTransitions": 2}}):
        with pytest.raises(ObservationError):
            require_tri_transition(old, bad, reply)
    with pytest.raises(ObservationError):
        require_tri_transition(old, changed, {**reply, "newState": "Off"})


@pytest.mark.parametrize("gap", [None, "duplicate", "foreign", "before-reply", "false-success", "no-effect", "input"])
def test_held_invoke_requires_one_owned_click_and_an_unknown_reply(gap):
    from .native_pattern_actions_consumer import HELD_INVOKE, HELD_INVOKE_UNKNOWN, require_held_invoke_effect

    identity = {"token": "this-case", "pid": 47, "ordinal": 1}
    effect = {**identity, "automationId": HELD_INVOKE, "runtime": "8.0.34", "wpf": "8.0.34+build"}
    before = {**BASE, "edges": {"pointerDown": 0, "keyDown": 0}}
    after = {**before, "invokeCount": 1}
    reply = {"error": HELD_INVOKE_UNKNOWN, "message": "Error: " + HELD_INVOKE_UNKNOWN}
    returned = {"released": True}
    if gap == "foreign":
        effect["pid"] = 48
    elif gap == "before-reply":
        returned["released"] = False
    elif gap == "false-success":
        reply["data"] = {"invoked": True}
    elif gap == "duplicate":
        after["invokeCount"] = 2
    elif gap == "no-effect":
        after["invokeCount"] = 0
    elif gap == "input":
        after["edges"] = {"pointerDown": 1, "keyDown": 0}
    if gap is None:
        require_held_invoke_effect(before, after, reply, effect, identity, returned)
    else:
        with pytest.raises(ObservationError):
            require_held_invoke_effect(before, after, reply, effect, identity, returned)


def test_terminal_hold_is_one_more_activation_without_resetting_running_counters():
    from .native_pattern_actions_consumer import HELD_INVOKE, HELD_INVOKE_UNKNOWN, require_held_invoke_effect

    identity = {"token": "case", "pid": 47, "ordinal": 1}
    effect = {**identity, "automationId": HELD_INVOKE, "runtime": "8.0.34", "wpf": "8.0.34+build"}
    before = {**BASE, "invokeCount": 4, "selectionChangedCount": 3, "selected": [1, 2]}
    after = {**before, "invokeCount": 5}
    error = {"code": 0, "message": HELD_INVOKE_UNKNOWN}
    require_held_invoke_effect(before, after, error, effect, identity, {"released": True}, cancelled=True)
    with pytest.raises(ObservationError, match="expected.*observed"):
        require_held_invoke_effect(before, {**after, "invokeCount": 1}, error, effect, identity,
                                   {"released": True}, cancelled=True)


def test_cancellation_after_a_click_cannot_be_reported_as_ordinary_cancellation():
    from .native_pattern_actions_consumer import HELD_INVOKE, HELD_INVOKE_UNKNOWN, require_held_invoke_effect

    receipt = {"token": "case", "pid": 47, "ordinal": 1}
    effect = {**receipt, "automationId": HELD_INVOKE, "runtime": "8.0.34", "wpf": "8.0.34+build"}
    after = {**BASE, "invokeCount": 1}
    require_held_invoke_effect(BASE, after, {"code": 0, "message": HELD_INVOKE_UNKNOWN}, effect, receipt,
                               {"released": True}, cancelled=True)
    with pytest.raises(ObservationError, match="hid the possible action effect"):
        require_held_invoke_effect(BASE, after, {"code": 0, "message": "Request cancelled"}, effect, receipt,
                                   {"released": True}, cancelled=True)


@pytest.mark.parametrize("framework,fallback", [("wpf", False), ("winforms", True)])
def test_ordinary_selection_journey_refuses_a_self_consistent_second_selected_row(monkeypatch, framework, fallback):
    import asyncio
    from types import SimpleNamespace

    from . import native_pattern_actions_consumer as patterns

    receiver = {**BASE, "selected": [0, 2]}
    second = {"index": 2, "automationId": "" if framework == "winforms" else "PatternItem2",
              "controlType": "ListItem", "name": "Pattern item 2"}
    if not fallback:
        second.update(selected=True, selected_count=2, method="SelectionPattern")

    async def call(_wire, name, _arguments):
        assert name == "ui_get_selected_item", "the journey continued after observing the wrong receiver"
        return SimpleNamespace(body=second, error=None)

    async def sample(_bound, _next_request):
        return receiver

    monkeypatch.setattr(patterns, "call", call)
    wire, oracle = SimpleNamespace(next_id=7), SimpleNamespace(sample=sample)
    with pytest.raises(ObservationError, match="wrong first selected receiver"):
        asyncio.run(patterns.observe_selection(wire, oracle, {}, receiver, {"ui_get_selected_item": []},
                                               {"ui_get_selected_item": []}, fallback, "candidate", lambda *_: None, framework))


@pytest.mark.parametrize("fallback", [False, True])
def test_selected_row_refuses_false_empty_on_either_backend(fallback):
    from .native_pattern_actions_consumer import selected_row_evidence

    reply = {"index": -1, "name": "", "automationId": "", "controlType": ""}
    if not fallback:
        reply.update(selected=False, selected_count=0, method="SelectionItemPatternScan")
    assert selected_row_evidence(reply, [], fallback, "avalonia") == reply
    with pytest.raises(ObservationError, match="wrong first selected receiver"):
        selected_row_evidence(reply, [2], fallback, "avalonia")


def test_released_invoke_uses_only_the_proved_selectors_on_the_exact_bound_window():
    from .native_pattern_actions_consumer import can_invoke_released_button, require_invoke_window

    bound = {"pid": 47, "started": "1200", "windows": {"main": {"hwnd": "6500"}}}
    target = {"automationId": "PatternInvoke", "name": "Pattern action", "type": "ControlType.Button",
              "enabled": True, "hasPattern": True}
    button = {"roots": 1, "ids": 1, "names": 1, "scoped": 1, "receiver": target}
    proof = {"pid": 47, "started": "1200", "hwnd": "6500", "button": button}
    require_invoke_window(proof, bound)
    for wrong in ({**proof, "started": "1201"}, {**proof, "hwnd": "6510"}, {**proof, "pid": 48}):
        with pytest.raises(ObservationError, match="does not concern the owned window"):
            require_invoke_window(wrong, bound)
    by_id = {"automation_id": "PatternInvoke"}
    by_name = {"name": "Pattern action"}
    scoped = {**by_name, "root_id": "PatternGroup"}
    collision = {**proof, "button": {**button, "names": 2}}
    assert can_invoke_released_button(collision, by_id)
    assert not can_invoke_released_button(collision, by_name)
    assert can_invoke_released_button(proof, scoped)
    for wrong in ({**button, "roots": 0}, {**button, "scoped": 0}, {**button, "receiver": None},
                  {**button, "receiver": {**target, "hasPattern": False}}):
        assert not can_invoke_released_button({**proof, "button": wrong}, scoped)


@pytest.mark.parametrize(("initial_counts", "replacement", "reads", "error"), [
    ({"roots": 0, "scoped": 0}, {}, 1, None),
    ({"roots": 2, "scoped": 0}, {}, 0, "unconfirmed"),
    ({"roots": 0, "scoped": 0}, {"started": "1201"}, 1, "owned window"),
    ({"roots": 0, "scoped": 0}, {"button": {"roots": 0, "scoped": 0}}, 1, "unconfirmed"),
])
def test_scoped_reference_invoke_reobserves_only_the_missing_owned_root(initial_counts, replacement, reads, error):
    import asyncio

    from .native_pattern_actions_consumer import require_released_invoke

    bound = {"pid": 47, "started": "1200", "windows": {"main": {"hwnd": "6500"}}}
    target = {"automationId": "PatternInvoke", "name": "Pattern action", "type": "ControlType.Button",
              "enabled": True, "hasPattern": True}
    button = {"roots": 1, "ids": 1, "names": 1, "scoped": 1, "receiver": target}
    stable = {"pid": 47, "started": "1200", "hwnd": "6500", "button": button}
    first = {**stable, "button": {**button, **initial_counts}}
    selector = {"name": "Pattern action", "control_type": "Button", "root_id": "PatternGroup"}
    refreshes = []

    async def refresh():
        refreshes.append(True)
        return {**stable, **replacement, "button": {**button, **replacement.get("button", {})}}

    if error is None:
        asyncio.run(require_released_invoke(first, selector, bound, refresh))
    else:
        with pytest.raises(ObservationError, match=error):
            asyncio.run(require_released_invoke(first, selector, bound, refresh))
    assert len(refreshes) == reads


@pytest.mark.parametrize(("change", "fresh", "max_reads", "error"), [
    ({}, {}, 1, None),
    ({"ids": 2}, {}, 0, "unconfirmed"),
    ({"scoped": 0}, {}, 0, "unconfirmed"),
    ({"names": 2}, {}, 0, "unconfirmed"),
    ({"roots": 0, "names": 0, "scoped": 0}, {}, 0, "unconfirmed"),
    ({}, {"hwnd": "another window"}, 1, "owned window"),
    ({}, {"button": {"ids": 0, "receiver": None}}, 1, "unconfirmed"),
])
def test_exact_reference_invoke_reobserves_the_inconsistent_owned_id(change, fresh, max_reads, error):
    import asyncio

    from .native_pattern_actions_consumer import require_released_invoke

    bound = {"pid": 47, "started": "1200", "windows": {"main": {"hwnd": "6500"}}}
    target = {"automationId": "PatternInvoke", "name": "Pattern action", "type": "ControlType.Button",
              "enabled": True, "hasPattern": True}
    button = {"roots": 1, "ids": 1, "names": 1, "scoped": 1, "receiver": target}
    stable = {"pid": 47, "started": "1200", "hwnd": "6500", "button": button}
    first = {**stable, "button": {**button, "ids": 0, "receiver": None, **change}}
    response = {**stable, **fresh, "button": {**button, **fresh.get("button", {})}}
    refreshes = []

    async def refresh():
        refreshes.append(True)
        return response

    selector = {"automation_id": "PatternInvoke"}
    if error is None:
        actual = asyncio.run(require_released_invoke(first, selector, bound, refresh))
        assert actual == response
        assert asyncio.run(require_released_invoke(actual, selector, bound, None)) == response
    else:
        with pytest.raises(ObservationError, match=error):
            asyncio.run(require_released_invoke(first, selector, bound, refresh))
    assert len(refreshes) == max_reads


def test_scope_refusal_must_identify_the_missing_target_not_an_unavailable_helper():
    from types import SimpleNamespace

    from .native_pattern_actions_consumer import require_scoped_invoke_refusal

    unavailable = SimpleNamespace(error="The local UI helper is unavailable before dispatch.", body={})
    not_found = SimpleNamespace(error="No element matches the requested selector in the bound window.", body={})
    lost_root = SimpleNamespace(error="Root element not found: 'NoSuchOwnedRoot'.", body={})
    assert require_scoped_invoke_refusal(not_found, None) == not_found.error
    assert require_scoped_invoke_refusal(lost_root, "NoSuchOwnedRoot") == lost_root.error
    for answer, root in ((lost_root, "Other"), (unavailable, None)):
        with pytest.raises(ObservationError, match="missing authorized target"):
            require_scoped_invoke_refusal(answer, root)


def test_winforms_selection_retains_only_the_observed_historical_undercount():
    from .native_pattern_actions_consumer import selected_row_observation

    row = {"index": 0, "name": "Pattern item 0", "automationId": "", "controlType": "ListItem",
           "selected": True, "selected_count": 1, "method": "SelectionPattern"}
    assert selected_row_observation(row, [0, 2], False, "winforms", "reference") == {
        "reply": row, "receiver": [0, 2], "falseEmpty": False,
        "difference": "released-provider-undercounted-selection",
    }
    with pytest.raises(ObservationError, match="missing primary selection evidence"):
        selected_row_observation(row, [0, 2], False, "winforms", "candidate")
    with pytest.raises(ObservationError, match="wrong first selected receiver"):
        selected_row_observation(row, [1, 2], False, "winforms", "reference")


def test_winforms_replacement_requires_native_and_managed_selection_to_agree():
    from .native_pattern_actions_consumer import require_selection_witness

    receiver = {**BASE, "selected": [1]}
    sample = {"patternControls": receiver, "nativeListSelection": [1]}
    assert require_selection_witness(sample, [1]) == receiver
    with pytest.raises(ObservationError, match="managed selected-index cache"):
        require_selection_witness({**sample, "patternControls": {**receiver, "selected": [0, 1, 2]}}, [1])
    with pytest.raises(ObservationError, match="native list bits"):
        require_selection_witness({**sample, "nativeListSelection": [0, 2]}, [1])


@pytest.mark.parametrize("side, retained, error, difference", [
    ("reference", [0, 2], False, "released-provider-kept-old-selection"),
    ("candidate", [2], True, "stock-provider-replacement-refused"),
    ("candidate", [0], False, None),
])
def test_paired_old_winforms_keeps_provider_defect_distinct_from_replacement(
    side, retained, error, difference,
):
    from types import SimpleNamespace

    from . import native_pattern_actions_consumer as patterns

    before = {**BASE, "selected": [2]}
    after = {**before, "selected": retained, "selectionChangedCount": int(retained != [2])}
    body = {"selected": 1, "selected_count": 1, "automationId": patterns.LIST,
            "indices": [0], "mode": "replace", "method": "SelectionItemPattern"}
    answer = SimpleNamespace(error=patterns.WINFORMS_REPLACE_ERROR if error else None,
                             body={} if error else body, envelope={})

    evidence = patterns.primary_selection_observation(
        answer, before, after, [0], "replace", side, legacy_winforms=True,
    )

    assert evidence == {"reply": {"error": answer.error} if error else body, "selected": retained,
                        **({"difference": difference} if difference else {})}


@pytest.mark.parametrize("side, retained, error, legacy_winforms", [
    ("candidate", [0, 2], False, True),  # A release false-success is still a native defect.
    ("candidate", [0], True, True),  # No clean refusal after delivering any effect.
    ("reference", [0, 1, 2], False, True),  # An unexpected additional row is not the known delta.
    ("reference", [0, 2], False, False),
])
def test_paired_old_winforms_rejects_unexpected_effects(side, retained, error, legacy_winforms):
    from types import SimpleNamespace

    from . import native_pattern_actions_consumer as patterns

    before = {**BASE, "selected": [2]}
    after = {**before, "selected": retained, "selectionChangedCount": 1}
    body = {"selected": 1, "selected_count": 1, "automationId": patterns.LIST,
            "indices": [0], "mode": "replace", "method": "SelectionItemPattern"}
    answer = SimpleNamespace(error=patterns.WINFORMS_REPLACE_ERROR if error else None,
                             body={} if error else body, envelope={})

    with pytest.raises(ObservationError):
        patterns.primary_selection_observation(
            answer, before, after, [0], "replace", side, legacy_winforms=legacy_winforms,
        )


def test_range_requires_real_effect_and_unchanged_siblings():
    result = {**BASE, "value": 3.5, "valueChangedCount": 1}
    require_receiver(BASE, result, "value", "valueChangedCount", 3.5)
    with pytest.raises(ObservationError):
        require_receiver(BASE, {**result, "selected": [1]}, "value", "valueChangedCount", 3.5)
    with pytest.raises(ObservationError):
        require_receiver(BASE, {**BASE, "value": 3.5}, "value", "valueChangedCount", 3.5)


@pytest.mark.parametrize("side,error", [("reference", FALLBACK_SELECTION_ERROR), ("candidate", NATIVE_SELECTION_ERROR)])
def test_unbridged_selection_preserves_preexisting_selection_and_reports_the_actual_error(side, error):
    seeded = {**BASE, "selected": [2]}
    assert selection_refusal(True, side, error, seeded, seeded) == error
    assert selection_refusal(False, side, None, BASE, BASE) is None
    for fallback, message, state in ((False, error, seeded), (True, None, seeded), (True, "unrelated", seeded),
                                     (True, error, BASE), (True, error, {**seeded, "selectionChangedCount": 1})):
        with pytest.raises(ObservationError):
            selection_refusal(fallback, side, message, seeded, state)


def test_selection_returns_the_final_receiver_for_the_next_stage(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from . import native_pattern_actions_consumer as patterns

    from .native_window_discovery_consumer import Call

    receiver = {**BASE, "selected": [2], "selectionChangedCount": 3}

    def respond(tool, arguments, data):
        return Call(tool, arguments, {}, {"result": {"structuredContent": {"data": data}}})

    async def next_call(_wire, name, args):
        nonlocal receiver
        if name == "ui_get_selected_item":
            index = receiver["selected"][0]
            return respond(name, args, {"index": index, "name": f"Pattern item {index}",
                "automationId": f"PatternItem{index}", "controlType": "ListItem", "selected": True,
                "selected_count": len(receiver["selected"]), "method": "SelectionPattern"})
        index, = args["indices"]
        mode = args.get("mode", "replace")
        expected = sorted(set(receiver["selected"]) | {index}) if mode == "add" else [index]
        receiver = {**receiver, "selected": expected, "selectionChangedCount": receiver["selectionChangedCount"] + 1}
        return respond(name, args, {"selected": 1, "selected_count": 1, "indices": [index], "mode": mode,
                                                "automationId": patterns.LIST, "method": "SelectionItemPattern"})

    async def sample(_bound, _next_request):
        return receiver

    monkeypatch.setattr(patterns, "call", next_call)
    bags = lambda: {"ui_get_selected_item": [], "ui_select_items": []}
    final = asyncio.run(patterns.observe_selection(SimpleNamespace(next_id=7), SimpleNamespace(sample=sample), {},
                                                   receiver, bags(), bags(), False, "candidate", lambda *_, **_options: None, "wpf"))
    assert final["selected"] == [1] and final["selectionChangedCount"] == 6


def test_select_add_requires_full_membership_not_just_the_requested_index():
    before = {**BASE, "selected": [0], "selectionChangedCount": 1}
    after = {**before, "selected": [0, 2], "selectionChangedCount": 2}
    require_receiver(before, after, "selected", "selectionChangedCount", [0, 2])
    with pytest.raises(ObservationError):
        require_receiver(before, {**after, "selected": [2]}, "selected", "selectionChangedCount", [0, 2])


def test_a_button_requires_one_invocation_and_no_sibling_effect():
    require_effect(BASE, {**BASE, "invokeCount": 1}, "ui_invoke")
    for changes in ({}, {"invokeCount": 2}, {"invokeCount": 1, "checked": True}, {"invokeCount": 1, "buttonPointerCount": 1}, {"replacementInvokeCount": 1}):
        with pytest.raises(ObservationError):
            require_effect(BASE, {**BASE, **changes}, "ui_invoke")
    with pytest.raises(ObservationError):
        require_effect(BASE, {**BASE, "invokeCount": 1}, "ui_invoke", refused=True)


def test_toggle_must_change_both_the_value_and_the_matching_counter():
    on = {**BASE, "checked": True, "checkedCount": 1}
    require_effect(BASE, on, "ui_toggle")
    require_effect(on, {**on, "checked": False, "uncheckedCount": 1}, "ui_toggle")
    with pytest.raises(ObservationError):
        require_effect(BASE, {**BASE, "checked": True}, "ui_toggle")


def test_no_second_expand_or_collapse_event_for_an_already_matching_state():
    expanded = {**BASE, "expanded": True, "expandedCount": 1}
    collapsed = {**expanded, "expanded": False, "collapsedCount": 1}
    require_effect(BASE, expanded, "ui_expand")
    require_effect(expanded, expanded, "ui_expand")
    require_effect(expanded, collapsed, "ui_collapse")
    require_effect(collapsed, collapsed, "ui_collapse")
    with pytest.raises(ObservationError):
        require_effect(expanded, {**expanded, "expandedCount": 2}, "ui_expand")


def test_a_refused_action_cannot_credit_an_effect_that_was_then_reversed():
    require_effect(BASE, BASE, "ui_expand", refused=True)
    with pytest.raises(ObservationError):
        require_effect(
            BASE, {**BASE, "expandedCount": 1, "collapsedCount": 1}, "ui_expand", refused=True
        )
