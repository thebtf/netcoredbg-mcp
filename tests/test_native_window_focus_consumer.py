"""Pure checks for the NCD-029 focus read pair: fixture witness, released shapes, both profiles."""

import asyncio
import json
from pathlib import Path

import pytest

from .native_window_discovery_consumer import (
    MARKER_ID,
    MARKERS,
    ROOT_ID,
    TITLES,
    ObservationError,
    Recorder,
)
from .native_window_focus_consumer import (
    CONTROL_A,
    CONTROL_A2,
    CONTROL_B,
    CONTROL_TYPE,
    DECOY_MARKER,
    FOCUS_A,
    FOCUS_A2,
    FOCUS_B,
    FOCUS_MATCHED,
    FOCUS_OUTSIDE,
    INVALID_SELECTOR,
    MAIN_ROOT_ID,
    MAIN_WINDOW_ID,
    NAME_A,
    NAME_A2,
    SECOND_ROOT_ID,
    SECOND_WINDOW_ID,
    SELECTOR_MISS,
    UNKNOWN_ACTION,
    UNSUPPORTED_REASON,
    VALUE_A,
    VALUE_A2,
    assert_facts,
    focus_facts,
    focus_witness,
    focused_element_facts,
    journey,
    refusal_facts,
)

FIXTURE_PID = 4242
MAIN_HANDLE = "70001"
SECOND_HANDLE = "70002"
VALUE_B = "focus control B value"
NAME_B = "Focus control B"


# ── the fixture's own publication ────────────────────────────────────────────────


def _rect(x: int, y: int) -> dict:
    return {"x": x, "y": y, "width": 240, "height": 26}


def _control(automation_id: str, name: str, value: str, x: int, y: int, *, focused: bool) -> dict:
    return {
        "automationId": automation_id,
        "name": name,
        "controlType": CONTROL_TYPE,
        "value": value,
        "hasKeyboardFocus": focused,
        "rect": _rect(x, y),
    }


def _focus_window(role: str, handle: str, root: str, controls: list[dict], x: int) -> dict:
    return {
        "role": role,
        "automationId": MAIN_WINDOW_ID if role == "A" else SECOND_WINDOW_ID,
        "handle": handle,
        "visible": True,
        "rootAutomationId": root,
        "rect": {"x": x, "y": 100, "width": 520, "height": 300},
        "dpi": 96,
        "controls": controls,
    }


def observation(focused: str | None = "A") -> dict:
    """The fixture's own publication: NCD-028 window facts plus the NCD-029 focus block."""
    return {
        "schemaVersion": 1,
        "seq": 1,
        "phase": "main",
        "pid": FIXTURE_PID,
        "processStartTicks": "638000000000000000",
        "rootAutomationId": ROOT_ID,
        "markerAutomationId": MARKER_ID,
        "markerNames": MARKERS,
        "windows": [
            {
                "role": "main",
                "title": TITLES["main"],
                "automationId": MAIN_WINDOW_ID,
                "handle": MAIN_HANDLE,
                "visible": True,
                "identityKind": "hwnd",
                "ownerHandle": None,
                "platformHandleDescriptor": None,
                "root": {"automationId": ROOT_ID, "controlType": "Group"},
                "marker": {
                    "automationId": MARKER_ID,
                    "name": MARKERS["main"],
                    "controlType": "Text",
                },
            }
        ],
        "markers": [
            {
                "windowRole": "main",
                "automationId": MARKER_ID,
                "name": MARKERS["main"],
                "controlType": "Text",
            }
        ],
        "closedWindows": [],
        "appliedActions": [],
        "rejections": [],
        "input": {},
        "post": None,
        "focus": {
            "focused": focused,
            "keyboard": {None: None, "A": CONTROL_A, "A2": CONTROL_A2, "B": CONTROL_B}[focused],
            "windows": [
                _focus_window(
                    "A",
                    MAIN_HANDLE,
                    MAIN_ROOT_ID,
                    [
                        _control(CONTROL_A, NAME_A, VALUE_A, 48, 140, focused=focused == "A"),
                        _control(CONTROL_A2, NAME_A2, VALUE_A2, 48, 180, focused=focused == "A2"),
                    ],
                    40,
                ),
                _focus_window(
                    "B",
                    SECOND_HANDLE,
                    SECOND_ROOT_ID,
                    [_control(CONTROL_B, NAME_B, VALUE_B, 772, 140, focused=focused == "B")],
                    760,
                ),
            ],
        },
        "exitRequested": False,
        "cleanup": "none",
    }


