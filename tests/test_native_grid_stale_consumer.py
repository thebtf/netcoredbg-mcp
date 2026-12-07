import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from . import native_grid_stale_consumer as stale
from .native_grid_stale_consumer import (
    GRID, REFUSAL, SCOPE, commit_with_immediate_sample, scope_tree_ids, verify_commit, verify_later_row_identity,
    verify_no_mutation, verify_scope_identity, require_retained_row_refusal,
)


def test_first_row_selection_fails_before_a_settled_sample_can_hide_it():
    before = {"automationId": GRID, "gridInstance": 1, "rowCount": 160, "selectionChanges": 0,
              "selectedRowNames": [], "detachedSelection": None,
              "anchor": {"rowIndex": 0, "name": "Virtual row 0", "containerMatchesItem": True, "containerId": 11},
              "target": {"rowIndex": 120, "name": "Virtual row 120", "containerMatchesItem": False, "containerId": None}}
    steps = []

    async def exchange(stage, _request):
        steps.append(stage)
        return {"status": "unknown"}

    async def sample(label):
        steps.append(label)
        return {"virtualGrid": {**before, "selectionChanges": 1, "selectedRowNames": ["Virtual row 1"]}}

    with pytest.raises(ValueError, match="selection-change counter"):
        asyncio.run(commit_with_immediate_sample(exchange, [42, 43], sample, before))
    assert steps == ["commit", "afterCommit"]


@pytest.mark.parametrize(("grid_id", "row_count", "first_container", "visible", "later_name", "message"), [
    ([42, 43], 160, 8, True, "Virtual row 2 replacement", None),
    ([42, 44], 160, 8, True, "Virtual row 2 replacement", "grid identity or row count"),
    ([42, 43], 159, 8, True, "Virtual row 2 replacement", "grid identity or row count"),
    ([42, 43], 160, 9, True, "Virtual row 2 replacement", "unchanged and visible"),
    ([42, 43], 160, 8, False, "Virtual row 2 replacement", "unchanged and visible"),
    ([42, 43], 160, 8, True, "Virtual row 2", "not replaced by a visible row"),
])
def test_later_row_control_requires_same_grid_and_unchanged_visible_first_row(
    grid_id, row_count, first_container, visible, later_name, message,
):
    first = {"name": "Virtual row 1", "containerId": 8, "visibleInViewport": True}
    later = {"name": "Virtual row 2", "automationId": "VirtualRow2", "visibleInViewport": True}
    before = {"gridInstance": 1, "rowCount": 160, "rangeRows": [first, later]}
    after = {**before, "rowCount": row_count, "rangeRows": [
        {**first, "containerId": first_container, "visibleInViewport": visible},
        {**later, "name": later_name, "automationId": "VirtualRow2Replacement"},
    ]}
    if message is None:
        verify_later_row_identity(before, after, [42, 43], grid_id)
    else:
        with pytest.raises(ValueError, match=message):
            verify_later_row_identity(before, after, [42, 43], grid_id)


def test_requested_scope_replacement_fails_when_fresh_prepare_cannot_qualify():
    before = {"automationId": GRID, "rowCount": 160, "scopeAutomationId": SCOPE, "scopeInstance": 1,
              "gridInstance": 1, "selectionChanges": 0, "selectedRowNames": [], "detachedSelection": None,
              "generatorStatus": "ContainersGenerated",
              "rangeRows": [
                  {"rowIndex": 1, "name": "Virtual row 1", "automationId": "VirtualRow1",
                   "containerMatchesItem": True, "containerId": 11},
                  {"rowIndex": 2, "name": "Virtual row 2 replacement", "automationId": "VirtualRow2Replacement",
                   "containerMatchesItem": True, "containerId": 12},
              ],
              "anchor": {"rowIndex": 0, "name": "Virtual row 0", "containerMatchesItem": False},
              "target": {"rowIndex": 120, "name": "Virtual row 120", "containerMatchesItem": False}}
    after = {**before, "scopeInstance": 2}
    replacement = {"seq": 2, "virtualGrid": after, "virtualGridScopeReplacement": {
        "seq": 2, "before": before, "after": after, "oldScopeDetached": True, "sameGridReparented": True,
    }}

    @asynccontextmanager
    async def pipe(label, **_):
        async def exchange(operation, _request):
            assert operation in ("prepare", "observe")
            return {"status": "ready", "elementRuntimeId": [42, 3]} if label == "scope-old" else REFUSAL
        yield exchange

    async def sample(label, *_):
        if label == "replaced":
            return replacement
        return {"virtualGrid": after if label == "beforeCommit" else before}

    case = {}
    with pytest.raises(ValueError, match="did not prepare an eligible grid"):
        asyncio.run(stale.replace_scope(pipe, sample, {}, {"expectedTarget": {}}, case))
    assert case["status"] == "unqualified"
    assert "did not prepare an eligible grid" in case["reason"]


