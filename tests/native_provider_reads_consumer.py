"""Record the two released read-only provider tools on both installed peers.

:func:`journey` drives one installed peer — the released Python 0.23.17 CLI or the native
standalone host — over the same owned WPF discovery fixture as
``tests.native_window_discovery_consumer`` and returns a :class:`Recorder` holding what
that peer actually answered for ``ui_property`` and ``ui_read_text``. The runner owns the
processes, the fixture and the decoy; this module only speaks the wire and writes the
fixture's ``command.json``.

Every shape pinned here is taken from the pinned release ``0.23.17``:

* ``src/netcoredbg_mcp/tools/ui_evidence.py`` — ``ui_property`` accepts the single action
  ``read``; it refuses an unknown action, a missing property name and an empty selector as
  ``status="FAIL"`` data *before* a backend runs; it reports a backend miss as ``BLOCKED``
  with ``reason="selector not found"``; otherwise it answers ``PASS``. Its payload is the
  backend row filtered through a fixed key list, then ``property``, ``value``, an optional
  ``source`` and the ``selector`` — so no arbitrary member of the element row can appear.
* ``src/netcoredbg_mcp/tools/ui.py`` — ``ui_read_text`` publishes the backend's own
  ``{text, source}`` and turns a raised backend error into the released error envelope.
* ``src/netcoredbg_mcp/ui/pywinauto_backend.py`` — that profile raises for a selector that
  resolves nothing, and its text order is ValuePattern, Name, WindowText,
  LegacyIAccessible name/value, then visible Text descendants. It never tries TextPattern.

The fixture publishes its own marker names in ``observation.json``, so every successful
read is compared against that independent record rather than against another peer's
answer. An element with no text is kept as its own result: the released reader answers an
empty ``text`` with source ``None``, which is a success, not a missing element.

Every selector here names a control the fixture itself publishes inside the selected
window; nothing outside the owned project or window is addressed.
"""

from __future__ import annotations

import os
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import native_pattern_actions_consumer as patterns
from .native_window_discovery_consumer import (
    MARKER_ID,
    MARKER_TYPE,
    MARKERS,
    ROOT_ID,
    Call,
    DecoyOracle,
    ObservationError,
    Oracle,
    Recorder,
    call,
    decoy_observation,
    read_observation,
    require,
    require_fresh_pair,
    state,
    wait_for_phase,
    witness_log,
)

TOOLS = ("ui_property", "ui_read_text", *patterns.TOOLS)
FRAMEWORKS = ("wpf", "winforms", "avalonia")
CASES = ("AC-030-1", "AC-030-2")
SIDES = ("reference", "candidate")

#: The fixture's own marker control, published in ``DiscoveryProtocol``.
TEXT_AUTOMATION_ID = MARKER_ID
TEXT_CONTROL_TYPE = MARKER_TYPE
DECOY_MARKER = "Decoy marker"

#: The released refusals, all of them data rather than transport errors.
ACCEPTED_ACTIONS = ["read"]
ACCEPTED_PROPERTIES = [
    "AutomationId",
    "Name",
    "ControlType",
    "ClassName",
    "Text",
    "Value",
    "ValueText",
]
SELECTOR_KEYS = ["automation_id", "name", "control_type", "root_id", "xpath"]
UNKNOWN_ACTION_REASON = "unknown property action"
INVALID_PROPERTY_REASON = "invalid property"
INVALID_SELECTOR_REASON = "invalid selector"
SELECTOR_MISS_REASON = "selector not found"
UNKNOWN_ACTION_NEXT_STEP = 'Use ui_property(action="read") for read-only property evidence.'
INVALID_PROPERTY_NEXT_STEP = "Provide property or property_name to read."
SELECTOR_NEXT_STEP = "Inspect the fixture UI tree and update the selector."

#: The released ``_bounded_property_backend_result`` key list. A PASS may carry these,
#: and the three the tool adds. Anything else in a body is an unbounded or arbitrary
#: member the release would have dropped.
BACKEND_KEYS = (
    "status",
    "found",
    "reason",
    "error",
    "matched",
    "unsupported",
    "backend",
    "requested",
    "accepted",
    "next_step",
    "source",
)
ENVELOPE_KEYS = ("property", "value", "selector")
UNBOUNDED_KEYS = frozenset({"full_tree", "raw_tree", "ui_tree", "window_tree"})

#: Text-family property names the release routes through its text reader.
TEXT_PROPERTY_NAMES = ("text", "value", "valuetext")

#: A selector no control in the owned window carries.
ABSENT_AUTOMATION_ID = "providerReadMarkerThatIsNotThere"
EMPTY_READ_MARKER_ID = "EmptyReadMarker"

#: The text sources each backend can legally report, in its released order. A source
#: outside its own order would mean the peer claimed a strategy it does not run.
BRIDGE_SOURCES = (
    "ValuePattern",
    "TextPattern",
    "Name",
    "LegacyIAccessible.Name",
    "LegacyIAccessible.Value",
    "TextDescendants",
)
FALLBACK_SOURCES = (
    "ValuePattern",
    "Name",
    "WindowText",
    "LegacyIAccessible.Name",
    "LegacyIAccessible.Value",
    "TextDescendants",
)


def is_text_property(name: str) -> bool:
    return name.lower() in TEXT_PROPERTY_NAMES


#: The released public envelope fields both tools answer with, and the only ones compared
#: across peers. Numeric request ids, timing and nesting order are not part of this: a
#: project that compared whole frames would fail on its own bookkeeping rather than on a
#: difference a client can see.
ENVELOPE_STATE = "state"
ERROR_SUFFIX = ". Try one of the suggested next_actions."

#: The released state action lists, in released order
#: (``src/netcoredbg_mcp/response.py`` ``VALID_ACTIONS``). Running is the only state these
#: reads answer in, but the table is spelled out so a later profile cannot drift silently.
RELEASED_ACTIONS = {
    "idle": ["start_debug", "attach_debug", "get_progress"],
    "initializing": ["get_debug_state", "get_progress", "stop_debug"],
    "configured": [
        "get_debug_state",
        "get_progress",
        "stop_debug",
        "add_breakpoint",
        "add_function_breakpoint",
        "get_loaded_sources",
    ],
    "running": [
        "pause_execution",
        "get_output",
        "get_output_tail",
        "search_output",
        "get_debug_state",
        "debuggee_activity",
        "get_progress",
        "stop_debug",
        "add_breakpoint",
        "add_function_breakpoint",
        "get_loaded_sources",
    ],
    "terminated": [
        "get_output",
        "get_output_tail",
        "search_output",
        "get_progress",
        "get_loaded_sources",
        "stop_debug",
        "start_debug",
    ],
}