def test_focus_facts_project_the_fixture_witness():
    facts = focus_facts(observation("A"))
    witness = focus_witness(facts)

    assert witness["focused"] == "A"
    assert witness["focusedControl"] == CONTROL_A
    assert witness["distinctWindows"] is True
    assert witness["controlOriginsInsideTheirWindow"] is True
    assert witness["windows"]["A"]["controls"] == sorted(
        [(CONTROL_A, True), (CONTROL_A2, False)]
    )
    assert witness["windows"]["B"]["controls"] == [(CONTROL_B, False)]


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda raw: raw.pop("focus"), "no focus facts"),
        (lambda raw: raw["focus"].update(focused="C"), "unknown focused control"),
        (lambda raw: raw["focus"].update(keyboard=CONTROL_B), "contradicts"),
        (lambda raw: raw["focus"]["windows"][1].update(role="A"), "duplicate focus window role"),
        (lambda raw: raw["focus"]["windows"].pop(), "shows"),
        (lambda raw: raw["focus"]["windows"][0].update(visible=False), "not visible"),
        (lambda raw: raw["focus"]["windows"][1].update(handle=MAIN_HANDLE), "share one handle"),
        (lambda raw: raw["focus"]["windows"][0].update(rect={"x": 0, "y": 0, "width": 0, "height": 0}), "empty rectangle"),
        (
            lambda raw: raw["focus"]["windows"][0]["controls"][1].update(hasKeyboardFocus=True),
            "disagrees with the fixture's keyboard focus",
        ),
        (lambda raw: raw["focus"]["windows"][1]["controls"].pop(), "published"),
    ],
)
def test_focus_facts_reject_an_unwitnessed_publication(mutate, message):
    raw = json.loads(json.dumps(observation("A")))
    mutate(raw)

    with pytest.raises(ObservationError, match=message):
        focus_facts(raw)


def test_focus_witness_turns_placement_into_relations():
    placed = json.loads(json.dumps(observation("A")))
    for window in placed["focus"]["windows"]:
        window["rect"] = {key: value + 1000 for key, value in window["rect"].items()}
        for control in window["controls"]:
            control["rect"] = {key: value + 1000 for key, value in control["rect"].items()}

    assert focus_witness(focus_facts(placed)) == focus_witness(focus_facts(observation("A")))


# ── the released answer shapes ───────────────────────────────────────────────────


class FakeCall:
    """A real :class:`Call` around one release-shaped envelope, so parsing is exercised too."""

    def __new__(cls, name: str, body: dict, *, error: str | None = None):
        from .native_window_discovery_consumer import Call

        envelope = {"data": body} if error is None else {"error": error}
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {}},
        }
        response = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": envelope}}
        return Call(name, {}, request, response)


def test_physical_read_at_144_dpi_rejects_an_unscaled_width():
    from .native_window_focus_consumer import require_focus_pixels

    witness = focus_facts(observation("A"))
    window = witness["windows"]["A"]
    window["dpi"] = 144
    physical = {**window["controls"][CONTROL_A]["rect"], "width": 360, "height": 39}
    window["controls"][CONTROL_A]["rect"] = physical
    require_focus_pixels(FakeCall("ui_get_focused_element", {"rect": physical}), witness, "A", CONTROL_A)
    with pytest.raises(ObservationError, match="144 DPI"):
        require_focus_pixels(FakeCall("ui_get_focused_element", {"rect": {**physical, "width": 240}}),
                             witness, "A", CONTROL_A)


def test_focused_element_facts_require_the_bridge_identity():
    body = {
        "found": True,
        "focused": True,
        "automationId": CONTROL_A,
        "name": NAME_A,
        "controlType": CONTROL_TYPE,
        "className": "TextBox",
        "value": VALUE_A,
        "rect": {"x": 0, "y": 0, "width": 1, "height": 1},
    }
    facts = focused_element_facts(FakeCall("ui_get_focused_element", body), profile="primary")

    assert facts == {
        "found": True,
        "focused": True,
        "automationId": CONTROL_A,
        "name": NAME_A,
        "controlType": CONTROL_TYPE,
        "value": VALUE_A,
    }
    with pytest.raises(ObservationError, match="no admitted focus"):
        focused_element_facts(
            FakeCall("ui_get_focused_element", {**body, "found": False, "focused": False}),
            profile="primary",
        )


