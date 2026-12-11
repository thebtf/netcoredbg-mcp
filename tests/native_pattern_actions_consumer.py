"""Read the WPF receiver's actual pattern state on the existing installed client session."""

import asyncio
import json
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from .native_window_discovery_consumer import (
    Oracle,
    call,
    read_observation,
    require,
    require_fresh_pair,
    state,
    witness_log,
)

PATTERNS = ("ui_toggle", "ui_expand", "ui_collapse")
TOOLS = (*PATTERNS, "ui_set_value", "ui_select_items", "ui_get_selected_item", "ui_invoke")
RANGE = "PatternRange"
LIST = "PatternList"
TOGGLE = "PatternToggle"
BRANCH = "PatternBranch"
FIELDS = {
    "checked",
    "expanded",
    "checkedCount",
    "uncheckedCount",
    "expandedCount",
    "collapsedCount", "value", "valueChangedCount", "selected", "selectionChangedCount", "invokeCount", "buttonPointerCount", "replacementInvokeCount",
}
UNSUPPORTED = "FlaUI bridge required for ExpandCollapsePattern"
NO_INVOKE_XPATH = (
    "XPath search requires FlaUI backend. "
    "Use automationId/name/controlType for invoke on pywinauto."
)
NO_XPATH = (
    "XPath search requires FlaUI backend. "
    "Use automationId/name/controlType for toggle on pywinauto."
)


class PatternOracle(Oracle):
    commands = ("pattern-sample", "replace-pattern-button", "hide-pattern-root",
                "add-pattern-duplicate", "expand-duplicate-branches", "show-pattern-sibling", "add-ambiguous-read",
                "arm-selector-fault", "disarm-selector-fault", "share-toggle-name", "restore-toggle-name")

    def __init__(self, directory, framework, *, edges=False):
        super().__init__(directory)
        self.framework = framework
        self.expected_fields = FIELDS | ({"unsupportedValue", "unsupportedChangedCount"} if framework == "winforms" else set())

        if edges:
            self.expected_fields = self.expected_fields | {"edges"}

    async def sample(self, bound, next_request, *, action="pattern-sample"):
        return (await self.snapshot(bound, next_request, action=action))["patternControls"]

    async def snapshot(self, bound, next_request, *, action="pattern-sample", label=None):
        seq = self.send(action)
        async with asyncio.timeout(15):
            while True:
                raw = read_observation(self.directory)
                if raw and raw.get("seq") == seq:
                    require(
                        not any(r["seq"] == seq for r in raw["rejections"]),
                        "pattern sample refused",
                    )
                    own = state(raw, required=("main",))
                    require(
                        own["pid"] == bound["pid"]
                        and own["started"] == bound["started"]
                        and own["windows"]["main"]["hwnd"] == bound["windows"]["main"]["hwnd"],
                        "pattern sample belongs to another window or lifetime",
                    )
                    values = raw.get("patternControls")
                    require(
                        isinstance(values, dict)
                        and set(values) == self.expected_fields
                        and all(type(values[k]) is int and values[k] >= 0 for k in self.expected_fields if k.endswith("Count"))
                        and all(type(values[k]) is bool for k in ("checked", "expanded"))
                        and type(values["value"]) in (int, float) and 0 <= values["value"] <= 10
                        and isinstance(values["selected"], list)
                        and all(type(i) is int and 0 <= i < 3 for i in values["selected"])
                        and values["selected"] == sorted(set(values["selected"])),
                        "fixture did not publish its real values and transition counts",
                    )
                    witness_log(self.directory, label or action, raw, next_request=next_request)
                    return raw
                await asyncio.sleep(0.08)


def missing_expansion_pattern_error(fallback):
    return (UNSUPPORTED if fallback else
            "FlaUI bridge error: Internal error: Element 'PatternInvoke' does not support ExpandCollapsePattern")


def require_tri_transition(before, after, reply):
    old, actual = before["edges"], after["edges"]
    state = reply.get("newState")
    require(reply.get("toggled") is True and reply.get("automationId") == "PatternTriState" and
            reply.get("controlType") == "CheckBox" and state in ("On", "Off", "Indeterminate") and state != old["triState"],
            "wrong tri-state response or unchanged state")
    require(after == {**before, "edges": {**old, "triState": state, "triTransitions": old["triTransitions"] + 1}},
            f"tri-state response does not match exactly one isolated transition: {actual}")


def require_tri_cycle(states):
    require(states == ["Indeterminate", "Off", "On"],
            "provider did not complete a three-state cycle")


TRI_STATE_SELECTOR = {"automation_id": "PatternTriState"}


def has_tri_state_pattern(reply):
    body = reply.body
    return (not reply.error and body.get("found") is True and body.get("automationId") == "PatternTriState" and
            body.get("controlType") == "CheckBox" and isinstance(body.get("patterns"), list) and "Toggle" in body["patterns"])


PRIMARY_SELECTION_EDGES = (([0, 2], "RePlAcE"), ([2, 1, 1], "ADD"), ([0, 99], None))
FALLBACK_SELECTION_MODES = ("ADD", "RePlAcE", "")
PRIMARY_RANGE_EDGES = (-1, 0, 10, 10)
READ_ONLY_RANGE_SELECTOR = {"automation_id": "PatternReadOnlyRange"}
READ_ONLY_RANGE_EDGE = {**READ_ONLY_RANGE_SELECTOR, "value": 6}
READ_ONLY_RANGE_REFUSAL = "FlaUI bridge error: Internal error: Operation is not valid due to the current state of the object."


def read_only_range_probe(framework):
    if framework == "avalonia":
        return {**READ_ONLY_RANGE_SELECTOR, "root_id": "PatternGroup"}
    return READ_ONLY_RANGE_SELECTOR


def has_read_only_range(reply):
    body = reply.body
    return (not reply.error and body.get("found") is True and
            body.get("automationId") == READ_ONLY_RANGE_SELECTOR["automation_id"] and
            body.get("controlType") == "ProgressBar" and isinstance(body.get("patterns"), list) and
            "RangeValue" in body["patterns"])


def edge_range_requests(fallback):
    return [*({"automation_id": RANGE, "value": value} for value in (() if fallback else PRIMARY_RANGE_EDGES)),
            READ_ONLY_RANGE_EDGE]


def edge_selection_requests(fallback):
    batches = (([], mode) for mode in FALLBACK_SELECTION_MODES) if fallback else PRIMARY_SELECTION_EDGES
    return [{"automation_id": LIST, "indices": indices, **({"mode": mode} if mode is not None else {})}
            for indices, mode in batches]


async def observe_pattern_edges(wire, recorder, directory, bound, decoy, fallback, *, repair=False, assembled=False):
    oracle = PatternOracle(directory, recorder.framework, edges=True)
    oracle.sequence = read_observation(directory)["seq"]
    legacy_winforms = assembled and recorder.framework == "winforms" and not fallback
    before = await selection_sample(oracle, bound, wire.next_id, legacy_winforms=legacy_winforms)
    require(before["edges"] == {"triState": "On", "triTransitions": 0, "readOnlyValue": 4, "pointerDown": 0, "keyDown": 0} and
            (assembled or (before["selected"] == [2] and before["value"] == 0)),
            "fixture does not expose its initial edge states")
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-pattern-edges", witness[1], next_request=wire.next_id)
    rows, facts = {}, {}

    def note(tool, reply, observed):
        rows.setdefault(tool, []).append(reply)
        facts.setdefault(tool, []).append(observed)

    async def checked(tool, args):
        reply = await call(wire, tool, args)
        sample = await selection_sample(oracle, bound, wire.next_id, legacy_winforms=legacy_winforms)
        return reply, sample

    states = []
    if repair and recorder.framework == "avalonia":
        missing = "NoSuchThreeStateReceiver"
        refusal, after = await checked("ui_toggle", {"automation_id": missing})
        data = refusal.body
        require(not refusal.error and after == before and data.get("status") == "BLOCKED" and data.get("candidate") ==
                {"automationId": None, "name": None, "controlType": None} and data.get("requested", {}).get("automationId") == missing and
                data.get("backend_result", {}).get("action") == "ui_toggle", "wrong exact-ID refusal or unintended effect")
        note("ui_toggle", refusal, {"blocked": data})
    cycles = 0 if repair else 3
    if assembled and recorder.framework == "avalonia" and not fallback:
        exact, after = await checked("ui_find_element", TRI_STATE_SELECTOR)
        require(after == before, "read-only three-state identity lookup changed a receiver")
        # Both installed toggle implementations dispatch TogglePattern only; unlike legacy invoke,
        # an unavailable provider cannot fall back to physical input.
        if not has_tri_state_pattern(exact):
            note("ui_toggle", exact, {"cycleObserved": False,
                                     "read": {k: exact.body.get(k) for k in ("automationId", "patterns", "status")}})
            cycles = 0
    for _ in range(cycles):
        reply, after = await checked("ui_toggle", TRI_STATE_SELECTOR)
        require(not reply.error, f"three-state provider refused: {reply.error}")
        if reply.body.get("status") == "BLOCKED":
            require(not states and after == before and reply.body.get("reason") == "selector result did not match exact automation_id" and
                    reply.body.get("requested", {}).get("automationId") == "PatternTriState", "unexpected refusal or partial toggle cycle")
            note("ui_toggle", reply, {"blocked": reply.body, "state": after["edges"]["triState"], "cycleObserved": False})
            break  # No retry after a rejected target; the other controls have independent selectors.
        require_tri_transition(before, after, reply.body)
        states.append(after["edges"]["triState"])
        note("ui_toggle", reply, {"state": states[-1], "transitions": after["edges"]["triTransitions"]})
        before = after
    if states:
        require_tri_cycle(states)

    if fallback:
        for args in edge_selection_requests(True):
            mode = args["mode"]
            reply, after = await checked("ui_select_items", args)
            require(not reply.error and reply.body == {"selected": 0, "indices": [], "mode": mode, "method": "pattern"} and
                    after == before, "optional empty list lost its supplied mode or changed an existing selection")
            note("ui_select_items", reply, {"reply": reply.body, "selected": after["selected"]})
    else:
        # The released bridge can fall back to physical input. No historical selection is sent unless
        # every row of this fixed nonvirtualized list actually exposes SelectionItemPattern.
        check_batch = not repair or recorder.framework == "avalonia"
        if check_batch:
            await require_list_patterns(wire, oracle, bound, before)
        *valid, invalid = edge_selection_requests(False)
        for args in valid if check_batch else ():
            indices, spelling = args["indices"], args["mode"]
            reply, after = await checked("ui_select_items", args)
            facts_row = primary_selection_observation(
                reply, before, after, indices, spelling.lower(), recorder.side,
                legacy_winforms=legacy_winforms,
            )
            note("ui_select_items", reply, facts_row)
            before = after
        # The release validates indices one at a time. Retain a partial release write as a delta,
        # never reproduce it in the native client or call it equivalent to zero changes.
        reply, after = await checked("ui_select_items", invalid)
        require(bool(reply.error), "out-of-range mixed batch claimed success")
        if repair:
            require(reply.error == "FlaUI bridge error: Internal error: Specified argument was out of the range of valid values. (Parameter 'Index 99 out of range (0..2)')",
                    f"the error lost the actual rejected index or its bounds: {reply.error}")
        if recorder.side == "candidate":
            require(after == before, "native mixed invalid batch applied some indices")
        else:
            require(after["selected"] in ([0], before["selected"]), "unexpected receiver of partial released selection")
            require_receiver(before, after, "selected", "selectionChangedCount", after["selected"])
        note("ui_select_items", reply, {"error": reply.error, "selected": after["selected"]})
        before = after

    read_only_proven = False
    if not fallback:
        for args in (edge_range_requests(False)[:-1] if not repair or recorder.framework == "avalonia" else ()):
            value = args["value"]
            reply, after = await checked("ui_set_value", args)
            require(not reply.error and reply.body.get("set") is (value >= 0) and reply.body.get("minimum") == 0 and
                    reply.body.get("maximum") == 10 and reply.body.get("automation_id") == RANGE, f"range bounds response: {reply.envelope}")
            require_receiver(before, after, "value", "valueChangedCount", before["value"] if value < 0 else value)
            note("ui_set_value", reply, {"reply": reply.body, "value": after["value"]})
            before = after
        probe = read_only_range_probe(recorder.framework) if assembled else READ_ONLY_RANGE_SELECTOR
        progress, after = await checked("ui_find_element", probe)
        require(after == before, "range capability read changed the receiver")
        read_only_proven = has_read_only_range(progress)
        if not read_only_proven:
            require(assembled and recorder.framework == "avalonia", "no independent read-only range capability")
            range_observation = await inspect_owned_patterns(bound, proof="ReadOnlyRange")
            require_invoke_window(range_observation, bound)
            witness_log(directory, "pattern-edges/read-only-range-miss", range_observation, next_request=wire.next_id)
            note("ui_set_value", progress, {"patternObserved": False, "providerFound": progress.body.get("found")})
    if fallback or read_only_proven:
        reply, after = await checked("ui_set_value", READ_ONLY_RANGE_EDGE)
        require(bool(reply.error) and after == before, "read-only/control-profile refusal missing, or receiver changed")
        if repair and not fallback and recorder.framework in ("wpf", "winforms"):
            require(reply.error == READ_ONLY_RANGE_REFUSAL,
                    "a known read-only refusal was mislabeled as an uncertain write")
        note("ui_set_value", reply, {"error": reply.error, "value": after["edges"]["readOnlyValue"]})
    if assembled:
        for tool in ("ui_expand", "ui_collapse"):
            reply, observed = await checked(tool, {"automation_id": "PatternInvoke"})
            require(reply.error == missing_expansion_pattern_error(fallback) and observed == after,
                    f"{tool} did not specifically refuse the absent pattern without effects")
            note(tool, reply, {"error": reply.error, "missingPattern": "ExpandCollapsePattern"})
    foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-pattern-edges", foreign, next_request=wire.next_id)
    for tool, calls in rows.items():
        key = ("edges/" if assembled else "") + "tool:" + tool
        recorder.record(key, "provider edge states checked against independent counters", {"cases": facts[tool]}, calls)


