"""Focused non-GUI checks for the alternate-backend discovery consumer.

Nothing here opens a window, launches a peer or reads the operator desktop. A scripted
:class:`FakeWire` answers the recorded MCP request ids with payloads transcribed from the
pinned release v0.23.17 sources, and a temporary oracle directory drives the fixture
protocol, so the consumer's own extraction and comparison logic is what is under test.
"""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from .native_window_discovery_consumer import (
    MARKER_ID,
    MARKER_TYPE,
    MARKERS,
    ROOT_ID,
    TITLES,
    Call,
    DecoyOracle,
    state,
    tree_facts,
)
from .native_window_fallback_consumer import (
    BLOCKED_REASON,
    DECOY_MARKER,
    FIND_MISSING_REASON,
    FIND_XPATH_REASON,
    GRID_REASON,
    INFORMATIONAL_FACTS,
    PRIMARY_ALTERNATE_DIFFERENCES,
    REQUIRED_KEYS,
    SWITCH_REASON,
    WAIT_CRITERION_REASON,
    WINDOW_AUTOMATION_ID,
    call,
    clamped,
    compare,
    fallback_journey,
    find_facts,
    query_facts,
    require_timeout,
    single_tree_facts,
    switch_facts,
    wait_facts,
)

FIXTURE_PID = 4321
DECOY_PID = 8765
ABSENT = "discoveryMarkerThatIsNotThere"
#: The sawtooth the journey asserts is a real bound, not a sleep of the whole timeout.
WAIT_POLL = 0.15
SLACK = 0.05


# ── fixture-side payloads ───────────────────────────────────────────────────────


def _observation(*, windows: tuple[str, ...] = ("main",), seq: int = 1) -> dict:
    facts = []
    for index, role in enumerate(windows):
        facts.append(
            {
                "role": role,
                "title": TITLES[role],
                "automationId": WINDOW_AUTOMATION_ID[role],
                "handle": str(1000 + index),
                "visible": True,
                "identityKind": "hwnd",
                "ownerHandle": None if role == "main" else "1000",
                "root": {"automationId": ROOT_ID, "controlType": "Group"},
                "marker": {"automationId": MARKER_ID, "name": MARKERS[role], "controlType": "Text"},
            }
        )
    return {
        "schemaVersion": 1,
        "seq": seq,
        "phase": "modal" if "modal" in windows else "main",
        "pid": FIXTURE_PID,
        "processStartTicks": "638000000000000000",
        "rootAutomationId": ROOT_ID,
        "markerAutomationId": MARKER_ID,
        "markerNames": dict(MARKERS),
        "windows": facts,
        "markers": [
            {
                "windowRole": fact["role"],
                "automationId": MARKER_ID,
                "name": MARKERS[fact["role"]],
                "controlType": "Text",
            }
            for fact in facts
        ],
        "closedWindows": [],
        "appliedActions": [],
        "rejections": [],
        "exitRequested": False,
        "cleanup": "none",
    }


def _decoy(*, seq: int = 3, events: dict | None = None, sampled: int | None = None) -> dict:
    """The decoy's published observation; ``sampled`` is the acknowledged sample sequence."""
    return {
        "schemaVersion": 1,
        "role": "decoy",
        "seq": seq,
        "sampledSeq": seq if sampled is None else sampled,
        "pid": DECOY_PID,
        "processStartTicks": "638000000000000001",
        "title": "Discovery Decoy",
        "automationId": "DiscoveryDecoyWindow",
        "handle": "9001",
        "visible": True,
        "root": {"automationId": ROOT_ID, "controlType": "Group"},
        "marker": {
            "automationId": MARKER_ID,
            "name": DECOY_MARKER,
            "controlType": "Text",
            "text": DECOY_MARKER,
        },
        "events": events or {"activated": 0, "focus": 0, "key": 0, "mouse": 0, "invoke": 0},
        "childEvents": {"focus": 0, "mouse": 0},
        "exitRequested": False,
    }


