"""Record the two released read-only focus tools on one installed peer over the owned WPF fixture.

:func:`journey` has the common runner's callback shape
``journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side)`` and takes a
keyword-only ``profile`` (``"primary"`` or ``"fallback"``) bound with
``functools.partial`` by :mod:`tests.native_window_read_pair`. The profile names which
installed backend is under test; it is never inferred from an answer, so a peer that
answers the other profile's shape fails the run instead of selecting its own comparison.

The fixture is launched in its NCD-029 focus scene (``NATIVE_DISCOVERY_FOCUS=1``), which
owns a second top-level window and moves keyboard focus between its own controls on
command. It is the witness, never the subject: after every effect it republishes
``observation.json`` with the control its own input system reports as keyboard-focused,
and each owned window's handle, physical rectangle, DPI and per-control identity, value,
keyboard focus and rectangle. Every recorded tool fact comes from a response that was
really received and is paired with its JSON-RPC request by id.

Nothing here activates, focuses or reads a window this fixture does not own. Focus is only
ever moved by the fixture itself; the consumer writes ``command.json`` and reads files.

After the fixture moves focus into its other window, the record keeps the actual client
answer both before and after an explicit window switch on the primary backend.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from .native_window_discovery_consumer import (
    Call,
    DecoyOracle,
    Oracle,
    Recorder,
    call,
    decoy_observation,
    publish_fixture_command,
    read_observation,
    require,
    require_fresh_pair,
    state,
    switch_facts,
    witness_log,
)

FRAMEWORK = "wpf"
PROFILES = ("primary", "fallback")

#: Fixture-published focus facts (``tests/fixtures/NativeDiscoveryFixture/DiscoveryProtocol.cs``).
FOCUS_FLAG = "NATIVE_DISCOVERY_FOCUS"
FOCUS_A = "focus-control-a"
FOCUS_A2 = "focus-control-a2"
FOCUS_B = "focus-control-b"
CONTROL_A, CONTROL_A2, CONTROL_B = "FocusControlA", "FocusControlA2", "FocusControlB"
NAME_A, NAME_A2 = "Focus control A", "Focus control A2"
VALUE_A, VALUE_A2 = "focus control A value", "focus control A2 value"
CONTROL_TYPE = "Edit"
MAIN_WINDOW_ID = "DiscoveryMainWindow"
SECOND_WINDOW_ID = "DiscoveryFocusSecondWindow"
MAIN_ROOT_ID = "ScopedRoot"
SECOND_ROOT_ID = "ScopedFocusRootB"
ABSENT_CONTROL = "focusControlThatIsNotThere"
DECOY_MARKER = "Decoy marker"

#: Released text, pinned at 0532ba3b77daf7b1604d86d54c91b7a05a0d7e50 (v0.23.17).
UNKNOWN_ACTION = "unknown focus action"
INVALID_SELECTOR = "invalid selector"
FOCUS_MATCHED = "focus matched"
FOCUS_OUTSIDE = "focus outside selector"
SELECTOR_MISS = "selector not found"
UNSUPPORTED_BACKEND = "pywinauto"
UNSUPPORTED_REASON = (
    "FlaUI bridge required for focus assertion evidence. "
    "The pywinauto backend cannot prove focus containment safely."
)

#: The two windows the focus scene owns, in the role letters its commands address.
ROLES = ("A", "B")
WINDOW_IDS = {"A": MAIN_WINDOW_ID, "B": SECOND_WINDOW_ID}
WINDOW_ROOTS = {"A": MAIN_ROOT_ID, "B": SECOND_ROOT_ID}
CONTROLS = {
    "A": ((CONTROL_A, NAME_A, VALUE_A), (CONTROL_A2, NAME_A2, VALUE_A2)),
    "B": ((CONTROL_B, "Focus control B", "focus control B value"),),
}
KEYBOARD = {"A": CONTROL_A, "A2": CONTROL_A2, "B": CONTROL_B}
SAMPLE = "focus-sample"
COMMANDS = (FOCUS_A, FOCUS_A2, FOCUS_B, SAMPLE, "defer-control-a2", "clip-control-a2")
#: Which focus key each command must leave keyboard focus on.
ACTION_ROLE = {FOCUS_A: "A", FOCUS_A2: "A2", FOCUS_B: "B"}


def _value(automation_id: str) -> str:
    return {CONTROL_A: VALUE_A, CONTROL_A2: VALUE_A2, CONTROL_B: "focus control B value"}[
        automation_id
    ]


def rectangle(value: Any, label: str) -> dict:
    require(isinstance(value, dict), f"{label} published no rectangle: {value!r}")
    require(
        set(value) == {"x", "y", "width", "height"}
        and all(
            isinstance(value[key], (int, float)) and not isinstance(value[key], bool)
            for key in value
        ),
        f"{label} rectangle is not four numbers: {value!r}",
    )
    require(value["width"] > 0 and value["height"] > 0, f"{label} published an empty rectangle: {value!r}")
    return value


def focus_facts(raw: Any) -> dict:
    """Validate the fixture's own focus publication.

    Every field is the fixture's observation of its own two windows and its own keyboard
    state; nothing here comes from a tool answer, so a tool that lies cannot make this
    pass and a fixture that never moved fails loudly.
    """
    require(isinstance(raw, dict), f"the fixture published no observation: {raw!r}")
    focus = raw.get("focus")
    require(isinstance(focus, dict), f"the fixture published no focus facts: {sorted(raw)}")
    focused = focus.get("focused")
    require(focused is None or focused in KEYBOARD, f"the fixture named an unknown focused control: {focused!r}")
    require(
        focus.get("keyboard") == (KEYBOARD[focused] if isinstance(focused, str) else None),
        f"the fixture's keyboard identity {focus.get('keyboard')!r} contradicts {focused!r}",
    )

    windows = focus.get("windows")
    require(isinstance(windows, list) and windows, f"no focus windows array: {sorted(focus)}")
    observed: dict[str, dict] = {}
    for item in windows:
        require(isinstance(item, dict), "malformed focus window")
        role = item.get("role")
        require(role in ROLES, f"unknown focus window role {role!r}")
        require(role not in observed, f"duplicate focus window role {role}")
        require(item.get("automationId") == WINDOW_IDS[role], f"wrong window AutomationId for {role}")
        require(item.get("rootAutomationId") == WINDOW_ROOTS[role], f"wrong root AutomationId for {role}")
        require(item.get("visible") is True, f"the focus window {role} is not visible")
        handle = item.get("handle")
        require(
            isinstance(handle, str) and handle.isdigit() and int(handle) > 0,
            f"the focus window {role} published no HWND: {handle!r}",
        )
        require(
            isinstance(item.get("dpi"), int) and 96 <= item["dpi"] <= 480,
            f"the focus window {role} published no plausible DPI: {item.get('dpi')!r}",
        )

        expected = {key: name for key, name, _ in CONTROLS[role]}
        controls: dict[str, dict] = {}
        for control in item.get("controls") or []:
            require(isinstance(control, dict), f"malformed control in {role}")
            automation_id = control.get("automationId")
            require(automation_id in expected, f"unknown control {automation_id!r} in {role}")
            require(automation_id not in controls, f"duplicate control {automation_id}")
            require(
                (control.get("name"), control.get("value")) == (expected[automation_id], _value(automation_id)),
                f"the control {automation_id} published the wrong name or value: {control!r}",
            )
            require(control.get("controlType") == CONTROL_TYPE, f"{automation_id} is not an {CONTROL_TYPE}")
            require(
                control.get("hasKeyboardFocus") is (focused is not None and KEYBOARD[focused] == automation_id),
                f"{automation_id} disagrees with the fixture's keyboard focus {focused!r}",
            )
            controls[automation_id] = {
                "name": control["name"],
                "controlType": control["controlType"],
                "value": control["value"],
                "hasKeyboardFocus": control["hasKeyboardFocus"],
                "rect": rectangle(control.get("rect"), automation_id),
            }
        require(
            set(controls) == set(expected),
            f"{role} published {sorted(controls)} instead of {sorted(expected)}",
        )
        observed[role] = {
            "automationId": item["automationId"],
            "handle": handle,
            "visible": item["visible"],
            "rect": rectangle(item.get("rect"), f"{role} window"),
            "dpi": item["dpi"],
            "controls": controls,
        }

    require(set(observed) == set(ROLES), f"the focus scene shows {sorted(observed)} windows")
    require(
        len({observed[role]["handle"] for role in observed}) == len(ROLES),
        f"the two owned windows share one handle: {[observed[role]['handle'] for role in ROLES]}",
    )
    return {"focused": focused, "windows": observed}


def focus_witness(facts: dict) -> dict:
    """The fixture's own record, projected to what both peers owe equally.

    Absolute screen coordinates and the DPI magnitude are published on every hosted cell
    by whoever owns the desktop, so they are turned into relations: which window holds
    keyboard focus on which named control, whether the two windows are distinguishable,
    and whether every control's origin sits inside its own window. Those hold for any DPI
    and for any placement, and they are what a caller can actually check.
    """
    windows = facts["windows"]
    return {
        "focused": facts["focused"],
        "focusedControl": KEYBOARD[facts["focused"]] if facts["focused"] else None,
        "windows": {
            role: {
                "automationId": window["automationId"],
                "visible": window["visible"],
                "controls": sorted(
                    (control, entry["hasKeyboardFocus"])
                    for control, entry in window["controls"].items()
                ),
            }
            for role, window in windows.items()
        },
        "distinctWindows": windows["A"]["automationId"] != windows["B"]["automationId"]
        and windows["A"]["rect"] != windows["B"]["rect"],
        "controlOriginsInsideTheirWindow": all(
            _inside(windows[role]["rect"], entry["rect"])
            for role in windows
            for entry in windows[role]["controls"].values()
        ),
    }


def _inside(window: dict, control: dict) -> bool:
    return (
        control["x"] >= window["x"]
        and control["y"] >= window["y"]
        and control["x"] < window["x"] + window["width"]
        and control["y"] < window["y"] + window["height"]
    )


class FocusOracle(Oracle):
    """The fixture's command channel plus the focus commands this slice needs."""

    def focus(self, action: str) -> int:
        require(action in COMMANDS, f"refusing to send unknown focus action {action!r}")
        require(self.writable, f"{self.directory} is not this journey's oracle")
        self.sequence += 1
        staging = self.directory / "command.tmp"
        staging.write_bytes(json.dumps({"seq": self.sequence, "action": action}, sort_keys=True).encode("utf-8"))
        publish_fixture_command(staging, self.directory / "command.json")
        return self.sequence

    async def moved(self, action: str, *, seconds: float = 40, next_request: int | None = None) -> dict:
        """Send one focus command and return the facts its own acknowledgement publishes."""
        require(action in COMMANDS, f"refusing to settle unknown focus action {action!r}")
        sent = self.focus(action)
        async with asyncio.timeout(seconds):
            while True:
                raw = read_observation(self.directory)
                if isinstance(raw, dict) and raw.get("seq") == sent:
                    rejected = [item for item in raw.get("rejections", []) if item.get("seq") == sent]
                    require(not rejected, f"the fixture rejected {action}: {rejected}")
                    facts = focus_facts(raw)
                    require(
                        action == SAMPLE or facts["focused"] == ACTION_ROLE[action],
                        f"the fixture acknowledged {action} without moving its own keyboard focus: "
                        f"{facts['focused']!r}",
                    )
                    state(raw, required=("main",))
                    witness_log(self.directory, action, raw, next_request=next_request)
                    return facts
                await asyncio.sleep(0.08)


