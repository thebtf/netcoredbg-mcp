"""Record the five released discovery tools on both installed peers over owned fixtures.

One call of :func:`journey` drives a single installed peer — the released Python
0.23.17 CLI or the native standalone host — through the same fixture script and
returns a :class:`Recorder` holding what that peer actually answered. The runner
launches the peer, the fixture under its debug session and the foreign decoy, and
publishes both recorders through :meth:`Recorder.merge`, which refuses to pair two
sides whose independently observed facts disagree.

A fixture publishes ``observation.json`` in the directory named by
``NATIVE_DISCOVERY_ORACLE_DIR``: the phase derived from the windows actually on
screen, each live window's role/title/HWND/visibility/owner and the marker it
carries, plus the windows it reported closed. The consumer only writes
``command.json`` with ``open-modal``, ``open-popup``, ``close-child`` or ``exit``;
it never types, clicks, activates or takes focus.

Every recorded fact comes from a response that was really received and is paired
with its JSON-RPC request by id. Volatile identities (pid, HWND, elapsed time) are
compared for their relationships, not their values, and the raw frames are kept
alongside the normalized facts so a reader can check both.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, TypedDict

TOOLS = ("ui_find_element", "ui_get_window_tree", "ui_query", "ui_switch_window", "ui_wait_for")
FRAMEWORKS = ("wpf", "winforms", "avalonia")
CASES = ("AC-028-1", "AC-028-2")
ROLES = ("main", "modal", "popup")
MARKERS = {"main": "Main marker", "modal": "Modal marker", "popup": "Popup marker"}
TITLES = {"main": "Discovery Main", "modal": "Discovery Modal", "popup": "Discovery Popup"}
ROOT_ID = "ScopedRoot"
MARKER_ID = "ScopedMarker"
MARKER_TYPE = "Text"
WIDE_PAGE_ERROR = "FlaUI bridge error: Internal error: One of the identified items was in an invalid format."
# FlaUI's AutomationElementXPathNavigator walks the control tree, so a bare
# descendant step is the form both installed peers can evaluate.
SUPPORTED_XPATH = f"//*[@AutomationId='{MARKER_ID}']"
ABSENT_ID = "discoveryMarkerThatIsNotThere"
ABSENT_WINDOW = "discoveryWindowThatIsNotThere"
# The WPF opt-in scene's two grids (tests/fixtures/ProviderAttachFixture/DiscoveryScene.cs).
# Nothing here clicks or types: the scene writes one grid's initial selection.
SELECTED_GRID_ID = "DiscoverySelectedGrid"
EMPTY_GRID_ID = "DiscoveryEmptyGrid"
GRID_TYPE = "DataGrid"
GRID_UNAVAILABLE = (
    "FlaUI bridge required for DataGrid evidence. "
    "The pywinauto backend cannot provide UIA Grid/Selection proof."
)
COMMANDS = ("open-modal", "post-enter", "open-popup", "close-child", "exit")
#: The released wait reports its clamped deadline inside the timeout text.
WAIT_BOUND = re.compile(r"within (\d+(?:\.\d+)?)s")


class ObservationError(ValueError):
    """A required observation did not happen."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ObservationError(message)


# ── wire ─────────────────────────────────────────────────────────────────────────


class Call:
    """One tools/call with the exact frames that were exchanged for it."""

    def __init__(self, name: str, arguments: dict, request: dict, response: dict):
        self.name = name
        self.arguments = arguments
        self.request = request
        self.response = response

    @property
    def envelope(self) -> dict:
        result = self.response.get("result")
        require(isinstance(result, dict), f"{self.name} answered without a result: {self.response}")
        require(
            result.get("isError") is not True, f"{self.name} was refused at the transport: {result}"
        )
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        for block in result.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                try:
                    value = json.loads(block.get("text") or "")
                except ValueError:
                    continue
                if isinstance(value, dict):
                    return value
        raise ObservationError(f"{self.name} produced no tool body: {result}")

    @property
    def body(self) -> dict:
        value = self.envelope
        return value["data"] if isinstance(value.get("data"), dict) else value

    @property
    def error(self) -> str | None:
        body = self.envelope
        for candidate in (
            body.get("error"),
            (body.get("data") or {}).get("error") if isinstance(body.get("data"), dict) else None,
        ):
            if isinstance(candidate, str) and candidate.strip():
                return candidate
        return None

    def frame(self) -> dict:
        return self.request

    def pair(self) -> dict:
        return {"request": self.request, "response": self.response}