def _node(name: str, *, marker: bool = True, children: list | None = None) -> dict:
    children = list(children or [])
    return {
        "automationId": MARKER_ID if marker else ROOT_ID,
        "controlType": "Text" if marker else "Group",
        "name": name,
        "className": "",
        "rectangle": {"left": 0, "top": 0, "right": 10, "bottom": 10},
        "isEnabled": True,
        "isVisible": True,
        "hasKeyboardFocus": False,
        "childCount": len(children),
        "children": children,
    }


def _single_window(role: str, *, max_depth: int = 3) -> dict:
    """The fixture's window > ScopedRoot > ScopedMarker chain, cut at ``max_depth``."""
    marker = _node(MARKERS[role])
    root = _node(ROOT_ID, marker=False, children=[marker] if max_depth > 1 else [])
    window = _node(TITLES[role], marker=False, children=[root])
    window["automationId"] = WINDOW_AUTOMATION_ID[role]
    window["controlType"] = "Window"
    return window


def _element(name: str, *, marker: bool = True) -> dict:
    return _node(name, marker=marker)


class FakeWire:
    """Answer recorded requests with release-shaped payloads; no process is started."""

    def __init__(self):
        self.next_id = 1
        self.requests: list[dict] = []
        self.modal = False
        self.tree_depth = 0

    async def begin(self, method: str, params: dict) -> int:
        request_id = self.next_id
        self.next_id += 1
        self.requests.append({"id": request_id, "method": method, "params": params})
        return request_id

    async def response(self, request_id: int) -> dict:
        request = next(item for item in self.requests if item["id"] == request_id)
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": await self._result(request["method"], request["params"]),
        }

    def _role(self) -> str:
        return "modal" if self.modal else "main"

    async def _result(self, method: str, params: dict) -> dict:
        assert method == "tools/call", f"unexpected method {method}"
        name = params["name"]
        arguments = params["arguments"]
        if name == "start_debug":
            return self._ok({"success": True, "state": "running"})
        if name == "get_debug_state":
            return self._ok({"state": "running", "debuggeePid": FIXTURE_PID})
        if name == "ui_get_window_tree":
            self.tree_depth = arguments.get("max_depth", 3)
            return self._ok(_single_window(self._role(), max_depth=self.tree_depth))
        if name == "ui_find_element":
            return self._find(arguments)
        if name == "ui_query":
            return self._query(arguments)
        if name == "ui_switch_window":
            if not arguments:
                return self._error("ui_switch_window requires at least one of: name, automation_id")
            return self._error(
                "switch_window requires the FlaUI bridge backend. The pywinauto backend does "
                "not support multi-window retargeting."
            )
        if name == "ui_wait_for":
            return await self._wait(arguments)
        raise AssertionError(f"unexpected tool {name}")

    def _find(self, arguments: dict) -> dict:
        if arguments.get("xpath"):
            return self._error(
                f"{FIND_XPATH_REASON}. Install FlaUIBridge.exe or use "
                f"automationId/name/controlType search instead."
            )
        if not any(
            arguments.get(key) for key in ("automation_id", "name", "control_type", "root_id")
        ):
            # UIAutomation.find_element raises ValueError for empty criteria.
            return self._error(WAIT_CRITERION_REASON)
        role = self._role()
        wanted_id = arguments.get("automation_id")
        wanted_name = arguments.get("name")
        wanted_type = arguments.get("control_type")
        criteria = {
            key: value
            for key, value in (
                ("auto_id", wanted_id),
                ("title", wanted_name),
                ("control_type", wanted_type),
            )
            if value is not None
        }
        if wanted_id == ROOT_ID:
            return self._ok(_element(ROOT_ID, marker=False))
        if wanted_name is None and wanted_id is None and arguments.get("root_id") == ROOT_ID:
            return self._ok(_element(ROOT_ID, marker=False))
        # The live window publishes its own marker and nothing else, so a name or a
        # control type that the live window does not carry is a miss. This is what makes a
        # read of a closed window distinguishable from a read of the surviving one.
        if wanted_name is not None and wanted_name != MARKERS[role]:
            return self._error(f"{FIND_MISSING_REASON} {criteria}: no element")
        if wanted_type is not None and wanted_type != MARKER_TYPE:
            return self._error(f"{FIND_MISSING_REASON} {criteria}: no element")
        if wanted_id is not None and wanted_id != MARKER_ID:
            return self._error(f"{FIND_MISSING_REASON} {criteria}: no element")
        return self._ok(_element(MARKERS[role]))

    def _query(self, arguments: dict) -> dict:
        fields = arguments.get("fields") or []
        if "bogusDiscoveryField" in fields:
            return self._ok(
                {
                    "status": "FAIL",
                    "reason": "unknown UI fields",
                    "invalid_fields": ["bogusDiscoveryField"],
                    "allowed_fields": ["text"],
                }
            )
        reason = GRID_REASON if fields == ["selection"] else BLOCKED_REASON
        return self._ok(
            {
                "status": "BLOCKED",
                "unsupported": True,
                "backend": "pywinauto",
                "reason": reason,
                "elements": [],
            }
        )

    async def _wait(self, arguments: dict) -> dict:
        if set(arguments) == {"control_type", "timeout"} and arguments["control_type"] == "Text":
            return self._error(f"Element not found within {arguments['timeout']}s. Last error: ")
        if not any(key in arguments for key in ("automation_id", "name", "control_type", "xpath")):
            return self._error(WAIT_CRITERION_REASON)
        bound = clamped(float(arguments.get("timeout", 5.0)))
        if arguments.get("xpath"):
            # The released loop swallows only ElementNotFoundError; this refusal lands in
            # last_error, so it appears on the deadline rather than immediately.
            await asyncio.sleep(min(WAIT_POLL, bound))
            return self._error(
                f"Element not found within {bound}s. Last error: {FIND_XPATH_REASON}. "
                f"Install FlaUIBridge.exe or use automationId/name/controlType search instead."
            )
        if arguments.get("automation_id") == ABSENT:
            await asyncio.sleep(bound)
            return self._error(f"Element not found within {bound}s. Last error: ")
        return self._ok(
            {"found": True, "elapsed": 0.01, "element": _element(MARKERS[self._role()])}
        )

    @staticmethod
    def _ok(data: dict) -> dict:
        return {"isError": False, "structuredContent": {"state": "running", "data": data}}

    @staticmethod
    def _error(text: str) -> dict:
        return {"isError": False, "structuredContent": {"error": text, "state": "running"}}