def test_focused_element_facts_require_exactly_the_bridge_less_fields():
    body = {"name": NAME_A, "automationId": CONTROL_A, "controlType": CONTROL_TYPE, "value": VALUE_A}

    assert focused_element_facts(FakeCall("ui_get_focused_element", body), profile="fallback") == body
    with pytest.raises(ObservationError, match="released four fields"):
        focused_element_facts(
            FakeCall("ui_get_focused_element", {**body, "found": True}), profile="fallback"
        )


def test_assert_facts_reject_a_status_the_release_never_publishes():
    body = {
        "status": "UNSUPPORTED",
        "expected": {"automationId": CONTROL_A2},
        "actual": None,
    }

    with pytest.raises(ObservationError, match="unexpected focus status"):
        assert_facts(FakeCall("ui_focus", body))


def test_refusal_facts_reject_focus_evidence_a_backend_could_not_have_proved():
    with pytest.raises(ObservationError, match="published focus evidence"):
        refusal_facts(
            FakeCall(
                "ui_focus",
                {"status": "BLOCKED", "reason": SELECTOR_MISS, "actual": {"automationId": CONTROL_B}},
            )
        )
    with pytest.raises(ObservationError, match="where focus evidence was impossible"):
        refusal_facts(FakeCall("ui_focus", {"status": "PASS", "focused": True}))


def test_comparison_rejects_a_changed_nested_selector_error():
    from .native_window_discovery_consumer import compare_facts

    def refused(reason):
        return refusal_facts(FakeCall("ui_focus", {
            "status": "BLOCKED", "reason": SELECTOR_MISS,
            "result": {"status": "BLOCKED", "reason": reason},
        }))

    text = "Element not found. Search: automationId='missing'"
    with pytest.raises(ObservationError, match="observed facts differ"):
        compare_facts("tool:ui_focus/miss", refused("FlaUI bridge error: Internal error: " + text), refused(text))


# ── one installed peer, without a desktop ────────────────────────────────────────


class FixtureModel:
    """The fixture's state as the journey drives it: a command moves its own focus."""

    def __init__(self):
        self.focused: str | None = None
        self.seq = 1
        self.command = 0
        self.actions: list[str] = []

    def settle(self, action: str) -> None:
        self.actions.append(action)
        if action != "focus-sample":
            self.focused = {FOCUS_A: "A", FOCUS_A2: "A2", FOCUS_B: "B"}[action]

    def publish(self) -> dict:
        raw = observation(self.focused)
        raw["seq"] = self.seq
        raw["appliedActions"] = list(self.actions)
        return raw


def _identity(key: str) -> tuple[str, str, str]:
    return {
        "A": (CONTROL_A, NAME_A, VALUE_A),
        "A2": (CONTROL_A2, NAME_A2, VALUE_A2),
        "B": (CONTROL_B, NAME_B, VALUE_B),
    }[key]


def _info(key: str) -> dict:
    automation_id, name, value = _identity(key)
    return {
        "found": True,
        "automationId": automation_id,
        "name": name,
        "controlType": CONTROL_TYPE,
        "className": "TextBox",
        "value": value,
        "rect": _rect(*{"A": (48, 140), "A2": (48, 180), "B": (772, 140)}[key]),
    }


def _empty_focused() -> dict:
    return {
        "found": False,
        "focused": False,
        "automationId": "",
        "name": "",
        "controlType": "",
        "className": "",
        "value": "",
        "rect": {"x": 0, "y": 0, "width": 0, "height": 0},
    }


def _admitted(key: str) -> dict:
    """The released bridge shape: element info plus ``focused`` and the provider value."""
    return {**_info(key), "focused": True}