def test_scope_observation_rejects_grid_outside_the_named_scope():
    process = {"processId": 7, "processIdentity": "process_7_start_28"}
    expected = {"hwnd": "2", "rootRuntimeId": [42, 1]}
    tree = {
        "kind": "ui_window_tree", "process": process, "window": {"hwnd": "2", "runtimeId": [42, 1]},
        "nodes": [
            {"nodeId": 0, "parentId": None, "automationId": "Window", "runtimeId": [42, 1]},
            {"nodeId": 1, "parentId": 0, "automationId": SCOPE, "runtimeId": [42, 2]},
            {"nodeId": 2, "parentId": 0, "automationId": GRID, "runtimeId": [42, 3]},
        ],
    }
    with pytest.raises(ValueError, match="not under the observed public root_id"):
        scope_tree_ids(tree, process, expected)


@pytest.mark.parametrize(("reply", "changes", "selected", "message"), [
    (REFUSAL, 4, [], None),
    ({"status": "succeeded", "result": {"status": "BLOCKED", "selection_mutated": False}}, 4, [], None),
    ({"status": "unknown"}, 4, [], "no-mutation rejection"),
    ({"status": "succeeded", "result": {"status": "OK", "selection_mutated": False}}, 4, [], "no-mutation rejection"),
    ({"status": "succeeded", "result": {"status": "BLOCKED", "selection_mutated": 0}}, 4, [], "no-mutation rejection"),
    (REFUSAL, 5, [], "selection-change counter"),
    (REFUSAL, 4, ["Virtual row 1"], "selected rows"),
])
def test_later_row_commit_requires_immediate_denial_and_zero_effect(reply, changes, selected, message):
    before = {"selectionChanges": 4, "selectedRowNames": [], "detachedSelection": None}
    after = {**before, "selectionChanges": changes, "selectedRowNames": selected}
    if message is None:
        verify_no_mutation(reply, before, after)
    else:
        with pytest.raises(ValueError, match=message):
            verify_no_mutation(reply, before, after)


@pytest.mark.parametrize("fault", [None, "generic-refusal", "missing-visibility-refusal", "missing-visibility-status",
                                  "visibility-pass", "moved-viewport", "selected-row"])
def test_retained_row_review_requires_specific_refusal_without_either_effect(fault):
    before = {"visibleIndices": [18, 19, 20], "selectionChanges": 0, "selectedRowNames": []}
    immediate, settled = before.copy(), before.copy()
    visibility = {"status": "BLOCKED", "reason": "current grid visibility evidence is unavailable"}
    refusal = {"status": "succeeded", "result": {"status": "BLOCKED", "selection_mutated": False,
        "action_skipped": True, "ensure_visible_result": visibility}}
    if fault == "generic-refusal":
        refusal = REFUSAL
    elif fault == "missing-visibility-refusal":
        del refusal["result"]["ensure_visible_result"]
    elif fault == "missing-visibility-status":
        del visibility["status"]
    elif fault == "visibility-pass":
        visibility["status"] = "PASS"
    elif fault == "moved-viewport":
        immediate["visibleIndices"] = [1, 2, 3]
    elif fault == "selected-row":
        settled.update(selectionChanges=1, selectedRowNames=["Virtual row 2 replacement"])
    if fault is None:
        require_retained_row_refusal(refusal, before, immediate, settled)
    else:
        with pytest.raises(ValueError, match="visibility refusal|changed the viewport or selection"):
            require_retained_row_refusal(refusal, before, immediate, settled)


@pytest.mark.parametrize(("new_scope", "new_grid", "message"), [
    ([42, 2], [42, 3], None),
    ([42, 1], [42, 3], "different UIA scope"),
    ([42, 2], [42, 4], "same Grid UIA"),
])
def test_scope_control_does_not_qualify_a_changed_grid_or_reused_scope(new_scope, new_grid, message):
    before = ([42, 1], [42, 3])
    after = (new_scope, new_grid)
    if message is None:
        verify_scope_identity(before, after, [42, 3], new_grid)
    else:
        with pytest.raises(ValueError, match=message):
            verify_scope_identity(before, after, [42, 3], new_grid)