class FakeDecoyHost:
    """The decoy's command loop without a UI: it acknowledges ``sample`` and nothing else.

    A real decoy republishes its own observation at the sampled sequence on its next tick.
    This host does the same synchronously, so the consumer's real :class:`DecoyOracle` and
    :func:`require_fresh_pair` decide freshness exactly as they would against the fixture.
    """

    def __init__(self, directory):
        self.directory = directory
        self.state = _decoy(seq=0)
        self.publish(self.state)

    def publish(self, state: dict) -> None:
        self.state = state
        (self.directory / "decoy.json").write_text(json.dumps(state), encoding="utf-8")

    def acknowledge(self, sequence: int) -> None:
        self.publish({**self.state, "seq": sequence, "sampledSeq": sequence})


def make_peer(root, monkeypatch):
    """Build one independent bridge-less peer: its own oracle, decoy and transport."""
    oracle = root / "fixture"
    decoy = root / "decoy"
    oracle.mkdir(parents=True)
    decoy.mkdir()
    (oracle / "observation.json").write_text(json.dumps(_observation()), encoding="utf-8")
    host = FakeDecoyHost(decoy)
    wire = FakeWire()

    from . import native_window_fallback_consumer as alternate

    async def decoy_now(directory):
        return json.loads((directory / "decoy.json").read_text(encoding="utf-8"))

    async def wait_phase(
        oracle_arg, phase, *, seconds=40, required=("main", "modal", "popup"), next_request=None
    ):
        assert phase == "main" and oracle_arg.directory == oracle
        # The fixture closed its child and settled back to the main window, so the fake
        # peer's live window is the main one from here on.
        wire.modal = False
        raw = _observation()
        (oracle / "observation.json").write_text(json.dumps(raw), encoding="utf-8")
        return state(raw, required=("main",))

    async def settled(self, action, *, seconds=40, required=("main", "modal", "popup")):
        assert self.directory == oracle and action == "open-modal"
        self.send(action)
        return _open_modal(oracle, wire)

    original_sample = DecoyOracle.sample

    def sample(self):
        sequence = original_sample(self)
        host.acknowledge(sequence)
        return sequence

    monkeypatch.setattr(alternate, "decoy_observation", decoy_now)
    monkeypatch.setattr(alternate, "wait_for_phase", wait_phase)
    monkeypatch.setattr(alternate.Oracle, "settled", settled)
    monkeypatch.setattr(alternate.DecoyOracle, "sample", sample)
    return wire, oracle, decoy, host