#: The released state messages, verbatim (``STATE_MESSAGES``).
RELEASED_MESSAGES = {
    "idle": "No active debug session.",
    "initializing": "Debug session is initializing.",
    "configured": "Debug session configured. Breakpoints set, awaiting launch.",
    "running": (
        "Program is RUNNING. Variable references from previous stops are INVALID. "
        "Do NOT call get_variables — wait for the program to stop."
    ),
    "terminated": "Program has terminated. Check output for errors, then stop the session.",
}


def envelope_facts(call_: Call) -> dict:
    """Project the stable public envelope fields of one read answer.

    What is kept is what a client can rely on: the state, the exact ordered hint list for
    that state, the released state message, whether this is an error, and — for an error —
    the released recovery sentence. Request ids, elapsed time and nesting order are left
    out; a difference in any of them is not a difference in the published contract.
    """
    envelope = call_.envelope
    if not isinstance(envelope, dict):
        raise ObservationError(f"{call_.name} answered with no envelope object: {envelope!r}")
    state = envelope.get("state")
    if not (isinstance(state, str) and state.strip()):
        raise ObservationError(f"{call_.name} answered without a state: {sorted(envelope)}")
    actions = envelope.get("next_actions")
    if not isinstance(actions, list):
        raise ObservationError(f"{call_.name} answered without next_actions: {sorted(envelope)}")
    message = envelope.get("message")
    if not (isinstance(message, str) and message.strip()):
        raise ObservationError(f"{call_.name} answered without a message: {sorted(envelope)}")
    error = envelope.get("error")
    is_error = isinstance(error, str) and bool(error.strip())
    return {
        "state": state,
        "next_actions": actions,
        "message": message,
        "error": error if is_error else None,
        "data": envelope.get("data"),
    }


def released_envelope(state: str, *, error: str | None = None, message: str | None = None) -> dict:
    """The envelope the release builds for one state, with or without an error."""
    require(state in RELEASED_ACTIONS, f"no released action list for {state!r}")
    actions = list(RELEASED_ACTIONS[state])
    if error is None:
        base = message if message is not None else RELEASED_MESSAGES.get(state, "")
        return {"state": state, "next_actions": actions, "message": base, "error": None}
    return {
        "state": state,
        "next_actions": actions,
        "message": f"Error: {error}{ERROR_SUFFIX}",
        "error": error,
    }


def require_envelope(call_: Call, state: str, *, error: str | None = None) -> dict:
    """Require one answer's public envelope to be exactly what the release publishes.

    An ordinary error must carry the released recovery sentence; an uncertain outcome must
    not, because its own "do not retry" guidance is the last thing the client reads.
    """
    facts = envelope_facts(call_)
    require(
        facts["state"] == state,
        f"{call_.name} answered in state {facts['state']!r}, expected {state!r}",
    )
    require(
        facts["next_actions"] == RELEASED_ACTIONS[state],
        f"{call_.name} answered hints {facts['next_actions']}, the release publishes "
        f"{RELEASED_ACTIONS[state]}",
    )
    if error is None:
        require(facts["error"] is None, f"{call_.name} was an error: {facts['error']!r}")
        require(
            facts["message"] == RELEASED_MESSAGES[state],
            f"{call_.name} message {facts['message']!r}, the release publishes "
            f"{RELEASED_MESSAGES[state]!r}",
        )
        return facts
    require(facts["error"] == error, f"{call_.name} error {facts['error']!r}, expected {error!r}")
    require(
        facts["message"] == f"Error: {error}{ERROR_SUFFIX}",
        f"{call_.name} message {facts['message']!r} is not the released error form",
    )
    return facts


def require_uncertain_envelope(call_: Call, state: str) -> dict:
    """An unknown-outcome error keeps the bare message and never gains a retry hint."""
    facts = envelope_facts(call_)
    require(facts["error"], f"{call_.name} was not an error")
    require(
        facts["next_actions"] == RELEASED_ACTIONS[state],
        f"{call_.name} uncertain error published {facts['next_actions']}",
    )
    require(
        facts["message"] == f"Error: {facts['error']}",
        f"{call_.name} uncertain error appended guidance: {facts['message']!r}",
    )
    require(
        not facts["message"].endswith(ERROR_SUFFIX),
        f"{call_.name} uncertain error invited a retry: {facts['message']!r}",
    )
    return facts


def accepted_property(name: str) -> bool:
    return name.lower() in {item.lower() for item in ACCEPTED_PROPERTIES}


# ── payload facts ────────────────────────────────────────────────────────────────


def property_facts(call_: Call) -> dict:
    """Project one ``ui_property`` answer the way the release shapes it.

    A refusal is data, not a transport error, so both outcomes are read from the body.
    Only members the release would publish are accepted, which is what keeps an
    arbitrary element member from reaching a client unnoticed.
    """
    require(call_.error is None, f"ui_property raised instead of answering data: {call_.error}")
    body = call_.body
    status = body.get("status")
    if status == "FAIL":
        require(
            set(body) <= set(BACKEND_KEYS) | {"action", "accepted_actions", "accepted_properties"},
            f"a FAIL published an unexpected member: {sorted(body)}",
        )
        return {
            "status": status,
            "reason": body.get("reason"),
            "action": body.get("action"),
            "accepted_actions": body.get("accepted_actions"),
            "accepted_properties": body.get("accepted_properties"),
            "next_step": body.get("next_step"),
        }
    if status == "BLOCKED":
        requested = body.get("requested") or {}
        accepted = body.get("accepted") or {}
        result = body.get("result")
        require(
            isinstance(requested, dict) and isinstance(requested.get("selector"), dict),
            f"a blocked property read carries no requested selector: {sorted(body)}",
        )
        require(
            isinstance(accepted, dict) and accepted.get("selector_keys") == SELECTOR_KEYS,
            f"the blocked property read publishes {accepted.get('selector_keys')!r}"
            if isinstance(accepted, dict)
            else f"the blocked property read publishes no accepted keys: {sorted(body)}",
        )
        if not isinstance(result, dict):
            raise ObservationError(f"a blocked read carries no bounded result: {sorted(body)}")
        require(
            set(body) <= set(BACKEND_KEYS) | {"requested", "accepted", "result"},
            f"a BLOCKED published an unexpected member: {sorted(body)}",
        )
        bounded: dict = result
        require(
            set(bounded) <= set(BACKEND_KEYS),
            f"the blocked result carries a member the release drops: {sorted(bounded)}",
        )
        require(
            not UNBOUNDED_KEYS & set(bounded),
            f"the blocked result carries a tree: {sorted(bounded)}",
        )
        return {
            "status": status,
            "reason": body.get("reason"),
            "requested": requested["selector"],
            "next_step": body.get("next_step"),
            "result": {key: bounded.get(key) for key in sorted(bounded)},
        }

    require(status == "PASS", f"ui_property answered neither PASS nor a refusal: {sorted(body)}")
    require(
        isinstance(body.get("property"), str) and body["property"],
        f"a PASS carries no property name: {sorted(body)}",
    )
    require("value" in body, f"a PASS carries no value key: {sorted(body)}")
    require(isinstance(body.get("selector"), dict), f"a PASS carries no selector: {sorted(body)}")
    published = set(body) - set(BACKEND_KEYS) - set(ENVELOPE_KEYS)
    require(
        not published,
        f"a PASS published a member the release drops: {sorted(published)}",
    )
    require(not UNBOUNDED_KEYS & set(body), f"a PASS carries a tree: {sorted(body)}")
    facts = {
        "status": status,
        "property": body["property"],
        "value": body.get("value"),
        "selector": body["selector"],
    }
    if "source" in body:
        facts["source"] = body["source"]
    if "found" in body:
        facts["found"] = body["found"]
    return facts