class FakeWire:
    """Answer the journey's tools with the released payloads; nothing is launched."""

    def __init__(self, model: FixtureModel, profile: str, *, stale: bool = False):
        self.model = model
        self.profile = profile
        self.selected_role = "A"
        self.stale = stale
        self.next_id = 1
        self.requests: dict[int, dict] = {}
        self.cached: dict | None = None

    async def begin(self, method: str, params: dict) -> int:
        request_id = self.next_id
        self.next_id += 1
        self.requests[request_id] = {"method": method, "params": params}
        return request_id

    async def response(self, request_id: int) -> dict:
        request = self.requests[request_id]
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"structuredContent": self._answer(request["params"])},
        }

    def _answer(self, params: dict) -> dict:
        name, arguments = params["name"], params["arguments"]
        if name == "start_debug":
            return {"success": True, "state": "running"}
        if name == "ui_switch_window":
            assert self.profile == "primary" and arguments == {"automation_id": SECOND_WINDOW_ID}
            self.selected_role = "B"
            return {"switched": True, "automationId": SECOND_WINDOW_ID, "title": "Second window"}
        if name == "ui_get_focused_element":
            payload = self._focused_element()
            if self.stale and self.cached is None:
                self.cached = payload
            return self.cached if self.stale and self.cached is not None else payload
        return self._focus(arguments)

    def _focused_element(self) -> dict:
        key = self.model.focused
        if self.profile == "fallback":
            if key is None:
                return {"name": "", "automationId": "", "controlType": "", "value": ""}
            automation_id, name, value = _identity(key)
            return {
                "name": name,
                "automationId": automation_id,
                "controlType": CONTROL_TYPE,
                "value": "",
            }
        return _empty_focused() if key is None else _admitted(key)

    def _focus(self, arguments: dict) -> dict:
        action = arguments.get("action")
        if action != "assert":
            return {
                "status": "FAIL",
                "reason": UNKNOWN_ACTION,
                "action": action,
                "accepted_actions": ["assert"],
            }
        selector = {
            key: arguments[key]
            for key in ("automation_id", "name", "control_type", "root_id", "xpath")
            if arguments.get(key)
        }
        if not selector:
            return {"status": "FAIL", "reason": INVALID_SELECTOR}
        if self.profile == "fallback":
            return {
                "status": "UNSUPPORTED",
                "unsupported": True,
                "backend": "pywinauto",
                "reason": UNSUPPORTED_REASON,
            }
        expected = self._resolve(selector)
        if expected is None:
            return {
                "status": "BLOCKED",
                "reason": SELECTOR_MISS,
                "requested": {"selector": selector},
                "accepted": {"selector_keys": list(selector)},
                "next_step": "Inspect the fixture UI tree and update the selector.",
                "result": {"status": "BLOCKED", "reason": "Element not found."},
            }
        focused = self.model.focused
        actual = None if focused is None else _info(focused)
        matched = focused == expected
        return {
            "status": "PASS" if matched else "FAIL",
            "selector": selector,
            "focused": matched,
            "reason": FOCUS_MATCHED if matched else FOCUS_OUTSIDE,
            "expected": {
                "found": True,
                "automationId": _identity(expected)[0],
                "name": _identity(expected)[1],
                "controlType": CONTROL_TYPE,
                "className": "TextBox",
                "rect": {"x": 0, "y": 0, "width": 240, "height": 26},
            },
            "actual": actual,
        }

    def _resolve(self, selector: dict) -> str | None:
        by_key = {"B": (CONTROL_B, NAME_B)} if self.selected_role == "B" else {
            "A": (CONTROL_A, NAME_A),
            "A2": (CONTROL_A2, NAME_A2),
        }
        root = MAIN_ROOT_ID if self.selected_role == "A" else SECOND_ROOT_ID
        if selector.get("root_id", root) != root:
            return None
        for key, (automation_id, name) in by_key.items():
            if selector.get("automation_id") == automation_id or selector.get("name") == name:
                return key
            if selector.get("xpath") == f"//*[@AutomationId='{automation_id}']":
                return key
            if not (selector.keys() - {"control_type", "root_id"}) and selector.get("control_type") == CONTROL_TYPE:
                return key
        return None


class FakeDecoy:
    """The decoy's freshness channel, acknowledging consecutive samples in memory."""

    def __init__(self, directory, *, sequence: int = 0):
        self.directory = directory
        self.sequence = sequence

    async def bracket(self):
        self.sequence += 1
        return self.sequence, _decoy(self.sequence)


def _decoy(sequence: int) -> dict:
    return {
        "seq": sequence,
        "sampledSeq": sequence,
        "pid": 999,
        "processStartTicks": "638000000000000001",
        "handle": "80001",
        "visible": True,
        "title": "Discovery Decoy",
        "automationId": "DiscoveryDecoyWindow",
        "role": "decoy",
        "root": {"automationId": ROOT_ID},
        "marker": {"automationId": MARKER_ID, "text": DECOY_MARKER},
        "events": {"activated": 0, "focus": 0, "key": 0, "mouse": 0, "invoke": 0},
        "childEvents": {"focus": 0, "mouse": 0},
        "exitRequested": False,
    }