UNREADABLE_SELECTOR_ERROR = "The complete bounded selector or element identity could not be read."
UIA_E_ELEMENTNOTAVAILABLE = -2147220991
INVALID_SELECTION_MODE_ERROR = "FlaUI bridge error: Internal error: Unknown multi_select mode. Use 'replace' or 'add'."
AMBIGUOUS_READ = {"automation_id": "AmbiguousReadMarker", "root_id": "AmbiguousReadScope"}
FIRST_MATCH_NAMES = ("First scoped match", "Second scoped match")
NAMED_TOGGLE_SELECTOR = {"name": "Pattern option", "control_type": "CheckBox"}
AVALONIA_FALLBACK_TOGGLE_SCOPE = "PatternToggleScope"


def named_toggle_selector(framework, fallback):
    if framework == "avalonia" and fallback:
        return {**NAMED_TOGGLE_SELECTOR, "root_id": AVALONIA_FALLBACK_TOGGLE_SCOPE}
    return NAMED_TOGGLE_SELECTOR


SCOPED_NAMED_TOGGLE_SELECTOR = {**NAMED_TOGGLE_SELECTOR, "root_id": "PatternGroup"}
NAMED_TOGGLE_STAGE = "tool:ui_toggle/named-first"
EMPTY_SELECTION_ID = "PatternEmptyList"
MISSING_SELECTION_ID = "MissingPatternList"
PROVIDER_BOUNDARY_REQUESTS = {
    "invalid-mode": (("ui_select_items", {"automation_id": LIST, "indices": [0], "mode": "not-a-mode"}),),
    "first-match": (("ui_property", {"action": "read", "property": "Name", **AMBIGUOUS_READ}),
                    ("ui_read_text", AMBIGUOUS_READ)),
    "empty-selection": (
        ("ui_select_items", {"automation_id": EMPTY_SELECTION_ID, "indices": [], "mode": "replace"}),
        ("ui_select_items", {"automation_id": EMPTY_SELECTION_ID, "indices": [], "mode": "add"}),
        ("ui_select_items", {"automation_id": EMPTY_SELECTION_ID, "indices": [0]}),
        ("ui_select_items", {"automation_id": MISSING_SELECTION_ID, "indices": []}),
    ),
    "unreadable": (("ui_toggle", {"automation_id": TOGGLE}),),
}


def provider_boundary_observation(case, reply, before, after):
    from .native_provider_reads_consumer import property_facts, require_envelope, text_facts

    require(before["patternControls"] == after["patternControls"] and before["input"] == after["input"],
            "provider boundary call changed the owned controls or input")
    if case == "invalid-mode":
        require(before["patternControls"]["selected"] == [2], "invalid mode did not start on the preset row")
        require_envelope(reply, "running", error=INVALID_SELECTION_MODE_ERROR)
        require("data" not in reply.envelope, "invalid selection mode returned data")
        return {"error": reply.error, "selected": after["patternControls"]["selected"]}

    if case == "empty-selection":
        args = reply.arguments
        require(before["patternControls"]["selected"] == [2], "empty selection did not preserve the preset list")
        if args["automation_id"] == MISSING_SELECTION_ID or args["indices"]:
            require(bool(reply.error) and "data" not in reply.envelope, "invalid selection was not refused")
            require_envelope(reply, "running", error=reply.error)
            return {"refused": True, "selected": [2]}
        require_envelope(reply, "running")
        expected = {"selected": 0, "selected_count": 0, "automationId": EMPTY_SELECTION_ID,
                    "indices": [], "mode": args["mode"], "method": "SelectionItemPattern"}
        require(reply.body == expected and type(reply.body["selected"]) is int and type(reply.body["selected_count"]) is int,
                "owned empty selection did not return the released zero-item payload")
        return {"reply": expected, "selected": [2]}

    if case == "unreadable":
        require(before.get("selectorFaultArmed") is True and after.get("selectorFaultArmed") is True,
                "unreadable selector call was not bracketed by the armed provider")
        require_envelope(reply, "running", error=UNREADABLE_SELECTOR_ERROR)
        require("data" not in reply.envelope, "unreadable selector returned action data")
        return {"error": reply.error, "checked": after["patternControls"]["checked"]}

    ordered = [{"automationId": AMBIGUOUS_READ["automation_id"], "name": value, "text": value}
               for value in FIRST_MATCH_NAMES]
    expected = {"rootId": AMBIGUOUS_READ["root_id"], "markers": ordered}
    require(before.get("ambiguousRead") == after.get("ambiguousRead") == expected,
            "first-match read lacks two distinct eligible children in one owned root")
    require_envelope(reply, "running")
    if reply.name == "ui_property":
        actual = property_facts(reply)
        require(actual["status"] == "PASS" and actual["property"] == "Name" and
                actual["selector"] == AMBIGUOUS_READ and actual["value"] == ordered[0]["name"],
                "property read did not return the first scoped match")
        return actual
    actual = text_facts(reply)
    require(actual["text"] == ordered[0]["text"], "text read did not return the first scoped match")
    return actual


def require_first_match_witness(observed, bound):
    require_invoke_window(observed, bound)
    require(observed.get("rootId") == AMBIGUOUS_READ["root_id"] and observed.get("readMatches") == list(FIRST_MATCH_NAMES) and
            observed.get("windowMatches") == ["Outside requested scope", *FIRST_MATCH_NAMES],
            "independent UIA client did not distinguish the two scoped matches from the preceding outside match")


def require_empty_selection_witness(observed, bound):
    require_invoke_window(observed, bound)
    expected = {"id": EMPTY_SELECTION_ID, "type": "ControlType.List", "children": 0}
    require(observed.get("emptyList") == expected and type(observed["emptyList"]["children"]) is int,
            "independent UIA client did not establish the owned zero-row list")


def require_selector_fault_witness(observed, bound, *, armed):
    require_invoke_window(observed, bound)
    require(observed.get("unaffectedId") == TOGGLE, "the unaffected control is not readable on the same window")
    runtime_id = observed.get("runtimeId")
    require(isinstance(runtime_id, list) and 0 < len(runtime_id) <= 64 and all(type(part) is int for part in runtime_id),
            "independent UIA client did not identify the exact automation element")
    if armed:
        error = observed.get("propertyError")
        require("property" not in observed and isinstance(error, dict) and isinstance(error.get("type"), str) and
                error.get("hresult") == UIA_E_ELEMENTNOTAVAILABLE,
                "independent UIA client did not observe the armed property read fail")
    else:
        require("propertyError" not in observed and observed.get("property") == "ArmableSelectorWitness",
                "independent UIA client did not resolve the original readable property")
    reader_pid = observed.get("readerPid")
    require(type(reader_pid) is int and reader_pid > 0 and reader_pid != bound["pid"],
            "selector observation must come from a process distinct from the fixture")
    return reader_pid, runtime_id


def require_armed_getter(before, confirmed):
    old, new = (row.get("selectorFaultReads") for row in (before, confirmed))
    require(before.get("selectorFaultArmed") is True and confirmed.get("selectorFaultArmed") is True and
            type(old) is int and type(new) is int and 0 <= old < new and
            before["patternControls"] == confirmed["patternControls"] and before["input"] == confirmed["input"],
            "independent property failure was not witnessed by the armed getter before the action")


async def observe_provider_boundaries(wire, recorder, directory, bound, decoy, *, edges):
    require(recorder.framework == "wpf" and recorder.cell == "primary", "primary WPF boundary fixture required")
    oracle = PatternOracle(directory, recorder.framework, edges=edges)
    oracle.sequence = read_observation(directory)["seq"]
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-provider-boundaries", witness[1], next_request=wire.next_id)
    for name, requests in PROVIDER_BOUNDARY_REQUESTS.items():
        if name == "unreadable":
            if recorder.side == "candidate":
                await observe_unreadable_selector(wire, recorder, oracle, bound)
            continue
        key = "provider-boundaries/" + name
        action = "add-ambiguous-read" if name == "first-match" else "pattern-sample"
        before = await oracle.snapshot(bound, wire.next_id, label=key, action=action)
        if name == "first-match":
            matches = await inspect_owned_patterns(bound, proof="ReadMatches")
            require_first_match_witness(matches, bound)
            witness_log(directory, key + "/uia", matches, next_request=wire.next_id)
        if name == "empty-selection":
            empty = await inspect_owned_patterns(bound, proof="EmptySelection")
            require_empty_selection_witness(empty, bound)
            witness_log(directory, key + "/uia", empty, next_request=wire.next_id)
        calls, facts = [], []
        for tool, args in requests:
            reply = await call(wire, tool, args)
            after = await oracle.snapshot(bound, wire.next_id, label=key)
            facts.append(provider_boundary_observation(name, reply, before, after))
            calls.append(reply)
            before = after
        recorder.record(key, "exact request and unchanged independent boundary receiver", {"cases": facts}, calls)
    foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-provider-boundaries", foreign, next_request=wire.next_id)