def require_property_refusal(facts, reason, *, action=None):
    require(facts["status"] == "FAIL" and facts["reason"] == reason, "wrong invalid property refusal")
    if reason == UNKNOWN_ACTION_REASON:
        require(facts["action"] == action and facts["accepted_actions"] == ACCEPTED_ACTIONS and
                facts["next_step"] == UNKNOWN_ACTION_NEXT_STEP, "unknown action lost the released recovery fields")
    elif reason == INVALID_PROPERTY_REASON:
        require(facts["accepted_properties"] == ACCEPTED_PROPERTIES and facts["next_step"] == INVALID_PROPERTY_NEXT_STEP,
                "missing property lost the released recovery fields")
    return facts


def require_missing_property(facts, selector):
    require(facts["status"] in ("BLOCKED", "PASS") and facts.get("value") is None and facts.get("found") is not True,
            "missing selector did not return a bounded miss")
    if facts["status"] == "BLOCKED":
        require(facts.get("reason") == SELECTOR_MISS_REASON and facts.get("requested") == selector and
                facts.get("next_step") == SELECTOR_NEXT_STEP, "blocked property miss lost the released recovery fields")
    return facts


def text_facts(call_: Call) -> dict:
    """Project one ``ui_read_text`` answer: the released text and its source."""
    if call_.error is not None:
        return {"refused": True, "reason": call_.error}
    body = call_.body
    require(
        set(body) == {"text", "source"}, f"ui_read_text published extra members: {sorted(body)}"
    )
    require(isinstance(body.get("text"), str), f"ui_read_text published no text: {sorted(body)}")
    require(
        isinstance(body.get("source"), str) and body["source"],
        f"ui_read_text published no source: {sorted(body)}",
    )
    return {"refused": False, "text": body["text"], "source": body["source"]}


def marker_text(observation: dict, role: str) -> str:
    """The marker text the fixture itself published for one window role."""
    markers = observation.get("markers")
    if not isinstance(markers, dict):
        raise ObservationError(f"the fixture published no marker map: {markers!r}")
    value = markers.get(role)
    if not (isinstance(value, str) and value.strip()):
        raise ObservationError(f"the fixture published no {role} marker text")
    return value


def text_profile(source: str) -> str | None:
    """Which backend's released order can produce ``source``, if exactly one can."""
    allowed = [
        name
        for name, order in (("bridge", BRIDGE_SOURCES), ("fallback", FALLBACK_SOURCES))
        if source in order
    ]
    if not allowed:
        raise ObservationError(f"text source {source!r} is in neither backend's released order")
    return allowed[0] if len(allowed) == 1 else None


def require_text_from_fixture(facts: dict, expected: str) -> str:
    """A text read must equal the fixture's own marker text, and be a success at all.

    The distinction this keeps is the one that matters: an element whose text the fixture
    publishes is a success only with the same text. A known empty receiver has no source.
    """
    require(not facts["refused"], f"the text read was refused: {facts.get('reason')}")
    if expected == "":
        require(facts["text"] == "" and facts["source"] == "None", f"expected a present empty receiver: {facts}")
        return facts["source"]
    require(
        facts["text"] != "",
        f"the text read reported source {facts['source']!r} with empty text",
    )
    require(
        facts["text"] == expected,
        f"the text read answered {facts['text']!r}; the fixture publishes {expected!r}",
    )
    text_profile(facts["source"])
    return facts["source"]


def require_property_from_fixture(facts: dict, name: str, expected: str) -> dict:
    """A successful ``ui_property`` read must equal the fixture's own text too."""
    require(
        facts["status"] == "PASS", f"the {name} property read answered {facts['status']}: {facts}"
    )
    require(
        facts["property"] == name,
        f"the property read answered for {facts['property']!r} instead of {name!r}",
    )
    require(
        facts["value"] == expected,
        f"the {name} read answered {facts['value']!r}; the fixture publishes {expected!r}",
    )
    return facts


def selector_precedence_root(framework):
    return "ProviderSelectorRoot" if framework == "avalonia" else ROOT_ID


def selector_precedence_requests(framework, index, marker_text):
    root = selector_precedence_root(framework)
    item_id, item_name = f"PatternItem{index}", f"Pattern item {index}"
    item = {"name": item_name} if framework == "winforms" else {"automation_id": item_id}
    xpath = f"//*[@Name='{item_name}']" if framework == "winforms" else f"//*[@AutomationId='{item_id}']"
    by_id = {"automation_id": TEXT_AUTOMATION_ID, "name": item_name, "xpath": xpath, "root_id": root}
    by_xpath = {"name": marker_text, "xpath": xpath, "root_id": root}
    name_read = {"action": "read", "property": "Name"}
    text_read = {"action": "read", "property": "Text"}
    return {
        "conflict-control": ("ui_property", {**name_read, **item, "root_id": root}),
        "conflicting-id-and-name": ("ui_property", {**name_read, **by_id}),
        "text-id-first": ("ui_property", {**text_read, **by_id}),
        "id-first": ("ui_read_text", by_id),
        "name-before-xpath": ("ui_property", {**name_read, **by_xpath}),
        "text-xpath-first": ("ui_property", {**text_read, **by_xpath}),
        "xpath-first": ("ui_read_text", by_xpath),
    }


def selected_xpath_cases(fallback):
    root = "PatternGroup"
    yield "xpath", {"automation_id": patterns.LIST, "root_id": root, "xpath": "//*[@AutomationId='AbsentList']"}
    if not fallback:
        yield "xpath-backstop", {"automation_id": "AbsentList", "root_id": root,
                                 "xpath": f"//*[@AutomationId='{patterns.LIST}']"}


def selected_xpath_evidence(answer, before, after, framework, side, fallback):
    left, right = (state(sample, required=("main",)) for sample in (before, after))
    require(left["started"].isdecimal() and int(left["started"]) > 0 and isinstance(left["input"], dict)
            and left["seq"] + 1 == right["seq"]
            and all(left[key] == right[key] for key in ("pid", "started", "windows", "input")),
            "selected-item read did not preserve the same owned window and fresh receiver")
    receiver = before["patternControls"]
    require(receiver["selected"] == [2] and receiver == after["patternControls"],
            "selected-item selector did not preserve the independently preselected row")
    require_envelope(answer, "running")
    require(answer.error is None, "selected-item selector reported an action error")
    return patterns.selected_row_observation(answer.body, receiver["selected"], fallback, framework, side)


