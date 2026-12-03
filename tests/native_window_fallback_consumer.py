"""Record what an alternate UI backend really answers for the five released discovery tools.

:func:`fallback_journey` drives one peer that resolved **no external bridge** over the
same owned fixture script and the same ``observation.json`` channel as
:func:`tests.native_window_discovery_consumer.journey`. It launches the fixture through
``start_debug`` and leaves it alive: the caller owns the peer, the fixture and the decoy.

Every shape asserted or extracted here is taken from the pinned release
``0532ba3b77daf7b1604d86d54c91b7a05a0d7e50`` (v0.23.17), not from this checkout:

* ``src/netcoredbg_mcp/ui/pywinauto_backend.py`` — ``query_ui`` answers ``UNSUPPORTED``
  without reading the selector, ``switch_window`` answers
  ``{switched: False, unsupported: True, reason}``, ``find_element`` raises
  ``NotImplementedError`` for a non-empty ``xpath``, and ``_find_element_scoped``
  returns the root element itself when only ``root_id`` is given.
* ``src/netcoredbg_mcp/tools/ui.py`` — ``ui_query`` rewrites ``UNSUPPORTED`` into
  ``status="BLOCKED"`` with ``elements=[]``; ``ui_switch_window`` rewrites
  ``unsupported`` into a tool error; ``ui_wait_for`` clamps ``timeout`` into
  ``0.5..30`` and reports the clamped value in its timeout message.
* ``src/netcoredbg_mcp/ui/automation.py`` and ``ui/serialization.py`` — the tree is one
  ``Application.top_window()`` serialized as ``{automationId, controlType, name, ...}``;
  there is no ``windows``, ``count`` or ``primary`` wrapper.

The journey therefore asserts the released semantics against whichever peer ``side``
names, so one function serves as both the released-fallback reference and the
bridge-less native candidate of one differential cell. Where the two backends must
disagree, :func:`compare` reports the observed difference beside the documented reason
in :data:`PRIMARY_ALTERNATE_DIFFERENCES` instead of demanding equality.

No peer is accepted as an external or unverified GUI target: once the fixture publishes
its own pid, the journey requires ``get_debug_state`` to name that same pid as the
debuggee, and requires the foreign decoy's marker, counters and windows to stay as they
were.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .native_window_discovery_consumer import (
    ABSENT_ID,
    ABSENT_WINDOW,
    MARKER_ID,
    MARKER_TYPE,
    MARKERS,
    ROOT_ID,
    SUPPORTED_XPATH,
    TITLES,
    Call,
    DecoyOracle,
    ObservationError,
    Oracle,
    Recorder,
    call,
    decoy_observation,
    depth,
    named,
    require,
    require_fresh_pair,
    wait_for_phase,
    witness_log,
)

SIDES = ("reference", "candidate")
ROLES = ("main", "modal", "popup")

#: The fixture's own window AutomationIds, from ``DiscoveryContract.WindowAutomationId``.
WINDOW_AUTOMATION_ID = {
    "main": "DiscoveryMainWindow",
    "modal": "DiscoveryModalWindow",
    "popup": "DiscoveryPopupWindow",
}
DECOY_MARKER = "Decoy marker"

ROLE_OF_TITLE = {title: role for role, title in TITLES.items()}

BLOCKED_REASON = "FlaUI bridge required for focused UI evidence"
GRID_REASON = "FlaUI bridge required for DataGrid evidence"
FIND_XPATH_REASON = "XPath search requires FlaUI backend"
FIND_MISSING_REASON = "Element not found with criteria"
SWITCH_REASON = "switch_window requires the FlaUI bridge backend"
SWITCH_ARGS_REASON = "requires at least one of"
WAIT_CRITERION_REASON = "At least one search criterion must be provided."
TIMEOUT_REASON = "Element not found within"
#: The literal the released wait writes between its bound and the last error text.
LAST_ERROR_DELIMITER = "Last error: "

#: Rows the differential cell consumes; both peers must produce all of them.
REQUIRED_KEYS = (
    "AC-028-1",
    "AC-028-2",
    "tool:ui_find_element",
    "tool:ui_get_window_tree",
    "tool:ui_query",
    "tool:ui_switch_window",
    "tool:ui_wait_for",
)

#: Facts recorded for the judge but not required to be equal across backends: the
#: payload shape must match, while a backend's own wording and self-description must not
#: force the bridge-less native peer to present itself as pywinauto.
INFORMATIONAL_FACTS = ("detail",)

#: Where a release-bridge peer and an alternate backend must disagree, and why.
PRIMARY_ALTERNATE_DIFFERENCES = (
    {
        "aspect": "ui_get_window_tree envelope",
        "primary": "{windows, count, primary}",
        "alternate": "one serialized top_window() with automationId/name/children",
        "reason": "the alternate release calls self._app.top_window() and serializes one window",
        "source": "src/netcoredbg_mcp/ui/automation.py:636-676; ui/serialization.py:52-66",
    },
    {
        "aspect": "ui_get_window_tree owned roots",
        "primary": "every top-level window of the process",
        "alternate": "one window; sibling dialogs are not enumerated",
        "reason": "the alternate backend keeps no multi-window registry",
        "source": "src/netcoredbg_mcp/ui/pywinauto_backend.py:851-854",
    },
    {
        "aspect": "ui_find_element success body",
        "primary": "{found: true, automationId, name, controlType}",
        "alternate": "{automationId, controlType, name, className, rectangle, ...}",
        "reason": "the alternate backend returns ElementInfo.to_dict() unchanged",
        "source": "src/netcoredbg_mcp/ui/pywinauto_backend.py:153-173; ui/serialization.py:22-47",
    },
    {
        "aspect": "ui_find_element missing body",
        "primary": "{found: false, topLevelWindowCount, searchRootAutomationId}",
        "alternate": "tool error: Element not found with criteria ...",
        "reason": "ElementNotFoundError becomes build_error_response",
        "source": "src/netcoredbg_mcp/ui/automation.py:678-745; tools/ui.py:836-874",
    },
    {
        "aspect": "ui_find_element xpath",
        "primary": "supported by the bridge",
        "alternate": "tool error: XPath search requires FlaUI backend",
        "reason": "PywinautoBackend.find_element raises NotImplementedError for xpath",
        "source": "src/netcoredbg_mcp/ui/pywinauto_backend.py:164-169",
    },
    {
        "aspect": "ui_wait_for xpath",
        "primary": "supported by the bridge",
        "alternate": "timeout error whose last error names the FlaUI requirement",
        "reason": "the wait loop swallows the refusal and reports it on the deadline",
        "source": "src/netcoredbg_mcp/tools/ui.py:3434-3512",
    },
    {
        "aspect": "ui_query valid fields",
        "primary": "{status: PASS, fields, elements}",
        "alternate": "{status: BLOCKED, unsupported: true, elements: []}",
        "reason": "query_ui answers UNSUPPORTED and the tool layer rewrites it to BLOCKED",
        "source": "src/netcoredbg_mcp/ui/pywinauto_backend.py:751-768; ui/snapshots.py:42-103",
    },
    {
        "aspect": "ui_query DataGrid selection",
        "primary": "grid_selected_rows evidence",
        "alternate": "BLOCKED carrying the DataGrid reason",
        "reason": "grid_selected_rows answers UNSUPPORTED on this backend",
        "source": "src/netcoredbg_mcp/ui/snapshots.py:208-282; ui/pywinauto_backend.py:640-647",
    },
    {
        "aspect": "ui_switch_window",
        "primary": "{switched: true, title, automationId}",
        "alternate": "tool error: switch_window requires the FlaUI bridge backend",
        "reason": "the alternate backend cannot retarget; the tool layer turns it into an error",
        "source": "src/netcoredbg_mcp/ui/pywinauto_backend.py:856-882; tools/ui.py:776-834",
    },
)


# ── response facts for the alternate payloads ────────────────────────────────────


def visible_bounds(body: dict) -> dict:
    rect = body.get("rectangle")
    if not isinstance(rect, dict) or set(rect) != {"left", "top", "right", "bottom"}:
        raise ObservationError(f"missing fixture rectangle: {rect!r}")
    require(
        all(type(value) is int for value in rect.values())
        and rect["left"] < rect["right"] and rect["top"] < rect["bottom"],
        f"invalid visible fixture rectangle: {rect!r}",
    )
    return rect


def single_tree_facts(call_: Call) -> dict:
    """Extract the one-window tree the alternate backend answers, or its refusal."""
    has_wrapper = False
    if call_.error is not None:
        return {"single": False, "refused": True, "detail": {"reason": call_.error}}
    body = call_.body
    for wrapper in ("windows", "count", "primary"):
        has_wrapper = has_wrapper or wrapper in body
    require(
        not has_wrapper,
        f"a multi-window wrapper is still present in {sorted(body)}; the alternate "
        f"backend must answer one serialized top window",
    )
    name = body.get("name")
    if not isinstance(name, str) or name not in ROLE_OF_TITLE:
        raise ObservationError(f"unexpected single-tree root name {name!r}")
    role = ROLE_OF_TITLE[name]
    require(
        body.get("automationId") == WINDOW_AUTOMATION_ID[role],
        f"the tree root is not the fixture's {role} window: {body.get('automationId')!r}",
    )
    return {
        "single": True,
        "rootName": name,
        "rootAutomationId": body.get("automationId"),
        "rootControlType": body.get("controlType"),
        "rectangle": visible_bounds(body),
        "markers": named(body, MARKER_ID)[:4],
        "depth": depth(body),
    }


def find_facts(call_: Call) -> dict:
    """An alternate find answers element fields; a miss is a tool error, not ``found:false``."""
    if call_.error is not None:
        return {"found": False, "refused": True, "detail": {"reason": call_.error}}
    body = call_.body
    automation_id = body.get("automationId")
    require(
        isinstance(automation_id, str) and bool(automation_id.strip()),
        f"an alternate find returned no element: {sorted(body)}",
    )
    return {
        "found": True,
        "automationId": automation_id,
        "name": body.get("name"),
        "controlType": body.get("controlType"),
        "hasFoundFlag": "found" in body,
        "rectangle": visible_bounds(body),
        "isEnabled": body["isEnabled"],
        "isVisible": body["isVisible"],
        "hasKeyboardFocus": body["hasKeyboardFocus"],
        "childCount": body["childCount"],
        "children": body["children"],
    }


def switch_facts(call_: Call) -> dict:
    if call_.error is not None:
        return {"switched": False, "refused": True, "detail": {"reason": call_.error}}
    body = call_.body
    require(
        body.get("switched") is True,
        f"the alternate backend claimed a retarget it cannot perform: {sorted(body)}",
    )
    return {"switched": True, "title": body.get("title"), "automationId": body.get("automationId")}


def query_facts(call_: Call) -> dict:
    """The public query payload: BLOCKED carries no elements, FAIL carries no projection."""
    if call_.error is not None:
        return {"refused": True, "detail": {"reason": call_.error}}
    body = call_.body
    status = body.get("status")
    require(status in ("PASS", "FAIL", "BLOCKED"), f"unexpected query status {status!r}")
    if status == "FAIL":
        invalid = body.get("invalid_fields")
        require(
            isinstance(invalid, list) and bool(invalid),
            f"a FAIL query named no invalid field: {sorted(body)}",
        )
        return {
            "status": status,
            "unsupported": body.get("unsupported"),
            "elementCount": None,
            "reportedFields": body.get("fields"),
            "detail": {
                "reason": body.get("reason"),
                "backend": body.get("backend"),
                "invalid_fields": invalid,
            },
        }
    elements = body.get("elements")
    if not isinstance(elements, list):
        raise ObservationError(f"the query body carries no elements array: {sorted(body)}")
    return {
        "status": status,
        "unsupported": body.get("unsupported"),
        "elementCount": len(elements),
        "reportedFields": body.get("fields"),
        "detail": {
            "reason": body.get("reason"),
            "backend": body.get("backend"),
            "invalid_fields": body.get("invalid_fields"),
        },
    }


def wait_facts(call_: Call) -> dict:
    if call_.error is not None:
        return {"wrapped": False, "detail": {"reason": call_.error}}
    body = call_.body
    require(body.get("found") is True, f"the wait did not wrap a result: {sorted(body)}")
    element = body.get("element")
    if not isinstance(element, dict):
        raise ObservationError(f"the wait wrapped no element body: {sorted(body)}")
    elapsed = body.get("elapsed")
    require(
        isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and elapsed >= 0,
        f"the wait reported no bounded elapsed time: {elapsed!r}",
    )
    return {
        "wrapped": True,
        "elementAutomationId": element.get("automationId"),
        "elementName": element.get("name"),
        "elapsed": elapsed,
    }


def clamped(timeout: float) -> float:
    """The released public clamp: ``max(0.5, min(timeout, 30.0))``."""
    return max(0.5, min(timeout, 30.0))


def require_timeout(reason: str | None, requested: float) -> str:
    """Require the *clamped* bound in a timeout message; return its ``Last error:`` text.

    The released wait catches ``ElementNotFoundError`` in its first ``except`` branch and
    leaves ``last_error`` untouched, so a plain miss reports an empty last error, while a
    backend refusal (``NotImplementedError`` for XPath) lands in ``last_error``.

    The message is ``Element not found within {clamped}s. Last error: {last_error}``, so
    the delimiter is part of the released shape. A message that omits it — or puts other
    text after the bound — is not this wait's timeout and must not be read as an empty
    last error: that would let any unrelated error pass as the expected one.
    """
    require(
        isinstance(reason, str) and bool(reason.strip()),
        f"a {requested}s wait reported no error: {reason!r}",
    )
    text = reason if isinstance(reason, str) else ""
    bound = clamped(requested)
    marker = f"{TIMEOUT_REASON} {bound}s. "
    require(
        marker in text,
        f"a {requested}s wait did not report the {bound}s clamp: {reason!r}",
    )
    tail = text.partition(marker)[2]
    require(
        tail.startswith(LAST_ERROR_DELIMITER),
        f"a {requested}s wait timeout carried no {LAST_ERROR_DELIMITER!r} delimiter: {reason!r}",
    )
    return tail[len(LAST_ERROR_DELIMITER) :].strip()


# ── cross-backend comparison ─────────────────────────────────────────────────────


def _contract(facts: dict) -> dict:
    return {key: value for key, value in facts.items() if key not in INFORMATIONAL_FACTS}


def compare(reference: Recorder, alternate: Recorder, *, require_equal: bool = True) -> dict:
    """Pair two recorders of one framework and report, per key, what matched.

    ``require_equal`` is the fallback differential: two peers of the *same* alternate
    backend owe the same answer, so a difference is a failure. Pass ``False`` for a
    primary-versus-alternate report, where :data:`PRIMARY_ALTERNATE_DIFFERENCES` is the
    expected outcome and the difference itself is the finding.
    """
    require(
        reference.framework == alternate.framework,
        f"{reference.framework} != {alternate.framework}",
    )
    require(
        {reference.side, alternate.side} == set(SIDES),
        f"cannot pair {reference.side} with {alternate.side}",
    )
    if reference.side == "reference":
        left, right = reference, alternate
    else:
        left, right = alternate, reference
    for key in REQUIRED_KEYS:
        require(key in left.rows, f"the reference never observed {key}")
        require(key in right.rows, f"the candidate never observed {key}")

    report: dict[str, Any] = {
        "framework": reference.framework,
        "equal": [],
        "differences": [],
        "unmatched": {"reference": [], "alternate": []},
        "documented": list(PRIMARY_ALTERNATE_DIFFERENCES),
    }
    for key in sorted(set(left.rows) & set(right.rows)):
        expected, actual = _contract(left.rows[key]["facts"]), _contract(right.rows[key]["facts"])
        if expected == actual:
            report["equal"].append(key)
            continue
        report["differences"].append(
            {
                "key": key,
                "reference": expected,
                "alternate": actual,
                "referenceDetail": left.rows[key]["facts"].get("detail"),
                "alternateDetail": right.rows[key]["facts"].get("detail"),
            }
        )
    report["unmatched"]["reference"] = sorted(set(left.rows) - set(right.rows))
    report["unmatched"]["alternate"] = sorted(set(right.rows) - set(left.rows))
    if require_equal and report["differences"]:
        first = report["differences"][0]
        raise ObservationError(
            f"{reference.framework} {first['key']}: reference {first['reference']} "
            f"!= alternate {first['alternate']}"
        )
    return report


# ── one framework on one bridge-less peer ────────────────────────────────────────


async def fallback_journey(
    wire: Any, fixture_dll: Path, oracle_dir: Path, decoy_dir: Path, framework: str, side: str
) -> Recorder:
    """Drive the owned fixture on a peer that resolved no external bridge.

    The fixture is started through ``start_debug`` and left alive; the caller stops the
    peer. The returned :class:`Recorder` carries the real paired :class:`Call` objects and
    the facts derived from them for both acceptance cases and each of the five tools.
    """
    oracle = Oracle(oracle_dir)
    recorder = Recorder(framework, side, cell="fallback")
    require(oracle_dir != decoy_dir, "the oracle and the decoy must be different directories")
    witness = await decoy_observation(decoy_dir)
    require(witness["marker"]["text"] == DECOY_MARKER, "the decoy reads an unexpected marker")
    decoy_identity = (witness["pid"], witness["handle"], witness["seq"], dict(witness["events"]))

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
    started = launch.body
    require(started.get("success") is True, f"{side} did not start the fixture: {sorted(started)}")

    main_state = await wait_for_phase(oracle, "main", required=("main",))
    require(main_state["pid"] != witness["pid"], f"{side} bound a process that is also the decoy")
    require(
        main_state["windows"]["main"]["hwnd"] != witness["handle"],
        f"{side} bound the decoy's window",
    )

    bound = await call(wire, "get_debug_state")
    require(bound.error is None, f"{side} could not report its debuggee: {bound.error}")
    debuggee = bound.body.get("debuggeePid")
    require(
        debuggee == main_state["pid"],
        f"{side} is not bound to the fixture it started: debuggeePid {debuggee!r} "
        f"!= fixture pid {main_state['pid']}",
    )
    require(debuggee != witness["pid"], f"{side} reports the foreign decoy as its debuggee")

    tree = await call(wire, "ui_get_window_tree")
    first = single_tree_facts(tree)
    require(
        first.get("single") is True, f"{side} refused the initial fallback tree: {tree.envelope}"
    )
    role = ROLE_OF_TITLE[first["rootName"]]
    require(
        first["markers"]
        == [{"automationId": MARKER_ID, "name": MARKERS[role], "controlType": MARKER_TYPE}],
        f"{side} read {first['markers']} in the {role} window",
    )
    recorder.record(
        "tool:ui_get_window_tree",
        f"enumerated one {first['rootName']!r} root at depth {first['depth']} carrying "
        f"{MARKERS[role]!r}, with no windows/count/primary wrapper",
        {"explicit": False, "liveWindows": sorted(main_state["windows"]), **first},
        [tree],
    )

    bounded_call = await call(wire, "ui_get_window_tree", {"max_depth": 1, "max_children": 2})
    bounded = single_tree_facts(bounded_call)
    require(bounded["depth"] <= 2, f"{side} ignored max_depth=1: depth {bounded['depth']}")
    require(bounded["rootName"] == first["rootName"], "max_depth=1 dropped the root window")
    require(
        MARKER_ID not in [item["automationId"] for item in bounded["markers"]],
        f"{side} kept {MARKER_ID} past max_depth=1: {bounded['markers']}",
    )
    recorder.record(
        "tool:ui_get_window_tree/max_depth",
        f"max_depth=1 returned the same root at depth {bounded['depth']} and cut {MARKER_ID}",
        {
            "explicit": 1,
            "measured": bounded["depth"],
            "rootName": bounded["rootName"],
            "markers": bounded["markers"],
        },
        [bounded_call],
    )
    recorder.record(
        "tool:ui_get_window_tree/max_children",
        "max_children=2 kept the root and bounded its children",
        {"explicit": 2, "rootName": bounded["rootName"], "markers": bounded["markers"]},
        [bounded_call],
    )

    found = await call(wire, "ui_find_element", {"automation_id": MARKER_ID})
    marker = find_facts(found)
    require(
        marker.get("automationId") == MARKER_ID and marker.get("name") == MARKERS[role],
        f"{side} resolved {marker} instead of the {role} marker",
    )
    recorder.record(
        "tool:ui_find_element",
        f"found {MARKER_ID} as {marker['name']!r} of type {marker['controlType']} "
        f"as element fields rather than a found flag",
        marker,
        [found],
    )
    recorder.record(
        "tool:ui_find_element/automation_id",
        "an AutomationId selector alone resolved one element",
        {"selector": {"automation_id": MARKER_ID}, **marker},
        [found],
    )

    root_only = await call(wire, "ui_find_element", {"root_id": ROOT_ID})
    root_marker = find_facts(root_only)
    require(
        root_marker.get("automationId") == ROOT_ID,
        f"{side} did not return the scoped root itself for a root-only selector: {root_marker}",
    )

    scoped = await call(wire, "ui_find_element", {"automation_id": MARKER_ID, "root_id": ROOT_ID})
    require(find_facts(scoped) == marker, f"{side} broke a root_id scoped lookup")
    recorder.record(
        "tool:ui_find_element/root_id",
        f"root_id={ROOT_ID} alone resolved the root element {ROOT_ID}, and with an "
        f"AutomationId it scoped the marker lookup",
        {"selector": {"root_id": ROOT_ID}, "root_only": root_marker, "with_automation_id": marker},
        [root_only, scoped],
    )

    by_name = await call(wire, "ui_find_element", {"name": MARKERS[role]})
    require(find_facts(by_name) == marker, f"{side} resolved a different element by name")
    recorder.record(
        "tool:ui_find_element/name",
        f"the accessible name {MARKERS[role]!r} resolved the marker",
        {"selector": {"name": MARKERS[role]}, **marker},
        [by_name],
    )

    by_type = await call(
        wire, "ui_find_element", {"control_type": MARKER_TYPE, "name": MARKERS[role]}
    )
    require(find_facts(by_type) == marker, f"{side} resolved a different element by control type")
    recorder.record(
        "tool:ui_find_element/control_type",
        f"control_type={MARKER_TYPE} with the marker name resolved the same element",
        {"selector": {"control_type": MARKER_TYPE}, **marker},
        [by_type],
    )

    by_xpath = await call(wire, "ui_find_element", {"xpath": SUPPORTED_XPATH})
    xpath = find_facts(by_xpath)
    require(
        xpath.get("refused") is True and FIND_XPATH_REASON in (xpath["detail"]["reason"] or ""),
        f"{side} did not refuse XPath with the released reason: {xpath}",
    )
    recorder.record(
        "tool:ui_find_element/xpath",
        f"the XPath {SUPPORTED_XPATH!r} was refused with {FIND_XPATH_REASON!r}",
        {"selector": {"xpath": SUPPORTED_XPATH}, **xpath},
        [by_xpath],
    )

    queried = await call(
        wire, "ui_query", {"fields": ["text", "enabled", "visible"], "automation_id": MARKER_ID}
    )
    query = query_facts(queried)
    require(
        query.get("status") == "BLOCKED"
        and query.get("unsupported") is True
        and query.get("elementCount") == 0,
        f"{side} did not answer the focused query as BLOCKED without elements: {query}",
    )
    require(
        BLOCKED_REASON in (query["detail"]["reason"] or ""),
        f"{side} blocked the query for an unexpected reason: {query['detail']}",
    )
    recorder.record(
        "tool:ui_query",
        f"projected text/enabled/visible of {MARKER_ID} as a BLOCKED payload with no elements",
        query,
        [queried],
    )

    grid = await call(wire, "ui_query", {"fields": ["selection"], "control_type": "DataGrid"})
    grid_facts = query_facts(grid)
    require(
        grid_facts.get("status") == "BLOCKED" and grid_facts.get("unsupported") is True,
        f"{side} did not block the DataGrid selection query: {grid_facts}",
    )
    require(
        GRID_REASON in (grid_facts["detail"]["reason"] or ""),
        f"{side} blocked the grid query for an unexpected reason: {grid_facts['detail']}",
    )
    recorder.record(
        "tool:ui_query/fields",
        "fields did not unlock a projection, and fields=[selection] on a DataGrid took the "
        "grid branch and stayed BLOCKED",
        {
            "requested": ["text", "enabled", "visible"],
            **query,
            "grid": {"selector": {"control_type": "DataGrid"}, **grid_facts},
        },
        [queried, grid],
    )
    recorder.record(
        "tool:ui_query/automation_id",
        "an AutomationId selector still yielded the BLOCKED payload",
        {"selector": {"automation_id": MARKER_ID}, **query},
        [queried],
    )

    query_root = await call(
        wire, "ui_query", {"fields": ["text"], "automation_id": MARKER_ID, "root_id": ROOT_ID}
    )
    rooted = query_facts(query_root)
    require(
        rooted.get("status") == "BLOCKED" and rooted.get("elementCount") == 0,
        f"{side} answered a scoped query differently: {rooted}",
    )
    recorder.record(
        "tool:ui_query/root_id",
        f"root_id={ROOT_ID} on the same BLOCKED payload",
        {"selector": {"root_id": ROOT_ID}, **rooted},
        [query_root],
    )

    query_name = await call(wire, "ui_query", {"fields": ["text"], "name": MARKERS[role]})
    named_query = query_facts(query_name)
    require(
        named_query.get("status") == "BLOCKED",
        f"{side} answered a by-name query differently: {named_query}",
    )
    recorder.record(
        "tool:ui_query/name",
        f"the name {MARKERS[role]!r} on the same BLOCKED payload",
        {"selector": {"name": MARKERS[role]}, **named_query},
        [query_name],
    )

    query_type = await call(wire, "ui_query", {"fields": ["text"], "control_type": MARKER_TYPE})
    typed = query_facts(query_type)
    require(
        typed.get("status") == "BLOCKED", f"{side} answered a by-type query differently: {typed}"
    )
    recorder.record(
        "tool:ui_query/control_type",
        f"control_type={MARKER_TYPE} on the same BLOCKED payload",
        {"selector": {"control_type": MARKER_TYPE}, **typed},
        [query_type],
    )

    query_xpath = await call(wire, "ui_query", {"fields": ["text"], "xpath": SUPPORTED_XPATH})
    projected = query_facts(query_xpath)
    require(
        projected.get("status") == "BLOCKED" and projected.get("unsupported") is True,
        f"{side} let XPath change the query payload: {projected}",
    )
    recorder.record(
        "tool:ui_query/xpath",
        f"the XPath {SUPPORTED_XPATH!r} never reached the backend; the payload stayed BLOCKED",
        {"selector": {"xpath": SUPPORTED_XPATH}, **projected},
        [query_xpath],
    )

    query_limit = await call(
        wire, "ui_query", {"fields": ["text"], "control_type": MARKER_TYPE, "max_results": 1}
    )
    limited = query_facts(query_limit)
    require(
        limited.get("status") == "BLOCKED" and limited.get("elementCount") == 0,
        f"{side} ignored max_results on the blocked payload: {limited}",
    )
    limit_calls = [query_limit]
    limit_facts = {"1": limited}
    for requested in (0, 21):
        attempt = await call(wire, "ui_query", {"fields": [], "max_results": requested})
        observed = query_facts(attempt)
        require(
            observed.get("status") == "BLOCKED" and observed.get("elementCount") == 0
            and BLOCKED_REASON in (observed["detail"]["reason"] or ""),
            f"{side} changed the fallback query result for fields=[] and max_results={requested}: {observed}",
        )
        limit_calls.append(attempt)
        limit_facts[str(requested)] = observed
    recorder.record(
        "tool:ui_query/max_results",
        "limits 0, 1 and 21 preserved the released BLOCKED response without elements",
        {"requestedLimits": limit_facts},
        limit_calls,
    )

    waited = await call(wire, "ui_wait_for", {"automation_id": MARKER_ID})
    wait = wait_facts(waited)
    require(
        wait.get("elementAutomationId") == MARKER_ID and wait.get("elementName") == MARKERS[role],
        f"{side} waited for the wrong element: {wait}",
    )
    recorder.record(
        "tool:ui_wait_for",
        f"waited and wrapped the found element {MARKERS[role]!r}",
        wait,
        [waited],
    )
    recorder.record(
        "tool:ui_wait_for/automation_id",
        "an AutomationId selector was the wait criterion",
        {"selector": {"automation_id": MARKER_ID}, **wait},
        [waited],
    )

    wait_name = await call(wire, "ui_wait_for", {"name": MARKERS[role]})
    require(
        wait_facts(wait_name).get("elementName") == MARKERS[role],
        f"{side} did not wait by name: {wait_name.body}",
    )
    recorder.record(
        "tool:ui_wait_for/name",
        f"the name {MARKERS[role]!r} was the wait criterion",
        {"selector": {"name": MARKERS[role]}, **wait_facts(wait_name)},
        [wait_name],
    )

    wait_type = await call(
        wire, "ui_wait_for", {"control_type": MARKER_TYPE, "name": MARKERS[role]}
    )
    require(
        wait_facts(wait_type).get("elementAutomationId") == MARKER_ID,
        f"{side} did not wait by control type: {wait_type.body}",
    )
    type_calls = [wait_type]
    if framework == "wpf":
        ambiguous_wait = await call(
            wire, "ui_wait_for", {"control_type": MARKER_TYPE, "timeout": 0.5}
        )
        require_timeout(ambiguous_wait.error, 0.5)
        type_calls.append(ambiguous_wait)
    recorder.record(
        "tool:ui_wait_for/control_type",
        f"control_type={MARKER_TYPE} with the marker name selected the owned marker",
        {"selector": {"control_type": MARKER_TYPE, "name": MARKERS[role]}, **wait_facts(wait_type)},
        type_calls,
    )

    wait_root = await call(wire, "ui_wait_for", {"automation_id": MARKER_ID, "root_id": ROOT_ID})
    require(
        wait_facts(wait_root).get("elementAutomationId") == MARKER_ID,
        f"{side} did not wait under root_id: {wait_root.body}",
    )
    recorder.record(
        "tool:ui_wait_for/root_id",
        f"root_id={ROOT_ID} scoped the wait",
        {"selector": {"root_id": ROOT_ID}, **wait_facts(wait_root)},
        [wait_root],
    )

    started_at = time.monotonic()
    wait_low = await call(wire, "ui_wait_for", {"automation_id": ABSENT_ID, "timeout": 0.01})
    low_seconds = time.monotonic() - started_at
    low = wait_facts(wait_low)
    require(low.get("wrapped") is False, f"{side} wrapped a missing element: {low}")
    require(
        require_timeout(low["detail"]["reason"], 0.01) == "",
        f"{side} put text in the last error of a plain miss: {low['detail']}",
    )
    require(low_seconds < 120, f"{side} did not bound the 0.01 s wait: {low_seconds:.1f} s")

    started_at = time.monotonic()
    wait_miss = await call(wire, "ui_wait_for", {"automation_id": ABSENT_ID, "timeout": 2.0})
    miss_seconds = time.monotonic() - started_at
    miss = wait_facts(wait_miss)
    require(miss.get("wrapped") is False, f"{side} wrapped a timed-out wait: {miss}")
    require(
        require_timeout(miss["detail"]["reason"], 2.0) == "",
        f"{side} put text in the last error of a plain miss: {miss['detail']}",
    )
    require(miss_seconds >= 1.5, f"{side} returned the 2.0 s wait after {miss_seconds:.2f} s")
    recorder.record(
        "tool:ui_wait_for/timeout",
        f"the default wait succeeded; timeout=0.01 reported the 0.5 s clamp after "
        f"{low_seconds:.1f} s and timeout=2.0 reported 2.0 s after {miss_seconds:.1f} s, "
        f"both with an empty last error because a miss is swallowed by the wait loop",
        {
            "default": wait,
            "lower_clamp": {"requested": 0.01, "clamped": clamped(0.01), **low},
            "in_range": {"requested": 2.0, "clamped": clamped(2.0), **miss},
        },
        [waited, wait_low, wait_miss],
    )

    wait_xpath = await call(wire, "ui_wait_for", {"xpath": SUPPORTED_XPATH, "timeout": 0.5})
    xpath_wait = wait_facts(wait_xpath)
    require(xpath_wait.get("wrapped") is False, f"{side} wrapped an XPath wait: {xpath_wait}")
    last_error = require_timeout(xpath_wait["detail"]["reason"], 0.5)
    require(
        FIND_XPATH_REASON in last_error,
        f"{side} lost the XPath refusal on the wait path: {xpath_wait['detail']!r}",
    )
    recorder.record(
        "tool:ui_wait_for/xpath",
        f"the XPath {SUPPORTED_XPATH!r} went through the wait loop and surfaced on the deadline",
        {"selector": {"xpath": SUPPORTED_XPATH}, **xpath_wait},
        [wait_xpath],
    )

    switched = await call(wire, "ui_switch_window", {"name": TITLES[role]})
    switch = switch_facts(switched)
    require(
        switch.get("refused") is True and SWITCH_REASON in (switch["detail"]["reason"] or ""),
        f"{side} did not refuse a retarget with the released reason: {switch}",
    )
    recorder.record(
        "tool:ui_switch_window",
        f"a retarget to {TITLES[role]!r} was refused with {SWITCH_REASON!r}",
        switch,
        [switched],
    )
    recorder.record(
        "tool:ui_switch_window/name",
        "the window title reached the backend and the FlaUI requirement was reported",
        {"selector": {"name": TITLES[role]}, **switch},
        [switched],
    )

    unknown_window = await call(wire, "ui_switch_window", {"automation_id": ABSENT_WINDOW})
    unknown = switch_facts(unknown_window)
    require(unknown.get("refused") is True, f"{side} accepted a retarget to an absent window")
    recorder.record(
        "tool:ui_switch_window/automation_id",
        f"an unknown AutomationId was refused: {unknown['detail']['reason']!r}",
        {"selector": {"automation_id": ABSENT_WINDOW}, **unknown},
        [unknown_window],
    )

    absent = await call(wire, "ui_find_element", {"automation_id": ABSENT_ID})
    absent_facts = find_facts(absent)
    require(
        absent_facts.get("refused") is True
        and FIND_MISSING_REASON in (absent_facts["detail"]["reason"] or ""),
        f"{side} did not report the absent element as a find error: {absent_facts}",
    )

    decoy = DecoyOracle(decoy_dir)
    before_sample = await decoy.bracket()
    before_foreign = before_sample[1]
    witness_log(decoy_dir, "before-foreign-refusal", before_foreign, next_request=wire.next_id)
    foreign = await call(wire, "ui_find_element", {"name": DECOY_MARKER})
    after_sample = await decoy.bracket()
    after_foreign = require_fresh_pair(before_sample, after_sample, main_state)
    witness_log(decoy_dir, "after-foreign-refusal", after_foreign, next_request=wire.next_id)
    foreign_facts = find_facts(foreign)
    require(
        foreign_facts.get("refused") is True,
        f"{side} resolved the foreign decoy's marker: {foreign_facts}",
    )

    empty_find = await call(wire, "ui_find_element", {})
    require(empty_find.error is not None, f"{side} accepted a find without a criterion")
    empty_switch = await call(wire, "ui_switch_window", {})
    require(
        empty_switch.error is not None and SWITCH_ARGS_REASON in empty_switch.error,
        f"{side} accepted a retarget without a criterion: {empty_switch.error!r}",
    )
    empty_wait = await call(wire, "ui_wait_for", {})
    require(
        empty_wait.error is not None and WAIT_CRITERION_REASON in empty_wait.error,
        f"{side} accepted a wait without a criterion: {empty_wait.error!r}",
    )
    bad_field = await call(wire, "ui_query", {"fields": ["bogusDiscoveryField"]})
    invalid_field = query_facts(bad_field)
    require(
        invalid_field.get("status") == "FAIL"
        and invalid_field["detail"].get("invalid_fields") == ["bogusDiscoveryField"],
        f"{side} accepted an unknown UI field: {invalid_field}",
    )
    bad_xpath = await call(wire, "ui_find_element", {"xpath": "//["})
    require(find_facts(bad_xpath).get("refused") is True, f"{side} accepted an invalid XPath")

    modal_state = await oracle.settled("open-modal", required=("main", "modal"))
    modal_tree_call = await call(wire, "ui_get_window_tree")
    modal_tree = single_tree_facts(modal_tree_call)
    modal_role = ROLE_OF_TITLE[modal_tree["rootName"]]
    require(
        modal_role in modal_state["windows"],
        f"{side} reported {modal_tree['rootName']!r}, which the fixture does not show",
    )
    live_names = {MARKERS[r] for r in modal_state["windows"]}
    observed_names = [m["name"] for m in modal_tree["markers"]]
    require(
        MARKERS[modal_role] in observed_names and set(observed_names) <= live_names,
        f"{side} reported markers outside the live owned windows: {observed_names}",
    )
    id_only = await call(wire, "ui_find_element", {"automation_id": MARKER_ID})
    duplicate = find_facts(id_only)
    require(
        duplicate.get("refused") or duplicate.get("name") in live_names,
        f"{side} resolved a foreign marker: {duplicate}",
    )
    disambiguated = await call(
        wire, "ui_find_element", {"automation_id": MARKER_ID, "name": MARKERS[modal_role]}
    )
    modal_marker = find_facts(disambiguated)
    require(
        modal_marker.get("name") == MARKERS[modal_role],
        f"{side} read {modal_marker.get('name')!r} while {modal_tree['rootName']!r} was the "
        f"reported window",
    )
    recorder.record(
        "AC-028-1",
        f"one root at a time: {first['rootName']!r} then {modal_tree['rootName']!r} of "
        f"{sorted(modal_state['windows'])} live fixture windows, each answer carrying the "
        f"current window's own {MARKER_ID} name",
        {
            "firstRoot": first["rootName"],
            "firstMarker": marker.get("name"),
            "liveWindowCount": len(modal_state["windows"]),
            "reportedWindowCount": 1,
            "secondRoot": modal_tree["rootName"],
            "secondMarker": modal_marker.get("name"),
            "observedMarkers": observed_names,
            "idOnlyFound": duplicate.get("found"),
            "idOnlyName": duplicate.get("name"),
            "queryStatus": query.get("status"),
            "waitElement": wait.get("elementName"),
            "switchRefused": switch.get("refused"),
        },
        [tree, bounded_call, modal_tree_call, id_only, disambiguated],
    )

    oracle.send("close-child")
    closed_state = await wait_for_phase(oracle, "main", required=("main",), next_request=wire.next_id)
    require(
        closed_state["pid"] == main_state["pid"],
        f"{side} lost the fixture across close-child: {closed_state['pid']}",
    )
    require(
        "modal" not in closed_state["windows"],
        f"{side} did not observe the modal closing: {sorted(closed_state['windows'])}",
    )

    # The stale read must name the closed window's own marker. A peer that keeps reading
    # the closed modal passes an absent-id probe, because no window ever published that
    # id; only the modal's real marker distinguishes a closed window from a dead one.
    stale = await call(wire, "ui_find_element", {"name": MARKERS["modal"]})
    stale_facts = find_facts(stale)
    require(
        stale_facts.get("refused") is True,
        f"{side} still resolved the closed modal's marker {MARKERS['modal']!r}: {stale_facts}",
    )
    require(
        FIND_MISSING_REASON in (stale_facts["detail"]["reason"] or ""),
        f"{side} refused the closed modal's marker for an unexpected reason: {stale_facts['detail']}",
    )

    survivor = await call(wire, "ui_find_element", {"name": MARKERS["main"]})
    survivor_facts = find_facts(survivor)
    require(
        survivor_facts.get("automationId") == MARKER_ID
        and survivor_facts.get("name") == MARKERS["main"],
        f"{side} lost the main window's marker after the modal closed: {survivor_facts}",
    )

    # The state recorded at the end of the journey is a fresh acknowledgement too: a decoy
    # file left from an earlier moment could otherwise hide input the peer delivered later.
    final_sample = await decoy.bracket()
    after = final_sample[1]
    require(
        (after["pid"], after["handle"]) == decoy_identity[:2],
        f"{side} changed the foreign decoy: {after['seq']} vs {witness['seq']}",
    )
    require(after["processStartTicks"] == witness["processStartTicks"], "the decoy process was replaced")
    require(after["marker"]["text"] == DECOY_MARKER, "the decoy marker itself changed")
    require(
        after["events"] == decoy_identity[3],
        f"{side} delivered input or activation to the decoy: {after['events']} vs "
        f"{decoy_identity[3]}",
    )
    recorder.record(
        "AC-028-2",
        f"absent element, foreign marker, empty selectors, unknown field and XPath refused; "
        f"the retarget was FlaUI-only; the 0.01 s wait reported the 0.5 s clamp; the decoy "
        f"{after['pid']} kept its marker and unchanged input counters",
        {
            "absentElement": absent_facts,
            "foreignMarker": foreign_facts,
            "emptyFind": empty_find.error,
            "emptySwitch": empty_switch.error,
            "emptyWait": empty_wait.error,
            "invalidField": invalid_field,
            "findXpath": xpath,
            "waitXpath": xpath_wait,
            "gridQuery": grid_facts,
            "switch": switch,
            "lowerClamp": {"requested": 0.01, "clamped": clamped(0.01)},
            "timeout": {"requested": 2.0, "clamped": clamped(2.0)},
            "closedModal": {
                "marker": MARKERS["modal"],
                "refused": stale_facts.get("refused"),
                "survivingMarker": survivor_facts.get("name"),
            },
            "decoy": {
                "marker": after["marker"]["text"],
                "eventDeltas": {key: count - decoy_identity[3][key] for key, count in after["events"].items()},
            },
        },
        [
            absent,
            foreign,
            wait_low,
            wait_miss,
            wait_xpath,
            empty_find,
            empty_switch,
            empty_wait,
            bad_field,
            bad_xpath,
            unknown_window,
            grid,
            modal_tree_call,
            stale,
            survivor,
        ],
    )
    return recorder