def _open_modal(oracle, wire):
    """The fixture-side answer to ``open-modal``: one more live, owned window."""
    seq = 2
    raw = _observation(windows=("main", "modal"), seq=seq)
    (oracle / "observation.json").write_text(json.dumps(raw), encoding="utf-8")
    wire.modal = True
    return state(raw, required=("main", "modal"))


@pytest.fixture
def peer(tmp_path, monkeypatch):
    return make_peer(tmp_path / "peer", monkeypatch)


def _run(coroutine):
    return asyncio.run(coroutine)


@pytest.fixture(scope="module")
def recorded_pair(tmp_path_factory):
    """One reference/candidate pair of the same backend, built once for comparisons."""
    root = tmp_path_factory.mktemp("pair")
    with pytest.MonkeyPatch.context() as patch:
        wire, oracle, decoy, _ = make_peer(root / "reference", patch)
        reference = _journey(wire, root / "reference", oracle, decoy, "reference")
        wire, oracle, decoy, host = make_peer(root / "candidate", patch)
        # Startup activation varies across independent processes; input during the request must not.
        snapshot = _decoy()
        snapshot["events"]["activated"] = 2
        host.publish(snapshot)
        candidate = _journey(wire, root / "candidate", oracle, decoy, "candidate")
    return reference, candidate


def _journey(wire, tmp_path, oracle, decoy, side="reference"):
    return _run(fallback_journey(wire, tmp_path / "fixture.dll", oracle, decoy, "wpf", side))


# ── fact extraction ─────────────────────────────────────────────────────────────


def test_single_tree_facts_rejects_the_multi_window_wrapper():
    body = {
        "windows": [
            {"name": TITLES["main"], "automationId": "x", "rect": {"width": 1, "height": 1}}
        ],
        "count": 1,
        "primary": TITLES["main"],
    }
    response = {"jsonrpc": "2.0", "id": 1, "result": {"isError": False, "structuredContent": body}}
    with pytest.raises(ValueError, match="multi-window wrapper"):
        single_tree_facts(Call("ui_get_window_tree", {}, {}, response))
    assert tree_facts(body)["count"] == 1


def test_single_tree_facts_names_the_reported_window():
    body = _single_window("main")
    response = {"jsonrpc": "2.0", "id": 1, "result": {"isError": False, "structuredContent": body}}
    facts = single_tree_facts(Call("ui_get_window_tree", {}, {}, response))
    assert facts["single"] is True and facts["rootName"] == TITLES["main"]
    assert facts["rootAutomationId"] == WINDOW_AUTOMATION_ID["main"]
    assert facts["markers"][0]["automationId"] == MARKER_ID
    assert facts["markers"][0]["name"] == MARKERS["main"]
    assert facts["depth"] == 3