async def call(wire: Any, name: str, arguments: dict | None = None) -> Call:
    payload = {"name": name, "arguments": dict(arguments or {})}
    request_id = await wire.begin("tools/call", payload)
    response = await wire.response(request_id)
    require(
        type(response.get("id")) is int and response["id"] == request_id,
        f"{name} answered a different request: {response.get('id')}",
    )
    request = {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": payload}
    return Call(name, payload["arguments"], request, response)


# ── fixture protocol ─────────────────────────────────────────────────────────────


def read_observation(directory: Path) -> Any:
    try:
        return json.loads((directory / "observation.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, PermissionError, ValueError):
        return None


def witness_log(directory: Path, label: str, observation: dict, *, next_request: int | None = None) -> None:
    with (directory / "witnesses.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps({"label": label, "observation": observation, "nextRequest": next_request}, ensure_ascii=True) + "\n"
        )


class FixtureState(TypedDict):
    pid: int
    seq: int
    phase: str
    windows: dict[str, dict]
    markers: dict[str, str]
    closed: dict[str, str]
    started: str
    input: Any
    post: Any


def state(raw: Any, *, required: tuple[str, ...]) -> FixtureState:
    require(isinstance(raw, dict), f"the fixture published no observation: {raw!r}")
    require(
        raw.get("schemaVersion") == 1, f"unexpected fixture schema {raw.get('schemaVersion')!r}"
    )
    require(raw.get("exitRequested") is False, "the fixture is already exiting")
    pid, seq = raw.get("pid"), raw.get("seq")
    require(type(pid) is int and pid > 0, f"missing fixture pid: {raw!r}")
    require(type(seq) is int and seq >= 0, f"missing fixture sequence: {raw!r}")
    require(raw.get("rootAutomationId") == ROOT_ID, "unexpected fixture root AutomationId")
    require(raw.get("markerAutomationId") == MARKER_ID, "unexpected fixture marker AutomationId")
    require(
        raw.get("markerNames") == MARKERS,
        f"unexpected fixture marker names: {raw.get('markerNames')!r}",
    )

    windows: dict[str, dict] = {}
    for item in raw.get("windows") or []:
        require(isinstance(item, dict), "malformed fixture window")
        role = item.get("role")
        require(role in ROLES, f"unknown fixture role {role!r}")
        require(role not in windows, f"duplicate fixture role {role}")
        require(
            item.get("title") == TITLES[role], f"unexpected title for {role}: {item.get('title')!r}"
        )
        require(item.get("visible") is True, f"fixture window {role} is not visible")
        require(item.get("identityKind") == "hwnd", f"unexpected identity kind for {role}")
        handle = item.get("handle")
        require(
            isinstance(handle, str) and handle.isdigit() and int(handle) > 0,
            f"invalid HWND for {role}: {handle!r}",
        )
        root = item.get("root")
        require(
            isinstance(root, dict) and root.get("automationId") == ROOT_ID,
            f"missing {ROOT_ID} in {role}",
        )
        marker = item.get("marker")
        require(
            isinstance(marker, dict)
            and marker.get("automationId") == MARKER_ID
            and marker.get("name") == MARKERS[role]
            and marker.get("controlType") == MARKER_TYPE,
            f"wrong marker in {role}: {marker!r}",
        )
        windows[role] = {
            "hwnd": handle,
            "title": TITLES[role],
            "owner": item.get("ownerHandle"),
            "marker": MARKERS[role],
            "automationId": item["automationId"],
        }

    require(
        set(windows) == set(required),
        f"fixture shows {sorted(windows)} instead of {sorted(required)}",
    )
    require(
        not [
            role
            for role, window in windows.items()
            if role != "main" and window["owner"] != windows["main"]["hwnd"]
        ],
        f"a child window is not owned by the main window: {windows}",
    )

    markers: dict[str, str] = {}
    for item in raw.get("markers") or []:
        require(isinstance(item, dict), "malformed fixture marker fact")
        role = item.get("windowRole")
        require(role in windows, f"marker reported for an absent window: {role!r}")
        require(
            item.get("automationId") == MARKER_ID
            and item.get("name") == MARKERS[role]
            and item.get("controlType") == MARKER_TYPE,
            f"wrong marker fact for {role}: {item!r}",
        )
        require(role not in markers, f"duplicate marker fact for {role}")
        markers[role] = item["name"]
    require(
        set(markers) == set(windows), f"no marker fact for {sorted(set(windows) - set(markers))}"
    )

    phase = raw.get("phase")
    expected = "popup" if "popup" in windows else "modal" if "modal" in windows else "main"
    require(phase == expected, f"phase {phase!r} does not match the live windows {sorted(windows)}")

    closed: dict[str, str] = {}
    for item in raw.get("closedWindows") or []:
        if isinstance(item, dict) and item.get("role") in ROLES and item.get("handle"):
            closed[item["role"]] = str(item["handle"])
    return {
        "pid": pid,
        "seq": seq,
        "phase": phase,
        "windows": windows,
        "markers": markers,
        "closed": closed,
        "started": str(raw.get("processStartTicks")),
        "input": raw.get("input"),
        "post": raw.get("post"),
    }


def publish_fixture_command(staging: Path, destination: Path) -> None:
    deadline = time.monotonic() + 0.25
    while True:
        try:
            staging.replace(destination)
            return
        except PermissionError as error:
            # WinError 5 can precede the rename even when the previous reader shares delete.
            if getattr(error, "winerror", None) != 5 or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


class Oracle:
    """The fixture's command/observation channel for one peer."""

    commands = COMMANDS

    def __init__(self, directory: Path, *, writable: bool = True):
        self.directory = directory
        self.writable = writable
        self.sequence = 0

    def send(self, action: str) -> int:
        require(self.writable, f"{self.directory} is not this journey's oracle")
        require(action in self.commands, f"refusing to send unknown action {action!r}")
        self.sequence += 1
        payload = json.dumps({"seq": self.sequence, "action": action}, sort_keys=True).encode(
            "utf-8"
        )
        staging = self.directory / "command.tmp"
        staging.write_bytes(payload)
        publish_fixture_command(staging, self.directory / "command.json")
        return self.sequence

    def peek(self, *, required: tuple[str, ...] = ROLES) -> dict:
        return state(read_observation(self.directory), required=required)

    async def settled(
        self, action: str, *, seconds: float = 40, required: tuple[str, ...] = ROLES, next_request: int | None = None
    ) -> dict:
        sent = self.send(action)
        async with asyncio.timeout(seconds):
            while True:
                raw = read_observation(self.directory)
                if isinstance(raw, dict) and raw.get("seq", -1) >= sent:
                    rejected = [
                        item for item in raw.get("rejections", []) if item.get("seq") == sent
                    ]
                    require(not rejected, f"fixture rejected {action}: {rejected}")
                    if raw.get("phase") != expected_phase(action):
                        await asyncio.sleep(0.08)
                        continue
                    current = state(raw, required=required)
                    if current["phase"] == expected_phase(action):
                        witness_log(self.directory, action, raw, next_request=next_request)
                        return current
                await asyncio.sleep(0.08)


def validate_scoped_post(snapshot):
    post, key = snapshot["post"], snapshot["input"]
    hwnd = snapshot["windows"]["modal"]["hwnd"]
    require(post.get("dispatched") is True and post.get("delivery") == "own-ui-thread" and key.get("scoped") is True and key.get("answersPost") is True
            and key.get("openedPopup") is True and key.get("count", 0) > 0
            and key.get("generation", 0) > 0 and key["generation"] == post.get("generation")
            and post.get("sequence") == key.get("postSeq") == key.get("atSeq") == snapshot["seq"]
            and key.get("expectedPid") == post.get("recipientPid") == snapshot["pid"]
            and key.get("messageId") == post.get("messageId") == 256 and key.get("virtualKey") == post.get("virtualKey") == 13
            and key.get("recipientHandle") == key.get("expectedHandle") == post.get("recipientHandle") == hwnd,
            "the observed Enter did not answer the fixture post for the current modal generation")


def expected_phase(action: str) -> str:
    return {
        "open-modal": "modal",
        "post-enter": "popup",
        "open-popup": "popup",
        "close-child": "modal",
    }[action]


# ── response facts ───────────────────────────────────────────────────────────────


def tree_facts(body: dict) -> dict:
    windows = body.get("windows")
    require(isinstance(windows, list) and windows, f"no windows array: {sorted(body)}")
    require(body.get("count") == len(windows), f"count {body.get('count')} != {len(windows)}")
    roots = []
    for window in windows:
        require(isinstance(window, dict), "malformed window root")
        title = window.get("name")
        require(title in TITLES.values(), f"unexpected window root title {title!r}")
        bounds = window.get("rect", {})
        require(
            bounds.get("width", 0) > 0 and bounds.get("height", 0) > 0,
            f"unreadable window bounds for {title}",
        )
        roots.append(
            {
                "title": title,
                "bounds": bounds,
                "automationId": window.get("automationId"),
                "markers": named(window, MARKER_ID),
            }
        )
    return {"count": len(windows), "roots": roots, "primary": body.get("primary")}


def named(node: Any, automation_id: str) -> list[dict]:
    found: list[dict] = []
    if isinstance(node, dict):
        if node.get("automationId") == automation_id:
            found.append(
                {
                    "automationId": node.get("automationId"),
                    "name": node.get("name"),
                    "controlType": node.get("controlType"),
                }
            )
        for child in node.get("children") or []:
            found.extend(named(child, automation_id))
    elif isinstance(node, list):
        for child in node:
            found.extend(named(child, automation_id))
    return found


def depth(node: Any) -> int:
    if not isinstance(node, dict):
        return 0
    return 1 + max(
        (depth(child) for child in node.get("children") or [] if isinstance(child, dict)), default=0
    )


def find_facts(call_: Call) -> dict:
    if call_.error is not None:
        return {"refused": True, "reason": call_.error}
    body = call_.body
    if body.get("found") is False:
        return {
            "found": False,
            "topLevelWindowCount": body.get("topLevelWindowCount"),
            "searchRootAutomationId": body.get("searchRootAutomationId"),
        }
    require(
        body.get("found") is True,
        f"find_element answered neither found nor missing: {sorted(body)}",
    )
    return {
        "found": True,
        "automationId": body.get("automationId"),
        "name": body.get("name"),
        "controlType": body.get("controlType"),
    }


def switch_facts(call_: Call) -> dict:
    if call_.error is not None:
        return {"switched": False, "refused": True, "reason": call_.error}
    body = call_.body
    require(body.get("switched") is True, f"switch_window did not switch: {sorted(body)}")
    return {"switched": True, "title": body.get("title"), "automationId": body.get("automationId")}


def query_facts(call_: Call) -> dict:
    if call_.error is not None:
        return {"refused": True, "reason": call_.error}
    body = call_.body
    require(
        body.get("status") in ("PASS", "FAIL", "BLOCKED"),
        f"unexpected query status: {body.get('status')!r}",
    )
    if body.get("status") == "FAIL":
        return {
            "status": "FAIL",
            "invalid": body.get("invalid_fields"),
            "reason": body.get("reason"),
        }
    elements = body.get("elements")
    require(isinstance(elements, list), f"no query elements: {sorted(body)}")
    texts = [element.get("text") for element in elements if isinstance(element, dict)]
    return {
        "status": body.get("status"),
        "fields": body.get("fields"),
        "elements": elements,
        "texts": texts,
        "returned": body.get("returned_count"),
        "omitted": body.get("omitted_count"),
        "invalid": body.get("invalid_fields"),
    }


def grid_selection_facts(call_: Call, automation_id: str) -> dict:
    """Project one ``ui_query(fields=["selection"])`` answer for a DataGrid.

    Only what the peer really answered is kept: the released shape carries the
    selected rows, and a backend without Grid/Selection proof answers BLOCKED.
    """
    if call_.error is not None:
        return {"refused": True, "reason": call_.error}
    body = call_.body
    status = body.get("status")
    if status != "PASS":
        require(
            status == "BLOCKED" and body.get("elements") == [],
            f"{automation_id}: unexpected selection answer {sorted(body)}",
        )
        return {
            "status": status,
            "unsupported": body.get("unsupported"),
            "reason": body.get("reason"),
            "elements": body.get("elements"),
        }
    elements = body.get("elements")
    require(
        isinstance(elements, list) and len(elements) == 1,
        f"{automation_id}: a selection answer must carry exactly one element: {body}",
    )
    element = elements[0]
    require(
        isinstance(element, dict) and element.get("element_id") == automation_id,
        f"{automation_id}: the answer names another element: {element}",
    )
    require(body.get("fields") == ["selection"] and body.get("element_count") == body.get("returned_count") == 1
            and body.get("omitted_count") == 0, f"{automation_id}: incorrect selected-grid page counts")
    selection = element.get("selection")
    require(
        isinstance(selection, dict) and isinstance(selection.get("selected_rows"), list),
        f"{automation_id}: the answer carries no selected rows: {element}",
    )
    rows = selection["selected_rows"]
    require(
        selection.get("selected_count") == len(rows),
        f"{automation_id}: selected_count {selection.get('selected_count')} != {len(rows)} rows",
    )
    return {
        "status": status,
        "source": selection.get("source"),
        "selected_count": selection.get("selected_count"),
        "fields": body.get("fields"), "count": body.get("element_count"), "returned": body.get("returned_count"),
        "omitted": body.get("omitted_count"), "evidence": body.get("evidence_refs"), "rows": rows,
    }


def selected_grid_pair(selected, empty):
    require(selected.get("source") == "grid_selected_rows" and selected.get("selected_count") == 1
            and selected["rows"][0].get("selected") is True and "DiscoverySelectedGrid Alpha" in selected["rows"][0]["cells"].values(),
            f"the selected WPF grid did not return the fixture row: {selected}")
    require(empty.get("source") == "grid_selected_rows" and empty.get("selected_count") == 0 and empty["rows"] == [],
            f"the unselected WPF grid did not return an empty selection: {empty}")
    return {"selector": {"control_type": GRID_TYPE}, "selected": selected, "empty": empty}


async def observe_selected_grids(wire):
    calls = [await call(wire, "ui_query", {"fields": ["selection"], "control_type": GRID_TYPE, "automation_id": key})
             for key in (SELECTED_GRID_ID, EMPTY_GRID_ID)]
    selected, empty = (grid_selection_facts(c, c.arguments["automation_id"]) for c in calls)
    return {"grid": selected_grid_pair(selected, empty)}, calls


def wait_facts(call_: Call) -> dict:
    if call_.error is not None:
        return {"wrapped": False, "reason": call_.error}
    body = call_.body
    require(body.get("found") is True, f"wait_for did not wrap a result: {sorted(body)}")
    element = body.get("element")
    require(isinstance(element, dict), f"wait_for wrapped no element body: {sorted(body)}")
    elapsed = body.get("elapsed")
    return {
        "wrapped": True,
        "elementFound": element.get("found"),
        "elementName": element.get("name"),
        "bounded": isinstance(elapsed, (int, float)) and elapsed >= 0,
    }


# ── the one retained reference defect ────────────────────────────────────────────


#: Case rows whose reference observation legitimately differs from a working peer.
CASE_DELTA = {
    "AC-028-1": (
        "roots",
        "markers",
        "reads",
        "selectedReads",
        "switches",
        "escalation",
        "nestedDialogs",
        "refusal",
    ),
    "AC-028-2": ("popup", "stale", "reopened", "refusal"),
}
#: Cells where that difference may meet a working candidate.
DELTA_CELLS = {("primary", "primary"), ("primary", "restored")}
NESTED_REASON = (
    "the released bridge lists the owned dialog as a child of the main HWND instead of a "
    "top-level root, so its window selectors have nothing to match and no dialog can be "
    "addressed"
)
NESTED_ERROR = (
    "FlaUI bridge error: Internal error: No top-level window matches {selector} in the "
    "target process."
)
NESTED_KINDS = {"name": "name", "automation_id": "automationId"}


def nested_selector(selector: dict) -> str:
    """The exact refusal the released bridge answers for one window selector."""
    (kind, value), = selector.items()
    require(kind in NESTED_KINDS, f"unknown window selector {selector!r}")
    return NESTED_ERROR.format(selector=f"{NESTED_KINDS[kind]}={value!r}")


def nested_dialogs(body: dict, windows: dict, roles: tuple[str, ...]) -> dict:
    """Read the owned dialogs a peer nested under its single enumerated root.

    A role is reported only when a child of that root is the fixture's own ``Window``
    with the expected AutomationId and title and exposes the fixture's marker.
    """
    roots = body.get("windows")
    require(
        isinstance(roots, list) and len(roots) == 1,
        f"the dialogs are not under one enumerated root: {roots!r}",
    )
    found: dict[str, dict] = {}

    def visit(node: dict) -> None:
        for child in node.get("children") or []:
            if not isinstance(child, dict):
                continue
            for role in roles:
                if child.get("automationId") != windows[role]["automationId"]:
                    continue
                require(role not in found, f"the {role} dialog appears twice")
                require(
                    child.get("controlType") == "Window",
                    f"the {role} AutomationId is not a nested window",
                )
                require(child.get("name") == TITLES[role], f"wrong nested {role} title")
                markers = named(child, MARKER_ID)
                require(
                    markers and markers[0]["name"] == MARKERS[role],
                    f"the nested {role} window carries no {MARKERS[role]!r}",
                )
                found[role] = {
                    "automationId": child["automationId"],
                    "name": child["name"],
                    "markers": markers,
                }
            visit(child)

    visit(roots[0])
    return found


def refusal_pair(side: str, call_: Call, selector: dict) -> dict:
    """Return one retained window-selector refusal with the exact frames exchanged."""
    require(
        side == "reference",
        f"{side} nested the owned dialog instead of selecting it; the released defect is "
        f"reference-only and must not be reproduced",
    )
    require(call_.error is not None, f"the {selector} selection was not refused: {call_.body}")
    expected = nested_selector(selector)
    require(call_.error == expected, f"unexpected refusal for {selector}: {call_.error!r}")
    return {"selector": selector, "request": call_.request, "response": call_.response, "error": call_.error}


def retained_record(tree: Call, dialogs: dict, fixture: dict, calls: list[dict]) -> dict:
    """Assemble the reference's real refused dialogs, tree roots and fixture facts."""
    facts = tree_facts(tree.body)
    windows = fixture["windows"]
    return {
        "calls": calls,
        "roots": [root["title"] for root in facts["roots"]],
        "nestedMarkers": {
            role: {"automationId": MARKER_ID, "name": dialog["markers"][0]["name"]}
            for role, dialog in dialogs.items()
        },
        "dialogs": {role: dialog["automationId"] for role, dialog in dialogs.items()},
        "fixture": {
            "count": len(windows),
            "distinctWindows": len({window["hwnd"] for window in windows.values()}) == len(ROLES),
            "windows": {
                role: {"hwnd": window["hwnd"], "title": TITLES[role], "marker": window["marker"]}
                for role, window in windows.items()
            },
        },
    }


def compare_facts(key: str, reference: dict, actual: dict) -> None:
    """Require two peers' normalized facts to agree, except for the retained defect.

    A key outside :data:`CASE_DELTA`, or a case whose reference recorded no retained
    refusal, is an exact comparison — fallback and every non-case profile stay strict.
    Where the reference did retain the observed nesting, only the pinned directional
    difference is accepted, and a candidate that reproduces the defect, substitutes
    another window or claims a selection it never made is rejected.
    """
    require(
        isinstance(reference, dict) and isinstance(actual, dict),
        f"{key}: the observed facts are not objects",
    )
    delta = CASE_DELTA.get(key, ())
    if not (delta and reference.get("refusal")):
        require(
            reference == actual,
            f"{key}: observed facts differ: reference {reference} != actual {actual}",
        )
        return
    retained = {name: value for name, value in reference.items() if name not in delta}
    observed = {name: value for name, value in actual.items() if name not in delta}
    require(
        retained == observed,
        f"{key}: non-delta facts differ: reference {retained} != actual {observed}",
    )
    if key == "AC-028-1":
        _nested_addressing(key, reference, actual)
    else:
        _nested_closure(key, reference, actual)


def _retained_refusal(key: str, refusal: dict) -> None:
    require(isinstance(refusal, dict), f"{key}: the retained refusal record is missing")
    require(
        set(refusal) == {"calls", "roots", "nestedMarkers", "dialogs", "fixture"},
        f"{key}: malformed retained refusal record: {sorted(refusal)}",
    )
    dialogs = refusal["dialogs"]
    require(
        isinstance(dialogs, dict)
        and set(dialogs) == {"modal", "popup"}
        and dialogs["modal"] != dialogs["popup"],
        f"{key}: the refused dialogs are not two distinct windows: {dialogs!r}",
    )
    require(
        refusal["roots"] == [TITLES["main"]],
        f"{key}: the retained enumeration is not one main root: {refusal['roots']}",
    )
    markers = refusal["nestedMarkers"]
    require(
        markers
        == {
            role: {"automationId": MARKER_ID, "name": MARKERS[role]}
            for role in ("modal", "popup")
        },
        f"{key}: the retained nested markers are {markers!r}",
    )
    fixture = refusal["fixture"]
    require(
        isinstance(fixture, dict)
        and fixture.get("count") == len(ROLES)
        and fixture.get("distinctWindows") is True
        and set(fixture.get("windows") or {}) == set(ROLES),
        f"{key}: the fixture observation is missing: {fixture!r}",
    )
    for role, window in fixture["windows"].items():
        require(
            window.get("title") == TITLES[role] and window.get("marker") == MARKERS[role],
            f"{key}: the fixture {role} observation is wrong: {window!r}",
        )

    calls = refusal["calls"]
    require(isinstance(calls, list) and len(calls) == 4, f"{key}: unexpected refusal count")
    expected = [
        ({"name": TITLES["modal"]}, dialogs["modal"]),
        ({"automation_id": dialogs["modal"]}, dialogs["modal"]),
        ({"name": TITLES["popup"]}, dialogs["popup"]),
        ({"automation_id": dialogs["popup"]}, dialogs["popup"]),
    ]
    for (selector, _), call_ in zip(expected, calls, strict=True):
        require(
            set(call_) == {"selector", "request", "response", "error"},
            f"{key}: malformed retained refusal {sorted(call_)}",
        )
        require(call_["selector"] == selector, f"{key}: retained selector {call_['selector']}")
        request = call_["request"]
        require(
            request.get("method") == "tools/call"
            and request.get("params", {}).get("name") == "ui_switch_window"
            and request["params"].get("arguments") == selector,
            f"{key}: the retained request is not the refused selector {selector}",
        )
        response = call_["response"]
        require(
            response.get("id") == request.get("id"),
            f"{key}: the retained response answers another request",
        )
        error = Call("ui_switch_window", selector, request, response).error
        require(
            error == nested_selector(selector) == call_["error"],
            f"{key}: unexpected retained refusal: {error!r}",
        )


def _nested_addressing(key: str, reference: dict, actual: dict) -> None:
    require(actual.get("refusal") is None, f"{key}: a working peer reported a refusal")
    live = reference["liveWindows"]
    require(
        live.get("count") == len(ROLES) and live.get("distinctWindows") is True,
        f"{key}: the fixture did not report three distinct live windows: {live}",
    )
    require(
        live.get("titles") == sorted(TITLES.values())
        and live.get("markers") == sorted(MARKERS.values()),
        f"{key}: the fixture live windows are {live}",
    )
    require(
        reference["escalation"] == [1, 1, 1],
        f"{key}: the reference did not report one root at each phase: {reference['escalation']}",
    )
    require(
        actual["escalation"] == [1, 2, 3],
        f"{key}: the candidate did not grow its root set with each dialog: "
        f"{actual['escalation']}",
    )
    require(
        reference["roots"] == [TITLES["main"]],
        f"{key}: the reference enumerated more than the main root: {reference['roots']}",
    )
    require(
        actual["roots"] == sorted(TITLES.values()),
        f"{key}: the candidate did not enumerate every owned root: {actual['roots']}",
    )
    require(
        reference["markers"] == {},
        f"{key}: the reference claimed a dialog marker read it never made: "
        f"{reference['markers']}",
    )
    require(
        actual["markers"] == MARKERS,
        f"{key}: the candidate did not read each window's own marker: {actual['markers']}",
    )
    require(
        reference["switches"] == {"main": TITLES["main"]},
        f"{key}: the reference claimed a dialog selection it could not make: "
        f"{reference['switches']}",
    )
    require(
        actual["switches"] == TITLES,
        f"{key}: the candidate did not select every owned window: {actual['switches']}",
    )
    require(
        reference["selectedReads"] == {} and actual["selectedReads"] == {
            role: {"query": MARKERS[role], "wait": MARKERS[role]} for role in ("modal", "popup")
        },
        f"{key}: query or wait did not read the selected window's own marker",
    )
    require(
        reference["reads"] == [],
        f"{key}: the reference claimed marker reads it never made: {reference['reads']}",
    )
    require(
        actual["reads"]
        == [
            {"window": TITLES["modal"], "name": MARKERS["modal"]},
            {"window": TITLES["popup"], "name": MARKERS["popup"]},
            {"window": TITLES["main"], "name": MARKERS["main"]},
        ],
        f"{key}: the candidate did not read each window's own marker after selecting it: "
        f"{actual['reads']}",
    )
    require(
        sorted(reference["nestedDialogs"]) == ["modal", "popup"] and actual["nestedDialogs"] == {},
        f"{key}: nested dialogs {reference['nestedDialogs']} / {actual['nestedDialogs']}",
    )
    require(
        reference["nestedDialogs"] == reference["refusal"]["dialogs"],
        f"{key}: the nested dialogs do not match the refused selectors",
    )
    _retained_refusal(key, reference["refusal"])


def _nested_closure(key: str, reference: dict, actual: dict) -> None:
    require(actual.get("refusal") is None, f"{key}: a working peer reported a refusal")
    require(
        reference["popup"] == {"selected": None, "marker": None, "nested": True},
        f"{key}: the reference popup record is {reference['popup']}",
    )
    require(
        actual["popup"]
        == {"selected": TITLES["popup"], "marker": MARKERS["popup"], "nested": False},
        f"{key}: the candidate popup record is {actual['popup']}",
    )
    for state in ("stale", "reopened"):
        require(
            reference[state] == {"observed": False, "reason": NESTED_REASON},
            f"{key}: the reference claimed a {state} observation it could not make",
        )
    require(
        actual["stale"] in (
            {"observed": True, "readName": None, "refused": True, "found": None},
            {"observed": True, "readName": None, "refused": False, "found": False},
        ),
        f"{key}: the stale lookup still read the closed popup: {actual['stale']}",
    )
    require(
        actual["reopened"]
        == {"observed": True, "switch": TITLES["popup"], "marker": MARKERS["popup"]},
        f"{key}: the reopened popup was not reselected: {actual['reopened']}",
    )
    _retained_refusal(key, reference["refusal"])


# ── recorder ─────────────────────────────────────────────────────────────────────


class Recorder:
    """What one installed peer actually did, ready to be paired with the other side."""

    def __init__(self, framework: str, side: str, cell: str = "primary"):
        require(framework in FRAMEWORKS, f"unknown framework {framework!r}")
        require(side in ("reference", "candidate"), f"unknown side {side!r}")
        self.framework = framework
        self.side = side
        self.cell = cell
        self.rows: dict[str, dict] = {}

    def record(self, key: str, observed: str, facts: dict, calls: list[Call]) -> None:
        require(key not in self.rows, f"{self.side} recorded {key} twice")
        require(isinstance(observed, str) and observed.strip(), f"empty observation for {key}")
        require(calls, f"{key} has no call")
        self.rows[key] = {
            "framework": self.framework,
            "observed": observed,
            "calls": calls,
            "facts": normalize(facts),
            "raw": [item.pair() for item in calls],
        }

    def merge(self, other: Recorder, keys: list[str]) -> dict[str, list[dict]]:
        """Pair this side's observations with the other side's for each key.

        The two recorders must describe the same framework and different sides, and
        their normalized facts must agree; a difference is a failed comparison, not
        a mergeable sample.
        """
        require(other.framework == self.framework, f"{self.framework} != {other.framework}")
        require(
            {self.side, other.side} == {"reference", "candidate"},
            f"cannot pair {self.side} with {other.side}",
        )
        reference, candidate = (self, other) if self.side == "reference" else (other, self)
        merged: dict[str, list[dict]] = {}
        for key in keys:
            require(key in reference.rows, f"the reference never observed {key}")
            require(key in candidate.rows, f"the candidate never observed {key}")
            expected, actual = reference.rows[key], candidate.rows[key]
            if CASE_DELTA.get(key) and expected["facts"].get("refusal"):
                require(
                    (reference.cell, candidate.cell) in DELTA_CELLS,
                    f"{self.framework} {key}: the retained refusal is only comparable between "
                    f"the primary reference and the primary or restored candidate, not "
                    f"{reference.cell}/{candidate.cell}",
                )
            compare_facts(key, expected["facts"], actual["facts"])
            merged[key] = [
                {
                    "framework": self.framework,
                    "observed": f"{self.framework}: {actual['observed']}",
                    "request": {"calls": [call.frame() for call in actual["calls"]]},
                    "reference": {"calls": expected["raw"], "facts": expected["facts"]},
                    "actual": {"calls": actual["raw"], "facts": actual["facts"]},
                }
            ]
        return merged


VOLATILE = {"hwnd", "pid", "elapsed", "processStartTicks", "handle", "ownerHandle"}


def normalize(value: Any) -> Any:
    """Keep relations, drop values that legitimately change between peers and runs."""
    if isinstance(value, dict):
        return {
            key: (
                "present"
                if key in VOLATILE and value[key] not in (None, "")
                else normalize(value[key])
            )
            for key in sorted(value)
        }
    if isinstance(value, list):
        return [normalize(item) for item in value]
    return value


# ── one framework on one peer ────────────────────────────────────────────────────


async def decoy_observation(directory: Path) -> dict:
    async with asyncio.timeout(25):
        while True:
            raw = read_decoy(directory)
            if raw is not None:
                return raw
            await asyncio.sleep(0.08)


def read_decoy(directory: Path) -> dict | None:
    """The decoy's published observation, or None while it is absent or unreadable."""
    try:
        raw = json.loads((directory / "decoy.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, PermissionError, ValueError):
        return None
    if not (raw and raw.get("visible") and raw.get("handle")):
        return None
    require(
        raw["role"] == "decoy" and raw["title"] == "Discovery Decoy" and raw["pid"] > 0,
        "wrong decoy identity",
    )
    require(
        raw["marker"]["text"] == "Decoy marker" and not raw["exitRequested"],
        "invalid decoy state",
    )
    require(
        set(raw["events"]) == {"activated", "focus", "key", "mouse", "invoke"},
        "missing decoy input counters",
    )
    require(set(raw.get("childEvents", {})) == {"focus", "mouse"}, "missing decoy child-event counters")
    return raw


#: The reserved exit sequence the runner writes; a sample must stay strictly below it.
DECOY_EXIT_SEQUENCE = 2**31


class DecoyOracle:
    """The decoy's private freshness channel, ``decoy.command.json``.

    A refusal is proved against the decoy's own counters, so the two observations that are
    compared have to be bound to moments this consumer chose. The decoy honours a private
    ``sample`` command that opens, closes, reads and activates nothing: it republishes its
    own state at the sequence it was asked for. Reading ``decoy.json`` without a sample
    only proves that *some* observation is on disk, which after a refusal is exactly the
    state that could be stale, so every comparison below is bracketed by two consecutive
    acknowledged samples.
    """

    def __init__(self, directory: Path, *, sequence: int = 0):
        self.directory = directory
        require(type(sequence) is int and 0 <= sequence < DECOY_EXIT_SEQUENCE,
                f"invalid decoy sequence {sequence!r}")
        self.sequence = sequence

    @property
    def path(self) -> Path:
        return self.directory / "decoy.command.json"

    def sample(self) -> int:
        """Ask for one acknowledgement and return the sequence it must carry."""
        sequence = self.sequence + 1
        require(sequence < DECOY_EXIT_SEQUENCE, "the decoy sample sequence ran into the reserved exit")
        payload = json.dumps({"seq": sequence, "action": "sample"}, sort_keys=True).encode("utf-8")
        staging = self.directory / "decoy.command.tmp"
        staging.write_bytes(payload)
        publish_fixture_command(staging, self.path)
        self.sequence = sequence
        return sequence

    async def acknowledged(self, sequence: int, *, seconds: float = 25) -> dict:
        """The decoy's observation once it has acknowledged exactly ``sequence``."""
        require(type(sequence) is int and sequence > 0, f"invalid decoy sample sequence {sequence!r}")
        async with asyncio.timeout(seconds):
            while True:
                raw = read_decoy(self.directory)
                if raw is not None and raw.get("sampledSeq") == sequence and raw.get("seq") == sequence:
                    return raw
                await asyncio.sleep(0.08)

    async def bracket(self) -> tuple[int, dict]:
        """One acknowledged sample: the sequence it was asked for and the state it proves."""
        sequence = self.sample()
        return sequence, await self.acknowledged(sequence)


def require_fresh_pair(before: tuple[int, dict], after: tuple[int, dict], fixture: dict) -> dict:
    """Refuse unless the two bracketed samples are consecutive acknowledgements of one decoy.

    ``after`` must be the acknowledgement of the sequence that follows ``before``'s, so a
    missing or stale acknowledgement cannot be read as the state after a refusal. Every
    other published field has to be identical: a refusal may not change the decoy's pid,
    birth identity, HWND, marker or any counter, and it may not disturb which sample the
    decoy is answering.
    """
    before_seq, before_state = before
    after_seq, after_state = after
    require(after_seq == before_seq + 1, "the decoy samples were not consecutive")
    require(
        before_state.get("seq") == before_seq and after_state.get("seq") == after_seq
        and before_state.get("sampledSeq") == before_seq and after_state.get("sampledSeq") == after_seq,
        "an observation did not acknowledge the sample it was asked for",
    )

    # The sampled window is the foreign process, not the fixture under the peer: same birth
    # identity, its own pid, and a handle outside the owned root set.
    owned = {window["hwnd"] for window in fixture["windows"].values()}
    for sample in (before_state, after_state):
        require(
            type(sample.get("pid")) is int and sample["pid"] > 0 and sample["pid"] != fixture["pid"],
            "a sampled window is not another process",
        )
        require(
            isinstance(sample.get("processStartTicks"), str) and sample["processStartTicks"].isdigit(),
            "a sampled window published no birth identity",
        )
        require(
            isinstance(sample.get("handle"), str) and sample["handle"] not in owned,
            "a sampled window carries an owned handle",
        )

    fields = (
        "pid", "processStartTicks", "handle", "visible", "title", "automationId",
        "root", "marker", "events", "childEvents", "exitRequested",
    )
    for field in fields:
        require(before_state.get(field) == after_state.get(field),
                f"the foreign window changed {field} across the refusal")
    return after_state


async def journey(
    wire: Any, fixture_dll: Path, oracle_dir: Path, decoy_dir: Path, framework: str, side: str
) -> Recorder:
    """Drive the owned fixture script on one installed peer and record every answer."""
    oracle = Oracle(oracle_dir)
    recorder = Recorder(framework, side)
    witness = await decoy_observation(decoy_dir)

    launch = await call(
        wire,
        "start_debug",
        {
            "program": str(fixture_dll),
            "cwd": str(fixture_dll.parent),
            "env": {"NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)},
            "pre_build": False,
            "stop_at_entry": False,
        },
    )
    require(launch.error is None, f"{side} refused the fixture: {launch.error}")
    body = launch.body
    require(body.get("success") is True, f"{side} did not start the fixture: {body}")

    main_state = await wait_for_phase(oracle, "main", required=("main",))
    require(main_state["pid"] != witness["pid"], f"{side} bound a process that is also the decoy")
    require(
        main_state["windows"]["main"]["hwnd"] != witness["handle"],
        f"{side} bound the decoy's window",
    )

    tree = await call(wire, "ui_get_window_tree")
    facts = tree_facts(tree.body)
    require(
        facts["count"] == 1 and facts["roots"][0]["title"] == TITLES["main"],
        f"{side} did not show one main root: {facts['roots']}",
    )
    require(
        facts["roots"][0]["markers"]
        == [{"automationId": MARKER_ID, "name": MARKERS["main"], "controlType": MARKER_TYPE}],
        f"{side} read the wrong main marker: {facts['roots'][0]['markers']}",
    )
    recorder.record(
        "tool:ui_get_window_tree",
        f"enumerated {facts['count']} owned root window carrying {MARKERS['main']!r}",
        {"explicit": False, **facts},
        [tree],
    )

    limited = await call(wire, "ui_get_window_tree", {"max_depth": 1, "max_children": 1})
    bounded = tree_facts(limited.body)
    measured = depth(limited.body["windows"][0])
    page = limited.body["windows"][0]["children"]
    original = tree.body["windows"][0]["children"]
    require(len(original) > 1 and not any(c.get("truncated") for c in original), "full root children not observed")
    require(len(page) == 2 and page[0].get("truncated") is not True
            and page[0].get("automationId") == original[0].get("automationId")
            and page[1] == {"truncated": True, "total": len(original)},
            f"{side}: max_children=1 returned the wrong page or omission count")
    require(measured <= 2, f"{side} ignored max_depth=1: depth {measured}")
    require(bounded["roots"][0]["title"] == TITLES["main"], "max_depth=1 dropped the root window")
    recorder.record(
        "tool:ui_get_window_tree/max_depth",
        f"max_depth=1 returned depth {measured} of the same root",
        {"explicit": 1, "measured": measured, "omitted": 3, "roots": bounded["roots"]},
        [limited],
    )
    recorder.record(
        "tool:ui_get_window_tree/max_children",
        "max_children=1 returned one child and the correct total",
        {"explicit": 1, "omitted": 50, "returnedChildren": len(page) - 1, "totalChildren": page[1]["total"], "roots": bounded["roots"]},
        [limited, tree],
    )

    found = await call(wire, "ui_find_element", {"automation_id": MARKER_ID})
    main_marker = find_facts(found)
    require(
        main_marker
        == {
            "found": True,
            "automationId": MARKER_ID,
            "name": MARKERS["main"],
            "controlType": MARKER_TYPE,
        },
        f"{side} read the wrong main element: {main_marker}",
    )
    recorder.record(
        "tool:ui_find_element",
        f"found {MARKER_ID} as {main_marker['name']!r} of type {main_marker['controlType']}",
        main_marker,
        [found],
    )
    recorder.record(
        "tool:ui_find_element/automation_id",
        "an AutomationId selector alone resolved one element",
        {"selector": {"automation_id": MARKER_ID}, **main_marker},
        [found],
    )

    scoped = await call(wire, "ui_find_element", {"automation_id": MARKER_ID, "root_id": ROOT_ID})
    require(find_facts(scoped) == main_marker, f"{side} broke a root_id scoped lookup")
    recorder.record(
        "tool:ui_find_element/root_id",
        f"root_id={ROOT_ID} scoped the same lookup to the main window",
        {"selector": {"root_id": ROOT_ID}, **main_marker},
        [scoped],
    )

    by_name = await call(wire, "ui_find_element", {"name": MARKERS["main"]})
    require(find_facts(by_name) == main_marker, f"{side} resolved a different element by name")
    recorder.record(
        "tool:ui_find_element/name",
        f"the accessible name {MARKERS['main']!r} resolved the marker",
        {"selector": {"name": MARKERS["main"]}, **main_marker},
        [by_name],
    )

    by_type = await call(
        wire, "ui_find_element", {"control_type": MARKER_TYPE, "name": MARKERS["main"]}
    )
    require(
        find_facts(by_type) == main_marker, f"{side} resolved a different element by control type"
    )
    recorder.record(
        "tool:ui_find_element/control_type",
        f"control_type={MARKER_TYPE} with the marker name resolved the same element",
        {"selector": {"control_type": MARKER_TYPE}, **main_marker},
        [by_type],
    )

    by_xpath = await call(wire, "ui_find_element", {"xpath": SUPPORTED_XPATH})
    xpath_marker = find_facts(by_xpath)
    require(
        xpath_marker.get("automationId") == MARKER_ID,
        f"{side} did not resolve the supported XPath {SUPPORTED_XPATH!r}: {by_xpath.body}",
    )
    recorder.record(
        "tool:ui_find_element/xpath",
        f"the supported XPath {SUPPORTED_XPATH!r} resolved {MARKER_ID}",
        {"selector": {"xpath": SUPPORTED_XPATH}, **xpath_marker},
        [by_xpath],
    )

    grid_fields, grid_calls = await observe_selected_grids(wire) if framework == "wpf" else ({}, [])

    queried = await call(
        wire, "ui_query", {"fields": ["text", "enabled", "visible"], "automation_id": MARKER_ID}
    )
    query = query_facts(queried)
    require(query.get("texts") == [MARKERS["main"]], f"{side} projected {query.get('texts')}")
    recorder.record(
        "tool:ui_query",
        f"projected text/enabled/visible of {MARKER_ID} as {MARKERS['main']!r}",
        query,
        [queried],
    )
    recorder.record(
        "tool:ui_query/fields",
        "fields limited the projection to the requested names" + ("; read selected and empty WPF grids" if grid_calls else ""),
        {
            "requested": ["text", "enabled", "visible"],
            **query,
            **grid_fields,
        },
        [queried, *grid_calls],
    )
    recorder.record(
        "tool:ui_query/automation_id",
        "an AutomationId selector chose the projected element",
        {"selector": {"automation_id": MARKER_ID}, **query},
        [queried],
    )

    query_root = await call(
        wire, "ui_query", {"fields": ["text"], "automation_id": MARKER_ID, "root_id": ROOT_ID}
    )
    rooted = query_facts(query_root)
    require(rooted.get("texts") == [MARKERS["main"]], f"{side} lost the marker under root_id")
    recorder.record(
        "tool:ui_query/root_id",
        f"root_id={ROOT_ID} bounded the projection to the scoped subtree",
        {"selector": {"root_id": ROOT_ID}, **rooted},
        [query_root],
    )

    query_name = await call(wire, "ui_query", {"fields": ["text"], "name": MARKERS["main"]})
    named_query = query_facts(query_name)
    require(named_query.get("texts") == [MARKERS["main"]], f"{side} lost the marker by name")
    recorder.record(
        "tool:ui_query/name",
        f"the name {MARKERS['main']!r} selected the projected element",
        {"selector": {"name": MARKERS["main"]}, **named_query},
        [query_name],
    )

    query_type = await call(
        wire, "ui_query", {"fields": ["text"], "control_type": MARKER_TYPE, "name": MARKERS["main"]}
    )
    typed = query_facts(query_type)
    require(
        MARKERS["main"] in typed.get("texts", []),
        f"{side} did not project the marker by control type: {typed}",
    )
    recorder.record(
        "tool:ui_query/control_type",
        f"control_type={MARKER_TYPE} projected the marker text",
        {"selector": {"control_type": MARKER_TYPE}, **typed},
        [query_type],
    )

    query_xpath = await call(wire, "ui_query", {"fields": ["text"], "xpath": SUPPORTED_XPATH})
    projected = query_facts(query_xpath)
    require(
        MARKERS["main"] in projected.get("texts", []),
        f"{side} did not project the marker by XPath: {projected}",
    )
    recorder.record(
        "tool:ui_query/xpath",
        f"the supported XPath {SUPPORTED_XPATH!r} projected the marker",
        {"selector": {"xpath": SUPPORTED_XPATH}, **projected},
        [query_xpath],
    )

    query_limit = await call(
        wire, "ui_query", {"fields": ["text"], "control_type": MARKER_TYPE, "max_results": 1}
    )
    limited_query = query_facts(query_limit)
    require(
        limited_query.get("returned") == len(limited_query.get("elements", [])) == 1 and limited_query.get("omitted", 0) >= 0,
        f"{side} ignored max_results=1: {limited_query}",
    )
    wide_limit = await call(wire, "ui_query", {"fields": ["text"], "control_type": MARKER_TYPE, "max_results": 2**31})
    wide_facts = query_facts(wide_limit)
    require(wide_limit.error == WIDE_PAGE_ERROR,
            f"{side}: the released Int32 bridge page limit did not return its conversion error: {wide_facts}")
    recorder.record(
        "tool:ui_query/max_results",
        "max_results=1 bounded the projection and reported what it omitted",
        {"explicit": 1, "omitted": 20, "outOfRange": wide_facts, **limited_query},
        [query_limit, wide_limit],
    )

    waited = await call(wire, "ui_wait_for", {"automation_id": MARKER_ID})
    wait = wait_facts(waited)
    require(
        wait.get("elementFound") is True and wait.get("elementName") == MARKERS["main"],
        f"{side} waited for the wrong element: {wait}",
    )
    recorder.record(
        "tool:ui_wait_for",
        f"waited and wrapped elementFound=true for {MARKERS['main']!r}",
        wait,
        [waited],
    )
    recorder.record(
        "tool:ui_wait_for/automation_id",
        "an AutomationId selector was the wait criterion",
        {"selector": {"automation_id": MARKER_ID}, **wait},
        [waited],
    )

    wait_name = await call(wire, "ui_wait_for", {"name": MARKERS["main"]})
    require(
        wait_facts(wait_name).get("elementName") == MARKERS["main"],
        f"{side} did not wait by name: {wait_name.body}",
    )
    recorder.record(
        "tool:ui_wait_for/name",
        f"the name {MARKERS['main']!r} was the wait criterion",
        {"selector": {"name": MARKERS["main"]}, **wait_facts(wait_name)},
        [wait_name],
    )

    wait_type = await call(wire, "ui_wait_for", {"control_type": MARKER_TYPE})
    require(
        wait_facts(wait_type).get("elementFound") is True,
        f"{side} did not wait by control type: {wait_type.body}",
    )
    recorder.record(
        "tool:ui_wait_for/control_type",
        f"control_type={MARKER_TYPE} narrowed the wait",
        {"selector": {"control_type": MARKER_TYPE}, **wait_facts(wait_type)},
        [wait_type],
    )

    wait_root = await call(wire, "ui_wait_for", {"automation_id": MARKER_ID, "root_id": ROOT_ID})
    require(
        wait_facts(wait_root).get("elementFound") is True,
        f"{side} did not wait under root_id: {wait_root.body}",
    )
    recorder.record(
        "tool:ui_wait_for/root_id",
        f"root_id={ROOT_ID} scoped the wait",
        {"selector": {"root_id": ROOT_ID}, **wait_facts(wait_root)},
        [wait_root],
    )

    wait_xpath = await call(wire, "ui_wait_for", {"xpath": SUPPORTED_XPATH})
    require(
        wait_facts(wait_xpath).get("elementFound") is True,
        f"{side} did not wait by supported XPath: {wait_xpath.body}",
    )
    recorder.record(
        "tool:ui_wait_for/xpath",
        f"the supported XPath {SUPPORTED_XPATH!r} was accepted by the wait",
        {"selector": {"xpath": SUPPORTED_XPATH}, **wait_facts(wait_xpath)},
        [wait_xpath],
    )

    absent = await call(wire, "ui_find_element", {"automation_id": ABSENT_ID})
    absent_facts = find_facts(absent)
    require(
        absent_facts.get("found") is False,
        f"{side} reported the absent element as found: {absent_facts}",
    )
    wait_absent = await call(wire, "ui_wait_for", {"automation_id": ABSENT_ID, "timeout": 0.5})
    wrapped = wait_facts(wait_absent)
    require(
        wrapped.get("wrapped") is True and wrapped.get("elementFound") is False,
        f"{side} did not wrap the documented missing body: {wrapped}",
    )

    switched = await call(wire, "ui_switch_window", {"name": TITLES["main"]})
    main_switch = switch_facts(switched)
    require(main_switch.get("title") == TITLES["main"], f"{side} did not select the main window")
    recorder.record(
        "tool:ui_switch_window",
        f"selected {TITLES['main']!r} by title",
        {"explicit": True, **main_switch},
        [switched],
    )
    recorder.record(
        "tool:ui_switch_window/name",
        "name matched the window title exactly",
        {"selector": {"name": TITLES["main"]}, **main_switch},
        [switched],
    )

    by_window_id = await call(
        wire, "ui_switch_window", {"automation_id": main_state["windows"]["main"]["automationId"]}
    )
    require(
        switch_facts(by_window_id) == main_switch,
        "window AutomationId did not select the same main window",
    )
    unknown = await call(wire, "ui_switch_window", {"automation_id": ABSENT_WINDOW})
    require(unknown.error is not None, f"{side} selected a window that does not exist")
    recorder.record(
        "tool:ui_switch_window/automation_id",
        f"an unknown AutomationId was refused: {unknown.error!r}",
        {"selected": switch_facts(by_window_id), "absent_refused": bool(unknown.error)},
        [by_window_id, unknown],
    )

    modal_state = await oracle.settled("open-modal", required=("main", "modal"))
    modal = modal_state["windows"]["modal"]
    modal_tree = await call(wire, "ui_get_window_tree")
    modal_facts = tree_facts(modal_tree.body)
    nested = TITLES["modal"] not in [root["title"] for root in modal_facts["roots"]]
    into_modal = await call(wire, "ui_switch_window", {"name": TITLES["modal"]})
    by_modal_id = await call(wire, "ui_switch_window", {"automation_id": modal["automationId"]})
    address: dict = {"switches": {}, "markers": {}, "reads": [], "nestedDialogs": {}}
    refusal: dict | None = None
    retained: list = []
    modal_marker: dict = {}
    modal_marker_call: Call | None = None
    scoped_reads: list[Call] = []
    selected_reads: dict = {}

    async def observe_selected(role):
        query = await call(wire, "ui_query", {"automation_id": MARKER_ID, "fields": ["text"]})
        wait = await call(wire, "ui_wait_for", {"automation_id": MARKER_ID})
        texts = query_facts(query).get("texts")
        waited = wait_facts(wait)
        name = waited.get("elementName")
        require(texts == [MARKERS[role]] and waited.get("elementFound") is True and name == MARKERS[role],
                f"{side}: selected {role} returned texts={texts!r}, wait={name!r}")
        scoped_reads.extend((query, wait))
        selected_reads[role] = {"query": texts[0], "wait": name}

    popup_marker_call: Call | None = None
    back: Call | None = None
    back_marker_call: Call | None = None
    if nested:
        retained = [
            refusal_pair(side, into_modal, {"name": TITLES["modal"]}),
            refusal_pair(side, by_modal_id, {"automation_id": modal["automationId"]}),
        ]
        address["nestedDialogs"] = nested_dialogs(
            modal_tree.body, {"modal": modal}, ("modal",)
        )
        address["roots"] = [root["title"] for root in modal_facts["roots"]]
        require(
            modal_facts["count"] == 1 and address["roots"] == [TITLES["main"]],
            f"{side} enumerated {address['roots']} instead of the single main root",
        )
    else:
        require(
            switch_facts(into_modal).get("title") == TITLES["modal"],
            f"{side} did not enter the modal: {into_modal.body}",
        )
        require(
            switch_facts(by_modal_id) == switch_facts(into_modal),
            f"{side}: the modal AutomationId selected a different window",
        )
        modal_marker_call = await call(wire, "ui_find_element", {"automation_id": MARKER_ID})
        modal_marker = find_facts(modal_marker_call)
        require(
            modal_marker.get("name") == MARKERS["modal"],
            f"{side} read {modal_marker.get('name')!r} instead of {MARKERS['modal']!r}",
        )
        await observe_selected("modal")
        address["switches"]["modal"] = TITLES["modal"]
        address["markers"]["modal"] = modal_marker.get("name")
        address["reads"].append({"window": TITLES["modal"], "name": modal_marker.get("name")})

    popup_state = await oracle.settled("post-enter", next_request=wire.next_id)
    validate_scoped_post(popup_state)
    key = popup_state["input"]
    popup = popup_state["windows"]["popup"]
    three_tree = await call(wire, "ui_get_window_tree")
    three = tree_facts(three_tree.body)
    into_popup = await call(wire, "ui_switch_window", {"name": TITLES["popup"]})
    by_popup_id = await call(wire, "ui_switch_window", {"automation_id": popup["automationId"]})
    popup_marker: dict = {}
    if nested:
        retained.append(refusal_pair(side, into_popup, {"name": TITLES["popup"]}))
        retained.append(refusal_pair(side, by_popup_id, {"automation_id": popup["automationId"]}))
        address["nestedDialogs"].update(
            nested_dialogs(three_tree.body, {"modal": modal, "popup": popup}, ("modal", "popup"))
        )
        address["roots"] = [root["title"] for root in three["roots"]]
        require(
            three["count"] == 1 and address["roots"] == [TITLES["main"]],
            f"{side} enumerated {address['roots']} instead of the single main root",
        )
        address["escalation"] = [facts["count"], modal_facts["count"], three["count"]]
        address["switches"] = {"main": TITLES["main"]}
        address["markers"] = {}
        address["popup"] = {"selected": None, "marker": None, "nested": True}
        refusal = retained_record(three_tree, address["nestedDialogs"], popup_state, retained)
    else:
        require(
            sorted(root["title"] for root in three["roots"])
            == sorted([TITLES["main"], TITLES["modal"], TITLES["popup"]]),
            f"{side} did not enumerate three owned roots: {three['roots']}",
        )
        require(
            three["count"] == 3,
            f"{side} enumerated {three['count']} roots; the same-image decoy leaked in",
        )
        require(
            switch_facts(into_popup).get("title") == TITLES["popup"],
            f"{side} did not enter the popup: {into_popup.body}",
        )
        require(
            switch_facts(by_popup_id) == switch_facts(into_popup),
            f"{side}: the popup AutomationId selected a different window",
        )
        popup_marker_call = await call(wire, "ui_find_element", {"automation_id": MARKER_ID})
        popup_marker = find_facts(popup_marker_call)
        require(
            popup_marker.get("name") == MARKERS["popup"],
            f"{side} read {popup_marker.get('name')!r} instead of {MARKERS['popup']!r}",
        )

        await observe_selected("popup")

        back = await call(wire, "ui_switch_window", {"name": TITLES["main"]})
        require(switch_facts(back).get("title") == TITLES["main"], f"{side} did not return to main")
        back_marker_call = await call(wire, "ui_find_element", {"automation_id": MARKER_ID})
        back_marker = find_facts(back_marker_call)
        require(
            back_marker.get("name") == MARKERS["main"],
            f"{side} read {back_marker.get('name')!r} after returning to main",
        )
        address["escalation"] = [facts["count"], modal_facts["count"], three["count"]]
        address["roots"] = sorted(root["title"] for root in three["roots"])
        address["switches"].update({"main": TITLES["main"], "popup": TITLES["popup"]})
        address["markers"].update(
            {"main": back_marker.get("name"), "popup": popup_marker.get("name")}
        )
        address["reads"].extend(
            [
                {"window": TITLES["popup"], "name": popup_marker.get("name")},
                {"window": TITLES["main"], "name": back_marker.get("name")},
            ]
        )
        address["popup"] = {
            "selected": TITLES["popup"],
            "marker": popup_marker.get("name"),
            "nested": False,
        }

    calls = [
        modal_tree,
        into_modal,
        by_modal_id,
        *(item for item in (modal_marker_call,) if item is not None),
        three_tree,
        into_popup,
        by_popup_id,
        *(item for item in (popup_marker_call, back, back_marker_call) if item is not None),
        *scoped_reads,
    ]
    live = {
        "count": len(popup_state["windows"]),
        "distinctWindows": len({w["hwnd"] for w in popup_state["windows"].values()})
        == len(ROLES),
        "titles": sorted(w["title"] for w in popup_state["windows"].values()),
        "markers": sorted(w["marker"] for w in popup_state["windows"].values()),
    }
    recorder.record(
        "AC-028-1",
        NESTED_REASON
        if nested
        else f"Selected modal, popup and main; read each window's own {MARKER_ID}.",
        {
            "liveWindows": live,
            "roots": address["roots"],
            "markers": address["markers"],
            "reads": address["reads"],
            "selectedReads": selected_reads,
            "switches": address["switches"],
            "escalation": address["escalation"],
            "nestedDialogs": {
                role: dialog["automationId"]
                for role, dialog in address["nestedDialogs"].items()
            },
            "refusal": refusal,
        },
        calls,
    )

    reselect: Call | None = None
    stale_facts: dict = {}
    reopened_state = popup_state
    if not nested:
        reselect = await call(wire, "ui_switch_window", {"name": TITLES["popup"]})
        require(
            switch_facts(reselect).get("title") == TITLES["popup"],
            f"{side} could not reselect the popup",
        )
    oracle.send("close-child")
    closed_state = await wait_for_phase(oracle, "modal", required=("main", "modal"), next_request=wire.next_id)
    require(
        closed_state["closed"].get("popup") == popup["hwnd"],
        f"{side}: the fixture did not report the popup closure: {closed_state['closed']}",
    )
    stale = await call(wire, "ui_find_element", {"automation_id": MARKER_ID})
    if not nested:
        stale_facts = find_facts(stale)
        require(
            stale_facts.get("refused") is True or stale_facts.get("name") != MARKERS["popup"],
            f"{side} still read the closed popup's marker: {stale_facts}",
        )
        stale_record = {
            "observed": True,
            "refused": stale_facts.get("refused") is True,
            "found": stale_facts.get("found"),
            "readName": stale_facts.get("name"),
        }
    else:
        stale_record = {"observed": False, "reason": NESTED_REASON}

    reopened_state = await oracle.settled("open-popup", next_request=wire.next_id)
    require(
        closed_state["closed"]["popup"] == popup["hwnd"],
        "reopen was not preceded by a witnessed close",
    )
    fresh: Call | None = None
    fresh_lookup: Call | None = None
    fresh_marker: dict = {}
    if not nested:
        fresh = await call(wire, "ui_switch_window", {"name": TITLES["popup"]})
        require(
            switch_facts(fresh).get("title") == TITLES["popup"],
            f"{side} did not select the reopened popup: {fresh.body}",
        )
        fresh_lookup = await call(wire, "ui_find_element", {"automation_id": MARKER_ID})
        fresh_marker = find_facts(fresh_lookup)
        require(
            fresh_marker.get("name") == MARKERS["popup"],
            f"{side} read {fresh_marker.get('name')!r} from the reopened popup",
        )
        reopened_record = {
            "observed": True,
            "switch": TITLES["popup"],
            "marker": fresh_marker.get("name"),
        }
    else:
        reopened_record = {"observed": False, "reason": NESTED_REASON}

    empty_find = await call(wire, "ui_find_element", {})
    require(empty_find.error is not None, f"{side} accepted a find without a criterion")
    empty_switch = await call(wire, "ui_switch_window", {})
    require(empty_switch.error is not None, f"{side} accepted a switch without a criterion")
    bad_field = await call(wire, "ui_query", {"fields": ["bogusDiscoveryField"]})
    require(
        bad_field.error is not None or query_facts(bad_field).get("status") == "FAIL",
        f"{side} accepted an unknown UI field: {bad_field.body}",
    )
    bad_xpath = await call(wire, "ui_find_element", {"xpath": "//["})
    require(bad_xpath.error is not None, f"{side} accepted an invalid XPath")

    wait_invalid = await call(wire, "ui_wait_for", {"xpath": "//[", "timeout": 0.1})
    clamped = WAIT_BOUND.search(wait_invalid.error or "")
    require(
        clamped is not None and float(clamped.group(1)) == 0.5,
        f"unexpected wait deadline: {wait_invalid.envelope}",
    )
    bound = float(clamped.group(1))
    recorder.record(
        "tool:ui_wait_for/timeout",
        "Verified the default success, a missing-element result and the 0.5s minimum timeout",
        {"default": wait, "miss": wrapped, "minimum_timeout": bound},
        [waited, wait_absent, wait_invalid],
    )

    decoy = DecoyOracle(decoy_dir)
    before_sample = await decoy.bracket()
    before = before_sample[1]
    witness_log(decoy_dir, "before-foreign-refusal", before, next_request=wire.next_id)
    foreign = await call(
        wire, "ui_switch_window", {"name": before["title"], "automation_id": before["automationId"]}
    )
    require(foreign.error is not None, "another process's window was selected")
    after_sample = await decoy.bracket()
    after = require_fresh_pair(before_sample, after_sample, reopened_state)
    witness_log(decoy_dir, "after-foreign-refusal", after, next_request=wire.next_id)
    require(
        before["handle"] not in {w["hwnd"] for w in reopened_state["windows"].values()},
        "foreign HWND entered the owned set",
    )
    require(
        stale_facts.get("refused") is True or stale_facts.get("found") is False or nested,
        f"the closed selection resolved to a different live window: {stale_facts}",
    )
    recorder.record(
        "AC-028-2",
        "Foreign window refused without changing its event counters or marker. "
        + (NESTED_REASON if nested else "Scoped Enter opened the popup; stale lookup failed and reselection found the replacement."),
        {
            "absent_element": absent_facts,
            "absent_wait": wrapped,
            "empty_find_rejected": bool(empty_find.error),
            "empty_switch_rejected": bool(empty_switch.error),
            "bad_field": query_facts(bad_field),
            "invalid_xpath_rejected": bool(bad_xpath.error),
            "lower_timeout_clamped": {"requested": 0.1, "clamped": bound},
            "popup": address["popup"],
            "stale": stale_record,
            "reopened": reopened_record,
            "refusal": refusal,
            "key": key["key"],
            "key_recipient_was_modal": key["recipientHandle"] == modal["hwnd"],
            "capture": key["capture"],
            "decoy_marker": after["marker"],
            "decoy_event_deltas": {n: after["events"][n] - v for n, v in before["events"].items()},
        },
        [
            absent,
            wait_absent,
            empty_find,
            empty_switch,
            bad_field,
            bad_xpath,
            wait_invalid,
            *(item for item in (reselect, stale, fresh, fresh_lookup) if item is not None),
            three_tree,
            foreign,
        ],
    )

    return recorder


async def wait_for_phase(
    oracle: Oracle, phase: str, *, seconds: float = 40, required: tuple[str, ...] = ROLES, next_request: int | None = None
) -> FixtureState:
    async def poll() -> FixtureState:
        while True:
            raw = read_observation(oracle.directory)
            if isinstance(raw, dict):
                try:
                    current = state(raw, required=required)
                except ObservationError:
                    current = None
                if current is not None and current["phase"] == phase:
                    witness_log(oracle.directory, phase, raw, next_request=next_request)
                    return current
            await asyncio.sleep(0.08)

    return await asyncio.wait_for(poll(), timeout=seconds)


if __name__ == "__main__":
    from . import native_window_discovery_runner

    native_window_discovery_runner.main()