class Peer:
    """One fake installed peer: its own oracle directory, its own transport and model."""

    def __init__(self, root: Path, profile: str, *, stale: bool = False):
        self.oracle = root / "fixture"
        self.decoy = root / "decoy"
        self.oracle.mkdir(parents=True)
        self.decoy.mkdir()
        self.model = FixtureModel()
        self.wire = FakeWire(self.model, profile, stale=stale)
        self.decoy_state = FakeDecoy(self.decoy)

    def read(self, directory: Path) -> dict:
        command = directory / "command.json"
        if command.is_file():
            payload = json.loads(command.read_text(encoding="utf-8"))
            if payload["seq"] > self.model.command:
                self.model.command = payload["seq"]
                self.model.seq = payload["seq"]
                self.model.settle(payload["action"])
        return self.model.publish()


@pytest.fixture
def peer(tmp_path, monkeypatch):
    from . import native_window_focus_consumer as consumer

    def build(root, profile="primary", *, stale=False):
        built = Peer(root, profile, stale=stale)

        async def decoy_now(directory):
            return _decoy(1)

        def read_observation(directory):
            return built.read(directory)

        monkeypatch.setattr(consumer, "decoy_observation", decoy_now)
        monkeypatch.setattr(consumer, "read_observation", read_observation)
        monkeypatch.setattr(consumer, "DecoyOracle", FakeDecoy)
        return built

    return build


def _drive(peer: Peer, side: str, profile: str) -> Recorder:
    return asyncio.run(
        journey(
            peer.wire,
            peer.oracle / "ProviderAttachFixture.dll",
            peer.oracle,
            peer.decoy,
            "wpf",
            side,
            profile=profile,
        )
    )


@pytest.mark.parametrize('profile', ['primary', 'fallback'])
def test_offline_replay_must_match_the_exact_request_and_receiver_samples(peer, tmp_path, profile):
    from .native_window_life_replay import reconstruct

    built = peer(tmp_path / profile, profile)
    wire = built.wire
    answer = wire.response
    original = {}

    async def recording_response(ident):
        response = await answer(ident)
        original[ident] = {'request': {'jsonrpc': '2.0', 'id': ident, **wire.requests[ident]}, 'response': response}
        return response

    wire.response = recording_response
    live = _drive(built, 'reference', profile)
    ident = wire.next_id
    original[ident] = {'request': {'id': ident, 'params': {'name': 'stop_debug', 'arguments': {}}}, 'response': {'id': ident, 'result': {}}}
    samples = [json.loads(line) for line in (built.oracle / 'witnesses.jsonl').read_text().splitlines()]
    def file(suffix):
        assert suffix == 'decoy-witnesses.jsonl'
        return built.decoy / 'witnesses.jsonl'
    saved = reconstruct('reads', profile, 'reference', original, samples, file)
    assert saved.rows['AC-029-1']['facts'] == live.rows['AC-029-1']['facts']
    samples[1]['nextRequest'] += 1
    with pytest.raises(ValueError, match='receiver acknowledged a different'):
        reconstruct('reads', profile, 'reference', original, samples, file)


def test_journey_records_every_primary_row(peer, tmp_path):
    recorder = _drive(peer(tmp_path / "primary", "primary"), "reference", "primary")

    assert set(recorder.rows) == {
        "tool:ui_get_focused_element",
        "tool:ui_get_focused_element/freshness",
        "tool:ui_focus/action",
        "tool:ui_focus/control_type",
        "tool:ui_focus/root_id",
        "tool:ui_focus/xpath",
        "tool:ui_focus",
        "tool:ui_focus/name",
        "tool:ui_focus/mismatch",
        "tool:ui_focus/miss",
        "tool:ui_focus/other-window",
        "AC-029-1",
        "AC-029-2",
    }
    assert recorder.rows["tool:ui_focus"]["facts"]["reason"] == FOCUS_MATCHED
    switched = recorder.rows["AC-029-1"]["facts"]["clientAfterFocusMoved"]["afterExplicitSwitch"]
    assert switched["assert"]["actual"]["automationId"] == CONTROL_B
    assert switched["read"]["automationId"] == CONTROL_B
    assert recorder.rows["tool:ui_focus/mismatch"]["facts"]["actual"]["automationId"] == CONTROL_A
    assert recorder.rows["tool:ui_focus/miss"]["facts"]["reason"] == SELECTOR_MISS
    assert recorder.rows["tool:ui_focus/other-window"]["facts"]["reason"] == SELECTOR_MISS
    assert recorder.rows["tool:ui_get_focused_element/freshness"]["facts"]["after"]["automationId"] == CONTROL_A2
    change = recorder.rows["AC-029-1"]["facts"]
    assert change["steps"][2]["focusedControl"] == CONTROL_B
    assert change["clientAfterFocusMoved"]["reportedId"] == CONTROL_B
    assert change["clientAfterFocusMoved"]["assertStatus"] == "BLOCKED"
    assert recorder.rows["AC-029-2"]["facts"]["foreign"]["status"] == "BLOCKED"