def require_focus_pixels(call_: Call, observed: dict, role: str, control: str) -> None:
    actual = rectangle(call_.body.get("rect"), "focused element")
    expected = observed["windows"][role]["controls"][control]["rect"]
    require(all(abs(actual[k] - expected[k]) <= 1 for k in ("x", "y", "width", "height")),
            f"{control} physical bounds differ at {observed['windows'][role]['dpi']} DPI: "
            f"{actual} vs {expected}")


def focused_element_facts(call_: Call, *, profile: str) -> dict:
    """The public answer of ``ui_get_focused_element``, keyed by the profile's backend."""
    require(call_.error is None, f"{call_.name} was refused: {call_.error}")
    body = call_.body
    if profile == "primary":
        require(
            body.get("found") is True and body.get("focused") is True,
            f"no admitted focus was reported: {sorted(body)}",
        )
        require(
            {"automationId", "name", "controlType", "value"} <= set(body),
            f"the bridge answer omits released identity keys: {sorted(body)}",
        )
        return {
            "found": True,
            "focused": True,
            "automationId": body["automationId"],
            "name": body["name"],
            "controlType": body["controlType"],
            "value": body["value"],
        }

    require(
        set(body) == {"name", "automationId", "controlType", "value"},
        f"the bridge-less answer is not the released four fields: {sorted(body)}",
    )
    return {
        "automationId": body["automationId"],
        "name": body["name"],
        "controlType": body["controlType"],
        "value": body["value"],
    }