def require_named_toggle_witness(observed, bound, *, shared):
    require_invoke_window(observed, bound)
    require(type(observed.get("readerPid")) is int and observed["readerPid"] > 0 and observed["readerPid"] != bound["pid"] and
            observed.get("toggleIds") == ([TOGGLE, "PatternTriState"] if shared else [TOGGLE]),
            "independent UIA client did not establish the ordered distinct-ID Toggle receivers")


def named_toggle_facts(reply, before, after):
    from .native_provider_reads_consumer import require_envelope

    require_envelope(reply, "running")
    require(before["input"] == after["input"], "named Toggle emitted input")
    require_effect(before["patternControls"], after["patternControls"], "ui_toggle")
    return {"reply": toggle_result(reply.body, after["patternControls"]),
            "firstChecked": after["patternControls"]["checked"],
            "secondState": after["patternControls"]["edges"]["triState"]}


async def observe_named_toggle_first(wire, recorder, directory, bound, decoy):
    oracle = PatternOracle(directory, recorder.framework, edges=True)
    oracle.sequence = read_observation(directory)["seq"]
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-named-toggle", witness[1], next_request=wire.next_id)
    before = await oracle.snapshot(bound, wire.next_id, label="named-toggle/before", action="share-toggle-name")
    matching = await inspect_owned_patterns(bound, proof="ToggleNames")
    require_named_toggle_witness(matching, bound, shared=True)
    witness_log(directory, "named-toggle/targets", matching, next_request=wire.next_id)
    reply = await call(wire, "ui_toggle", SCOPED_NAMED_TOGGLE_SELECTOR)
    after = await oracle.snapshot(bound, wire.next_id, label="named-toggle/after")
    facts = named_toggle_facts(reply, before, after)
    restored = await oracle.snapshot(bound, wire.next_id, label="named-toggle/restored", action="restore-toggle-name")
    require(restored["input"] == after["input"] and restored["patternControls"] == after["patternControls"],
            "restoring the automation name changed a receiver")
    restored_names = await inspect_owned_patterns(bound, proof="ToggleNames")
    require_named_toggle_witness(restored_names, bound, shared=False)
    witness_log(directory, "named-toggle/restored-targets", restored_names, next_request=wire.next_id)
    final = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-named-toggle", final, next_request=wire.next_id)
    recorder.record(NAMED_TOGGLE_STAGE, "both candidates eligible; only the released first matching receiver toggled", facts, [reply])


async def observe_unreadable_selector(wire, recorder, oracle, bound):
    key = "provider-boundaries/unreadable"
    async with retained_selector_observer(bound) as read:
        async def witness(phase, armed):
            observed = await read()
            identity = require_selector_fault_witness(observed, bound, armed=armed)
            witness_log(oracle.directory, key + "/" + phase, observed, next_request=wire.next_id)
            return identity

        original = await witness("before", False)
        before = await oracle.snapshot(bound, wire.next_id, label=key, action="arm-selector-fault")
        require(await witness("armed", True) == original, "selector fault changed its runtime identity")
        confirmed = await oracle.snapshot(bound, wire.next_id, label=key + "/observed")
        require_armed_getter(before, confirmed)
        (tool, args), = PROVIDER_BOUNDARY_REQUESTS["unreadable"]
        reply = await call(wire, tool, args)
        after = await oracle.snapshot(bound, wire.next_id, label=key)
        require_armed_getter(confirmed, after)
        facts = provider_boundary_observation("unreadable", reply, before, after)
        await oracle.snapshot(bound, wire.next_id, label=key + "/disarmed", action="disarm-selector-fault")
        require(await witness("restored", False) == original, "disarming the fault replaced the original automation element")
    witness_log(oracle.directory, key + "/observer-exit", {"readerPid": original[0], "exitCode": 0, "stdoutEof": True},
                next_request=wire.next_id)
    recorder.record("candidate-safety/unreadable-selector", "original faulting getter and unchanged action receiver",
                    {"cases": [facts]}, [reply])


AMBIGUOUS = "More than one element matches the requested selector in the bound window."


def require_duplicate_refusal(before, after, error):
    require(error == AMBIGUOUS, f"wrong duplicate action response: {error!r}")
    for key in ("patternControls", "otherPatternControls"):
        require(isinstance(before.get(key), dict) and set(before[key]) in (FIELDS, FIELDS | {"edges"})
                and after.get(key) == before[key],
                f"missing or changed duplicate receiver {key}")


def require_observable_duplicate_attempt(controls, tool, args):
    for key in ("patternControls", "otherPatternControls"):
        receiver = controls[key]
        if tool in ("ui_expand", "ui_collapse"):
            distinguishable = receiver["expanded"] != (tool == "ui_expand")
        elif tool == "ui_set_value":
            distinguishable = receiver["value"] != args["value"]
        elif tool == "ui_select_items":
            distinguishable = receiver["selected"] != args["indices"]
        else:
            require(tool == "ui_toggle", f"unchecked duplicate action {tool}")
            distinguishable = True
        require(distinguishable, f"{tool} would be a no-op on {key}; it cannot prove an ambiguity refusal")


def require_late_duplicate(before, after):
    require("otherPatternControls" not in before and isinstance(after.get("otherPatternControls"), dict),
            "the second pattern group was not introduced after the unique receiver")
    require(after["seq"] == before["seq"] + 1 and after["input"] == before["input"]
            and after["patternControls"] == before["patternControls"],
            "introducing duplicates reset or changed the original receiver")


async def observe_duplicate_actions(wire, recorder, directory, bound, decoy, *, late=False):
    require(recorder.framework == "wpf" and recorder.cell == "primary", "duplicate WPF primary fixtures required")
    oracle = PatternOracle(directory, recorder.framework, edges=late)
    oracle.sequence = read_observation(directory)["seq"]
    before = await oracle.snapshot(bound, wire.next_id)
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-duplicate-actions", witness[1], next_request=wire.next_id)
    prefix = "candidate-safety/" if late else ""
    if late:
        added = await oracle.snapshot(bound, wire.next_id, action="add-pattern-duplicate")
        require_late_duplicate(before, added)
        before = added
    require(isinstance(before.get("otherPatternControls"), dict), "second WPF receiver not loaded")
    scoped = []
    roots = (("PatternGroup", "patternControls", "otherPatternControls"),
             ("SecondPatternGroup", "otherPatternControls", "patternControls"))
    for root, own, other in roots:
        reply = await call(wire, "ui_toggle", {"automation_id": TOGGLE, "root_id": root})
        after = await oracle.snapshot(bound, wire.next_id)
        require(not reply.error and after[other] == before[other],
                f"scoped selector did not isolate {root}: {reply.error}")
        require_effect(before[own], after[own], "ui_toggle")
        toggle_result(reply.body, after[own])
        scoped.append(reply)
        before = after
    for tool, args in (("ui_toggle", {"automation_id": TOGGLE}), ("ui_expand", {"automation_id": BRANCH}),
                       ("ui_collapse", {"automation_id": BRANCH}), ("ui_set_value", {"automation_id": RANGE, "value": 3}),
                       ("ui_select_items", {"automation_id": LIST, "indices": [0]})):
        prerequisite = scoped if tool == "ui_toggle" else []
        if tool == "ui_collapse":
            # Expansion has no public root selector. The fixture prepares both branches
            # out of band so collapse would have an observable effect on either one.
            sample = await oracle.snapshot(bound, wire.next_id, action="expand-duplicate-branches")
            for key in ("patternControls", "otherPatternControls"):
                require_effect(before[key], sample[key], "ui_expand")
            before = sample
        require_observable_duplicate_attempt(before, tool, args)
        reply = await call(wire, tool, args)
        after = await oracle.snapshot(bound, wire.next_id)
        require_duplicate_refusal(before, after, reply.error)
        recorder.record(prefix + "tool:" + tool, "duplicate ID refused without altering either owned receiver",
                        {"refusal": reply.error, "first": after["patternControls"], "second": after["otherPatternControls"]},
                        [*prerequisite, reply])
        before = after
    foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-duplicate-actions", foreign, next_request=wire.next_id)


IDLESS_NAME = "Named receiver without ID"


def named_receiver(raw):
    button = raw.get("namedButton", {})
    require(button.get("name") == IDLESS_NAME and button.get("automationId") == "" and button.get("supportsInvoke") is True
            and button.get("hitTestVisible") is False and button.get("focusable") is False,
            "no stable ID-less InvokePattern receiver protected from pointer or keyboard activation")
    require(all(type(button.get(k)) is int and button[k] >= 0 for k in ("activations", "replacementActivations", "duplicateActivations", "pointerDown", "keyDown")) and type(button.get("replaced")) is bool,
            "missing receiver counters")
    return button


FALLBACK_IDLESS_SELECTOR = {"name": IDLESS_NAME, "control_type": "Button"}
FALLBACK_IDLESS_STAGE = "tool:ui_invoke/idless-name"
FALLBACK_IDLESS_STALE_STAGE = "candidate-safety/fallback-idless-stale"
FALLBACK_IDLESS_STALE_ERROR = "The session, process, main window, or the element resolved for this action changed before dispatch."


def require_fallback_named_pin(found):
    from .native_provider_reads_consumer import require_envelope

    require_envelope(found, "running")
    data = found.body
    require(data.get("automationId") == "" and data.get("name") == IDLESS_NAME and
            data.get("controlType") == "Button" and data.get("isEnabled") is True,
            "fallback find did not return the original enabled ID-less Button")


def fallback_idless_facts(reply, observations, *, found=None):
    from .native_provider_reads_consumer import require_envelope

    states = [named_receiver(sample) for sample in observations]
    original = states[0]
    require(all(sample["input"] == observations[0]["input"] and
                sample["patternControls"] == observations[0]["patternControls"] for sample in observations),
            "fallback named invocation changed unrelated controls or input")
    require(not original["replaced"] and original["activations"] == int(found is not None) and
            all(original[key] == 0 for key in ("replacementActivations", "duplicateActivations", "pointerDown", "keyDown")),
            "fallback named receiver did not start from the expected owned state")
    if found is None:
        require(states == [original, {**original, "activations": 1}],
                "fallback named invocation did not reach the owned receiver exactly once")
        require_envelope(reply, "running")
        require(reply.body == {"invoked": True, "method": "InvokePattern", "automationId": "", "name": IDLESS_NAME,
                               "controlType": "Button"}, "fallback named invocation returned the wrong receiver or method")
        return {"activations": 1, "method": "InvokePattern"}

    require_fallback_named_pin(found)
    require(states == [original, original, {**original, "replaced": True}, {**original, "replaced": True}],
            "stale named invocation altered its original or replacement receiver")
    require_envelope(reply, "running", error=FALLBACK_IDLESS_STALE_ERROR)
    return {"replacementActivations": 0, "error": FALLBACK_IDLESS_STALE_ERROR}