async def selected_xpath_reads(wire, recorder, directory, main, decoy, fallback):
    controls = patterns.PatternOracle(directory, recorder.framework, edges=True)
    controls.sequence = read_observation(directory)["seq"]
    witness = await decoy.bracket()
    witness_log(decoy.directory, "before-selected-selectors", witness[1], next_request=wire.next_id)
    for key, args in selected_xpath_cases(fallback):
        label = f"selected-selectors/{key}"
        before = await controls.snapshot(main, wire.next_id, label=label + ":before")
        answer = await call(wire, "ui_get_selected_item", args)
        after = await controls.snapshot(main, wire.next_id, label=label + ":after")
        evidence = selected_xpath_evidence(answer, before, after, recorder.framework, recorder.side, fallback)
        recorder.record(label, "selected-item selector bound to fresh before and after receiver samples", evidence, [answer])
    final = require_fresh_pair(witness, await decoy.bracket(), main)
    witness_log(decoy.directory, "after-selected-selectors", final, next_request=wire.next_id)


async def selector_reads(wire, recorder, directory, main, decoy, expected_text, fallback, *, selected_only=False, conflicts_only=False, cross_framework=False, repair_only=False, assembled=False, stop_after_empty=False):
    """Cover the selector options without dispatching any UI action."""
    controls = patterns.PatternOracle(directory, recorder.framework, edges=assembled)
    prefix = ("selector-precedence/" if conflicts_only else "selectors/") if assembled else ""
    controls.sequence = read_observation(directory)["seq"]
    initial_sample = await controls.snapshot(main, wire.next_id)
    initial = initial_sample["patternControls"]
    require(initial["selected"] == [2], "list was not independently preselected by the fixture")
    if cross_framework:
        require(initial_sample.get("emptyReadMarker") == {"automationId": EMPTY_READ_MARKER_ID, "text": ""},
                "the fixture does not attest a present empty marker")
    witness = await decoy.bracket()
    witness_log(decoy.directory, prefix + "before-selector-reads", witness[1], next_request=wire.next_id)
    calls, facts = {}, {}

    async def record(tool, args, validate, key, error=None, *, text_miss=False):
        answer = await call(wire, tool, args)
        sample = await controls.snapshot(main, wire.next_id, label=f"{prefix}{tool}/{key}" if assembled else None)
        observed_timeout = (assembled and fallback and recorder.side == "reference" and (
            (key == "conflicting-name" and answer.error == "timed out") or
            (key == "name" and recorder.framework == "avalonia" and answer.error == "Get element info timed out after 5 seconds")
        ))
        if observed_timeout:
            evidence = {"status": "TIMEOUT", "reason": answer.error}
        else:
            evidence = {"error": error} if error else validate(answer)
        require_envelope(answer, "running", error=evidence["reason"] if text_miss or observed_timeout else error)
        require(sample["patternControls"] == initial, "a read changed a provider receiver")
        if cross_framework:
            require(sample.get("emptyReadMarker") == initial_sample["emptyReadMarker"]
                    and state(sample, required=("main",))["input"] == main["input"],
                    "a read altered the marker or produced input")
        calls.setdefault(tool, []).append(answer)
        facts.setdefault(tool, []).append(evidence)
        recorder.record(f"{prefix}tool:{tool}/{key}", f"{key}: observed the scoped receiver or its actual refusal", evidence, [answer])

    def empty_text(answer):
        data = text_facts(answer)
        require_text_from_fixture(data, initial_sample["emptyReadMarker"]["text"])
        return data

    if repair_only:
        selector = {"automation_id": EMPTY_READ_MARKER_ID, "root_id": ROOT_ID}
        await record("ui_property", {"action": "read", "property": "AutomationId", **selector},
                     lambda a: require_property_from_fixture(property_facts(a), "AutomationId", EMPTY_READ_MARKER_ID),
                     "present-empty-marker")
        await record("ui_read_text", selector, empty_text, "empty-text")
        await record("ui_property", {"action": "read", "property": "Text", **selector},
                     lambda a: require_property_from_fixture(property_facts(a), "Text", ""), "empty-text-property")
    elif conflicts_only:
        require(not fallback, "conflicting XPath criteria require the bridge profile")
        sibling_index = initial["selected"][0]
        sibling_name = f"Pattern item {sibling_index}"
        plan = selector_precedence_requests(recorder.framework, sibling_index, expected_text)

        def value(key, expected):
            return lambda a: require_property_from_fixture(property_facts(a), key, expected)

        def text_value(answer, expected):
            data = text_facts(answer)
            require_text_from_fixture(data, expected)
            return data

        by_id = plan["id-first"][1]

        def conjunction_miss(answer):
            data = property_facts(answer)
            require(data["status"] in ("BLOCKED", "PASS") and data.get("value") is None
                    and answer.body.get("found") is not True, f"contradictory criteria selected a receiver: {data}")
            if data["status"] == "BLOCKED":
                require(data["reason"] == SELECTOR_MISS_REASON and data["requested"] == by_id,
                        f"blocked response did not describe the original selector: {data}")
            return data

        validators = {
            "conflict-control": value("Name", sibling_name),
            "conflicting-id-and-name": conjunction_miss,
            "text-id-first": value("Text", expected_text),
            "id-first": lambda reply: text_value(reply, expected_text),
            "name-before-xpath": value("Name", expected_text),
            "text-xpath-first": value("Text", sibling_name),
            "xpath-first": lambda reply: text_value(reply, sibling_name),
        }
        for key, (tool, args) in plan.items():
            await record(tool, args, validators[key], key)
    elif not selected_only:
        named = {"name": expected_text, "control_type": TEXT_CONTROL_TYPE, "root_id": ROOT_ID}
        marker_xpath = f"//*[@AutomationId='{TEXT_AUTOMATION_ID}']"
        prop = "ui_property"
        def check_property(answer, key, value):
            return require_property_from_fixture(property_facts(answer), key, value)
        await record(prop, {"action": "read", "property": "Name", "property_name": "AutomationId", **named},
                     lambda a: check_property(a, "AutomationId", TEXT_AUTOMATION_ID), "name")
        await record(prop, {"action": "read", "property": "ControlType", "property_name": None, **named},
                     lambda a: check_property(a, "ControlType", TEXT_CONTROL_TYPE), "control_type")
        xpath_error = "XPath search requires FlaUI backend. Install FlaUIBridge.exe or use automationId/name/controlType search instead."
        await record(prop, {"action": "read", "property": "Name", "xpath": marker_xpath, "root_id": ROOT_ID},
                     lambda a: check_property(a, "Name", expected_text), "xpath", xpath_error if fallback else None)
        def check_text(answer):
            data = text_facts(answer)
            require_text_from_fixture(data, expected_text)
            if not cross_framework:
                require(data["source"] == "Name", "unexpected source for the WPF marker")
            return data
        text_error = "XPath search requires FlaUI backend. Use automationId/name/controlType for text extraction on pywinauto."
        await record("ui_read_text", {"xpath": marker_xpath, "root_id": ROOT_ID}, check_text, "xpath", text_error if fallback else None)
    if cross_framework and not repair_only:
        def property_refusal(answer, reason):
            return require_property_refusal(property_facts(answer), reason)

        def property_miss(answer, selector):
            data = property_facts(answer)
            require(data["status"] in ("BLOCKED", "PASS") and data.get("value") is None
                    and answer.body.get("found") is not True, f"missing selector identified a receiver: {data}")
            if data["status"] == "BLOCKED":
                require(data["reason"] == SELECTOR_MISS_REASON and data["requested"] == selector,
                        f"wrong requested selector in the refusal: {data}")
            return data

        def missing_text(answer):
            data = text_facts(answer)
            require(data["refused"] and data["reason"].strip(), f"an absent element returned a value: {data}")
            return data

        marker = {"automation_id": TEXT_AUTOMATION_ID}
        empty = {"automation_id": EMPTY_READ_MARKER_ID, "root_id": ROOT_ID}
        missing = {"automation_id": ABSENT_AUTOMATION_ID}
        conflicting = {**marker, "name": "Absent marker name", "root_id": ROOT_ID}
        read = {"action": "read"}
        name_read = {**read, "property": "Name"}
        await record(prop, {**name_read, **marker}, lambda a: check_property(a, "Name", expected_text), "unscoped-name")
        await record("ui_read_text", marker, check_text, "unscoped-marker-text")
        await record("ui_read_text", {"name": expected_text, "root_id": ROOT_ID}, check_text, "scoped-name-text")
        await record(prop, {**name_read, **conflicting}, lambda a: property_miss(a, conflicting), "conflicting-name")
        await record(prop, {**read, "property": "AutomationId", **empty},
                     lambda a: check_property(a, "AutomationId", EMPTY_READ_MARKER_ID), "present-empty-marker")
        if not stop_after_empty:
            await record("ui_read_text", empty, empty_text, "empty-text")
            await record(prop, {**read, **marker}, lambda a: property_refusal(a, INVALID_PROPERTY_REASON), "missing-property")
            await record(prop, name_read, lambda a: property_refusal(a, INVALID_SELECTOR_REASON), "missing-selector")
            await record(prop, {**name_read, **missing}, lambda a: property_miss(a, missing), "missing-target")
            await record("ui_read_text", missing, missing_text, "missing-text-target", text_miss=True)
    if not (assembled or conflicts_only or repair_only or (cross_framework and fallback and recorder.framework == "avalonia")):
        for key, args in selected_xpath_cases(fallback):
            await record("ui_get_selected_item", args,
                         lambda a: patterns.selected_row_evidence(a.body, initial["selected"], fallback, recorder.framework), key)
    final = require_fresh_pair(witness, await decoy.bracket(), main)
    witness_log(decoy.directory, prefix + "after-selector-reads", final, next_request=wire.next_id)
    for tool, samples in calls.items():
        recorder.record(prefix + "tool:" + tool, "read-only selector and independent unchanged list/controls", {"reads": facts[tool]}, samples)