@pytest.mark.parametrize(("replacement_id", "echo", "reply", "settled", "message"), [
    ([42, 102], [42, 101], {"status": "refused", "code": "UI_ACTION_TARGET_CHANGED"}, {}, None),
    ([42, 101], [42, 101], {"status": "refused", "code": "UI_ACTION_TARGET_CHANGED"}, {}, "different grid runtime identity"),
    ([42, 102], [42, 102], {"status": "refused", "code": "UI_ACTION_TARGET_CHANGED"}, {}, "exact old identity"),
    ([42, 102], [42, 101], {"status": "unknown"}, {}, "authenticated stale-target refusal"),
    ([42, 102], [42, 101], {"status": "refused", "code": "INVALID_TOOL_ARGUMENTS"}, {}, "authenticated stale-target refusal"),
    ([42, 102], [42, 101], {"status": "refused", "code": "UI_ACTION_TARGET_CHANGED"}, {"selectionChanges": 2}, "receiver changed"),
    ([42, 102], [42, 101], {"status": "refused", "code": "UI_ACTION_TARGET_CHANGED"}, {"detachedSelection": ["Virtual row 1"]}, "receiver changed"),
    ([42, 102], [42, 101], {"status": "refused", "code": "UI_ACTION_TARGET_CHANGED"}, {"gridInstance": 3}, "receiver changed"),
])
def test_stale_commit_rejects_inconclusive_or_effectful_receipts(replacement_id, echo, reply, settled, message):
    replacement = {"gridInstance": 2, "selectionChanges": 0, "selectedRowNames": [], "detachedSelection": []}
    args = ([42, 101], replacement_id, {"operation": "action", "elementRuntimeId": echo}, reply,
            replacement, replacement.copy(), {**replacement, **settled})
    if message is None:
        verify_commit(*args)
    else:
        with pytest.raises(ValueError, match=message):
            verify_commit(*args)


def realize_grid(instance=2, *, target_container=None):
    return {"automationId": GRID, "gridInstance": instance, "rowCount": 160, "selectionChanges": 0,
            "selectedRowNames": [], "detachedSelection": [] if instance == 2 else None,
            "anchor": {"rowIndex": 0, "name": "Virtual row 0", "containerMatchesItem": True, "containerId": 11},
            "target": {"rowIndex": 120, "name": "Virtual row 120", "containerMatchesItem": target_container is not None,
                       "containerId": target_container}}


@pytest.mark.parametrize(("fault", "error"), [
    (None, None), ("transient-scroll", "receiver changed"), ("missing-sample", "could not observe both receivers"),
    ("lost-reply", "lost range reply"),
])
def test_range_only_witness_captures_effects_before_helper_close(monkeypatch, tmp_path, fault, error):
    def grid(instance):
        return {**realize_grid(instance), "generatorStatus": "ContainersGenerated", "visibleIndices": [1, 2],
                "rangeRows": [{"rowIndex": index, "name": f"Virtual row {index}", "automationId": f"VirtualRow{index}",
                               "containerMatchesItem": True, "containerId": instance * 10 + index}
                              for index in (1, 2)]}

    before, replacement = grid(1), grid(2)
    bound = {"pid": 7, "started": "28", "windows": {"main": {"hwnd": "2"}}}
    trace = {"pipes": {}, "owned": {}, "decoy": {}}
    lifecycle = []
    action_open = False
    receiver = SimpleNamespace(exe=lambda: "fixture.exe")
    parent = SimpleNamespace(children=lambda **_: [receiver])
    monkeypatch.setattr(stale, "psutil", SimpleNamespace(Process=lambda pid: receiver if pid == 7 else parent))

    async def call(_wire, name, _args=None):
        return SimpleNamespace(error=False, body={"start_debug": {"success": True}, "get_debug_state": {"debuggeePid": 7},
                                                 "ui_get_window_tree": {}}[name])

    async def wait_for_phase(*_args, **_kwargs):
        return bound

    class Owned:
        def __init__(self, _directory):
            pass

        async def sample(self, _bound, _ledger, label, command="virtual-grid-sample"):
            if label == "replaced":
                assert command == "replace-virtual-grid"
                return {"virtualGrid": replacement, "seq": 3, "virtualGridReplacement": {
                    "seq": 3, "oldGridDetached": True, "before": before, "after": replacement,
                }}
            assert command == "virtual-grid-sample"
            if label in ("beforePrepare", "afterPrepare"):
                return {"virtualGrid": before}
            if label != "beforeCommit":
                lifecycle.append(label)
            if label == "afterCommit" and fault == "missing-sample":
                raise ValueError("fixture did not acknowledge the immediate request")
            if label == "afterCommit" and action_open and fault == "transient-scroll":
                return {"virtualGrid": {**replacement, "visibleIndices": [2, 3]}}
            return {"virtualGrid": replacement}

    class Decoy:
        def __init__(self, _directory):
            self.seq = 0

        async def bracket(self):
            self.seq += 1
            return self.seq, {"pid": 18, "processStartTicks": "32", "handle": "4", "virtualGrid": before,
                              "seq": self.seq, "sampledSeq": self.seq}

    @asynccontextmanager
    async def pipe(_paths, _workspace, _output, _ledger, label, target, *, observe=False):
        nonlocal action_open
        assert label in ("root", "stale", "replacement")

        async def exchange(stage, request):
            if observe:
                return {"kind": "ui_window_tree", "process": {key: target[key] for key in ("processId", "processIdentity")},
                        "window": {"hwnd": "2", "runtimeId": [42, 1]}}
            if stage == "prepare":
                return {"status": "ready", "elementRuntimeId": [42, 2 if label == "stale" else 3]}
            assert label == "stale" and request == {"operation": "action", "elementRuntimeId": [42, 2]}
            lifecycle.append("commit")
            if fault == "lost-reply":
                raise ValueError("lost range reply")
            return REFUSAL

        if label == "stale":
            action_open = True
        try:
            yield exchange
        finally:
            if label == "stale":
                action_open = False
                lifecycle.append("close")

    monkeypatch.setattr(stale, "call", call)
    monkeypatch.setattr(stale, "wait_for_phase", wait_for_phase)
    monkeypatch.setattr(stale, "tree_facts", lambda _: {"count": 1})
    monkeypatch.setattr(stale, "RangeOracle", Owned)
    monkeypatch.setattr(stale, "DecoyOracle", Decoy)
    monkeypatch.setattr(stale, "bridge_pipe", pipe)
    result = stale.journey(SimpleNamespace(process=SimpleNamespace(pid=8)), tmp_path / "fixture.dll", tmp_path,
                           tmp_path, "wpf", "candidate", paths=(), output=tmp_path, trace=trace, positive=False,
                           scope_replacement=False, visibility_review=False, range_only=True)
    if error is None:
        asyncio.run(result)
        assert trace["internalTransportRefused"] is True
    else:
        with pytest.raises(ValueError, match=error):
            asyncio.run(result)
        assert "internalTransportRefused" not in trace
    assert lifecycle == ["commit", "afterCommit", "close", "settled"]