def assert_facts(call_: Call) -> dict:
    """The public answer of ``ui_focus(action="assert")`` on the bridge profile."""
    require(call_.error is None, f"{call_.name} was refused: {call_.error}")
    body = call_.body
    status = body.get("status")
    require(status in ("PASS", "FAIL"), f"unexpected focus status {status!r}: {body}")
    expected = body.get("expected")
    require(isinstance(expected, dict), f"the assert published no expected element: {sorted(body)}")
    actual = body.get("actual")
    require(actual is None or isinstance(actual, dict), f"malformed actual element: {actual!r}")
    observed = actual if isinstance(actual, dict) else None
    return {
        "status": status,
        "focused": body.get("focused"),
        "reason": body.get("reason"),
        "expected": {
            "automationId": expected.get("automationId"),
            "name": expected.get("name"),
            "controlType": expected.get("controlType"),
        },
        "actual": None
        if observed is None
        else {
            "automationId": observed.get("automationId"),
            "name": observed.get("name"),
            "controlType": observed.get("controlType"),
        },
        "selector": body.get("selector"),
    }


def refusal_facts(call_: Call) -> dict:
    """A focus call that published no focus at all, whatever the backend's reason."""
    require(call_.error is None, f"{call_.name} was refused: {call_.error}")
    body = call_.body
    require(
        body.get("status") in ("BLOCKED", "UNSUPPORTED"),
        f"{call_.name} answered {body} where focus evidence was impossible",
    )
    require(
        not {"focused", "actual", "expected"} & set(body),
        f"{call_.name} published focus evidence it could not have proved: {sorted(body)}",
    )
    return {"status": body["status"], "reason": body.get("reason"), "reply": call_.envelope}