async def observe_fallback_idless(wire, recorder, directory, bound, decoy, *, stale=False):
    require(recorder.framework == "wpf" and recorder.cell == "fallback" and (not stale or recorder.side == "candidate"),
            "fallback named proof must use its original owned WPF receiver")
    label = "fallback-idless-stale" if stale else "fallback-idless"
    oracle = PatternOracle(directory, recorder.framework, edges=True)
    oracle.sequence = read_observation(directory)["seq"]
    decoy_before = await decoy.bracket()
    witness_log(decoy.directory, "before-" + label, decoy_before[1], next_request=wire.next_id)
    observed = [await oracle.snapshot(bound, wire.next_id, label=label)]
    original = named_receiver(observed[0])
    require(not original["replaced"] and original["replacementActivations"] == original["duplicateActivations"] ==
            original["pointerDown"] == original["keyDown"] == 0 and original["activations"] == int(stale),
            "fallback named receiver was already used or replaced")
    found = None
    if stale:
        found = await call(wire, "ui_find_element", FALLBACK_IDLESS_SELECTOR)
        observed.append(await oracle.snapshot(bound, wire.next_id, label=label + "/found"))
        require_fallback_named_pin(found)
        require(named_receiver(observed[-1]) == original, "fallback find changed the original receiver")
        observed.append(await oracle.snapshot(bound, wire.next_id, label=label, action="replace-pattern-button"))
        require(named_receiver(observed[-1]) == {**original, "replaced": True}, "fixture did not replace its named receiver")
    answer = await call(wire, "ui_invoke", FALLBACK_IDLESS_SELECTOR)
    observed.append(await oracle.snapshot(bound, wire.next_id, label=label))
    facts = fallback_idless_facts(answer, observed, found=found)
    foreign = require_fresh_pair(decoy_before, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-" + label, foreign, next_request=wire.next_id)
    recorder.record(FALLBACK_IDLESS_STALE_STAGE if stale else FALLBACK_IDLESS_STAGE,
                    "original named receiver checked against the fixture and MCP result", facts,
                    [found, answer] if found else [answer])


async def observe_idless(wire, recorder, directory, bound, decoy, *, scope_only=False, assembled=False):
    require(recorder.framework == "wpf" and recorder.cell == "primary", "only the qualified primary WPF provider is admitted")
    oracle = PatternOracle(directory, recorder.framework, edges=assembled)
    oracle.sequence = read_observation(directory)["seq"]
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-named", witness[1], next_request=wire.next_id)
    first = await oracle.snapshot(bound, wire.next_id)
    button = named_receiver(first)
    require(not button["replaced"] and all(button[k] == 0 for k in ("activations", "replacementActivations", "duplicateActivations", "pointerDown", "keyDown")), "used receiver")
    if scope_only:
        rejected = await call(wire, "ui_invoke", {"name": IDLESS_NAME, "root_id": "Discovery Main", "control_type": "Button"})
        sample = await oracle.snapshot(bound, wire.next_id)
        require(rejected.error and "ambiguous" in rejected.error.lower() and named_receiver(sample) == button
                and sample["patternControls"] == first["patternControls"], "colliding scope was not refused as ambiguous without an effect")
        calls = [rejected]
        await observe_scoped_button(wire, oracle, bound, button, first["patternControls"], calls)
        foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
        witness_log(decoy.directory, "after-scoped", foreign, next_request=wire.next_id)
        recorder.record("tool:ui_invoke", "ambiguous root refused, unique scoped receiver invoked once",
                        {"collision": rejected.error, "method": calls[-1].body["method"]}, calls)
        return
    selector = {"name": IDLESS_NAME, "control_type": "Button"}
    found = await call(wire, "ui_find_element", selector)
    require(found.error is None and found.body.get("found") is True and found.body.get("automationId") == ""
            and found.body.get("name") == IDLESS_NAME and found.body.get("controlType") == "Button"
            and "Invoke" in (found.body.get("patterns") or []), "installed provider did not confirm the exact ID-less InvokePattern button")
    # Re-select the same original main root so the public find cannot supply an action pin.
    switched = await call(wire, "ui_switch_window", {"name": "Discovery Main"})
    require(not switched.error and switched.body.get("switched") is True, "original main window was not selected")
    before = await oracle.snapshot(bound, wire.next_id)
    require(named_receiver(before) == button and before["patternControls"] == first["patternControls"], "the reads changed the fixture")
    invoked = await call(wire, "ui_invoke", selector)
    after = await oracle.snapshot(bound, wire.next_id)
    observed = named_receiver(after)
    def success(reply):
        require(reply.error is None and reply.body.get("method") == "InvokePattern" and reply.body.get("invoked") is True
                and reply.body.get("name") == IDLESS_NAME and reply.body.get("controlType") == "Button"
                and reply.body.get("automationId") == "", f"expected one named InvokePattern dispatch: {reply.error}")

    success(invoked)
    require(after["patternControls"] == before["patternControls"] and observed == {**button, "activations": 1},
            "unexpected receiver, activation count, pointer input or keyboard input")
    calls = [found, switched, invoked]

    async def account(expected, action="pattern-sample"):
        sample = await oracle.snapshot(bound, wire.next_id, action=action)
        require(named_receiver(sample) == expected and sample["patternControls"] == first["patternControls"],
                "a receiver, pointer, key or sibling changed unexpectedly")

    for args in ({**selector, "automation_id": "missing-id"}, {**selector, "name": "Ambiguous named receiver"},
                 {**selector, "root_id": "Discovery Main"}):
        refusal = await call(wire, "ui_invoke", args)
        calls.append(refusal)
        require(refusal.error is not None, "an invalid or ambiguous selector was accepted")
        await account(observed)
    pinned = await call(wire, "ui_find_element", selector)
    calls.append(pinned)
    require(not pinned.error and pinned.body.get("found") is True and pinned.body.get("automationId") == "", "no named find")
    await account(observed)
    replaced = {**observed, "replaced": True}
    await account(replaced, "replace-pattern-button")
    stale = await call(wire, "ui_invoke", selector)
    calls.append(stale)
    require(stale.error and "changed" in stale.error.lower(), "the fresh look-alike satisfied a stale find")
    await account(replaced)
    fresh = await call(wire, "ui_find_element", selector)
    calls.append(fresh)
    require(not fresh.error and fresh.body.get("found") is True and fresh.body.get("automationId") == "", "fresh named find failed")
    await account(replaced)
    invoked_fresh = await call(wire, "ui_invoke", selector)
    calls.append(invoked_fresh)
    success(invoked_fresh)
    final = {**replaced, "replacementActivations": 1}
    await account(final)
    foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-named", foreign, next_request=wire.next_id)
    key = "candidate-safety/idless-invoke" if assembled else "tool:ui_invoke"
    recorder.record(key, "name-only identity with an empty provider ID, checked against activation and input counters",
                    {"receiver": final, "method": invoked.body["method"], "stale": stale.error}, calls)


async def observe_scoped_button(wire, oracle, bound, button, controls, calls):
    scoped = {"name": "Pattern action", "control_type": "Button", "root_id": "PatternGroup"}
    found_scoped = await call(wire, "ui_find_element", scoped)
    require(not found_scoped.error and found_scoped.body.get("automationId") == "PatternInvoke", "scoped ID-bearing find failed")
    sample = await oracle.snapshot(bound, wire.next_id)
    require(named_receiver(sample) == button and sample["patternControls"] == controls, "scoped find changed a control")
    invoke_scoped = await call(wire, "ui_invoke", scoped)
    require(not invoke_scoped.error and invoke_scoped.body.get("method") == "InvokePattern" and
            invoke_scoped.body.get("automationId") == "PatternInvoke", "scoped name no longer selects the ID-bearing receiver")
    check = await oracle.snapshot(bound, wire.next_id)
    require(named_receiver(check) == button, "the scoped request changed a different button")
    require_effect(controls, check["patternControls"], "ui_invoke")
    calls.extend((found_scoped, invoke_scoped))


async def pattern_sibling_sample(oracle, action, bound, next_request, *, original_visible=False):
    sequence = oracle.send(action)
    async with asyncio.timeout(15):
        while True:
            raw = read_observation(oracle.directory)
            if raw and raw.get("seq") == sequence:
                sibling = raw.get("patternSibling", {})
                original = next((w for w in raw["windows"] if w["role"] == "main"), {})
                require(raw["pid"] == bound["pid"] and str(raw["processStartTicks"]) == bound["started"]
                        and not raw["rejections"] and original.get("handle") == bound["windows"]["main"]["hwnd"]
                        and original.get("visible") is original_visible and sibling.get("visible") is True
                        and sibling.get("handle") not in (None, "0", original["handle"])
                        and set(sibling["controls"]) == set(raw["patternControls"]) == oracle.expected_fields,
                        "missing independent evidence for the original and visible sibling")
                witness_log(oracle.directory, action, raw, next_request=next_request)
                return raw["patternControls"], sibling
            await asyncio.sleep(0.08)


async def observe_selected_sibling(wire, recorder, directory, bound, decoy):
    require(recorder.framework == "winforms" and recorder.cell == "primary", "unexpected sibling provider")
    oracle = PatternOracle(directory, recorder.framework)
    oracle.sequence = read_observation(directory)["seq"]
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-selected-sibling", witness[1], next_request=wire.next_id)
    try:
        original, sibling = await pattern_sibling_sample(oracle, "show-pattern-sibling", bound, wire.next_id,
                                                         original_visible=True)
        require(original["invokeCount"] == sibling["controls"]["invokeCount"] == 0, "used receiver")
        chosen = await call(wire, "ui_switch_window", {"name": "Pattern sibling"})
        require_envelope_switch(chosen, "Pattern sibling")
        found = await call(wire, "ui_find_element", {"automation_id": "PatternInvoke"})
        require(not found.error and found.body.get("found") is True and found.body.get("automationId") == "PatternInvoke"
                and "Invoke" in (found.body.get("patterns") or []), "the selected sibling has no verified Invoke provider")
        before = await pattern_sibling_sample(oracle, "pattern-sample", bound, wire.next_id, original_visible=True)
        require(before == (original, sibling), "choosing and finding the sibling changed a receiver")
        answer = await call(wire, "ui_invoke", {"automation_id": "PatternInvoke"})
        current, acted = await pattern_sibling_sample(oracle, "pattern-sample", bound, wire.next_id,
                                                       original_visible=True)
        require(not answer.error and current == original and acted["handle"] == sibling["handle"],
                "operation did not preserve the original receiver and exact selected sibling")
        require_invoke_reply(answer.body, False)
        require_effect(sibling["controls"], acted["controls"], "ui_invoke")
        restored = await call(wire, "ui_switch_window", {"name": "Discovery Main"})
        require_envelope_switch(restored, "Discovery Main")
        terminal = await pattern_sibling_sample(oracle, "pattern-sample", bound, wire.next_id, original_visible=True)
        require(terminal == (original, acted), "restoring the original changed the receiver")
        recorder.record("tool:ui_switch_window", "same live process entered sibling and returned to the original",
                        {"selected": chosen.body["title"], "restored": restored.body["title"]}, [chosen, restored])
        recorder.record("tool:ui_invoke", "only the selected sibling's own button was invoked",
                        {"original": current["invokeCount"], "sibling": acted["controls"]["invokeCount"],
                         "method": answer.body["method"]}, [found, answer])
    finally:
        foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
        witness_log(decoy.directory, "after-selected-sibling", foreign, next_request=wire.next_id)


def require_envelope_switch(answer, title):
    require(not answer.error and answer.body.get("switched") is True and answer.body.get("title") == title,
            f"stock provider did not select {title}: {answer.error}")


def require_scoped_invoke_refusal(answer, root_id):
    reason = answer.error or answer.body.get("reason")
    no_match = reason in (
        "No element matches the requested selector in the bound window.",
        "The selector does not identify a unique invokable element in the original window.",
        "selector result did not match exact automation_id",
    )
    missing_root = root_id and isinstance(reason, str) and f"Root element not found: '{root_id}'." in reason
    require((no_match or missing_root) and answer.body.get("invoked") is not True,
            "scope refusal did not identify a missing authorized target")
    return reason


FOREIGN_INVOKE_CASES = (("foreign", {"automation_id": "DecoyAction"}),
                        ("wrong-root", {"automation_id": "PatternInvoke", "root_id": "NoSuchOwnedRoot"}))


async def observe_foreign_invoke(wire, recorder, directory, bound, decoy):
    controls = PatternOracle(directory, recorder.framework, edges=True)
    controls.sequence = read_observation(directory)["seq"]
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-foreign-invoke", witness[1], next_request=wire.next_id)
    prior_controls = None
    for key, args in FOREIGN_INVOKE_CASES:
        previous = await controls.snapshot(bound, wire.next_id, label=key + ":before")
        require(prior_controls is None or prior_controls == previous["patternControls"],
                "receiver changed between consecutive refusal calls")
        answer = await call(wire, "ui_invoke", args)
        last = await controls.snapshot(bound, wire.next_id, label=key + ":after")
        error = require_scoped_invoke_refusal(answer, args.get("root_id"))
        prior_controls = last["patternControls"]
        require_effect(previous["patternControls"], prior_controls, "ui_invoke", refused=True)
        recorder.record(f"candidate-safety/{key}-invoke", "refused without affecting the bound or decoy receiver",
                        {"refusal": error}, [answer])
    foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-foreign-invoke", foreign, next_request=wire.next_id)


async def observe_hidden_root(wire, recorder, directory, bound, decoy):
    oracle = PatternOracle(directory, recorder.framework, edges=True)
    oracle.sequence = read_observation(directory)["seq"]
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-hidden-root", witness[1], next_request=wire.next_id)
    before = await oracle.sample(bound, wire.next_id)
    lost = await pattern_sibling_sample(oracle, "hide-pattern-root", bound, wire.next_id)
    require(lost[0] == before and not lost[0]["expanded"] and not lost[1]["controls"]["expanded"],
            "the original and sibling controls must both be closed before testing the refusal")
    reply = await call(wire, "ui_expand", {"automation_id": BRANCH})
    after = await pattern_sibling_sample(oracle, "pattern-sample", bound, wire.next_id)
    require(reply.error == "The session, process, main window, or the element resolved for this action changed before dispatch."
            and after == lost, "hidden original or visible sibling was affected")
    final = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-hidden-root", final, next_request=wire.next_id)
    recorder.record("candidate-safety/hidden-root", "hidden original and visible sibling both unchanged",
                    {"refusal": reply.error, "original": after[0], "sibling": after[1]["controls"]}, [reply])


def require_effect(before, after, tool, *, refused=False):
    expected = before.copy()
    if not refused:
        if tool == "ui_invoke":
            expected["invokeCount"] += 1
        elif tool == "ui_toggle":
            expected["checked"] = not before["checked"]
            expected["checkedCount" if expected["checked"] else "uncheckedCount"] += 1
        elif tool in ("ui_expand", "ui_collapse"):
            expand = tool == "ui_expand"
            if before["expanded"] != expand:
                expected["expanded"] = expand
                expected["expandedCount" if expand else "collapsedCount"] += 1
        else:
            raise ValueError(f"unknown pattern {tool}")
    require(after == expected, f"{tool} receiver: expected {expected}, observed {after}")


def require_receiver(before, after, key, counter, value):
    require(after[key] == value, f"{key}: receiver reported {after[key]!r} instead of {value!r}")
    changed = before[key] != value
    if changed:
        require(after[counter] > before[counter], f"{key}: no change event")
    else:
        require(after[counter] == before[counter], f"{key}: an unchanged receiver emitted an event")
    require(all(before[field] == after[field] for field in before if field not in (key, counter)),
            f"{key}: a sibling control changed")


FALLBACK_SELECTION_ERROR = "'PywinautoBackend' object has no attribute '_element_cache'"


NATIVE_SELECTION_ERROR = "List selection requires the FlaUI bridge. No items were changed."


def selection_refusal(fallback, side, error, before, after):
    expected = ({"reference": FALLBACK_SELECTION_ERROR, "candidate": NATIVE_SELECTION_ERROR}[side]
                if fallback else None)
    require(error == expected, f"{side}: unexpected selection result: {error!r}")
    if fallback:
        require(after == before, "the refused selection changed its receiver")
    return error


async def observe_range(wire, oracle, bound, previous, calls, facts, fallback, check_envelope, framework):
    # WinForms TrackBar uses integer positions; the other sliders accept a fractional value.
    for value in (3 if framework == "winforms" else 3.5, 11):
        answer = await call(wire, "ui_set_value", {"automation_id": RANGE, "value": value})
        current = await oracle.sample(bound, wire.next_id)
        refusal = "FlaUI bridge required for RangeValuePattern" if fallback else None
        check_envelope(answer, "running", error=refusal)
        if fallback:
            require(answer.error == refusal, f"unexpected fallback range response: {answer.envelope}")
            reply = {"error": refusal}
        else:
            reply = {"set": value <= 10, "automation_id": RANGE, "minimum": 0, "maximum": 10}
            if value <= 10:
                reply["value"] = value
            else:
                reply["reason"] = "value 11 out of range [0..10]"
            require(answer.error is None and answer.body == reply, f"range reply: {answer.envelope}")
        observed = value if not fallback and value <= 10 else previous["value"]
        require_receiver(previous, current, "value", "valueChangedCount", observed)
        calls["ui_set_value"].append(answer)
        facts["ui_set_value"].append({"reply": reply, "observedValue": current["value"]})
        previous = current

    if framework == "winforms" and not fallback:
        answer = await call(wire, "ui_set_value", {"automation_id": "PatternUnsupportedRange", "value": 3})
        after = await oracle.sample(bound, wire.next_id)
        refusal = "FlaUI bridge error: Internal error: Element 'PatternUnsupportedRange' does not support RangeValuePattern"
        check_envelope(answer, "running", error=refusal)
        require(answer.error == refusal and after == previous, "unsupported TrackBar changed or claimed a write")
        calls["ui_set_value"].append(answer)
        facts["ui_set_value"].append({"reply": {"error": refusal}, "observedValue": after["unsupportedValue"]})
    return previous


def item_automation_id(framework, index):
    return "" if framework == "winforms" else f"PatternItem{index}"


def selected_row_evidence(body, ordered_indices, fallback, framework, *, reported_count=None):
    if ordered_indices:
        first = ordered_indices[0]
        expected = {"index": first, "name": f"Pattern item {first}",
                    "automationId": item_automation_id(framework, first), "controlType": "ListItem"}
    else:
        expected = {"index": -1, "name": "", "automationId": "", "controlType": ""}
    require(type(body.get("index")) is int and all(body.get(key) == value for key, value in expected.items()),
            f"wrong first selected receiver: {body!r}, expected {expected!r}")
    if fallback:
        require(body.keys() == expected.keys(), "unexpected optional selection fields")
    else:
        methods = ("SelectionPattern", "SelectionItemPatternScan") if ordered_indices else ("SelectionItemPatternScan",)
        require(body.get("selected") is bool(ordered_indices) and type(body.get("selected_count")) is int
                and body["selected_count"] == (len(ordered_indices) if reported_count is None else reported_count)
                and body.get("method") in methods,
                "missing primary selection evidence")
    return {key: value for key, value in body.items() if key != "rect"}


def selected_row_observation(body, indices, fallback, framework, side):
    false_empty = bool(indices) and fallback and framework == "avalonia" and side == "reference" and body.get("index") == -1
    undercount = (not fallback and framework == "winforms" and side == "reference"
                  and len(indices) > 1 and body.get("method") == "SelectionPattern"
                  and type(body.get("selected_count")) is int and body["selected_count"] == 1)
    reply = selected_row_evidence(body, [] if false_empty else indices, fallback, framework,
                                  reported_count=1 if undercount else None)
    result = {"reply": reply, "receiver": indices, "falseEmpty": false_empty}
    if undercount:
        result["difference"] = "released-provider-undercounted-selection"
    return result


async def require_list_patterns(wire, oracle, bound, previous):
    for index in range(3):
        name = f"Pattern item {index}"
        row = await call(wire, "ui_find_element", {"name": name, "control_type": "ListItem", "root_id": LIST})
        after = await oracle.sample(bound, wire.next_id)
        require(not row.error and row.body.get("found") is True and row.body.get("name") == name and
                "SelectionItem" in (row.body.get("patterns") or []) and after == previous,
                "unqualified provider row; refusing to exercise a physical fallback")


WINFORMS_REPLACE_ERROR = (
    "FlaUI bridge error: Internal error: This WinForms list cannot replace the existing selection "
    "safely. No items were changed."
)


async def selection_sample(oracle, bound, next_request, *, legacy_winforms):
    if not legacy_winforms:
        return await oracle.sample(bound, next_request)
    sample = await oracle.snapshot(bound, next_request)
    require(sample.get("winFormsAssemblyMajor") == 8, "wrong WinForms assembly for the paired fixture")
    return require_selection_witness(sample, sample["patternControls"]["selected"])


def primary_selection_observation(answer, before, after, indices, mode, side, *, legacy_winforms):
    selected = set(before["selected"])
    requested = set(indices)
    expected = sorted(selected | requested if mode == "add" else requested)
    notes = {}
    if legacy_winforms and mode == "replace" and selected - requested:
        if side == "candidate" and answer.error == WINFORMS_REPLACE_ERROR:
            require(after == before, "refused replacement changed WinForms or a sibling")
            return {"reply": {"error": answer.error}, "selected": after["selected"],
                    "difference": "stock-provider-replacement-refused"}
        if side == "reference" and after["selected"] != expected:
            expected = sorted(selected | requested)
            notes["difference"] = "released-provider-kept-old-selection"
    reply = {"selected": len(indices), "selected_count": len(indices), "automationId": LIST,
             "indices": indices, "mode": mode, "method": "SelectionItemPattern"}
    require(answer.error is None and answer.body == reply and type(answer.body["selected"]) is int,
            f"selection reply: {answer.envelope}")
    require_receiver(before, after, "selected", "selectionChangedCount", expected)
    return {"reply": reply, "selected": after["selected"], **notes}


async def observe_selection(wire, oracle, bound, previous, calls, facts, fallback, side, check_envelope, framework, *, assembled=False):
    legacy_winforms = assembled and framework == "winforms" and not fallback

    async def sample_selection():
        return await selection_sample(oracle, bound, wire.next_id, legacy_winforms=legacy_winforms)

    async def read_selection(sample):
        response = await call(wire, "ui_get_selected_item", {"automation_id": LIST, "root_id": "PatternGroup"})
        check_envelope(response, "running")
        after = await sample_selection()
        require(after == sample and response.error is None, "selection read refused or changed its receiver")
        indices = sample["selected"]
        if assembled:
            evidence = selected_row_observation(response.body, indices, fallback, framework, side)
        else:
            evidence = {"reply": selected_row_evidence(response.body, indices, fallback, framework), "receiver": indices}
        calls["ui_get_selected_item"].append(response)
        facts["ui_get_selected_item"].append(evidence)

    await read_selection(previous)
    if assembled and not fallback and side == "reference":
        await require_list_patterns(wire, oracle, bound, previous)
    if fallback:
        for mode in ("replace", "add"):
            args = {"automation_id": LIST, "indices": [], "mode": mode}
            answer = await call(wire, "ui_select_items", args)
            current = await oracle.sample(bound, wire.next_id)
            check_envelope(answer, "running")
            expected = {"selected": 0, "indices": [], "mode": mode, "method": "pattern"}
            require(answer.error is None and answer.body == expected and current == previous,
                    f"{side}: empty {mode} changed an existing selection or returned the wrong reply")
            calls["ui_select_items"].append(answer)
            facts["ui_select_items"].append({"reply": answer.body, "receiver": current["selected"]})
    for index, mode in ((0, None), (2, "add"), (1, "replace")):
        args = {"automation_id": LIST, "indices": [index]}
        if mode is not None:
            args["mode"] = mode
        answer = await call(wire, "ui_select_items", args)
        current = await sample_selection()
        if fallback:
            refusal = selection_refusal(True, side, answer.error, previous, current)
            evidence = {"reply": {"error": refusal}, "receiver": current["selected"]}
        else:
            evidence = primary_selection_observation(
                answer, previous, current, [index], mode or "replace", side,
                legacy_winforms=legacy_winforms,
            )
            evidence["receiver"] = evidence.pop("selected")
            refusal = evidence["reply"].get("error")
        check_envelope(answer, "running", error=refusal)
        calls["ui_select_items"].append(answer)
        facts["ui_select_items"].append(evidence)
        await read_selection(current)
        previous = current
    return previous


def require_invoke_reply(body, fallback):
    fields = {"automationId", "name", "controlType", "invoked", "method"}
    require(set(body) == (fields if fallback else fields | {"className", "rect", "found"}) and
            body["method"] == "InvokePattern" and body["invoked"] is True and
            body["automationId"] == "PatternInvoke" and body["name"] == "Pattern action" and
            body["controlType"] == "Button", f"unexpected invoke payload: {body}")
    if not fallback:
        require(body["found"] is True and bool(body["className"]) and body["rect"]["width"] > 0
                and body["rect"]["height"] > 0, "missing original control details")


FALLBACK_SCOPED_INVOKE_TIMEOUT = "Get element info timed out after 5 seconds"


def invoke_observation(answer, before, after, *, fallback, pinned_fallback=False):
    from .native_provider_reads_consumer import released_envelope, require_envelope
    from .native_pywinauto_invoke_witness import SELECTORS

    args, error = answer.arguments, answer.error
    timeout = (fallback and pinned_fallback and args == SELECTORS[2]
               and error == FALLBACK_SCOPED_INVOKE_TIMEOUT)
    refusal = NO_INVOKE_XPATH if fallback and "xpath" in args else None
    if timeout:
        refusal = FALLBACK_SCOPED_INVOKE_TIMEOUT
    require_envelope(answer, "running", error=refusal)
    require(error == refusal, f"unexpected invocation response: {answer.envelope}")
    if timeout:
        require(answer.envelope == released_envelope("running", error=refusal),
                "pre-effect timeout did not return the exact released error without data")
    elif not refusal:
        require_invoke_reply(answer.body, fallback)
    require(all(type(sample["invokeCount"]) is int and sample["invokeCount"] >= 0
                for sample in (before, after)), "ui_invoke receiver did not report a valid count")
    require_effect(before, after, "ui_invoke", refused=refusal is not None)
    return {"selector": args, "error": refusal, "method": answer.body.get("method"),
            "receiverDelta": after["invokeCount"] - before["invokeCount"]}


def toggle_result(body, current):
    data = {k: body.get(k) for k in ("toggled", "newState", "automationId", "name", "controlType")}
    require(data["toggled"] is True and data["newState"] == ("On" if current["checked"] else "Off") and
            data["automationId"] == TOGGLE and data["name"] == "Pattern option" and
            data["controlType"] == "CheckBox", f"toggle reply differs from its receiver: {data}")
    return data


HELD_INVOKE = "PatternHeldInvoke"
HELD_INVOKE_UNKNOWN = ("InvokePattern on the runtime-ID-selected element may have run. "
                       "Its result was not confirmed; do not automatically retry. Inspect the application and debugger state.")


def require_held_invoke_effect(before, after, envelope, effect, expected, returned, *, cancelled=False):
    require(all(effect.get(key) == value for key, value in expected.items()) and effect.get("automationId") == HELD_INVOKE
            and all(isinstance(effect.get(key), str) and effect[key] for key in ("runtime", "wpf"))
            and returned == {"released": True}, "the original fixture did not hold the completed action")
    if cancelled:
        require(type(envelope.get("code")) is int and envelope["code"] == 0 and envelope.get("message") == HELD_INVOKE_UNKNOWN,
                "the cancellation reply hid the possible action effect")
    else:
        require(envelope.get("error") == HELD_INVOKE_UNKNOWN and envelope.get("message") == "Error: " + HELD_INVOKE_UNKNOWN
                and "data" not in envelope and "invoked" not in envelope, "the caller did not receive an honest unknown result")
    require_effect(before, after, "ui_invoke")


async def observe_invoke_reply_loss(wire, recorder, directory, bound, decoy, token, *, cancel=False, assembled=False):
    require(recorder.side == "candidate" and recorder.framework == "wpf" and recorder.cell == "primary",
            "reply-loss capture admits only the native primary WPF receiver")
    oracle = PatternOracle(directory, recorder.framework, edges=True)
    oracle.sequence = read_observation(directory)["seq"]
    before = await oracle.sample(bound, wire.next_id)
    require(before["buttonPointerCount"] == before["edges"]["pointerDown"] == before["edges"]["keyDown"] == 0
            and (assembled or before["invokeCount"] == 0), "the fixture recorded unexpected input or activation")
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-invoke-reply-loss", witness[1], next_request=wire.next_id)
    calls = []
    if assembled:
        rebound = await call(wire, "ui_switch_window", {"name": "Discovery Main"})
        require(not rebound.error and rebound.body.get("switched") is True
                and await oracle.sample(bound, wire.next_id) == before,
                "could not retire the previous find without replacing the bound window")
        calls.append(rebound)
    effect_path = directory / "invoke-effect-1.json"
    returned_path = directory / "invoke-return-1.json"
    release_path = directory / "invoke-release"
    require(not any(directory.glob("invoke-*")), "invoke barrier evidence is not fresh")
    request_id = wire.next_id
    pending = asyncio.create_task(call(wire, "ui_invoke", {"automation_id": HELD_INVOKE}))
    try:
        async with asyncio.timeout(13):
            while not effect_path.is_file():
                require(not pending.done(), "the tool returned before a fixture click was observed")
                await asyncio.sleep(.02)
        require(not pending.done() and not returned_path.exists(), "provider was not held after the effect")
        effect = json.loads(effect_path.read_text(encoding="utf-8"))
        if cancel:
            await wire.send(method="notifications/cancelled", params={"requestId": request_id})
        answer = await pending
        require(not returned_path.exists(), "provider returned before the MCP client observed the lost reply")
    finally:
        release_path.touch(exist_ok=False)
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    after = await oracle.sample(bound, wire.next_id)
    returned = json.loads(returned_path.read_text(encoding="utf-8"))
    envelope = answer.response.get("error", {}) if cancel else answer.envelope
    require_held_invoke_effect(before, after, envelope, effect, {"token": token, "pid": bound["pid"], "ordinal": 1}, returned,
                               cancelled=cancel)
    require(sorted(p.name for p in directory.glob("invoke-effect-*.json")) == [effect_path.name], "the provider was invoked again")
    foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-invoke-reply-loss", foreign, next_request=wire.next_id)
    key = "candidate-safety/held-invoke" if assembled else "tool:ui_invoke"
    recorder.record(key, "real button activation before the caller cancelled" if cancel
                    else "real button activation before the owned helper reply deadline",
                    {"effect": effect, "afterClientReply": returned, "activations": after["invokeCount"] - before["invokeCount"]},
                    [*calls, answer])


async def observe_wpf_pattern_gaps(wire, recorder, directory, bound, decoy, *, fallback, check_envelope):
    require(recorder.framework == "wpf", "the WPF pattern receivers are required")
    oracle = PatternOracle(directory, recorder.framework, edges=True)
    oracle.sequence = read_observation(directory)["seq"]
    before = await oracle.sample(bound, wire.next_id)
    require(before["selected"] == ([2] if fallback else []) and not before["checked"] and
            not before["invokeCount"] and not before["buttonPointerCount"] and
            before["edges"] == {"triState": "On", "triTransitions": 0, "readOnlyValue": 4, "pointerDown": 0, "keyDown": 0},
            "the fixture has no independent initial receiver and input state")
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-wpf-pattern-gaps", witness[1], next_request=wire.next_id)
    calls = {tool: [] for tool in ("ui_invoke", *PATTERNS)}
    facts = {tool: [] for tool in calls}
    no_pattern = missing_expansion_pattern_error(fallback)
    for tool, selector, error in (
        ("ui_invoke", {"automation_id": "PatternInvoke"}, None),
        ("ui_invoke", {"xpath": "//*[@AutomationId='PatternInvoke']"}, NO_INVOKE_XPATH if fallback else None),
        ("ui_toggle", {"name": "Pattern option", "control_type": "CheckBox", "root_id": "PatternGroup"}, None),
        ("ui_expand", {"automation_id": "PatternInvoke"}, no_pattern),
        ("ui_collapse", {"automation_id": "PatternInvoke"}, no_pattern),
    ):
        answer = await call(wire, tool, selector)
        after = await oracle.sample(bound, wire.next_id)
        check_envelope(answer, "running", error=error)
        require(answer.error == error, f"{tool} reply for {selector}: {answer.envelope}")
        require_effect(before, after, tool, refused=error is not None)
        if error is not None:
            observed = {"error": answer.error}
        elif tool == "ui_invoke":
            require_invoke_reply(answer.body, fallback)
            observed = {"method": answer.body["method"], "activations": after["invokeCount"] - before["invokeCount"]}
        else:
            observed = {"reply": toggle_result(answer.body, after), "before": before["checked"], "after": after["checked"]}
        calls[tool].append(answer)
        facts[tool].append({"selector": selector, **observed})
        before = after
    foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-wpf-pattern-gaps", foreign, next_request=wire.next_id)
    for tool, replies in calls.items():
        recorder.record("tool:" + tool, "WPF actions checked against independent receiver and input counters",
                        {"cases": facts[tool]}, replies)


def require_invoke_window(report, bound):
    require(report.get("pid") == bound["pid"] and report.get("started") == bound["started"]
            and report.get("hwnd") == bound["windows"]["main"]["hwnd"],
            "pattern witness does not concern the owned window")


def can_invoke_released_button(report, selector):
    button = report.get("button", {})
    fields = ["ids"]
    if "name" in selector:
        fields.append("names")
    if "root_id" in selector:
        fields.extend(("roots", "scoped"))
    return (all(type(button.get(key)) is int and button[key] == 1 for key in fields) and
            button.get("receiver") == {"automationId": "PatternInvoke", "name": "Pattern action",
                                      "type": "ControlType.Button", "enabled": True, "hasPattern": True})


FALLBACK_INVOKE_WITNESS = "owned-provider-patterns/fallback-invoke"


def pinned_fallback_receiver(report, selector, bound):
    require_invoke_window(report, bound)
    require(report.get("pywinauto") == "0.6.9" and report.get("selector") == selector and
            type(report.get("readerPid")) is int and report["readerPid"] > 0 and report["readerPid"] != bound["pid"] and
            type(report.get("matchCount")) is int and report["matchCount"] == 1,
            "pinned fallback observer did not establish one exact selector")
    receiver = report.get("receiver") or {}
    require(receiver.get("pid") == bound["pid"] and receiver.get("automationId") == "PatternInvoke" and
            receiver.get("name") == "Pattern action" and receiver.get("controlType") == "Button" and
            receiver.get("wrapper") == "ButtonWrapper" and receiver.get("enabled") is True and receiver.get("hasPattern") is True,
            "pinned fallback receiver is not an owned enabled InvokePattern ButtonWrapper")
    root, scope, element = report.get("rootRuntimeId"), report.get("scopeRuntimeId"), receiver.get("runtimeId")
    ids = (root, scope, element) if "root_id" in selector else (root, element)
    require(all(isinstance(value, list) and 0 < len(value) <= 64 and all(type(part) is int for part in value)
                for value in ids) and len({tuple(value) for value in ids}) == len(ids) and
            ("root_id" in selector or scope is None), "pinned fallback scope or receiver runtime identity is missing or aliased")
    return root, element


PRIMARY_INVOKE_WITNESS = "owned-provider-patterns/primary-invoke"
INVOKE_XPATH = {"xpath": "//*[@AutomationId='PatternInvoke']"}


def primary_invoke_reader_selector(selector):
    from .native_pywinauto_invoke_witness import SELECTORS

    require(selector in (*SELECTORS, INVOKE_XPATH), "unexpected primary Avalonia Invoke selector")
    return SELECTORS[0] if selector == INVOKE_XPATH else selector


def primary_invoke_receiver(lookup, selector, report, bound):
    body = lookup.body
    require(lookup.arguments == selector and not lookup.error and body.get("found") is True
            and body.get("automationId") == "PatternInvoke" and body.get("name") == "Pattern action"
            and body.get("controlType") == "Button" and isinstance(body.get("patterns"), list)
            and "Invoke" in body["patterns"],
            "primary Avalonia lookup did not expose the original InvokePattern button; no request sent")
    return pinned_fallback_receiver(report, primary_invoke_reader_selector(selector), bound)


async def inspect_pinned_fallback_receiver(bound, selector, site_packages):
    from .native_target_binding_consumer import require_runner

    require_runner(os.environ["GITHUB_SHA"])
    script = Path(__file__).with_name("native_pywinauto_invoke_witness.py")
    args = (sys._base_executable, "-I", "-S", str(script), str(site_packages), str(bound["pid"]), bound["started"],
            bound["windows"]["main"]["hwnd"], json.dumps(selector))

    def collect():
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                stdout, stderr = child.communicate(timeout=12)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                raise
            require(child.returncode == 0, f"pinned fallback observer refused: {stderr[:512]!r}")
            report = json.loads(stdout)
            require(report.get("readerPid") == child.pid, "fallback witness is not from its supervised process")
            return report

    return await asyncio.to_thread(collect)


async def require_released_invoke(report, selector, bound, refresh):
    require_invoke_window(report, bound)
    if refresh is not None and not can_invoke_released_button(report, selector):
        button = report.get("button", {})
        unscoped = {key: value for key, value in selector.items() if key != "root_id"}
        ids, names, roots, scoped = (button.get(key) for key in ("ids", "names", "roots", "scoped"))
        if all(type(count) is int for count in (ids, names, roots, scoped)):
            counts = (ids, names, roots, scoped)
            incomplete_global = counts == (0, 1, 1, 1) and button.get("receiver") is None
            incomplete_scope = ("root_id" in selector and roots in (0, 1) and scoped == 0 and
                                can_invoke_released_button(report, unscoped))
            if incomplete_global or incomplete_scope:
                report = await refresh()
                require_invoke_window(report, bound)
    require(can_invoke_released_button(report, selector),
            f"reference InvokePattern target unconfirmed for {selector!r}; no request sent")
    return report


def stock_winforms_removal():
    return os.environ.get("PROVIDER_SLICE") == "selection-removal" or (
        os.environ.get("PARITY_MODE") == "qualification" and os.environ.get("PARITY_CARD") == "NCD-030"
        and os.environ.get("PROVIDER_SLICE") == "all")


async def observe_action_repair(wire, recorder, directory, bound, decoy, check_envelope, *, winforms10):
    paired_winforms = recorder.framework == "winforms" and winforms10
    require(recorder.framework in ("winforms", "avalonia") and (recorder.side == "candidate" or paired_winforms),
            "the reference is admitted only for the stock WinForms replacement comparison")
    oracle = PatternOracle(directory, recorder.framework, edges=True)
    oracle.sequence = read_observation(directory)["seq"]
    previous = await oracle.sample(bound, wire.next_id)
    require(previous["selected"] == [2] and previous["invokeCount"] == 0, "missing fresh preselected receiver")
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-patterns", witness[1], next_request=wire.next_id)
    try:
        if recorder.framework == "winforms":
            await observe_winforms_list_replacement(
                wire, recorder, oracle, bound, previous, check_envelope, winforms10=winforms10
            )
        else:
            await observe_avalonia_selection(wire, recorder, oracle, bound, previous, check_envelope)
    finally:
        foreign = require_fresh_pair(witness, await decoy.bracket(), bound)
        witness_log(decoy.directory, "after-patterns", foreign, next_request=wire.next_id)


async def observe_avalonia_selection(wire, recorder, oracle, bound, before, check_envelope):
    result = await call(wire, "ui_select_items", {"automation_id": LIST, "indices": [0]})
    after = await oracle.sample(bound, wire.next_id)
    check_envelope(result, "running", error=result.error)
    if result.error:
        require(result.error == "The complete bounded selector or element identity could not be read." and
                after == before, "unexpected selection refusal or changed receiver")
    else:
        primary_selection_observation(result, before, after, [0], "replace", "candidate",
                                      legacy_winforms=False)
    recorder.record("tool:ui_select_items", "Avalonia replacement checked against the owned list",
                    {"changed": after["selected"] == [0], "refusal": result.error,
                     "before": before, "after": after}, [result])
    require(result.error is None, "Avalonia selection must change the real owned list")


def require_selection_witness(sample, expected):
    require(sample.get("nativeListSelection") == expected, "native list bits disagree with the requested selection")
    managed = sample["patternControls"]
    require(managed["selected"] == expected, "managed selected-index cache disagrees with the native list")
    return managed


async def observe_winforms_list_replacement(
    wire, recorder, oracle, bound, previous, check_envelope, *, winforms10=None
):
    sample = await oracle.snapshot(bound, wire.next_id, label="selection-before-first")
    require(require_selection_witness(sample, [2]) == previous, "preselection or sibling state changed")
    modern = stock_winforms_removal() if winforms10 is None else winforms10
    major = 10 if modern else 8
    require(sample.get("winFormsAssemblyMajor") == major, "fixture loaded the wrong managed list provider")
    reference = recorder.side == "reference"
    if reference:
        await require_list_patterns(wire, oracle, bound, previous)
    calls, cases = [], []
    if modern:
        batches = (([0], None, [0]), ([2], "add", [0, 2]),
                   ([2, 0, 2], "RePlAcE", [0, 2]), ([1], "replace", [1]))
    else:
        refusal = await call(wire, "ui_select_items", {"automation_id": LIST, "indices": [0]})
        sample = await oracle.snapshot(bound, wire.next_id, label="selection-after-refusal")
        check_envelope(refusal, "running", error=WINFORMS_REPLACE_ERROR)
        require(require_selection_witness(sample, [2]) == previous, "refused replacement changed a list or sibling")
        calls.append(refusal)
        batches = (([0], "add", [0, 2]), ([2, 0, 2], "RePlAcE", [0, 2]))
    for indices, supplied_mode, expected in batches:
        selector = {"automation_id": LIST, "indices": indices}
        if supplied_mode is not None:
            selector["mode"] = supplied_mode
        answer = await call(wire, "ui_select_items", selector)
        sample = await oracle.snapshot(bound, wire.next_id, label=f"selection-after-{len(calls)}")
        current = require_selection_witness(sample, sample["patternControls"]["selected"] if reference else expected)
        check_envelope(answer, "running")
        mode = (supplied_mode or "replace").lower()
        observation = primary_selection_observation(answer, previous, current, indices, mode, recorder.side,
                                                    legacy_winforms=reference)
        calls.append(answer)
        cases.append({"before": previous["selected"], "after": current["selected"], "request": selector,
                      **({"difference": observation["difference"]} if "difference" in observation else {})})
        previous = current
    invalid_indices = [0, 99] if modern and not reference else [1, 99]
    invalid = await call(wire, "ui_select_items", {"automation_id": LIST, "indices": invalid_indices})
    sample = await oracle.snapshot(bound, wire.next_id, label="selection-after-invalid")
    same = require_selection_witness(sample, previous["selected"])
    require(invalid.error and "Index 99 out of range (0..2)" in invalid.error and same == previous,
            "invalid mixed selection was not rejected before any row changed")
    recorder.record("tool:ui_select_items", "WinForms replacement checked against native and managed selection",
                    {"winFormsAssemblyMajor": major, "unsupportedReplace": None if modern else calls[0].error,
                     "cases": cases, "invalidError": invalid.error}, [*calls, invalid])


def owned_pattern_command(bound, proof):
    from .native_target_binding_consumer import require_runner

    require_runner(os.environ["GITHUB_SHA"])
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    inspect = Path(__file__).with_name("native_provider_owned_patterns.ps1")
    return [str(shell), "-NonInteractive", "-NoProfile", "-File", str(inspect), "-TargetPid", str(bound["pid"]),
            "-ExpectedStartTicks", bound["started"], "-WindowHandle", bound["windows"]["main"]["hwnd"],
            *(["-" + proof] if proof else [])]


@asynccontextmanager
async def retained_selector_observer(bound):
    process = await asyncio.create_subprocess_exec(*owned_pattern_command(bound, "SelectorFault"),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None

    async def read():
        async with asyncio.timeout(12):
            process.stdin.write(b"read\n")
            await process.stdin.drain()
            line = await process.stdout.readline()
            if not line:
                require(False, f"owned selector inspection failed: {(await process.stderr.read())[:512]!r}")
            result = json.loads(line)
            require(result.get("readerPid") == process.pid, "selector evidence is not from the retained observer process")
            return result

    try:
        yield read
    finally:
        process.stdin.close()
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 12)
        except (TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.communicate()
            raise
    require(process.returncode == 0 and not stdout, f"owned selector observer did not close naturally: {stderr[:512]!r}")


def _read_matches_progress(stderr):
    if isinstance(stderr, bytes):
        stderr = stderr.decode("ascii", errors="replace")
    phases = {"entered": "none", "completed": "none"}
    for match in re.finditer(
        r"^ReadMatches phase (entered|completed) ([a-z-]{1,24} [0-9]{1,12}ms)\r?$",
        stderr or "", re.MULTILINE,
    ):
        phases[match[1]] = match[2]
    return f"ReadMatches last entered={phases['entered']}; last completed={phases['completed']}"


class ReadMatchesTimeoutExpired(subprocess.TimeoutExpired):
    def __str__(self):
        return f"{super().__str__()}; {_read_matches_progress(self.stderr)}"


async def inspect_owned_patterns(bound, *, proof=None):
    command = owned_pattern_command(bound, proof)
    try:
        result = await asyncio.to_thread(
            subprocess.run, command,
            capture_output=True, timeout=12, encoding="ascii", errors="replace",
        )
    except subprocess.TimeoutExpired as error:
        if proof != "ReadMatches":
            raise
        raise ReadMatchesTimeoutExpired(
            error.cmd, error.timeout, output=error.output, stderr=error.stderr,
        ) from error
    if result.returncode != 0:
        progress = f"{_read_matches_progress(result.stderr)}; " if proof == "ReadMatches" else ""
        require(False, f"owned pattern inspection failed: {progress}{result.stderr[:512]}")
    return json.loads(result.stdout)


async def observe(wire, recorder, directory, bound, decoy, *, fallback, check_envelope, selection_only=False, invoke_only=False, pins_only=False, controls_only=False, assembled=False, named_only=False, reference_site_packages=None):
    oracle = PatternOracle(directory, recorder.framework, edges=assembled)
    oracle.sequence = read_observation(directory)["seq"]
    previous = await oracle.sample(bound, wire.next_id)
    require(previous["selected"] == ([2] if fallback or assembled else [])
            and not any(v for k, v in previous.items() if k not in ("selected", "edges")),
            f"pattern controls did not start in their fixture-owned state: {previous}")
    decoy_before = await decoy.bracket()
    witness_log(decoy.directory, "before-patterns", decoy_before[1], next_request=wire.next_id)
    tools = ("ui_expand", "ui_collapse", "ui_set_value") if controls_only else ("ui_invoke",) if invoke_only else ("ui_select_items", "ui_get_selected_item") if selection_only else TOOLS
    calls = {tool: [] for tool in tools}
    facts = {tool: [] for tool in tools}
    avalonia_reference = assembled and recorder.framework == "avalonia" and recorder.side == "reference"
    pinned_fallback = avalonia_reference and fallback
    primary_avalonia = avalonia_reference and not fallback
    require(not avalonia_reference or reference_site_packages is not None, "missing pinned Avalonia reference environment")
    if not selection_only and not pins_only and not controls_only:
        owned_patterns = pinned_identity = None
        cases = ([{"name": "Pattern action"}, {"name": "Pattern action", "control_type": "Button", "root_id": "PatternGroup"}]
                 if named_only else [{"automation_id": "PatternInvoke"}])
        if assembled and recorder.side == "reference" and not avalonia_reference:
            owned_patterns = await inspect_owned_patterns(bound)
            witness_log(directory, "owned-provider-patterns", owned_patterns, next_request=wire.next_id)
            require_invoke_window(owned_patterns, bound)
        if not named_only and (invoke_only or assembled):
            cases += [{"name": "Pattern action"},
                      {"name": "Pattern action", "control_type": "Button", "root_id": "PatternGroup"},
                      INVOKE_XPATH]
        invoke_witness = owned_patterns
        can_refresh = True

        async def refresh_invoke_witness():
            nonlocal can_refresh
            can_refresh = False
            observed = await inspect_owned_patterns(bound)
            witness_log(directory, "owned-provider-patterns/invoke-refresh", observed, next_request=wire.next_id)
            return observed

        for args in cases:
            if assembled and recorder.side == "reference" and not (fallback and "xpath" in args):
                if pinned_fallback:
                    report = await inspect_pinned_fallback_receiver(bound, args, reference_site_packages)
                    identity = pinned_fallback_receiver(report, args, bound)
                    require(pinned_identity is None or pinned_identity == identity, "fallback invocation changed its original receiver")
                    pinned_identity = identity
                    witness_log(directory, FALLBACK_INVOKE_WITNESS, report, next_request=wire.next_id)
                elif primary_avalonia:
                    report = await inspect_pinned_fallback_receiver(
                        bound, primary_invoke_reader_selector(args), reference_site_packages)
                    lookup = await call(wire, "ui_find_element", args)
                    check_envelope(lookup, "running", error=lookup.error)
                    require(await oracle.sample(bound, wire.next_id) == previous,
                            "primary Avalonia lookup changed the fixture; no request sent")
                    identity = primary_invoke_receiver(lookup, args, report, bound)
                    require(pinned_identity is None or identity == pinned_identity,
                            "primary Avalonia lookup changed the original receiver; no request sent")
                    pinned_identity = identity
                    witness_log(directory, PRIMARY_INVOKE_WITNESS, report, next_request=wire.next_id)
                else:
                    invoke_witness = await require_released_invoke(
                        invoke_witness, args, bound, refresh_invoke_witness if can_refresh else None)
            answer = await call(wire, "ui_invoke", args)
            current = await oracle.sample(bound, wire.next_id)
            facts["ui_invoke"].append(invoke_observation(
                answer, previous, current, fallback=fallback, pinned_fallback=pinned_fallback))
            calls["ui_invoke"].append(answer)
            previous = current
    if not selection_only and not invoke_only:
        previous = await observe_patterns(wire, oracle, bound, previous, calls, facts, fallback, check_envelope,
                                          expand_only=controls_only, named_toggle=assembled)
        previous = await observe_range(wire, oracle, bound, previous, calls, facts, fallback, check_envelope, recorder.framework)
    if not invoke_only and not controls_only:
        previous = await observe_selection(wire, oracle, bound, previous, calls, facts, fallback, recorder.side,
                                           check_envelope, recorder.framework, assembled=assembled)
    if not named_only and recorder.side == "candidate" and (invoke_only or (assembled and recorder.framework != "wpf")):
        marker = {"automation_id": "PatternInvoke"}
        found = await call(wire, "ui_find_element", marker)
        initial = await oracle.sample(bound, wire.next_id)
        require(found.error is None and found.body.get("automationId") == "PatternInvoke" and initial == previous,
                "finding the original button failed or changed the receiver")
        pinned = await call(wire, "ui_invoke", marker)
        current = await oracle.sample(bound, wire.next_id)
        require(pinned.error is None and pinned.body.get("method") == "InvokePattern", "initial pin did not work")
        require_effect(initial, current, "ui_invoke")
        replaced = await oracle.sample(bound, wire.next_id, action="replace-pattern-button")
        require(replaced == current, "replacing the button dispatched an action")
        stale = await call(wire, "ui_invoke", marker)
        current = await oracle.sample(bound, wire.next_id)
        require(stale.error == ("The session, process, main window, or the element resolved for this action changed before dispatch."
                                if fallback else "The invocation target changed since the previous find."),
                f"the stale identity was not the reason for refusal: {stale.envelope}")
        require_effect(replaced, current, "ui_invoke", refused=True)
        replacement = await call(wire, "ui_find_element", marker)
        after_find = await oracle.sample(bound, wire.next_id)
        require(replacement.error is None and replacement.body.get("automationId") == "PatternInvoke" and after_find == current,
                "fresh replacement lookup failed or changed its receiver")
        fresh = await call(wire, "ui_invoke", marker)
        newest = await oracle.sample(bound, wire.next_id)
        require(fresh.error is None and fresh.body.get("method") == "InvokePattern"
                and newest == {**replaced, "replacementInvokeCount": replaced["replacementInvokeCount"] + 1},
                "freshly selected replacement did not receive exactly one invocation")
        if pins_only or assembled:
            evidence = {"originalBefore": initial, "afterOriginal": replaced, "staleRefusal": stale.error,
                        "afterStale": current, "afterFreshFind": after_find, "afterFreshInvoke": newest}
            actions = [found, pinned, stale, replacement, fresh]
            if assembled:
                recorder.record("candidate-safety/stale-pin", "stale observation refused and replacement rediscovered",
                                evidence, actions)
            else:
                calls["ui_invoke"].extend(actions)
                facts["ui_invoke"].append(evidence)
    if controls_only and recorder.side == "candidate":
        lost = await pattern_sibling_sample(oracle, "hide-pattern-root", bound, wire.next_id)
        require(lost[0] == previous and not lost[1]["controls"]["expanded"], "fixture changed a control while hiding its original root")
        denied = await call(wire, "ui_expand", {"automation_id": BRANCH})
        after_denial = await pattern_sibling_sample(oracle, "pattern-sample", bound, wire.next_id)
        require(denied.error == "The session, process, main window, or the element resolved for this action changed before dispatch."
                and after_denial == lost, "a changed original window was not refused without acting on its sibling")
    decoy_after = require_fresh_pair(decoy_before, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-patterns", decoy_after, next_request=wire.next_id)
    for tool in tools:
        if calls[tool]:
            recorder.record("tool:" + tool, f"{tool}: compared the public reply with independent {recorder.framework} state",
                            {"observations": facts[tool]}, calls[tool])



async def observe_patterns(wire, oracle, bound, previous, calls, facts, fallback, check_envelope, *, expand_only=False, named_toggle=False):
    selector = named_toggle_selector(oracle.framework, fallback)
    actions = [] if expand_only else [
        *([("ui_toggle", selector, None)] if named_toggle else []),
        (
            "ui_toggle",
            {
                "automation_id": TOGGLE,
                "name": "Pattern option",
                "control_type": "CheckBox",
                "root_id": selector.get("root_id", "PatternGroup"),
            },
            None,
        ),
        (
            "ui_toggle",
            {"xpath": "//*[@AutomationId='PatternToggle']"},
            NO_XPATH if fallback else None,
        ),
    ]
    if fallback:
        actions.append(("ui_toggle", {"automation_id": TOGGLE}, None))
    for tool in ("ui_expand", "ui_expand", "ui_collapse", "ui_collapse"):
        actions.append((tool, {"automation_id": BRANCH}, UNSUPPORTED if fallback else None))

    absent = "AbsentPatternBranch"
    actions.append(
        (
            "ui_expand",
            {"automation_id": absent},
            UNSUPPORTED
            if fallback
            else f"FlaUI bridge error: Internal error: Element not found: {absent}",
        )
    )
    for tool, args, refusal in actions:
        answer = await call(wire, tool, args)
        current = await oracle.sample(bound, wire.next_id)
        check_envelope(answer, "running", error=refusal)
        require_effect(previous, current, tool, refused=refusal is not None)
        if refusal:
            require(
                answer.error == refusal,
                f"{tool} did not return its documented refusal: {answer.envelope}",
            )
            data = {"error": answer.error}
        else:
            require(answer.error is None, f"{tool} refused a supported action: {answer.error}")
            body = answer.body
            if tool == "ui_toggle":
                data = toggle_result(body, current)
            else:
                result_key = "expanded" if tool == "ui_expand" else "collapsed"
                data = body
                require(
                    body.get(result_key) is True
                    and body.get("automation_id") == BRANCH
                    and body.get("was_already") is (current == previous),
                    f"{tool} reply differs from its receiver: {body}",
                )
        calls[tool].append(answer)
        # require_effect checked every sibling above; compare only this operation's effect across different installs.
        field = "checked" if tool == "ui_toggle" else "expanded"
        facts[tool].append({"reply": data, "before": previous[field], "after": current[field]})
        previous = current
    return previous