def test_find_facts_reports_element_fields_and_refusals(peer):
    wire = peer[0]

    async def run():
        found = await call(wire, "ui_find_element", {"automation_id": MARKER_ID})
        missing = await call(wire, "ui_find_element", {"automation_id": ABSENT})
        return find_facts(found), find_facts(missing)

    ok, refusal = _run(run())
    assert ok["found"] is True and ok["hasFoundFlag"] is False
    assert ok["automationId"] == MARKER_ID and ok["controlType"] == "Text"
    assert refusal["found"] is False and refusal["refused"] is True
    assert FIND_MISSING_REASON in refusal["detail"]["reason"]


def test_fallback_query_shape_rejects_an_unusable_marker_rectangle():
    body = _element(MARKERS["main"])
    body["rectangle"]["right"] = body["rectangle"]["left"]
    call_ = Call("ui_find_element", {"automation_id": MARKER_ID}, {}, {
        "result": {"structuredContent": body}
    })
    with pytest.raises(ValueError, match="rectangle"):
        find_facts(call_)


def test_query_facts_keep_blocked_and_invalid_field_payloads(peer):
    wire = peer[0]

    async def run():
        blocked = await call(wire, "ui_query", {"fields": ["text"], "automation_id": MARKER_ID})
        grid = await call(wire, "ui_query", {"fields": ["selection"], "control_type": "DataGrid"})
        bad = await call(wire, "ui_query", {"fields": ["bogusDiscoveryField"]})
        return query_facts(blocked), query_facts(grid), query_facts(bad)

    blocked, grid, bad = _run(run())
    assert blocked["status"] == "BLOCKED" and blocked["elementCount"] == 0
    assert BLOCKED_REASON in blocked["detail"]["reason"]
    assert grid["status"] == "BLOCKED" and GRID_REASON in grid["detail"]["reason"]
    assert bad["status"] == "FAIL"
    assert bad["detail"]["invalid_fields"] == ["bogusDiscoveryField"]


def test_switch_and_wait_facts_record_the_released_refusals(peer):
    wire = peer[0]

    async def run():
        switch = await call(wire, "ui_switch_window", {"name": TITLES["main"]})
        empty = await call(wire, "ui_switch_window", {})
        waited = await call(wire, "ui_wait_for", {"automation_id": MARKER_ID})
        return switch_facts(switch), empty.error, wait_facts(waited)

    refused, empty_error, waited = _run(run())
    assert refused["refused"] is True and SWITCH_REASON in refused["detail"]["reason"]
    assert "requires at least one of" in (empty_error or "")
    assert waited["wrapped"] is True and waited["elementAutomationId"] == MARKER_ID


def test_timeout_bound_comes_from_the_requested_value():
    assert clamped(0.01) == 0.5
    assert clamped(5.0) == 5.0
    assert clamped(120.0) == 30.0
    assert require_timeout("Element not found within 0.5s. Last error: ", 0.01) == ""
    assert require_timeout("Element not found within 2.0s. Last error: boom", 2.0) == "boom"
    with pytest.raises(ValueError, match="clamp"):
        require_timeout("Element not found within 2.0s. Last error: ", 0.01)
    with pytest.raises(ValueError, match="reported no error"):
        require_timeout(None, 2.0)


def test_timeout_message_must_carry_the_released_last_error_delimiter():
    """A message without the released delimiter is not this wait's timeout."""
    # The released message is exactly
    # ``Element not found within {clamped}s. Last error: {last_error}``.
    with pytest.raises(ValueError, match="clamp"):
        require_timeout("Element not found within 2.0s", 2.0)
    with pytest.raises(ValueError, match="delimiter"):
        require_timeout("Element not found within 2.0s. something else", 2.0)
    # A different bound is still a different timeout, delimiter or not.
    with pytest.raises(ValueError, match="clamp"):
        require_timeout("Element not found within 3.0s. Last error: boom", 2.0)


# ── the journey and the differential ────────────────────────────────────────────