def test_realize_prepare_precondition_rejects_an_already_realized_original():
    with pytest.raises(ValueError, match="offscreen"):
        stale.offscreen_grid(realize_grid(1, target_container=120))


@pytest.mark.parametrize(("failure", "message"), [
    (None, None),
    ("realized-before", "offscreen"),
    ("realized-immediate", "offscreen"),
    ("realized-settled", "offscreen"),
    ("decoy-changed", "decoy changed"),
    ("decoy-stale", "did not acknowledge"),
    ("unknown", "authenticated stale-target refusal"),
    ("wrong-refusal", "authenticated stale-target refusal"),
    ("lost-reply", "lost Realize reply"),
])
def test_stale_realize_requires_reply_and_two_ordered_receiver_samples(failure, message):
    before = realize_grid(target_container=120 if failure == "realized-before" else None)
    decoy = {"pid": 18, "processStartTicks": "32", "handle": "4", "virtualGrid": realize_grid(1)}
    witness = (1, {**decoy, "seq": 1, "sampledSeq": 1})
    bound = {"pid": 7, "windows": {"main": {"hwnd": "2"}}}
    transcript = []
    case = {}

    async def exchange(stage, request):
        assert request == {"operation": "action", "elementRuntimeId": [42, 101]}
        transcript.append(stage)
        await asyncio.sleep(0)
        transcript.append("reply")
        if failure == "lost-reply":
            raise ValueError("lost Realize reply")
        if failure == "unknown":
            return {"status": "unknown"}
        if failure == "wrong-refusal":
            return {"status": "refused", "code": "INVALID_TOOL_ARGUMENTS"}
        return REFUSAL

    async def sample(label):
        transcript.append((label, "owned"))
        realized = {"afterRealizeCommit": "realized-immediate", "realizeSettled": "realized-settled"}
        return {"virtualGrid": realize_grid(target_container=120 if failure == realized[label] else None)}

    async def sample_decoy(label):
        transcript.append((label, "decoy"))
        sequence = {"afterRealizeCommit": 2, "realizeSettled": 3}[label]
        observed = {**decoy, "seq": sequence, "sampledSeq": sequence}
        if failure == "decoy-changed" and sequence == 2:
            observed["virtualGrid"] = realize_grid(1, target_container=120)
        if failure == "decoy-stale" and sequence == 2:
            observed = witness[1]
        return sequence, observed

    result = stale.commit_stale_realize(exchange, [42, 101], [42, 102], before, sample, sample_decoy,
                                       witness, bound, case)
    if message is None:
        assert asyncio.run(result)[0] == 3
    else:
        with pytest.raises(ValueError, match=message):
            asyncio.run(result)
    assert transcript == ([] if failure == "realized-before" else [
        "commit", "reply", ("afterRealizeCommit", "owned"), ("afterRealizeCommit", "decoy"),
        ("realizeSettled", "owned"), ("realizeSettled", "decoy"),
    ])