COMPOSED_EDITOR = 'ScopedKeysEditor'
COMPOSED_NAME = 'Owned keyboard editor'


def framework_focus_arguments(tool, profile):
    if tool == 'ui_get_focused_element':
        return {}
    exact = {'automation_id': COMPOSED_EDITOR, 'control_type': 'Edit', 'root_id': MAIN_ROOT_ID}
    if tool == 'ui_focus':
        return {'action': 'assert', **exact}
    return {'name': COMPOSED_NAME, 'control_type': 'Edit'} if profile == 'primary' else exact


def framework_focus(answer, before, after, profile):
    require(after['focused'] is True and before['text'] == after['text'] and before['packets'] == after['packets'],
            'the original editor did not hold focus without input')
    expected = {'automationId': COMPOSED_EDITOR, 'name': COMPOSED_NAME, 'controlType': 'Edit'}
    if answer.name == 'ui_set_focus':
        require(answer.error is None and answer.body.get('focused') is True and before['focused'] is False,
                'focus was not transferred to the original editor by the public request')
        return {'focused': True, 'receiver': COMPOSED_EDITOR}
    require(before == after, 'a read changed the original editor witness')
    if answer.name == 'ui_get_focused_element':
        facts = focused_element_facts(answer, profile=profile)
        require(all(facts[k] == value for k, value in expected.items()) and facts['value'] in ('', None),
                f'focused element did not identify the original empty editor: {facts}')
        return {**expected, 'empty': True}
    if profile == 'fallback':
        facts = refusal_facts(answer)
        require(facts['status'] == 'UNSUPPORTED' and facts['reason'] == UNSUPPORTED_REASON,
                'bridge-less focus assertion did not return the released refusal')
        return {'status': 'UNSUPPORTED', 'reason': UNSUPPORTED_REASON}
    facts = assert_facts(answer)
    require(facts['status'] == 'PASS' and facts['focused'] is True and facts['reason'] == FOCUS_MATCHED
            and facts['expected'] == facts['actual'] == expected, 'focus assertion named a different original editor')
    return facts