def test_fallback_journey_records_the_required_rows(peer, tmp_path):
    wire, oracle, decoy, host = peer
    recorder = _journey(wire, tmp_path, oracle, decoy)
    assert set(REQUIRED_KEYS) <= set(recorder.rows)
    for key in REQUIRED_KEYS:
        row = recorder.rows[key]
        assert row["observed"].strip()
        assert row["facts"]
        assert row["raw"]
        assert all(item["request"]["method"] == "tools/call" for item in row["raw"])
        assert all(item["response"]["id"] == item["request"]["id"] for item in row["raw"])
    assert recorder.rows["tool:ui_get_window_tree"]["facts"]["single"] is True
    assert recorder.rows["tool:ui_query"]["facts"]["status"] == "BLOCKED"
    limits = recorder.rows["tool:ui_query/max_results"]["raw"]
    assert [call["request"]["params"]["arguments"]["max_results"] for call in limits] == [1, 0, 21]
    assert all(call["request"]["params"]["arguments"]["fields"] == [] for call in limits[1:])
    assert recorder.rows["AC-028-1"]["facts"]["reportedWindowCount"] == 1
    assert recorder.rows["AC-028-1"]["facts"]["secondRoot"] == TITLES["modal"]
    assert recorder.rows["AC-028-2"]["facts"]["foreignMarker"]["refused"] is True
    # The decoy was bracketed by two consecutive acknowledged samples, and the state it
    # published after the refusal is the acknowledgement of the second one.
    witnesses = [
        json.loads(line)
        for line in (decoy / "witnesses.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    before = next(item for item in witnesses if item["label"] == "before-foreign-refusal")["observation"]
    after = next(item for item in witnesses if item["label"] == "after-foreign-refusal")["observation"]
    assert after["sampledSeq"] == before["sampledSeq"] + 1
    assert before["seq"] == before["sampledSeq"] and after["seq"] == after["sampledSeq"]
    # The fixture is left alive: the caller issues stop_debug, not this journey.
    assert wire.requests[-1]["params"]["name"] != "stop_debug"
    assert wire.requests[0]["params"]["name"] == "start_debug"


def test_fallback_journey_rejects_a_peer_bound_to_another_debuggee(peer, tmp_path, monkeypatch):
    wire, oracle, decoy, host = peer
    original = FakeWire._result

    async def bound_elsewhere(self, method, params):
        if params["arguments"] == {} and params["name"] == "get_debug_state":
            return self._ok({"state": "running", "debuggeePid": DECOY_PID})
        return await original(self, method, params)

    monkeypatch.setattr(FakeWire, "_result", bound_elsewhere)
    with pytest.raises(ValueError, match="not bound to the fixture it started"):
        _journey(wire, tmp_path, oracle, decoy, "candidate")
    assert [item["params"]["name"] for item in wire.requests][-1] != "stop_debug"


def test_fallback_journey_refuses_a_decoy_that_received_input(peer, tmp_path, monkeypatch):
    wire, oracle, decoy, host = peer
    from . import native_window_fallback_consumer as alternate

    original = DecoyOracle.sample
    calls = {"count": 0}

    def sample(self):
        sequence = original(self)
        calls["count"] += 1
        if calls["count"] == 1:
            host.acknowledge(sequence)
        else:
            # The identity and the acknowledgement stay put; only a counter the refused call
            # must not touch moves, exactly as a decoy that received activation would publish.
            host.publish({**host.state, "seq": sequence, "sampledSeq": sequence,
                          "events": {"activated": 1, "focus": 0, "key": 0, "mouse": 0, "invoke": 0}})
        return sequence

    monkeypatch.setattr(alternate.DecoyOracle, "sample", sample)
    with pytest.raises(ValueError, match="changed events"):
        _journey(wire, tmp_path, oracle, decoy)


def test_fallback_journey_refuses_a_stale_decoy_acknowledgement(peer, tmp_path, monkeypatch):
    wire, oracle, decoy, host = peer
    from . import native_window_fallback_consumer as alternate

    # The decoy answers the sample taken before the refusal, then stops republishing: the
    # file keeps the state of that earlier moment. A reader must not take that unchanged
    # file for the state after the refusal, so the second bracket has to fail.
    acknowledge = host.acknowledge
    monkeypatch.setattr(host, "acknowledge", lambda seq: acknowledge(seq) if seq == 1 else None)
    wait = alternate.DecoyOracle.acknowledged

    async def brief_wait(self, sequence):
        return await wait(self, sequence, seconds=0.02)

    monkeypatch.setattr(alternate.DecoyOracle, "acknowledged", brief_wait)
    with pytest.raises(TimeoutError):
        _journey(wire, tmp_path, oracle, decoy)
    assert host.state["sampledSeq"] == 1


def test_fallback_journey_refuses_a_foreign_marker_that_resolved(peer, tmp_path, monkeypatch):
    wire, oracle, decoy, host = peer
    original = FakeWire._find

    def resolves_decoy(self, arguments):
        if arguments.get("name") == DECOY_MARKER:
            return self._ok(_element(DECOY_MARKER))
        return original(self, arguments)

    monkeypatch.setattr(FakeWire, "_find", resolves_decoy)
    with pytest.raises(ValueError, match="foreign decoy's marker"):
        _journey(wire, tmp_path, oracle, decoy)


def test_two_alternate_peers_must_agree_and_a_primary_peer_may_differ(recorded_pair):
    reference, original = recorded_pair
    candidate = copy.deepcopy(original)
    report = compare(reference, candidate)
    assert report["differences"] == []
    assert set(REQUIRED_KEYS) <= set(report["equal"])

    candidate.rows["tool:ui_query"]["facts"]["status"] = "PASS"
    with pytest.raises(ValueError, match="tool:ui_query"):
        compare(reference, candidate)
    permissive = compare(reference, candidate, require_equal=False)
    assert [item["key"] for item in permissive["differences"]] == ["tool:ui_query"]
    assert permissive["documented"] == list(PRIMARY_ALTERNATE_DIFFERENCES)


def test_informational_facts_do_not_force_backend_wording(recorded_pair):
    reference, original = recorded_pair
    candidate = copy.deepcopy(original)
    candidate.rows["tool:ui_query"]["facts"]["detail"] = {
        "reason": GRID_REASON,
        "backend": "native-uia",
        "invalid_fields": None,
    }
    assert compare(reference, candidate)["differences"] == []
    assert set(INFORMATIONAL_FACTS) == {"detail"}


def test_compare_refuses_two_sides_of_the_same_role(tmp_path, monkeypatch):
    wire, oracle, decoy, _ = make_peer(tmp_path / "first", monkeypatch)
    first = _journey(wire, tmp_path / "first", oracle, decoy, "reference")
    wire, oracle, decoy, _ = make_peer(tmp_path / "second", monkeypatch)
    second = _journey(wire, tmp_path / "second", oracle, decoy, "reference")
    with pytest.raises(ValueError, match="cannot pair reference with reference"):
        compare(first, second)


def test_compare_reports_a_missing_acceptance_row(recorded_pair):
    reference, original = recorded_pair
    candidate = copy.deepcopy(original)
    candidate.rows.pop("AC-028-2")
    with pytest.raises(ValueError, match="candidate never observed AC-028-2"):
        compare(reference, candidate)


def test_documented_differences_name_real_release_evidence():
    assert len(PRIMARY_ALTERNATE_DIFFERENCES) == 9
    aspects = {item["aspect"] for item in PRIMARY_ALTERNATE_DIFFERENCES}
    assert {"ui_switch_window", "ui_get_window_tree envelope"} <= aspects
    for item in PRIMARY_ALTERNATE_DIFFERENCES:
        assert item["reason"].strip() and item["primary"].strip() and item["alternate"].strip()
        assert "src/netcoredbg_mcp/" in item["source"]