# ── one peer ─────────────────────────────────────────────────────────────────────


FALLBACK_PROPERTY_MISS_ALIASES = ("Text", "Value", "ValueText")
ABSENT_TEXT_ROOT_ID = "AbsentProviderReadRoot"
FALLBACK_SCOPED_TEXT_MISSES = {
    "tool:ui_read_text/missing-root": ({"automation_id": ABSENT_AUTOMATION_ID, "root_id": ABSENT_TEXT_ROOT_ID},
                                       f"Element not found with criteria {{'auto_id': '{ABSENT_TEXT_ROOT_ID}'}}: timed out"),
    "tool:ui_read_text/missing-child": ({"automation_id": ABSENT_AUTOMATION_ID, "root_id": ROOT_ID}, "timed out"),
}


async def journey(
    wire: Any, fixture_dll: Path, oracle_dir: Path, decoy_dir: Path, framework: str, side: str, *, fallback=False, selection_only=False, invoke_only=False, pins_only=False, controls_only=False, idless=False, selectors_only=False, pattern_edges=False, duplicate_ids=False, wpf_gaps=False, invoke_reply_loss=False, assembled=False, action_repair=False, named_only=False, sibling_window=False, reference_empty_probe=False, boundaries_only=False, reference_site_packages=None, winforms10=None
) -> Recorder:
    """Drive the owned fixture on one installed peer and record every read answer.

    The fixture is started through ``start_debug`` and left alive; the caller stops the
    peer. The returned :class:`Recorder` carries the real :class:`Call` objects and, for
    each row, the facts derived from them.
    """
    require(not reference_empty_probe or (assembled and fallback and framework == "avalonia" and side == "reference"),
            "empty-read cutoff is diagnostic-only on the frozen Avalonia fallback")
    require(not invoke_reply_loss or (framework == "wpf" and side == "candidate" and not fallback),
            "held invoke requires the installed native primary WPF profile")
    paired_winforms = framework == "winforms" and (
        patterns.stock_winforms_removal() if winforms10 is None else winforms10
    )
    require(not action_repair or (not fallback and (side == "candidate" or paired_winforms)),
            "only the primary stock WinForms removal can compare both installed peers")
    boundary_cases = framework == "wpf" and not fallback and (assembled or boundaries_only)
    require(not boundaries_only or boundary_cases, "boundary diagnostic requires the primary WPF fixture")
    terminal_hold = assembled and framework == "wpf" and side == "candidate" and not fallback
    fallback_idless = assembled and framework == "wpf" and fallback
    held_invoke = uuid4().hex if invoke_reply_loss or terminal_hold else None
    oracle = Oracle(oracle_dir)
    recorder = Recorder(framework, side, "fallback" if fallback else "primary")
    require(oracle_dir != decoy_dir, "the oracle and the decoy must be different directories")
    witness = await decoy_observation(decoy_dir)
    require(witness["marker"]["text"] == DECOY_MARKER, "the decoy reads an unexpected marker")

    launch = await call(
        wire,
        "start_debug",
        {
            "program": str(fixture_dll),
            "cwd": str(fixture_dll.parent),
            "env": {"NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir), "NATIVE_DISCOVERY_PATTERNS": "1",
                    "NATIVE_DISCOVERY_PATTERN_PRESELECT": "1" if fallback or selectors_only or pattern_edges or assembled or action_repair or boundaries_only else "0",
                    **({"NATIVE_DISCOVERY_EMPTY_SELECTION_WITNESS": "1"} if boundary_cases else {}),
                    **({"NATIVE_DISCOVERY_SELECTOR_FAULT": "1"} if boundary_cases and side == "candidate" else {}),
                    "NATIVE_DISCOVERY_PATTERN_DUPLICATES": "1" if duplicate_ids else "0",
                    "NATIVE_DISCOVERY_PATTERN_EDGES": "1" if pattern_edges or wpf_gaps or held_invoke or assembled or action_repair else "0",
                    **({"NATIVE_DISCOVERY_HELD_INVOKE": held_invoke} if held_invoke else {}),
                    "NATIVE_DISCOVERY_IDLESS": "1" if idless or terminal_hold or fallback_idless else "0",
                    **({"NATIVE_DISCOVERY_SELECTION_WITNESS": "1"}
                       if action_repair or (assembled and framework == "winforms" and not fallback) else {}),
                    "NATIVE_DISCOVERY_EMPTY_READ": "1" if assembled or action_repair or selectors_only in ("provider-read-gaps", "provider-read-repair") else "0"},
            "pre_build": False,
            "stop_at_entry": False,
        },
    )
    require(launch.error is None, f"{side} refused the fixture: {launch.error}")
    require(launch.body.get("success") is True, f"{side} did not start the fixture: {launch.body}")

    main_state = await wait_for_phase(oracle, "main", required=("main",))
    require(main_state["pid"] != witness["pid"], f"{side} bound a process that is also the decoy")
    require(
        main_state["windows"]["main"]["hwnd"] != witness["handle"],
        f"{side} bound the decoy's window",
    )
    expected_text = marker_text(main_state, "main")
    require(
        expected_text == MARKERS["main"],
        f"the fixture published {expected_text!r} as its main marker",
    )

    bound = await call(wire, "get_debug_state")
    require(bound.error is None, f"{side} could not report its debuggee: {bound.error}")
    require(
        bound.body.get("debuggeePid") == main_state["pid"],
        f"{side} is not bound to the fixture it started: {bound.body.get('debuggeePid')!r}",
    )

    # ── positive: both tools over the fixture's own marker ───────────────────────
    decoy = DecoyOracle(decoy_dir)
    if fallback_idless:
        await patterns.observe_fallback_idless(wire, recorder, oracle_dir, main_state, decoy)
        bound = await call(wire, "get_debug_state")
        require(bound.error is None and bound.body.get("debuggeePid") == main_state["pid"],
                f"{side} lost the selected-row receiver after the first invoke")
    if boundaries_only:
        await patterns.observe_provider_boundaries(wire, recorder, oracle_dir, main_state, decoy, edges=False)
        return recorder
    if sibling_window:
        await patterns.observe_selected_sibling(wire, recorder, oracle_dir, main_state, decoy)
        return recorder
    if action_repair:
        await patterns.observe_action_repair(
            wire, recorder, oracle_dir, main_state, decoy, require_envelope, winforms10=paired_winforms
        )
        return recorder
    if invoke_reply_loss:
        await patterns.observe_invoke_reply_loss(wire, recorder, oracle_dir, main_state, decoy, held_invoke,
                                                 cancel=invoke_reply_loss == "invoke-cancel")
        return recorder
    if wpf_gaps:
        await patterns.observe_wpf_pattern_gaps(wire, recorder, oracle_dir, main_state, decoy,
                                                fallback=fallback, check_envelope=require_envelope)
        return recorder
    if duplicate_ids:
        await patterns.observe_duplicate_actions(wire, recorder, oracle_dir, main_state, decoy)
        return recorder
    if pattern_edges:
        await patterns.observe_pattern_edges(wire, recorder, oracle_dir, main_state, decoy, fallback, repair=pattern_edges == "edge-repair")
        return recorder
    if selectors_only:
        await selector_reads(wire, recorder, oracle_dir, main_state, decoy, expected_text, fallback,
                             selected_only=selectors_only == "selected-read", conflicts_only=selectors_only == "selector-conflicts",
                             cross_framework=selectors_only in ("provider-read-gaps", "provider-read-repair"),
                             repair_only=selectors_only == "provider-read-repair")
        return recorder
    if idless:
        await patterns.observe_idless(wire, recorder, oracle_dir, main_state, decoy, scope_only=idless == "named-scope")
        return recorder
    if selection_only or invoke_only or controls_only:
        await patterns.observe(wire, recorder, oracle_dir, main_state, decoy, fallback=fallback,
                               check_envelope=require_envelope, selection_only=selection_only, invoke_only=invoke_only, pins_only=pins_only, controls_only=controls_only, named_only=named_only)
        return recorder
    if assembled:
        await selected_xpath_reads(wire, recorder, oracle_dir, main_state, decoy, fallback)
        await selector_reads(wire, recorder, oracle_dir, main_state, decoy, expected_text, fallback,
                             cross_framework=True, assembled=True, stop_after_empty=reference_empty_probe)
        if reference_empty_probe:
            return recorder
        if not fallback:
            await selector_reads(wire, recorder, oracle_dir, main_state, decoy, expected_text, fallback,
                                 conflicts_only=True, assembled=True)
    read_oracle = patterns.PatternOracle(oracle_dir, framework, edges=True) if assembled else None
    if read_oracle is not None:
        read_oracle.sequence = read_observation(oracle_dir)["seq"]
        before_reads = await read_oracle.snapshot(main_state, wire.next_id, label="before-reads")
    before_decoy = await decoy.bracket()
    witness_log(decoy_dir, "before-reads", before_decoy[1], next_request=wire.next_id)
    by_name = await call(
        wire,
        "ui_property",
        {"action": "read", "property": "Name", "automation_id": TEXT_AUTOMATION_ID},
    )
    require_envelope(by_name, "running")
    name_facts = require_property_from_fixture(property_facts(by_name), "Name", expected_text)
    require(
        name_facts["selector"] == {"automation_id": TEXT_AUTOMATION_ID},
        f"{side} answered for another selector: {name_facts['selector']}",
    )
    recorder.record(
        "tool:ui_property",
        f"read Name={name_facts['value']!r} from {TEXT_AUTOMATION_ID}",
        name_facts,
        [by_name],
    )

    text = await call(wire, "ui_read_text", {"automation_id": TEXT_AUTOMATION_ID})
    require_envelope(text, "running")
    text_row = text_facts(text)
    source = require_text_from_fixture(text_row, expected_text)
    recorder.record(
        "tool:ui_read_text",
        f"read {text_row['text']!r} from {TEXT_AUTOMATION_ID} via {source}",
        text_row,
        [text],
    )

    # The text-family property names are one reader with the text tool in the release.
    for alias in ("Text", "Value"):
        alias_call = await call(
            wire,
            "ui_property",
            {"action": "read", "property_name": alias, "automation_id": TEXT_AUTOMATION_ID},
        )
        alias_facts = property_facts(alias_call)
        require_property_from_fixture(alias_facts, alias, expected_text)
        require(
            alias_facts.get("source") == source,
            f"{side} reported source {alias_facts.get('source')!r} for {alias} "
            f"but {source!r} for ui_read_text",
        )
        recorder.record(
            f"tool:ui_property/{alias.lower()}",
            f"property_name={alias} answered the same text and source as ui_read_text",
            alias_facts,
            [alias_call],
        )

    # ── positive: the released optional arguments ────────────────────────────────
    scoped = await call(
        wire,
        "ui_property",
        {
            "action": "read",
            "property": "AutomationId",
            "automation_id": TEXT_AUTOMATION_ID,
            "root_id": ROOT_ID,
        },
    )
    require_envelope(scoped, "running")
    scoped_facts = property_facts(scoped)
    require_property_from_fixture(scoped_facts, "AutomationId", TEXT_AUTOMATION_ID)
    require(
        scoped_facts["selector"] == {"automation_id": TEXT_AUTOMATION_ID, "root_id": ROOT_ID},
        f"{side} did not echo root_id in the selector: {scoped_facts['selector']}",
    )
    recorder.record(
        "AC-030-1",
        f"root_id={ROOT_ID} scoped the same read and echoed both criteria",
        scoped_facts,
        [scoped],
    )

    typed = await call(
        wire,
        "ui_read_text",
        {"automation_id": TEXT_AUTOMATION_ID, "name": expected_text, "root_id": ROOT_ID},
    )
    require_envelope(typed, "running")
    typed_row = text_facts(typed)
    require_text_from_fixture(typed_row, expected_text)
    recorder.record(
        "tool:ui_read_text/root_id",
        "root_id plus name narrowed to the same marker text",
        typed_row,
        [typed],
    )

    # ── refusals: the released data payloads, before any backend runs ────────────
    unknown = await call(
        wire,
        "ui_property",
        {"action": "write", "property": "Name", "automation_id": TEXT_AUTOMATION_ID},
    )
    require_envelope(unknown, "running")
    unknown_facts = require_property_refusal(property_facts(unknown), UNKNOWN_ACTION_REASON, action="write")
    recorder.record(
        "tool:ui_property/action",
        "an unknown action is the released FAIL payload and reads nothing",
        unknown_facts,
        [unknown],
    )

    unnamed = await call(
        wire, "ui_property", {"action": "read", "automation_id": TEXT_AUTOMATION_ID}
    )
    require_envelope(unnamed, "running")
    unnamed_facts = require_property_refusal(property_facts(unnamed), INVALID_PROPERTY_REASON)
    recorder.record(
        "tool:ui_property/property",
        "a missing property name is the released FAIL payload with the accepted names",
        unnamed_facts,
        [unnamed],
    )

    selectorless = await call(wire, "ui_property", {"action": "read", "property": "Name"})
    require_envelope(selectorless, "running")
    selectorless_facts = require_property_refusal(property_facts(selectorless), INVALID_SELECTOR_REASON)
    recorder.record(
        "tool:ui_property/selector",
        "an empty selector is the released FAIL payload",
        selectorless_facts,
        [selectorless],
    )

    # ── misses: the same absence, reported the way each tool's release reports it ─
    absent = await call(
        wire,
        "ui_property",
        {"action": "read", "property": "Name", "automation_id": ABSENT_AUTOMATION_ID},
    )
    require_envelope(absent, "running")
    absent_facts = require_missing_property(property_facts(absent), {"automation_id": ABSENT_AUTOMATION_ID})
    recorder.record(
        "AC-030-2",
        f"a selector that names nothing answered {absent_facts['status']} with no value",
        absent_facts,
        [absent],
    )

    if assembled and fallback:
        for alias in FALLBACK_PROPERTY_MISS_ALIASES:
            alias_miss = await call(wire, "ui_property",
                                    {"action": "read", "property": alias, "automation_id": ABSENT_AUTOMATION_ID})
            require_envelope(alias_miss, "running")
            facts = property_facts(alias_miss)
            require(facts["status"] == "BLOCKED" and facts == absent_facts,
                    f"{alias} property miss did not preserve the fallback blocked result")
            recorder.record(f"tool:ui_property/miss-{alias.lower()}", "missing text-family property returns blocked data", facts, [alias_miss])

    absent_text = await call(wire, "ui_read_text", {"automation_id": ABSENT_AUTOMATION_ID})
    absent_text_facts = text_facts(absent_text)
    require(
        absent_text_facts["refused"] is True,
        f"{side} answered a missing element with text {absent_text_facts}",
    )
    require(
        bool(absent_text_facts.get("reason", "").strip()),
        f"{side} refused a missing element without a reason",
    )
    require_envelope(absent_text, "running", error=absent_text_facts["reason"])
    recorder.record(
        "tool:ui_read_text/miss",
        f"a missing element is the released error envelope: {absent_text_facts['reason']!r}",
        absent_text_facts,
        [absent_text],
    )

    if fallback_idless:
        for key, (args, error) in FALLBACK_SCOPED_TEXT_MISSES.items():
            scoped_miss = await call(wire, "ui_read_text", args)
            require_envelope(scoped_miss, "running", error=error)
            require("data" not in scoped_miss.envelope, "scoped text miss returned data")
            recorder.record(key, "the released scoped text lookup identifies its failing step", text_facts(scoped_miss), [scoped_miss])

    # ── the owned window is untouched and still the one we bound ────────────────
    if read_oracle is not None:
        after_raw = await read_oracle.snapshot(main_state, wire.next_id, label="after-reads")
        require(after_raw["patternControls"] == before_reads["patternControls"] and
                after_raw.get("emptyReadMarker") == before_reads.get("emptyReadMarker"),
                "ordinary reads changed the independent receiver")
    else:
        after_raw = read_observation(oracle_dir)
        witness_log(oracle_dir, "after-reads", after_raw, next_request=wire.next_id)
    after = state(after_raw, required=("main",))
    require(
        after["pid"] == main_state["pid"]
        and after["windows"]["main"]["hwnd"] == main_state["windows"]["main"]["hwnd"],
        f"{side} changed the bound window while reading",
    )
    require(
        after["input"] == main_state["input"],
        f"{side} produced an input fact while reading: {after['input']!r}",
    )
    final_decoy = require_fresh_pair(before_decoy, await decoy.bracket(), after)
    witness_log(decoy_dir, "after-reads", final_decoy, next_request=wire.next_id)
    recorder.record(
        "AC-030-2/fixture",
        "the fixture window and its published state are unchanged after both reads",
        {"windows": sorted(after["windows"]), "input": after["input"]},
        [by_name, text],
    )
    if boundary_cases:
        await patterns.observe_provider_boundaries(wire, recorder, oracle_dir, main_state, decoy, edges=True)
    await patterns.observe(wire, recorder, oracle_dir, main_state, decoy, fallback=fallback,
                           check_envelope=require_envelope, assembled=assembled, reference_site_packages=reference_site_packages)
    if assembled:
        await patterns.observe_pattern_edges(wire, recorder, oracle_dir, main_state, decoy, fallback, assembled=True)
    if assembled and framework == "wpf" and not fallback:
        await patterns.observe_named_toggle_first(wire, recorder, oracle_dir, main_state, decoy)
    if assembled and side == "candidate":
        await patterns.observe_foreign_invoke(wire, recorder, oracle_dir, main_state, decoy)
    if assembled and side == "candidate" and framework == "winforms" and not fallback:
        await patterns.observe_hidden_root(wire, recorder, oracle_dir, main_state, decoy)
    if fallback_idless and side == "candidate":
        await patterns.observe_fallback_idless(wire, recorder, oracle_dir, main_state, decoy, stale=True)
    if terminal_hold:
        await patterns.observe_idless(wire, recorder, oracle_dir, main_state, decoy, assembled=True)
        await patterns.observe_duplicate_actions(wire, recorder, oracle_dir, main_state, decoy, late=True)
        await patterns.observe_invoke_reply_loss(wire, recorder, oracle_dir, main_state, decoy, held_invoke,
                                                 cancel=True, assembled=True)
    return recorder