async def journey(
    wire: Any,
    fixture_dll: Path,
    oracle_dir: Path,
    decoy_dir: Path,
    framework: str,
    side: str,
    *,
    profile: str = "primary",
) -> Recorder:
    """Drive the owned focus scene on one installed peer and record every answer."""
    require(framework == FRAMEWORK, f"the focus scene is WPF-only, not {framework!r}")
    require(profile in PROFILES, f"unknown installed profile {profile!r}")
    require(oracle_dir != decoy_dir, "the oracle and the decoy must be different directories")
    oracle = FocusOracle(oracle_dir)
    recorder = Recorder(FRAMEWORK, side)
    witness = await decoy_observation(decoy_dir)

    launch = await call(
        wire,
        "start_debug",
        {
            "program": str(fixture_dll),
            "cwd": str(fixture_dll.parent),
            "env": {"NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir), FOCUS_FLAG: "1"},
            "pre_build": False,
            "stop_at_entry": False,
        },
    )
    require(launch.error is None, f"{side} refused the fixture: {launch.error}")
    require(launch.body.get("success") is True, f"{side} did not start the fixture: {launch.body}")

    started = initial = None
    async with asyncio.timeout(40):
        while True:
            raw = read_observation(oracle_dir)
            if isinstance(raw, dict):
                try:
                    started = state(raw, required=("main",))
                    initial = focus_facts(raw)
                except Exception:
                    started, initial = None, None
                if started is not None and initial is not None:
                    break
            await asyncio.sleep(0.08)
    witness_log(oracle_dir, 'initial-fixture', raw, next_request=wire.next_id)
    witness_log(decoy_dir, 'initial-decoy', witness)
    require(started is not None and initial is not None, f"{side} never published a focus scene")
    require(started["pid"] != witness["pid"], f"{side} bound a process that is also the decoy")
    require(
        started["windows"]["main"]["hwnd"] != witness["handle"],
        f"{side} bound the decoy's window",
    )
    require(
        focus_witness(initial)["distinctWindows"] is True,
        f"{side}: the two owned windows are not distinguishable",
    )
    require(
        focus_witness(initial)["controlOriginsInsideTheirWindow"] is True,
        f"{side}: an owned control is outside its own window: {initial['windows']}",
    )

    # ── the fixture's own focus, in its first window ────────────────────────────
    first = await oracle.moved(FOCUS_A, next_request=wire.next_id)
    read_a = await call(wire, "ui_get_focused_element")
    reported_a = focused_element_facts(read_a, profile=profile)
    if profile == "primary":
        require_focus_pixels(read_a, first, "A", CONTROL_A)
    require(
        (reported_a["automationId"], reported_a["name"], reported_a["controlType"], reported_a["value"])
        == (CONTROL_A, NAME_A, CONTROL_TYPE, VALUE_A if profile == "primary" else ""),
        f"{side} reported {reported_a} instead of the control the fixture focused",
    )
    recorder.record(
        "tool:ui_get_focused_element",
        f"read {CONTROL_A!r} while the fixture itself held keyboard focus on it",
        reported_a,
        [read_a],
    )

    # ── focus moved inside one root: an answer that was cached is detectable ────
    second = await oracle.moved(FOCUS_A2, next_request=wire.next_id)
    read_a2 = await call(wire, "ui_get_focused_element")
    reported_a2 = focused_element_facts(read_a2, profile=profile)
    require(
        reported_a2["automationId"] == CONTROL_A2,
        f"{side} still reported {reported_a2['automationId']!r} after the fixture moved focus",
    )
    if profile == "primary":
        require_focus_pixels(read_a2, second, "A", CONTROL_A2)
    recorder.record(
        "tool:ui_get_focused_element/freshness",
        f"the second read followed the fixture from {CONTROL_A!r} to {CONTROL_A2!r}",
        {
            "before": reported_a,
            "after": reported_a2,
            "fixture": {"first": CONTROL_A, "second": CONTROL_A2},
        },
        [read_a, read_a2],
    )

    # ── an action outside the one read, and a call with no criterion ────────────
    unknown = await call(wire, "ui_focus", {"action": "focus", "automation_id": CONTROL_A})
    unknown_facts = unknown.body
    require(
        unknown_facts.get("status") == "FAIL"
        and unknown_facts.get("reason") == UNKNOWN_ACTION
        and unknown_facts.get("accepted_actions") == ["assert"],
        f"{side} answered an unknown focus action with {unknown_facts}",
    )
    empty = await call(wire, "ui_focus", {"action": "assert"})
    require(
        empty.body.get("status") == "FAIL" and empty.body.get("reason") == INVALID_SELECTOR,
        f"{side} answered an empty selector with {empty.body}",
    )
    recorder.record(
        "tool:ui_focus/action",
        "an action outside the one released read, and a call with no criterion, were refused as data",
        {
            "unknownAction": {
                "status": unknown_facts["status"],
                "reason": unknown_facts["reason"],
                "acceptedActions": unknown_facts["accepted_actions"],
            },
            "emptySelector": {"status": empty.body["status"], "reason": empty.body["reason"]},
        },
        [unknown, empty],
    )

    if profile == "primary":
        matched = await call(wire, "ui_focus", {"action": "assert", "automation_id": CONTROL_A2})
        matched_facts = assert_facts(matched)
        require(
            matched_facts["status"] == "PASS"
            and matched_facts["focused"] is True
            and matched_facts["reason"] == FOCUS_MATCHED,
            f"{side} did not confirm focus on the selected control: {matched_facts}",
        )
        require(
            matched_facts["actual"] is not None
            and matched_facts["actual"]["automationId"] == CONTROL_A2,
            f"{side} confirmed focus without naming the focused control: {matched_facts}",
        )
        recorder.record(
            "tool:ui_focus",
            f"asserted focus on {CONTROL_A2!r} that the fixture itself had moved there",
            matched_facts,
            [matched],
        )

        by_name = await call(wire, "ui_focus", {"action": "assert", "name": NAME_A2})
        named_facts = assert_facts(by_name)
        require(
            (named_facts["status"], named_facts["focused"], named_facts["reason"])
            == (matched_facts["status"], matched_facts["focused"], matched_facts["reason"])
            and named_facts["expected"] == matched_facts["expected"],
            f"{side}: the accessibility name did not select the same control: {named_facts}",
        )
        recorder.record(
            "tool:ui_focus/name",
            f"the name {NAME_A2!r} selected the same focused control as its AutomationId",
            {"selector": {"name": NAME_A2}, **named_facts},
            [by_name],
        )

        # ── the fixture moves focus to a sibling, so a cached PASS is detectable ──
        back = await oracle.moved(FOCUS_A, next_request=wire.next_id)
        require(back["focused"] == "A", "the fixture did not move its focus back to the sibling")
        mismatch = await call(wire, "ui_focus", {"action": "assert", "automation_id": CONTROL_A2})
        mismatch_facts = assert_facts(mismatch)
        require(
            mismatch_facts["status"] == "FAIL"
            and mismatch_facts["focused"] is False
            and mismatch_facts["reason"] == FOCUS_OUTSIDE
            and (mismatch_facts["actual"] or {}).get("automationId") == CONTROL_A,
            f"{side} did not report the real focused control after a mismatch: {mismatch_facts}",
        )
        mixed = await call(wire, "ui_focus", {"action": "assert", "name": NAME_A2, "automation_id": "", "control_type": "", "root_id": "", "xpath": ""})
        mixed_facts = assert_facts(mixed)
        require(mixed_facts['selector'] == {'name': NAME_A2} and mixed_facts['status'] == 'FAIL' and mixed_facts['focused'] is False and
                mixed_facts['expected']['automationId'] == CONTROL_A2 and (mixed_facts['actual'] or {}).get('automationId') == CONTROL_A,
                f"{side}: empty criteria changed the target of a named focus assertion: {mixed.envelope}")
        mismatch_facts['nameWithEmptyCriteria'] = mixed_facts
        recorder.record(
            "tool:ui_focus/mismatch",
            f"asserting {CONTROL_A2!r} while the fixture held {CONTROL_A!r} answered FAIL with the real focus",
            mismatch_facts,
            [mismatch, mixed],
        )

        miss = await call(wire, "ui_focus", {"action": "assert", "automation_id": ABSENT_CONTROL})
        miss_facts = miss.body
        require(
            miss_facts.get("status") == "BLOCKED" and miss_facts.get("reason") == SELECTOR_MISS,
            f"{side} reported a missing control as {miss_facts}",
        )
        inner = miss_facts.get("result")
        require(
            isinstance(inner, dict) and inner.get("status") == "BLOCKED",
            f"{side} attached no backend failure to the blocked selector: {miss_facts}",
        )
        recorder.record(
            "tool:ui_focus/miss",
            "a selector that matches no control answered the released blocked envelope",
            refusal_facts(miss),
            [miss],
        )

        # The second owned window is a different root of the same process: through the
        # selected window's assert it is a miss, never a success and never a foreign read.
        # It is probed last of the bridge rows, because the fixture must still be bound to
        # its first window when this runs.
        other = await call(wire, "ui_focus", {"action": "assert", "automation_id": CONTROL_B})
        other_facts = other.body
        require(
            other_facts.get("status") == "BLOCKED" and other_facts.get("reason") == SELECTOR_MISS,
            f"{side} resolved the other owned window's control from this window: {other_facts}",
        )
        recorder.record(
            "tool:ui_focus/other-window",
            f"{CONTROL_B!r} in the second owned window is not addressable through the selected window",
            refusal_facts(other),
            [other],
        )
    else:
        # ── the bridge-less backend refuses focus proof instead of approximating it ──
        unsupported = await call(wire, "ui_focus", {"action": "assert", "automation_id": CONTROL_A2})
        payload = unsupported.body
        require(
            payload.get("status") == "UNSUPPORTED"
            and payload.get("unsupported") is True
            and payload.get("backend") == UNSUPPORTED_BACKEND
            and payload.get("reason") == UNSUPPORTED_REASON
            and "focused" not in payload
            and "actual" not in payload,
            f"{side} answered the bridge-less assert with {payload}",
        )
        recorder.record(
            "tool:ui_focus",
            "the bridge-less backend refused focus proof with the released unsupported answer and read no focus",
            {
                "status": payload["status"],
                "unsupported": payload["unsupported"],
                "backend": payload["backend"],
                "reason": payload["reason"],
                "publishedFocus": sorted(key for key in payload if key in ("focused", "actual", "expected")),
            },
            [unsupported],
        )

    # ── a foreign target neither resolves nor disturbs the decoy ────────────────
    before_foreign = await oracle.moved(SAMPLE, next_request=wire.next_id)
    decoy = DecoyOracle(decoy_dir)
    before_sample = await decoy.bracket()
    witness_log(decoy_dir, "before-foreign-focus", before_sample[1], next_request=wire.next_id)
    foreign = await call(wire, "ui_focus", {"action": "assert", "name": DECOY_MARKER})
    foreign_facts = refusal_facts(foreign)
    after_sample = await decoy.bracket()
    require_fresh_pair(
        before_sample,
        after_sample,
        {
            "pid": started["pid"],
            "windows": {
                "A": {"hwnd": started["windows"]["main"]["hwnd"]},
                "B": {"hwnd": second["windows"]["B"]["handle"]},
            },
        },
    )
    witness_log(decoy_dir, "after-foreign-focus", after_sample[1], next_request=wire.next_id)

    kept = await oracle.moved(SAMPLE, next_request=wire.next_id)
    require(
        kept == before_foreign,
        f"{side}: a foreign refusal changed the fixture's own focus or windows: "
        f"{before_foreign['focused']!r} -> {kept['focused']!r}",
    )

    # ── last: the fixture focuses its own second window ─────────────────────────
    # The fixture has two owned roots. Keep each peer's actual answer after the
    # active root changes: a refusal and a successful read are not interchangeable.
    moved = await oracle.moved(FOCUS_B, next_request=wire.next_id)
    witness_after = focus_witness(moved)
    require(
        witness_after["focusedControl"] == CONTROL_B,
        f"{side}: the second owned window did not take its own keyboard focus: {witness_after}",
    )
    require(
        moved["windows"]["A"]["controls"][CONTROL_A2]["hasKeyboardFocus"] is False
        and moved["windows"]["A"]["visible"] is True,
        "the first owned window changed while the fixture focused the second",
    )

    read_b = await call(wire, "ui_get_focused_element")
    assert_b = await call(wire, "ui_focus", {"action": "assert", "automation_id": CONTROL_B})
    if read_b.body.get("automationId"):
        require(read_b.body["automationId"] == CONTROL_B, "focus read returned a stale control")
        if profile == "primary":
            require_focus_pixels(read_b, moved, "B", CONTROL_B)
    observed_b = {
        "readError": read_b.error, "reportedId": read_b.body.get("automationId"),
        "readFound": read_b.body.get("found"), "readFocused": read_b.body.get("focused"),
        "assertError": assert_b.error, "assertStatus": assert_b.body.get("status"),
        "assertReason": assert_b.body.get("reason"), "assertFocused": assert_b.body.get("focused"),
    }
    if assert_b.body.get("status") in ("BLOCKED", "UNSUPPORTED"):
        observed_b["refusal"] = refusal_facts(assert_b)
    second_window_calls = [read_b, assert_b]
    if profile == "primary":
        switched = await call(wire, "ui_switch_window", {"automation_id": SECOND_WINDOW_ID})
        selected = switch_facts(switched)
        require(selected.get("automationId") == SECOND_WINDOW_ID,
                f"{side} did not select window B: {selected}")
        scoped_read = await call(wire, "ui_get_focused_element")
        scoped_assert = await call(
            wire, "ui_focus", {"action": "assert", "automation_id": CONTROL_B}
        )
        read = focused_element_facts(scoped_read, profile=profile)
        assertion = assert_facts(scoped_assert)
        require(
            read["automationId"] == CONTROL_B
            and assertion["status"] == "PASS" and assertion["focused"] is True
            and assertion["expected"]["automationId"] == CONTROL_B
            and (assertion["actual"] or {}).get("automationId") == CONTROL_B,
            f"{side}: selected window B did not report its focused control: {read}, {assertion}",
        )
        require_focus_pixels(scoped_read, moved, "B", CONTROL_B)
        observed_b["afterExplicitSwitch"] = {"window": selected, "read": read, "assert": assertion}
        second_window_calls.extend((switched, scoped_read, scoped_assert))
    for label, selector in (
        ('control_type', {'control_type': CONTROL_TYPE}),
        ('root_id', {'root_id': SECOND_ROOT_ID, 'control_type': CONTROL_TYPE}),
        ('xpath', {'xpath': f"//*[@AutomationId='{CONTROL_B}']"}),
    ):
        answer = await call(wire, 'ui_focus', {'action': 'assert', **selector})
        if profile == 'primary':
            facts = assert_facts(answer)
            require(facts['status'] == 'PASS' and facts['focused'] is True and
                    facts['expected']['automationId'] == (facts['actual'] or {}).get('automationId') == CONTROL_B,
                    f'{side}: {selector} did not resolve the focused control inside B: {answer.envelope}')
        else:
            facts = refusal_facts(answer)
            require(facts['status'] == 'UNSUPPORTED' and facts['reason'] == UNSUPPORTED_REASON, f'{side}: {selector} produced fallback focus evidence')
        recorder.record('tool:ui_focus/' + label, 'queried the focused control in the second owned window', facts, [answer])
    final = await oracle.moved(SAMPLE, next_request=wire.next_id)
    require(
        final["focused"] == "B" and focus_witness(final) == witness_after,
        f"{side}: the fixture lost its own focus: {final['focused']!r}",
    )

    recorder.record(
        "AC-029-1",
        f"cycled the fixture's own focus {CONTROL_A!r} -> {CONTROL_A2!r} -> {CONTROL_B!r} across two owned "
        "windows and read each move back from the fixture",
        {
            "steps": [focus_witness(first), focus_witness(second), witness_after],
            "secondWindowOwnFocus": witness_after["focusedControl"] == CONTROL_B,
            "clientAfterFocusMoved": observed_b,
            "firstWindowEmptyAfterMove": moved["windows"]["A"]["controls"][CONTROL_A2]["hasKeyboardFocus"] is False,
        },
        [read_a, read_a2, *second_window_calls],
    )
    recorder.record(
        "AC-029-2",
        "an unknown action, an empty selector and a foreign name were refused; the foreign process kept every "
        "counter and the fixture kept its own focus",
        {
            "unknownAction": {
                "status": unknown_facts["status"],
                "reason": unknown_facts["reason"],
                "acceptedActions": unknown_facts["accepted_actions"],
            },
            "emptySelector": {"status": empty.body["status"], "reason": empty.body["reason"]},
            "foreign": foreign_facts,
            "decoy": {
                field: before_sample[1].get(field) == after_sample[1].get(field)
                for field in ("pid", "handle", "marker", "events", "childEvents", "visible", "title")
            },
            "fixtureKeptFocus": kept["focused"],
            "fixtureUnchanged": kept == before_foreign,
        },
        [unknown, empty, foreign],
    )
    return recorder


if __name__ == "__main__":
    from functools import partial

    from .native_window_read_pair import run

    run(
        "NCD-029",
        ("ui_focus", "ui_get_focused_element"),
        partial(journey, profile="primary"),
        fallback=partial(journey, profile="fallback"),
    )