def test_journey_records_the_bridge_less_refusal_only(peer, tmp_path):
    recorder = _drive(peer(tmp_path / "fallback", "fallback"), "reference", "fallback")

    assert set(recorder.rows) == {
        "tool:ui_get_focused_element",
        "tool:ui_get_focused_element/freshness",
        "tool:ui_focus/action",
        "tool:ui_focus/control_type",
        "tool:ui_focus/root_id",
        "tool:ui_focus/xpath",
        "tool:ui_focus",
        "AC-029-1",
        "AC-029-2",
    }
    assert recorder.rows["tool:ui_focus"]["facts"]["status"] == "UNSUPPORTED"
    assert recorder.rows["tool:ui_focus"]["facts"]["publishedFocus"] == []
    assert recorder.rows["tool:ui_get_focused_element"]["facts"] == {
        "automationId": CONTROL_A,
        "name": NAME_A,
        "controlType": CONTROL_TYPE,
        "value": "",
    }
    assert recorder.rows["AC-029-2"]["facts"]["foreign"]["status"] == "UNSUPPORTED"


def test_two_sides_of_one_profile_pair_into_equal_facts(peer, tmp_path):
    left = _drive(peer(tmp_path / "left", "primary"), "reference", "primary")
    right = _drive(peer(tmp_path / "right", "primary"), "candidate", "primary")

    merged = left.merge(right, sorted(left.rows))

    assert set(merged) == set(left.rows)


def test_journey_fails_a_peer_that_returns_a_cached_focus_read(peer, tmp_path):
    stale = peer(tmp_path / "stale", "primary", stale=True)

    with pytest.raises(ObservationError, match="still reported"):
        _drive(stale, "reference", "primary")


@pytest.mark.parametrize(
    "framework, profile, message",
    [
        ("winforms", "primary", "WPF-only"),
        ("wpf", "optional", "unknown installed profile"),
    ],
)
def test_journey_refuses_an_unowned_cell(peer, tmp_path, framework, profile, message):
    built = peer(tmp_path / "refused", profile if profile == "primary" else "primary")

    with pytest.raises(ObservationError, match=message):
        asyncio.run(
            journey(
                built.wire,
                built.oracle / "ProviderAttachFixture.dll",
                built.oracle,
                built.decoy,
                framework,
                "reference",
                profile=profile,
            )
        )


def test_journey_refuses_a_decoy_that_is_the_bound_process(peer, tmp_path, monkeypatch):
    from . import native_window_focus_consumer as consumer

    built = peer(tmp_path / "same-process", "primary")

    async def decoy_now(directory):
        return {**_decoy(1), "pid": FIXTURE_PID, "handle": "80001"}

    monkeypatch.setattr(consumer, "decoy_observation", decoy_now)

    with pytest.raises(ObservationError, match="also the decoy"):
        _drive(built, "reference", "primary")


def test_journey_refuses_a_foreign_window_that_changed_across_the_refusal(peer, tmp_path, monkeypatch):
    from . import native_window_focus_consumer as consumer

    built = peer(tmp_path / "disturbed", "primary")

    class Disturbed(FakeDecoy):
        async def bracket(self):
            self.sequence += 1
            state = _decoy(self.sequence)
            if self.sequence > 1:
                state["events"] = dict(state["events"], focus=1)
            return self.sequence, state

    monkeypatch.setattr(consumer, "DecoyOracle", Disturbed)

    with pytest.raises(ObservationError, match="changed"):
        _drive(built, "reference", "primary")