__all__ = [
    "ABSENT_AUTOMATION_ID",
    "ACCEPTED_ACTIONS",
    "ACCEPTED_PROPERTIES",
    "BACKEND_KEYS",
    "BRIDGE_SOURCES",
    "CASES",
    "FALLBACK_SOURCES",
    "FRAMEWORKS",
    "SELECTOR_KEYS",
    "SELECTOR_MISS_REASON",
    "SIDES",
    "TEXT_AUTOMATION_ID",
    "TOOLS",
    "ObservationError",
    "accepted_property",
    "is_text_property",
    "journey",
    "property_facts",
    "text_facts",
    "text_profile",
]


if __name__ == "__main__":
    from .native_window_read_pair import run

    scope = os.environ.get("PROVIDER_SLICE", "all")
    if scope == "provider-boundaries":
        run("NCD-030", ("ui_property", "ui_read_text", "ui_select_items", "ui_toggle"),
            partial(journey, boundaries_only=True), profiles=("primary",), frameworks=("wpf",))
        raise SystemExit(0)
    require(scope in ("selection", "selection-fallback", "all", "winforms-avalonia", "invoke", "invoke-pins", "first-named", "winforms-controls", "named-no-id", "named-scope", "read-selectors", "selector-conflicts", "selected-read", "pattern-edges", "edge-repair", "duplicate-ids", "action-repair", "selection-removal", "avalonia-selection", "sibling-window", "wpf-pattern-gaps", "wpf-assembled", "avalonia-assembled", "provider-read-gaps", "provider-read-repair", "invoke-reply-loss", "invoke-cancel"), f"unknown provider diagnostic slice: {scope}")
    action_repair = scope in ("action-repair", "selection-removal", "avalonia-selection")
    selection_only = scope in ("selection", "selection-fallback")
    invoke_only = scope in ("invoke", "invoke-pins", "first-named")
    controls_only = scope == "winforms-controls"
    idless = scope if scope in ("named-no-id", "named-scope") else None
    assembled = scope in ("all", "wpf-assembled", "avalonia-assembled")
    chosen = partial(journey, assembled=assembled, named_only=scope == "first-named", wpf_gaps=scope == "wpf-pattern-gaps", invoke_reply_loss=scope if scope in ("invoke-reply-loss", "invoke-cancel") else None, duplicate_ids=scope == "duplicate-ids", selection_only=selection_only, invoke_only=invoke_only, pins_only=scope == "invoke-pins", controls_only=controls_only, idless=idless, selectors_only=scope if scope in ("read-selectors", "selector-conflicts", "selected-read", "provider-read-gaps", "provider-read-repair") else None, pattern_edges=scope if scope in ("pattern-edges", "edge-repair") else None)
    tools = ("ui_expand", "ui_collapse", "ui_set_value") if controls_only else ("ui_invoke",) if invoke_only or idless else ("ui_select_items", "ui_get_selected_item") if selection_only else TOOLS
    if scope in ("invoke-reply-loss", "invoke-cancel"):
        tools = ("ui_invoke",)
    elif scope == "read-selectors":
        tools = ("ui_property", "ui_read_text", "ui_get_selected_item")
    elif scope in ("selector-conflicts", "provider-read-gaps", "provider-read-repair"):
        tools = ("ui_property", "ui_read_text")
    elif scope in ("pattern-edges", "edge-repair"):
        tools = ("ui_toggle", "ui_select_items", "ui_set_value")
    elif scope == "wpf-pattern-gaps":
        tools = ("ui_invoke", *patterns.PATTERNS)
    elif scope == "duplicate-ids":
        tools = (*patterns.PATTERNS, "ui_set_value", "ui_select_items")
    elif scope == "selected-read":
        tools = ("ui_get_selected_item",)
    if scope == "sibling-window":
        run("NCD-030", ("ui_switch_window", "ui_invoke"), partial(journey, sibling_window=True),
            profiles=("primary",), frameworks=("winforms",))
        raise SystemExit(0)
    if action_repair:
        run("NCD-030", ("ui_select_items",), partial(journey, action_repair=True),
            profiles=("primary",), frameworks=("avalonia" if scope == "avalonia-selection" else "winforms",),
            reference_frameworks=("winforms",) if scope == "selection-removal" else ())
        raise SystemExit(0)
    run("NCD-030", tools, chosen, fallback=partial(chosen, fallback=True), profiles=("primary",) if controls_only or idless or scope in ("edge-repair", "duplicate-ids", "selector-conflicts", "invoke-reply-loss", "invoke-cancel", "first-named") else ("fallback",) if scope == "selection-fallback" else ("primary", "fallback"),
        frameworks=FRAMEWORKS if scope in ("all", "pattern-edges", "edge-repair", "first-named") else ("winforms",) if controls_only else ("avalonia",) if scope == "avalonia-assembled" else ("winforms", "avalonia") if invoke_only or scope in ("winforms-avalonia", "provider-read-gaps", "provider-read-repair") else ("wpf",),
        candidate_slice=scope if scope in ("invoke-pins", "first-named", "named-no-id", "named-scope", "selected-read", "duplicate-ids", "invoke-reply-loss", "invoke-cancel") else None,
        reference_frameworks=("avalonia",) if scope == "edge-repair" else None, provider_idle=assembled)
