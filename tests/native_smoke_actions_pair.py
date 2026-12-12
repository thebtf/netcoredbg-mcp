"""Observe ordinary smoke actions and UI oracles from the exact installed Windows host."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import sys
from ctypes import create_unicode_buffer, wintypes
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

from . import native_installed_pair as install
from . import native_smoke_plan_files as smoke
from .native_element_gesture_consumer import require_element_delivery
from .native_expression_consumer import Owned, Peer, same_path, spawn_options
from .native_grid_gesture_consumer import NONCE, SCENE, GestureOracle, grid, verified_delivery
from .native_grid_stale_consumer import incarnation
from .native_owned_drag_consumer import position
from .native_physical_click_consumer import SIGNATURE, DesktopWitness, button_packets
from .native_pointer_witness_check import delta
from .native_scoped_keys_consumer import EDITOR, suffix, transitions
from .native_text_keys_consumer import KeyboardSnapshotOracle, received, unicode_pairs
from .native_virtualized_item_consumer import GRID
from .native_window_discovery_consumer import (
    DecoyOracle,
    Oracle,
    read_observation,
    require_fresh_pair,
    state,
    wait_for_phase,
)
from .native_window_discovery_runner import exited_cleanly, managed

START = "runtime_smoke_start"
DIRECT = "run_runtime_smoke"
WAIT = "runtime_smoke_wait_for_result"
SCHEMA = "netcoredbg.runtime_smoke.v2"
FROZEN = "0532ba3b77daf7b1604d86d54c91b7a05a0d7e50"
BUTTON = {"automation_id": "PointerTarget", "root_id": "ScopedRoot"}
FOREIGN_BUTTON = {"automation_id": "DecoyAction"}
EDITOR_SELECTOR = {"automation_id": EDITOR, "control_type": "Edit"}
GRID_SELECTOR = {"automation_id": GRID, "control_type": "DataGrid"}
GRID_FIELDS = {
    "selector": GRID_SELECTOR,
    "identity": {"column": "Name"},
    "columns": ["Name", "Note"],
}
PROTECTED = {"no_global_input": True}
RELAX = {"no_global_input": False}
NOOP = {"kind": "ui.noop"}
POINTER = {
    "NATIVE_DISCOVERY_POINTER": "1",
    "NATIVE_DISCOVERY_ELEMENT_GESTURES": "1",
    "NATIVE_DISCOVERY_SELECTOR_CLICK": "1",
    "NATIVE_DISCOVERY_OWNED_HOVER": "1",
}
KEYBOARD = {
    "NATIVE_DISCOVERY_SCOPED_KEYS": "1",
    "NATIVE_DISCOVERY_SNAPSHOTS": "1",
    "NATIVE_DISCOVERY_UNNAMED_EDITOR": "1",
}
DRAG = {"NATIVE_DISCOVERY_POINTER": "1", "NATIVE_DISCOVERY_OWNED_DRAG": "1"}
GRID_PROFILE = {**SCENE, "NATIVE_DISCOVERY_GRID_VIEWPORT_WITNESS": "1"}
WAIT_TICK_MS = 16
WAIT_MINIMUM_MS = 50
WAIT_POSITIVE_MS = 600
WAIT_INPUTS = (
    ("wait-zero", {"kind": "wait", "idle_ms": 0}, "file"),
    ("wait-positive-string", {"kind": "wait", "idle_ms": str(WAIT_POSITIVE_MS)}, "start"),
    ("wait-positive-number", {"kind": "wait", "idle_ms": float(WAIT_POSITIVE_MS)}, "file"),
    ("wait-default", {"kind": "wait"}, "file"),
)
WAIT_REFUSALS = (
    ("negative", -1), ("fractional", 1.5), ("bool", True), ("invalid", "abc"), ("ceiling", 2_147_483_648),
)
HEADLESS_ROWS = (
    ("noop-literal", {"kind": "noop"}, "file"), ("ui-noop-literal", NOOP, "direct"), *WAIT_INPUTS,
)
WAIT_ROWS = (*HEADLESS_ROWS, *(
    (f"wait-refuses-{label}", {"kind": "wait", "idle_ms": value}, "file") for label, value in WAIT_REFUSALS
))


def require(condition, message):
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True)
class ProbeCheck:
    request: dict
    status: str = "PASS"
    before_status: str = "PASS"

    def phases(self):
        phase = self.request.get("phase", "both")
        return ("before", "after") if phase == "both" else (phase,)


@dataclass(frozen=True)
class Cell:
    name: str
    action: dict | None
    effect: str = "unchanged"
    route: str = "file"
    status: str = "PASS"
    action_status: str = "PASS"
    protected: bool = False
    classification: str | None = None
    probes: tuple[ProbeCheck, ...] = ()
    expected: object = None

    def transition(self):
        row = {"id": self.name, "settle": {"idle_ms": 0}}
        if self.action is not None:
            row["action"] = self.action
        if self.probes:
            row["probes"] = [probe.request for probe in self.probes]
        return row

    def plan(self):
        plan = {
            "schema": SCHEMA,
            "name": self.name,
            "cases": [{"id": self.name, "transitions": [self.transition()]}],
        }
        if self.protected:
            plan["input_policy"] = PROTECTED
        return plan


def property_probe(name, selector, prop, *, alias=False, **extra):
    return {
        "kind": "ui.property",
        "name": name,
        "selector": selector,
        "property_name" if alias else "property": prop,
        **extra,
    }


def pack(name, left, right):
    return {
        "kind": "oracle_pack",
        "name": name,
        "id": name,
        "checks": [],
        "schema": "netcoredbg.runtime_smoke.diagnostics.v1",
        "status": "PASS",
        "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 8192},
        "sources": [{"id": "property", "probe": left}, {"id": "text", "probe": right}],
    }


def pointer_cells():
    def action(kind, selector=BUTTON, **args):
        return {"kind": "ui." + kind, "selector": selector, **args}

    def verified(kind, expected="PointerTarget"):
        return action(
            kind,
            {"automation_id": "PointerTarget"},
            postcondition={
                "op": "ui.get_property",
                "property_name": "automationId",
                "equals": expected,
            },
        )

    return (
        Cell("invoke-provider", action("invoke"), "invoke", "direct"),
        Cell(
            "invoke-foreign-selector",
            action("invoke", FOREIGN_BUTTON),
            status="BLOCKED",
            action_status="BLOCKED",
        ),
        Cell(
            "invoke-wrong-root",
            action("invoke", {**BUTTON, "root_id": "DecoyAction"}),
            status="BLOCKED",
            action_status="BLOCKED",
        ),
        Cell(
            "click-provider-inherited",
            action("click", input_policy=RELAX),
            "invoke",
            protected=True,
            classification="APP_DISPATCH_SAFE",
        ),
        Cell(
            "invoke-provider-action-policy",
            action("invoke", input_policy=PROTECTED),
            "invoke",
            classification="APP_DISPATCH_SAFE",
        ),
        Cell(
            "click-noninvoke-inherited",
            action("click", {"automation_id": "PointerNonInvoke"}, input_policy=RELAX),
            status="BLOCKED",
            action_status="BLOCKED",
            protected=True,
            classification="APP_DISPATCH_SAFE",
        ),
        Cell(
            "click-noninvoke-ordinary",
            action("click", {"automation_id": "PointerNonInvoke"}),
            "physical-click",
        ),
        Cell(
            "ensure-background",
            action("input.ensure_target", require={"visible": True, "enabled": True}),
            protected=True,
            classification="BACKGROUND_SAFE",
        ),
        Cell(
            "focus-protected",
            action(
                "input.ensure_target",
                {"automation_id": "PointerHoverFocus"},
                require={"visible": True, "enabled": True, "focus": True},
                input_policy=RELAX,
            ),
            status="BLOCKED",
            action_status="BLOCKED",
            protected=True,
            classification="REQUIRES_GLOBAL_INPUT",
        ),
        Cell(
            "focus-original",
            action(
                "input.ensure_target",
                {"automation_id": "PointerHoverFocus"},
                require={"visible": True, "enabled": True, "focus": True},
            ),
            "focus",
            expected="PointerHoverFocus",
        ),
        Cell(
            "hover-protected",
            action("hover", input_policy=PROTECTED),
            status="BLOCKED",
            action_status="BLOCKED",
            classification="REQUIRES_GLOBAL_INPUT",
        ),
        Cell(
            "hover-invalid-timeout",
            action("hover", timeout_ms=0),
            status="BLOCKED",
            action_status="BLOCKED",
        ),
        Cell("hover-original", action("hover", timeout_ms=5000), "hover"),
        Cell("left-verified", verified("click_verified"), "invoke"),
        Cell(
            "left-verified-observed-mismatch",
            verified("click_verified", "wrong"),
            "invoke",
            status="FAIL",
            action_status="FAIL",
        ),
        Cell(
            "left-verified-malformed-postcondition",
            action(
                "click_verified",
                postcondition={"op": "ui.get_property", "property": "automationId"},
            ),
            status="BLOCKED",
            action_status="BLOCKED",
        ),
        Cell("right-verified", verified("right_click_verified"), "right"),
        Cell("double-verified", verified("double_click_verified"), "double"),
        Cell(
            "property-aliases",
            NOOP,
            probes=(
                ProbeCheck(
                    property_probe("literal", BUTTON, "automationId", expected="PointerTarget")
                ),
                ProbeCheck(
                    property_probe(
                        "alias", BUTTON, "automation_id", alias=True, expected="PointerTarget"
                    )
                ),
            ),
            expected={"literal": "PointerTarget", "alias": "PointerTarget"},
        ),
        Cell(
            "property-after-expectation",
            NOOP,
            status="FAIL",
            probes=(
                ProbeCheck(
                    property_probe("mismatch", BUTTON, "automationId", expected="decoy"),
                    status="FAIL",
                ),
            ),
            expected={"mismatch": "PointerTarget"},
        ),
        Cell(
            "property-missing-selector",
            None,
            status="BLOCKED",
            probes=(
                ProbeCheck(
                    {
                        "kind": "ui.property",
                        "name": "missing",
                        "property": "automationId",
                        "phase": "before",
                    },
                    before_status="BLOCKED",
                ),
            ),
        ),
        Cell(
            "property-foreign-selector",
            None,
            expected={"wrong": None},
            probes=(
                ProbeCheck(
                    property_probe(
                        "wrong", {"automation_id": "DecoyAction"}, "automationId", phase="before"
                    ),
                ),
            ),
        ),
    )


def keyboard_cells():
    def text(name, **args):
        return {"kind": "ui.text", "name": name, "selector": EDITOR_SELECTOR, **args}

    def key(keys):
        return {"kind": "ui.key_sequence", "selector": EDITOR_SELECTOR, "keys": keys}

    def replace(value):
        return {
            "kind": "ui.text.type_replace_selection",
            "selector": EDITOR_SELECTOR,
            "text": value,
        }

    prefix, replacement = "seed", "Café+雪"
    actual = {"read": replacement, "state": replacement}
    prop = property_probe("property-leaf", EDITOR_SELECTOR, "text")
    return (
        Cell(
            "keys-protected",
            key(prefix),
            status="BLOCKED",
            action_status="BLOCKED",
            protected=True,
            classification="REQUIRES_GLOBAL_INPUT",
        ),
        Cell("keys-array", key(["se", "ed"]), "keys", expected=prefix),
        Cell("keys-string-select-all", key("^a"), "select-text", expected=(0, len(prefix))),
        Cell(
            "text-selection-range-aliases",
            NOOP,
            probes=(
                ProbeCheck(
                    text(
                        "nested",
                        action="assert_selection",
                        selection={"start": 0, "end": len(prefix)},
                    )
                ),
                ProbeCheck(
                    text(
                        "flat",
                        action="assert_selection",
                        selection_start=0,
                        selection_end=len(prefix),
                    )
                ),
            ),
            expected={"nested": True, "flat": True},
        ),
        Cell(
            "text-selection-mismatch-before",
            None,
            status="FAIL",
            probes=(
                ProbeCheck(
                    text(
                        "selection-mismatch",
                        action="assert_selection",
                        selection_start=0,
                        selection_end=1,
                        phase="before",
                    ),
                    before_status="FAIL",
                ),
            ),
            expected={"selection-mismatch": False},
        ),
        Cell(
            "text-selection-missing-bounds",
            None,
            status="FAIL",
            probes=(
                ProbeCheck(
                    text(
                        "selection-missing",
                        action="assert_selection",
                        selection_start=0,
                        phase="before",
                    ),
                    before_status="FAIL",
                ),
            ),
        ),
        Cell(
            "text-default-assert-before",
            NOOP,
            probes=(
                ProbeCheck(text("precondition", contains="ee", equals=prefix, must_exist=True)),
            ),
            expected={"precondition": prefix},
        ),
        Cell(
            "text-explicit-assert-fails-before",
            None,
            status="FAIL",
            probes=(
                ProbeCheck(
                    text("precondition", action="assert", contains="absent", phase="before"),
                    before_status="FAIL",
                ),
            ),
            expected={"precondition": None},
        ),
        Cell(
            "replace-selection-literal",
            replace(replacement),
            "replacement",
            "start",
            expected=replacement,
        ),
        Cell(
            "text-read-state",
            NOOP,
            probes=(
                ProbeCheck(text("read", action="read")),
                ProbeCheck(text("state", action="get_state")),
            ),
            expected=actual,
        ),
        Cell(
            "ui-pack-agrees-inherited",
            NOOP,
            protected=True,
            classification="BACKGROUND_SAFE",
            probes=(ProbeCheck(pack("agree", prop, text("text-leaf", action="read"))),),
            expected={
                "agree": {
                    "source_statuses": ["PASS", "PASS"],
                    "source_values": [replacement, replacement],
                }
            },
        ),
        Cell(
            "ui-pack-disagrees",
            NOOP,
            status="BLOCKED",
            probes=(
                ProbeCheck(
                    {
                        **pack(
                            "disagree",
                            property_probe("id", EDITOR_SELECTOR, "automationId"),
                            text("text-leaf", action="read"),
                        ),
                        "phase": "after",
                    },
                    status="BLOCKED",
                ),
            ),
            expected={
                "disagree": {
                    "source_statuses": ["PASS", "PASS"],
                    "source_values": [EDITOR, replacement],
                    "classification": "DISAGREEING_SOURCES",
                }
            },
        ),
        Cell(
            "ui-pack-foreign-miss",
            NOOP,
            status="BLOCKED",
            probes=(
                ProbeCheck(
                    {
                        **pack(
                            "foreign-miss",
                            property_probe(
                                "foreign", {"automation_id": "DecoyAction"}, "automationId"
                            ),
                            text("text-leaf", action="read"),
                        ),
                        "phase": "after",
                    },
                    status="BLOCKED",
                ),
            ),
            expected={
                "foreign-miss": {
                    "source_statuses": ["PASS", "PASS"],
                    "classification": "DISAGREEING_SOURCES",
                    "source_values": [None, replacement],
                }
            },
        ),
        Cell(
            "ui-pack-blocked-leaf",
            NOOP,
            status="BLOCKED",
            probes=(
                ProbeCheck(
                    {
                        **pack(
                            "blocked-leaf",
                            {"kind": "ui.property", "name": "unscoped", "property": "automationId"},
                            text("text-leaf", action="read"),
                        ),
                        "phase": "after",
                    },
                    status="BLOCKED",
                ),
            ),
            expected={
                "blocked-leaf": {
                    "source_statuses": ["BLOCKED", "PASS"],
                    "source_values": [None, replacement],
                }
            },
        ),
        Cell("replace-selection-empty", replace(""), "replacement", expected=""),
        Cell(
            "text-empty-allowed",
            NOOP,
            probes=(ProbeCheck(text("empty", must_exist=False, equals="")),),
            expected={"empty": ""},
        ),
        Cell(
            "text-empty-required",
            None,
            status="FAIL",
            probes=(
                ProbeCheck(text("required", must_exist=True, phase="before"), before_status="FAIL"),
            ),
            expected={"required": None},
        ),
    )


def grid_action(kind, **args):
    return {"kind": "ui.grid." + kind, **GRID_FIELDS, **args}


def grid_cells():
    return tuple(cell for _, cases in grid_groups() for cell in cases)


def receiver_groups():
    yield "pointer", POINTER, pointer_cells()
    yield "keyboard", KEYBOARD, keyboard_cells()
    for name, cells in grid_groups():
        yield name, GRID_PROFILE, cells
    yield "drag", DRAG, ()


def grid_groups():
    def row(index):
        return f"Virtual row {index}"

    def assertion(value):
        return {
            "kind": "ui.grid",
            "name": "rows",
            **GRID_FIELDS,
            "phase": "after",
            "rows": [{"index": 0, "contains": {"Name": value}}],
        }

    reveal = {"max_scrolls": 64, "scroll_settle_ms": 70}
    viewport = {"kind": "ui.grid.viewport", "name": "viewport", **GRID_FIELDS}
    yield "grid", (
        Cell(
            "grid-viewport-empty-selection-capability",
            NOOP,
            status="BLOCKED",
            probes=(
                ProbeCheck(
                    {**viewport, "expect": {"selected_payload_preserved": True}}, status="BLOCKED"
                ),
            ),
            expected={"viewport": "unchanged"},
        ),
        Cell(
            "grid-set-noncontiguous-indices",
            grid_action("select", indices=[0, "2"]),
            "grid-set",
            "start",
            expected=[0, 2],
        ),
        Cell(
            "grid-set-noncontiguous-identities",
            grid_action("select", row_identities=[row(1), row(3)], indices=[2]),
            "grid-set",
            expected=[1, 3],
        ),
        Cell(
            "grid-set-stale-identity",
            grid_action("select", row_identities=[row(1), "Missing row"]),
            status="BLOCKED",
            action_status="BLOCKED",
        ),
        Cell(
            "grid-set-duplicate-identity",
            grid_action("select", row_identities=[" " + row(1), row(1), row(2)]),
            status="BLOCKED",
            action_status="BLOCKED",
        ),
    )
    yield "grid-range", (
        Cell(
            "grid-set-exact-range",
            grid_action("select", row_identities=[row(1), row(2)]),
            "grid-set",
            expected=[1, 2],
        ),
        Cell(
            "grid-assert-exact-range",
            grid_action("assert_range", start_index="1", end_index=2),
            "grid-read",
            expected=[1, 2],
        ),
        Cell(
            "grid-assert-range-mismatch",
            grid_action("assert_range", start_index=0, end_index=2),
            status="FAIL",
            action_status="FAIL",
        ),
        Cell(
            "grid-state-window",
            grid_action("get_state", rows={"start_index": 1, "end_index": 2}),
            "grid-state",
            expected=[1, 2],
        ),
        Cell(
            "grid-probe-row-window",
            NOOP,
            probes=(
                ProbeCheck(
                    {
                        "kind": "ui.grid",
                        "name": "window",
                        **GRID_FIELDS,
                        "row_window": {"start_index": 1, "end_index": 2},
                    }
                ),
            ),
            expected={"window": [1, 2]},
        ),
        Cell(
            "grid-probe-row-assertion",
            NOOP,
            probes=(ProbeCheck(assertion(row(0))),),
            expected={"rows": [0]},
        ),
        Cell(
            "grid-probe-row-mismatch",
            NOOP,
            status="FAIL",
            probes=(ProbeCheck(assertion("Missing row"), status="FAIL"),),
            expected={"rows": [0]},
        ),
        Cell(
            "grid-viewport-no-movement",
            NOOP,
            status="FAIL",
            probes=(ProbeCheck({**viewport, "expect": {"viewport_moved": True}}, status="FAIL"),),
            expected={"viewport": "unchanged"},
        ),
        Cell(
            "grid-select-row-identity",
            grid_action("select_row", row={"key": row(0)}),
            "grid-select",
            protected=True,
            classification="BACKGROUND_SAFE",
            expected=[0],
        ),
        Cell(
            "grid-click-row",
            grid_action("click_row", row={"identity": row(2)}),
            "grid-gesture",
            expected=("click_row", 2, None),
        ),
        Cell(
            "grid-right-row",
            grid_action("right_click_row", row={"index": "1"}, column="Note"),
            "grid-gesture",
            expected=("right_click_row", 1, "Note"),
        ),
        Cell(
            "grid-double-row-without-reveal",
            grid_action("double_click_row", row={"index": 120}, column="Name"),
            status="BLOCKED",
            action_status="BLOCKED",
        ),
        Cell(
            "grid-double-row-reveal",
            grid_action(
                "double_click_row", row={"index": 120}, column="Name", ensure_visible=True, **reveal
            ),
            "grid-gesture",
            expected=("double_click_row", 120, "Name"),
        ),
        Cell(
            "grid-ensure-visible-provider",
            grid_action("ensure_visible", row={"index": 0}, **reveal),
            "grid-reveal",
            protected=True,
            classification="BACKGROUND_SAFE",
            probes=(
                ProbeCheck(
                    {
                        **viewport,
                        "expect": {
                            "viewport_moved": True,
                            "direction": "up",
                            "row_count_preserved": True,
                            "selected_payload_preserved": True,
                        },
                    }
                ),
            ),
            expected={"viewport": "up"},
        ),
    )


def check_result(cell, result, run_id):
    require(
        result.get("run_id") == run_id and result.get("status") == cell.status,
        f"{cell.name}: wrong terminal run or verdict",
    )
    (case,) = result["cases"]
    require(
        case["id"] == cell.name and case["status"] == cell.status,
        f"{cell.name}: wrong case or case verdict",
    )
    (transition,) = case["transitions"]
    require(
        transition["id"] == cell.name and transition["status"] == cell.status,
        f"{cell.name}: wrong transition or transition verdict",
    )
    actions = transition["actions"]
    require(
        len(actions) == int(cell.action is not None), f"{cell.name}: wrong action occurrence count"
    )
    action = actions[0] if actions else {}
    if actions:
        kind = cell.action["kind"]
        require(
            action.get("kind") == kind and action.get("status") == cell.action_status,
            f"{cell.name}: wrong public action kind or disposition: {action}",
        )
        require(
            action.get("outcome_unknown") is not True,
            f"{cell.name}: uncertain dispatch is not a known effect or refusal",
        )
        if cell.action_status == "BLOCKED":
            result_data = action.get("result", {})
            require(
                action.get("delivery") == "Refused"
                and bool(action.get("reason"))
                or action.get("delivery") == "Completed"
                and result_data.get("action_skipped") is True,
                f"{cell.name}: missing typed pre-dispatch refusal",
            )
        if cell.classification:
            require(
                action.get("input_policy") == PROTECTED
                and action.get("operator_isolated") is True
                and action.get("input_classification") == cell.classification
                and action.get("physical_fallback_attempted") is False,
                f"{cell.name}: protected route lost inherited or action-local input policy",
            )
    require(
        set(transition["probes"]) == {"before", "after"}, f"{cell.name}: incomplete probe phases"
    )
    for phase, observations in transition["probes"].items():
        expected = [probe for probe in cell.probes if phase in probe.phases()]
        require(
            len(observations) == len(expected),
            f"{cell.name}: missing or extra {phase} observations",
        )
        for want, actual in zip(expected, observations, strict=True):
            status = want.before_status if phase == "before" else want.status
            require(
                actual.get("path") == f"{want.request['kind']}.{want.request['name']}"
                and actual.get("kind") == want.request["kind"]
                and actual.get("name") == want.request["name"]
                and actual.get("status") == status,
                f"{cell.name}: wrong public {phase} probe: {actual}",
            )
    require(
        result["cleanup"]["status"] == "PASS" and not result["cleanup"]["failures"],
        f"{cell.name}: cleanup failed",
    )
    return transition, action


def grid_window(rows, indices):
    values = []
    for row in rows:
        index, cells = row["index"], row["cells"]
        name, note = cells.get("Name"), cells.get("Note")
        original = "" if index % 3 == 0 else f"Note {index}"
        fallback = f"Item: Virtual row {index}, Column Display Index: 1"
        require(name == f"Virtual row {index}" and isinstance(note, str)
                and (note == original or index % 3 == 0 and note == fallback),
                "wrong row order or identity or missing requested Grid data")
        values.append((index, name, note))
    require([item[0] for item in values] == indices, "wrong row order or identity in Grid window")
    return values


def check_probe_values(cell, transition, before, after):
    expected = cell.expected if isinstance(cell.expected, dict) else {}
    for phase, observations in transition["probes"].items():
        witness = before if phase == "before" else after
        for row in observations:
            name, kind, value = row["name"], row["kind"], row["value"]
            if name not in expected:
                continue
            want = expected[name]
            if kind == "oracle_pack":
                sources = value["sources"]
                require(
                    [
                        (source["id"], source["kind"], source["status"], source.get("value"))
                        for source in sources
                    ]
                    == [
                        (
                            "property",
                            "ui.property",
                            want["source_statuses"][0],
                            want["source_values"][0],
                        ),
                        (
                            "text",
                            "ui.text",
                            want["source_statuses"][1],
                            witness["keyboard"]["text"],
                        ),
                    ]
                    and row.get("classification") == want.get("classification"),
                    f"{name}: wrong UI pack leaf evidence",
                )
            elif kind == "ui.grid":
                hits = [entry for entry in value if entry["index"] in want]
                grid_window(hits, want)
                require(
                    [entry["index"] for entry in hits] == want
                    and (name != "window" or hits == value)
                    and all(
                        entry["cells"]["Name"] == f"Virtual row {entry['index']}" for entry in hits
                    )
                    and set(want) <= set(grid(witness)["visibleIndices"]),
                    f"{name}: wrong Grid row payload",
                )
            elif kind == "ui.grid.viewport":
                observed = grid(witness)
                visible = observed["visibleIndices"]
                names = [f"Virtual row {i}" for i in visible]
                require(
                    value["row_count"] == observed["rowCount"]
                    and (value["first_visible_index"], value["last_visible_index"])
                    == (visible[0], visible[-1])
                    and [entry["identity"] for entry in value["visible_rows"]] == names,
                    f"{name}: smoke and WPF viewport samples differ",
                )
                if phase == "after":
                    original = grid(before)
                    comparison = row["comparison"]
                    require(
                        comparison["direction"] == want
                        and comparison["viewport_moved"] is (want != "unchanged")
                        and comparison["before_order"]
                        == [f"Virtual row {i}" for i in original["visibleIndices"]]
                        and comparison["after_order"] == names
                        and comparison["row_count_preserved"] is True,
                        f"{name}: viewport movement/order did not match WPF",
                    )
                    if cell.name == "grid-ensure-visible-provider":
                        require(
                            comparison["selected_before"] == original["selectedRowNames"]
                            and comparison["selected_after"] == observed["selectedRowNames"]
                            and comparison["selected_duplicate_identities"]
                            == comparison["selected_lost_identities"]
                            == comparison["selected_unexpected_identities"]
                            == [],
                            "viewport omitted or changed selected identities",
                        )
                    if cell.name == "grid-viewport-empty-selection-capability":
                        require(
                            comparison["selected_payload_preserved"] is None
                            and original["selectedRowNames"] == observed["selectedRowNames"] == [],
                            "empty selection was credited as an observed preserved payload",
                        )
            else:
                require(
                    type(value) is type(want) and value == want,
                    f"{name}: incorrect observed probe value",
                )
                if kind == "ui.text" and isinstance(want, str):
                    require(
                        value == witness["keyboard"]["text"],
                        f"{name}: UI text did not match the original editor",
                    )
                if name == "state":
                    editor = witness["keyboard"]
                    require(
                        type(row.get("caret_index")) is int
                        and row["caret_index"] == editor["caretIndex"]
                        and row.get("focus_within") is True and editor["focus"] == EDITOR
                        and row["selection"]["start"] == row["selection"]["end"] == editor["selectionStart"]
                        and editor["selectionLength"] == 0
                        and editor["selectionStart"] == editor["caretIndex"] == len(want.encode("utf-16-le")) // 2,
                        "text state omitted the actual collapsed selection/caret/focus",
                    )


def signed_pointer(before, after):
    return [
        packet
        for packet in delta(before, after)
        if packet["signature"] == SIGNATURE
        or packet["kind"] != "move"
        or packet["left"]
        or packet["right"]
    ]


def unchanged_decoy(before, after, owned, *, after_retirement=False):
    old, new = before[1], after[1]
    if after_retirement and old["events"] != new["events"]:
        events, child = old["events"], old["childEvents"]
        passive = {**events, "activated": events["activated"] + 1, "focus": events["focus"] + 1}
        require(new["events"] == passive and new["childEvents"] in (child, {**child, "focus": child["focus"] + 1}),
                "foreign receiver recorded more than passive focus after the original window retired")
        after = (after[0], {**new, "events": events, "childEvents": child})
    require_fresh_pair(before, after, owned)
    for field in ("virtualGrid", "keyboard"):
        if field in old:
            require(old[field] == new.get(field), f"foreign {field} changed during installed smoke")
    if "pointer" in old:
        require(
            not signed_pointer(old["pointer"], new["pointer"])
            and all(
                old["pointer"][key] == new["pointer"][key]
                for key in ("buttonClicks", "nonInvokeClicks", "drag", "menuOpens", "doubleClicks")
            ),
            "foreign pointer receiver changed during installed smoke",
        )


def check_target_evidence(cell, action):
    target = action["target"]
    require(target.get("found") is True and target.get("verified") is True
            and target.get("automationId") == cell.action["selector"]["automation_id"]
            and target.get("visible", target.get("isVisible")) is True
            and target.get("enabled", target.get("isEnabled")) is True,
            f"{cell.name}: missing visible and enabled evidence for the original target")
    if "postcondition" in cell.action:
        post = action["postcondition"]
        expected = cell.action["postcondition"]["equals"]
        require(post["op"] == "ui.get_property" and post["property"] == "automationId"
                and post["expected"] == expected and post["actual"] == target["automationId"]
                and post["verified"] is (expected == post["actual"])
                and post["verified"] is (cell.action_status == "PASS"),
                f"{cell.name}: postcondition did not read back the requested property")


def check_effect(cell, action, before, after, nonce):
    effect = cell.effect
    if "pointer" in before:
        old, new = before["pointer"], after["pointer"]
        packets = signed_pointer(old, new)
        if effect == "invoke":
            require(
                new["buttonClicks"] == old["buttonClicks"] + 1
                and not packets
                and old["nonInvokeClicks"] == new["nonInvokeClicks"]
                and old["independentChildClicks"] == new["independentChildClicks"]
                and old["cursor"] == new["cursor"],
                "Invoke did not activate exactly the original receiver without physical input",
            )
            if "verified" in cell.action["kind"]:
                verified = cell.action_status == "PASS"
                require(
                    action["postcondition"]["actual"] == "PointerTarget"
                    and action["postcondition"]["verified"] is verified,
                    "left verification did not independently read the original receiver property",
                )
        elif effect == "physical-click":
            clicks = button_packets(old, new)
            require(
                new["nonInvokeClicks"] == old["nonInvokeClicks"] + 1
                and new["buttonClicks"] == old["buttonClicks"]
                and [p["kind"] for p in clicks] == ["left-down", "left-up"]
                and all(
                    p["signature"] == SIGNATURE and position(p) == old["nonInvokePoint"]
                    for p in clicks
                ),
                "ordinary fallback did not deliver one signed click to the same non-Invoke control",
            )
        elif effect in {"right", "double"}:
            point = old["buttonPoint"]
            origin = old["clientOrigin"]
            client = point["x"] - origin["x"], point["y"] - origin["y"]
            require_element_delivery(
                old, new, point, client=client, dpi=old["dpi"], right=effect == "right"
            )
            require(
                action["postcondition"]["actual"] == "PointerTarget"
                and action["postcondition"]["verified"] is True,
                "verified gesture did not report its property observation",
            )
        elif effect == "hover":
            require(
                old["cursor"] != new["cursor"]
                and new["mouseOverTarget"] is True
                and old["foregroundHwnd"] == new["foregroundHwnd"] == old["hwnd"]
                and old["focus"] == new["focus"]
                and old["buttonClicks"] == new["buttonClicks"]
                and not button_packets(old, new)
                and any(p["kind"] == "move" and p["signature"] == SIGNATURE for p in packets),
                "hover had no owned pointer motion or changed input/focus",
            )
        elif effect == "focus":
            require(
                old["focus"] != new["focus"] == cell.expected
                and not packets
                and old["cursor"] == new["cursor"],
                "focus did not change to the exact original control without physical input",
            )
        elif effect == "grid-gesture":
            kind, index, column = cell.expected
            verified_delivery(kind, index, column, before, after, nonce, signed=True)
        elif effect in {"straight-drag", "shaped-drag"}:
            check_drag_effect(cell, action, before, after, packets)
        else:
            grid_focus = (effect == "grid-reveal" and old["focus"] == ""
                          and new["focus"] == grid(before)["automationId"] == grid(after)["automationId"])
            require(
                not packets
                and (old["focus"] == new["focus"] or grid_focus)
                and all(
                    old[key] == new[key]
                    for key in (
                        "buttonClicks",
                        "nonInvokeClicks",
                        "independentChildClicks",
                        "drag",
                        "menuOpens",
                        "menuOpen",
                        "doubleClicks",
                        "cursor",
                        "foregroundHwnd",
                    )
                ),
                f"{cell.name}: read/protected/refused action had a physical or receiver effect",
            )
    if "keyboard" in before:
        old, new = before["keyboard"], after["keyboard"]
        require(old["nextText"] == new["nextText"] == "", "keys leaked to the adjacent editor")
        if effect in {"keys", "select-text", "replacement"}:
            require(
                new["focus"] == EDITOR and new["foreground"] == old["hwnd"],
                "keys did not target the bound editor",
            )
            if effect == "keys":
                received(old, new, EDITOR, unicode_pairs(cell.expected))
                require(
                    new["text"] == old["text"] + cell.expected,
                    "ordered key sequence did not reach the original editor",
                )
            else:
                packets = suffix(old["packets"], new["packets"])
                key_edges = [(vk, down) for vk, _, _, down in transitions(packets, old["hwnd"])]
                require(
                    key_edges[:4] == [(0x11, True), (0x41, True), (0x41, False), (0x11, False)]
                    and all(packet["focus"] == EDITOR for packet in packets),
                    "select-all chord did not reach the original editor exactly once",
                )
                if effect == "select-text":
                    require(
                        len(key_edges) == 4 and old["text"] == new["text"],
                        "select-all changed text or sent extra keys",
                    )
                else:
                    length = len(old["text"].encode("utf-16-le")) // 2
                    require(
                        new["text"] == action["actual"] == cell.expected
                        and action["precondition"]["selected"] is True
                        and action["precondition"]["actual"]["selection_end"] == length
                        and len(key_edges) > 4,
                        "replacement did not verify full selection and final editor text",
                    )
        else:
            require(old == new, f"{cell.name}: editor or keyboard packet journal changed")
            if cell.name == "text-explicit-assert-fails-before":
                require(old["text"] == "seed", "missing seeded text before the failed assertion")
            if cell.name == "text-empty-required":
                require(old["text"] == "", "required text did not fail on an empty editor")
    if "virtualGrid" in before:
        old, new = grid(before), grid(after)
        require(
            old["gridInstance"] == new["gridInstance"] and old["rowCount"] == new["rowCount"],
            "original Grid changed",
        )
        chosen = new["selectedRowNames"]
        if effect in {"grid-set", "grid-select"}:
            require(
                sorted(chosen) == sorted(f"Virtual row {i}" for i in cell.expected)
                and action["result"]["confirmed_selection"] is True,
                f"{cell.name}: exact original Grid selection was not confirmed",
            )
            if effect == "grid-set":
                require(
                    sorted(action["result"]["observed_selected_indices"]) == cell.expected,
                    "public Grid selection widened or omitted requested indices",
                )
            require(
                old["visibleIndices"] == new["visibleIndices"],
                "provider selection moved the viewport",
            )
        elif effect in {"grid-state", "grid-read"}:
            require(
                old == new and sorted(chosen) == sorted(f"Virtual row {i}" for i in cell.expected),
                "Grid read changed the receiver or missed the exact preseeded selection",
            )
            if effect == "grid-state":
                payload = action["result"].get("snapshot", action["result"])
                grid_window(payload["visible_rows"], cell.expected)
                require(
                    [entry["index"] for entry in payload["visible_rows"]] == cell.expected
                    and sorted(entry["cells"]["Name"] for entry in payload["selected_rows"])
                    == sorted(chosen),
                    "Grid read reported a different row window or selected set",
                )
        elif effect == "grid-reveal":
            require(
                0 not in old["visibleIndices"]
                and 0 in new["visibleIndices"]
                and old["selectedRowNames"] == chosen
                and old["selectionChanges"] == new["selectionChanges"],
                "provider did not reveal the offscreen original row without changing the selection",
            )
        elif effect != "grid-gesture":
            require(old == new, f"{cell.name}: read/refusal changed the original Grid")


def check_released(desktop, evidence, name, peer):
    held = [
        key
        for key in (0x01, 0x02, 0x10, 0x11, 0x12, 0x1B, 0x5B, 0x5C)
        if desktop.user.GetAsyncKeyState(key) < 0
    ]
    record = {
        "heldKeys": held,
        "foregroundHwnd": desktop.foreground(),
        "monotonicNs": perf_counter_ns(),
        "nextRequest": peer.next_id,
    }
    try:
        install.save(evidence / f"{name}-desktop.json", record)
    except (OSError, ValueError) as error:
        if not held:
            raise
        failure = smoke.InputReleaseUnconfirmed(f"{name}: physical input remained pressed")
        failure.__notes__ = [f"release evidence: {type(error).__name__}"]
        raise failure from error
    if held:
        raise smoke.InputReleaseUnconfirmed(f"{name}: physical input remained pressed")


@contextmanager
def released(desktop, evidence, name, peer):
    """Prove the physical release once, on the success and on the failure path alike."""
    failure = None
    try:
        yield
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            check_released(desktop, evidence, name, peer)
        except smoke.InputReleaseUnconfirmed as error:
            if failure is not None:
                error.__notes__ = [
                    *getattr(error, "__notes__", ()), f"scenario: {type(failure).__name__}: {failure}"
                ]
            raise
        except (OSError, ValueError) as error:
            if failure is None:
                raise
            failure.__notes__ = [
                *getattr(failure, "__notes__", ()), f"release evidence: {type(error).__name__}"
            ]


def check_drag_effect(cell, action, before, after, packets):
    effect = cell.effect
    evidence = action["result"]
    route = evidence["route_evidence"]
    edges = [
        packet for packet in packets if packet["kind"] != "move" and "wheel" not in packet["kind"]
    ]
    require(
        [packet["kind"] for packet in edges] == ["left-down", "left-up"]
        and all(packet["signature"] == SIGNATURE and packet["mapped"] for packet in edges)
        and edges[0]["left"] is True
        and edges[1]["left"] is False
        and position(edges[-1]) == route["final_pointer"]
        and evidence["cleanup"]["pointer_cleanup"]["left_button_released"] is True
        and evidence["dispatch_outcome"] == "dropped",
        f"{cell.name}: missing original signed drag delivery/release",
    )
    moves = [
        packet
        for packet in packets
        if edges[0]["seq"] < packet["seq"] < edges[1]["seq"] and packet["kind"] == "move"
    ]
    require(
        moves and all(packet["signature"] == SIGNATURE and packet["left"] for packet in moves),
        "original held motion was not signed",
    )
    old, new = before["pointer"]["drag"], after["pointer"]["drag"]
    require(
        position(edges[0]) == old["start"]
        and position(edges[1]) == old["end"]
        and new["drops"] == old["drops"] + 1
        and new["targetContent"] == f"Token {new['drops']}"
        and new["effect"] == "move"
        and not new["captured"]
        and not new["threshold"],
        "the original drag target did not accept one actual drop",
    )
    if effect == "shaped-drag":
        waypoint = cell.expected
        require(
            any(position(packet) == {"x": waypoint["x"], "y": waypoint["y"]} for packet in moves)
            and waypoint in route["hold_points"]
            and max(route["execution"]["hold_ms"]) >= waypoint["hold_ms"],
            "non-collinear held waypoint was not observed",
        )
    else:
        require(
            all(position(packet)["y"] == old["start"]["y"] for packet in moves),
            "straight-control route did not stay straight",
        )


async def tool(peer, name, **arguments):
    request, data, envelope = await smoke.call(peer, name, arguments)
    require(
        bool(envelope) and "error" not in envelope and bool(data),
        f"{name}: no ordinary MCP tool data",
    )
    return request, data


def check_admission(data, source, plan, name):
    if plan["schema"] == SCHEMA:
        issue = smoke.validation_error(data, source)
        require(issue is None, f"{name}: {issue}: {data}")
    else:
        require(
            data.get("status") == "PASS"
            and data.get("can_run") is True
            and data.get("plan_source") == source
            and not data.get("run_id")
            and data.get("run_created") is not True
            and data.get("validation_errors") == [],
            f"{name}: retained v1 did not pass validation without execution",
        )


MAX_WAITS = 2


def wait_finished(reply, run_id):
    require(reply.get("run_id") == run_id, "wait belongs to another run")
    if reply.get("final") is True:
        return True
    require(reply.get("final") is False and reply.get("status") == "BLOCKED"
            and reply.get("reason") == "runtime smoke wait timed out" and reply.get("contaminated") is not True,
            "wait did not return a pending run or a terminal reply")
    return False


async def terminal_result(peer, run_id, row, *, wait_ms=30_000):
    requests = row["waitRequests"] = []
    for _ in range(MAX_WAITS):
        request, waited = await tool(peer, WAIT, run_id=run_id, timeout_ms=wait_ms)
        requests.append(request)
        if wait_finished(waited, run_id):
            row["resultRequest"], result = await tool(peer, smoke.RESULT, run_id=run_id)
            require(result.get("run_id") == run_id and result.get("final") is True
                    and waited["result"]["status"] == result["status"], "durable read did not reach the matching terminal result")
            return result
    raise ValueError("durable run did not finish within the observation budget")


async def execute(peer, project, evidence, plan, name, mode, index, *, cleanup_blocked=False):
    path = project / f"{name}.json"
    install.save(path, plan)
    (evidence / path.name).write_bytes(path.read_bytes())
    index["plan"] = path.name
    source = smoke.plan_source(path, "json") if mode == "file" else None
    args = {"plan_path": str(path)} if mode == "file" else {"plan": plan}
    index["validationRequest"], admitted = await tool(peer, smoke.VALIDATE, **args)
    check_admission(admitted, source, plan, name)
    entry = {"file": smoke.RUN, "start": START, "direct": DIRECT}[mode]
    started = perf_counter_ns()
    index["runRequest"], result = await tool(peer, entry, **args)
    run_id = result.get("run_id")
    if cleanup_blocked:
        check_cleanup_contamination(result, source, plan, name)
        index.update(runId=None, route=entry, status="BLOCKED")
        return result, None
    if mode != "direct":
        require(bool(run_id), f"{name}: no run ID for the original request")
        require(
            result.get("status") == "RUNNING" and result.get("final") is False,
            f"{name}: non-durable admission",
        )
        if mode == "file":
            check_admission(result.get("validation", {}), source, plan, name)
        result = await terminal_result(peer, run_id, index)
        index["executionNs"] = perf_counter_ns() - started
    index.update(runId=run_id, route=entry, plan=path.name, status=result.get("status"))
    return result, run_id


class PointerOracle(Oracle):
    commands = ("pointer-sample", "close-pointer-menu")


class ActionOwned(Owned):
    MAX = 512


@asynccontextmanager
async def started_fixture(peer, launch):
    request, started = await tool(peer, "start_debug", **launch, stealth_mode=False)
    require(started.get("success") is True, "debugger did not admit its fixture")
    try:
        yield request
    finally:
        try:
            with smoke.cleanup_step("stop fixture"):
                _, stopped = await tool(peer, "stop_debug")
                require(stopped.get("success") is True, "ordinary owner did not stop its fixture")
        finally:
            with smoke.cleanup_step("check fixture debugger state"):
                require((await smoke.idle(peer))["state"] == "idle", "fixture debugger did not return to idle")


@asynccontextmanager
async def bound_receiver(receiver, desktop, fixtures, name):
    async with started_fixture(receiver.peer, receiver.launch) as request:
        fixtures[name] = {**await receiver.bind(desktop), "launchRequest": request}
        yield
    await wait_retired(receiver.identity)


DRAG_NAMES = ("drag-zero-distance", "drag-straight", "drag-shaped-hold", "drag-protected")


def drag_cells(snapshot):
    start, end = (snapshot["pointer"]["drag"][key] for key in ("start", "end"))
    waypoint = {"x": (start["x"] + end["x"]) // 2, "y": start["y"] + 15, "hold_ms": 1500}
    base = {"kind": "ui.drag", "source": {"selector": {"automation_id": "OwnedDragSource"}},
            "drop": {"selector": {"automation_id": "OwnedDragTarget"}}, "duration_ms": 350}
    return (
        Cell(DRAG_NAMES[0], {"kind": "ui.drag", "source": {"point": start}, "path": [start]},
                     status="BLOCKED", action_status="BLOCKED"),
        Cell(DRAG_NAMES[1], {**base, "path": [start, end]}, "straight-drag"),
        Cell(DRAG_NAMES[2], {**base, "path": [start, waypoint, end]}, "shaped-drag", "direct", expected=waypoint),
        Cell(DRAG_NAMES[3], {**base, "path": [start, waypoint, end], "input_policy": RELAX},
                     status="BLOCKED", action_status="BLOCKED", protected=True, classification="REQUIRES_GLOBAL_INPUT"),
    )


class Receiver:
    def __init__(self, peer, owned, directory, evidence, program, profile, *, nonce):
        self.peer, self.owned, self.directory, self.evidence = peer, owned, directory, evidence
        self.nonce = nonce
        self.launch = {
            "program": str(program),
            "cwd": str(program.parent),
            "pre_build": False,
            "stop_at_entry": False,
            "env": {**profile, "NATIVE_DISCOVERY_ORACLE_DIR": str(directory)},
        }
        self.oracle = (
            GestureOracle(directory)
            if profile is GRID_PROFILE
            else KeyboardSnapshotOracle(directory)
            if profile is KEYBOARD
            else PointerOracle(directory)
        )
        self.command = (
            "virtual-grid-sample"
            if profile is GRID_PROFILE
            else "snapshot-sample"
            if profile is KEYBOARD
            else "pointer-sample"
        )
        self.embedded = profile is GRID_PROFILE or profile is KEYBOARD
        self.bound = self.identity = None

    async def bind(self, desktop):
        self.bound = await wait_for_phase(
            self.oracle, "main", required=("main",), next_request=self.peer.next_id
        )
        pid, birth, hwnd = incarnation(self.bound)
        self.owned.capture()
        (self.identity,) = (
            identity
            for identity, row in self.owned.rows.items()
            if row["pid"] == pid and row["role"] == "debuggee"
        )
        require(
            Owned.live(self.identity) is not None
            and desktop.owner(int(hwnd)) == pid
            and abs(self.identity[1] - (int(birth) / 10_000_000 - 62_135_596_800)) < 1,
            "fixture publisher is not the original live debugger descendant",
        )
        return {"pid": pid, "birthTicks": birth, "hwnd": hwnd}

    async def sample(self, label, *, command=None):
        action = command or self.command
        if isinstance(self.oracle, GestureOracle):
            raw = await self.oracle.sample(self.bound, {}, label, action)
            grid(raw)
            require(
                raw["virtualGrid"]["gestures"]["nonce"] == self.nonce,
                "wrong Grid observation nonce",
            )
        else:
            sequence = self.oracle.send(action)
            async with asyncio.timeout(10):
                while True:
                    if self.embedded:
                        raw = read_observation(self.directory)
                    else:
                        try:
                            raw = json.loads((self.directory / "pointer.json").read_bytes())
                        except (FileNotFoundError, PermissionError):
                            raw = None
                    if raw and raw.get("seq") == sequence:
                        break
                    await asyncio.sleep(0.04)
            if self.embedded:
                require(
                    incarnation(state(raw, required=("main",))) == incarnation(self.bound),
                    "receiver incarnation changed",
                )
            else:
                raw = {"pointer": raw}
        if "pointer" in raw:
            pointer = raw["pointer"]
            require(
                (pointer["pid"], pointer["processStartTicks"], pointer["hwnd"])
                == incarnation(self.bound),
                "pointer journal changed receiver",
            )
        require(
            self.identity is not None and Owned.live(self.identity) is not None,
            "sample came from a retired fixture",
        )
        if label is not None:
            self.publish_sample(label, raw)
        return raw

    def publish_sample(self, label, raw):
        install.save(self.evidence / f"{label}.json", {
            "nextRequest": self.peer.next_id,
            "monotonicNs": perf_counter_ns(),
            "observation": raw,
        })

    async def observe_invoke(self, name, running):
        async with asyncio.timeout(17):
            while True:
                observed = await self.sample(None)
                require(not running.done(), "baseline retired before the independent receiver read")
                clicks = observed["pointer"]["buttonClicks"]
                require(clicks in (0, 1), "baseline invoked the receiver more than once")
                if clicks == 1:
                    self.publish_sample(name + "-after", observed)
                    return observed
                await asyncio.sleep(0.04)

    async def confirm_retired(self):
        if self.identity is None:
            raise ValueError("no original fixture identity to retire")
        await confirm_retired(self.peer, self.identity)


async def wait_retired(identity):
    async with asyncio.timeout(8):
        while Owned.live(identity) is not None:
            await asyncio.sleep(0.04)


async def confirm_retired(peer, identity):
    await wait_retired(identity)
    require(
        (await smoke.idle(peer))["state"] == "idle",
        "retired fixture did not return its debugger to idle",
    )


async def foreign_sample(decoy, evidence, label, peer):
    sampled = await decoy.bracket()
    install.save(
        evidence / f"{label}-decoy.json",
        {"nextRequest": peer.next_id, "monotonicNs": perf_counter_ns(), "observation": sampled[1]},
    )
    return sampled


async def observe_cell(receiver, decoy, desktop, project, evidence, cell, rows):
    name = cell.name
    row = rows[name] = {"action": cell.action, "expectedStatus": cell.status}
    before = await receiver.sample(name + "-before")
    untouched = await foreign_sample(decoy, evidence, name + "-before", receiver.peer)
    with released(desktop, evidence, name, receiver.peer):
        run = execute(receiver.peer, project, evidence, cell.plan(), name, cell.route, row)
        if cell.effect == "shaped-drag":
            pending = asyncio.create_task(run)
            waypoint = {axis: cell.expected[axis] for axis in ("x", "y")}
            held = []
            try:
                while not pending.done():
                    live = await receiver.sample(None)
                    pointer = live["pointer"]
                    if (
                        pointer["cursor"] == waypoint
                        and desktop.left_down()
                        and pointer["drag"]["captured"]
                    ):
                        held.append({"monotonicNs": perf_counter_ns(), "observation": live})
                result, run_id = await pending
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                install.save(evidence / f"{name}-held.json", held)
            require(
                len(held) > 1
                and held[-1]["monotonicNs"] - held[0]["monotonicNs"] >= 350_000_000
                and all(
                    record["observation"]["pointer"]["drag"]["drops"]
                    == before["pointer"]["drag"]["drops"]
                    for record in held
                ),
                "the receiver did not observe a sustained non-collinear hold before the drop",
            )
        else:
            result, run_id = await run
        after = await receiver.sample(name + "-after")
        foreign_after = await foreign_sample(decoy, evidence, name + "-after", receiver.peer)
        unchanged_decoy(untouched, foreign_after, receiver.bound)
    cleanup = result.get("cleanup")
    require(result.get("run_id") == run_id and isinstance(cleanup, dict) and cleanup.get("status") == "PASS"
            and cleanup.get("failures") == [], f"{name}: run or cleanup not confirmed ({result.get('reason')})")
    (case,) = result["cases"]
    (terminal,) = case["transitions"]
    require(terminal["id"] == name and not any(
        item.get("outcome_unknown") or item.get("delivery") == "Unknown" for item in terminal["actions"]
    ), f"{name}: wrong transition or uncertain delivery")
    try:
        transition, action = check_result(cell, result, run_id)
        check_effect(cell, action, before, after, receiver.nonce)
        check_probe_values(cell, transition, before, after)
    except (ValueError, KeyError, TypeError, IndexError) as error:
        row.update(observed=False, transitionStatus=terminal["status"], failure=str(error))
        return False
    row.update(
        observed=True,
        transitionStatus=transition["status"],
        actionStatus=action.get("status"),
        probeStatuses={
            phase: {probe["name"]: probe["status"] for probe in probes}
            for phase, probes in transition["probes"].items()
        },
    )
    if cell.effect == "right":
        closed = await receiver.sample(name + "-menu-closed", command="close-pointer-menu")
        require(
            closed["pointer"]["menuOpen"] is False, "fixture menu did not close on its own control"
        )
    elif cell.name == "grid-right-row":
        closed = await receiver.sample(name + "-menu-closed", command="close-virtual-grid-menu")
        require(
            not grid(closed)["gestures"]["menuOpen"],
            "fixture Grid menu did not close on its own control",
        )
    return True


async def headless(peer, project, evidence, rows):
    marker = project / "headless-sentinel.json"
    install.save(marker, {"marker": "unchanged"})
    (evidence / "sentinel-before.json").write_bytes(marker.read_bytes())
    for name, operands, mode in HEADLESS_ROWS:
        witness = ProbeCheck(
            {
                "kind": "file.json",
                "name": "sentinel",
                "path": str(marker),
                "jsonpath": "$.marker",
                "expected": "unchanged",
            }
        )
        cell = Cell(name, operands, route=mode, probes=(witness,))
        row = rows[name] = {}
        result, run_id = await execute(peer, project, evidence, cell.plan(), name, mode, row)
        transition, action = check_result(cell, result, run_id)
        require(
            action["route"] == ("wait" if operands["kind"] == "wait" else "noop")
            and [transition["probes"][phase][0]["value"] for phase in ("before", "after")]
            == ["unchanged"] * 2
            and json.loads(marker.read_bytes()) == {"marker": "unchanged"},
            "headless action changed its phase witnesses",
        )
        if operands["kind"] == "wait":
            check_wait_duration(name, action, operands, row["executionNs"])
        row["observed"] = True
    for label, value in WAIT_REFUSALS:
        name = f"wait-refuses-{label}"
        cell = Cell(name, {"kind": "wait", "idle_ms": value})
        plan = cell.plan()
        deadline = label == "ceiling"
        if deadline:
            plan["budgets"] = {"max_elapsed_seconds": 1}
        row = rows[name] = {}
        result, run_id = await execute(peer, project, evidence, plan, name, "file", row)
        check_wait_refusal(name, result, run_id, deadline=deadline)
        row["observed"] = True
    (evidence / "sentinel-after.json").write_bytes(marker.read_bytes())


def check_wait_duration(name, action, operands, elapsed_ns, *, reference=False):
    requested = int(operands.get("idle_ms", 0))
    normalized, duration = action.get("idle_ms"), action.get("duration_ms")
    require(type(normalized) is int and normalized == requested, f"{name}: normalized wait differs from request")
    # The frozen wheel schedules and reports on coarse Windows ticks. The observer uses a separate clock.
    tick = WAIT_TICK_MS if reference else 0
    floor = max(WAIT_MINIMUM_MS, requested - 2 * WAIT_TICK_MS) if requested else 0
    require(type(duration) is int and duration >= floor, f"{name}: reported wait below {floor} ms")
    require(type(elapsed_ns) is int and elapsed_ns >= max(floor, duration - tick) * 1_000_000,
            f"{name}: wait exceeds its observed execution interval")


def check_wait_refusal(name, result, run_id, *, deadline):
    require(
        result.get("run_id") == run_id and result["cleanup"]["status"] == "PASS",
        f"{name}: wait lost its original run or clean completion",
    )
    if deadline:
        require(
            result["status"] == "IMPASSE"
            and result["reason"] == "elapsed time budget exhausted"
            and result["action_count"] == 0
            and not any(tr["actions"] for case in result["cases"] for tr in case["transitions"]),
            f"{name}: admitted oversized wait did not expire before completing",
        )
        return
    (case,) = result["cases"]
    (transition,) = case["transitions"]
    (action,) = transition["actions"]
    require(
        result["status"] == case["status"] == transition["status"] == action["status"] == "BLOCKED"
        and case["id"] == transition["id"] == name
        and action["kind"] == "wait"
        and action["reason"] == "invalid wait duration",
        f"{name}: missing typed invalid wait action",
    )


def check_cleanup_contamination(result, source, plan, name):
    require(
        result.get("status") == "BLOCKED"
        and result.get("contaminated") is True
        and result.get("reason") == "runtime smoke cleanup is unconfirmed"
        and result.get("run_created") is False
        and result.get("run_id") is None,
        "later no-op did not refuse contaminated cleanup before allocating a run",
    )
    check_admission(result.get("validation", {}), source, plan, name)


PROFILE_TEARDOWN = "isolated_profile.teardown"
CLEANUP_PROFILE_CASE = "cleanup-profile-teardown"
CLEANUP_CONTROL = "cleanup-profile-teardown-following-noop"
CLEANUP_PROFILE_ROWS = (
    ("cleanup-profile-teardown-explicit", "isolated"),
    ("cleanup-profile-teardown-default", "auto"),
)


def cleanup_profile_plans():
    plan = Cell(CLEANUP_PROFILE_CASE, NOOP).plan()
    plan["cleanup"] = {
        "steps": [
            {"kind": PROFILE_TEARDOWN},
            {"kind": PROFILE_TEARDOWN, "profile": "isolated"},
        ]
    }
    return {CLEANUP_PROFILE_CASE: plan, CLEANUP_CONTROL: Cell(CLEANUP_CONTROL, NOOP).plan()}


def check_profile_refusal(result, run_id):
    (case,) = result["cases"]
    (transition,) = case["transitions"]
    (action,) = transition["actions"]
    require(
        result["run_id"] == run_id
        and result["status"] == "FAIL"
        and case["id"] == transition["id"] == CLEANUP_PROFILE_CASE
        and case["status"] == transition["status"] == action["status"] == "PASS"
        and action["kind"] == "ui.noop",
        "profile teardown refusal must be a cleanup failure after an ordinary passing action",
    )
    cleanup = result["cleanup"]
    require(
        cleanup["status"] == "FAIL"
        and cleanup["isolated_profiles_torn_down"] == 0
        and cleanup["attempted"] == [f"{PROFILE_TEARDOWN}:{p}" for _, p in CLEANUP_PROFILE_ROWS]
        and len(cleanup["failures"]) == len(CLEANUP_PROFILE_ROWS),
        "teardown did not retain both profile attempts in reverse order",
    )
    for failure in cleanup["failures"]:
        refused = failure["result"]
        require(
            failure["kind"] == PROFILE_TEARDOWN
            and refused["status"] == "BLOCKED"
            and failure["reason"] == refused["reason"] == f"adapter unavailable: {PROFILE_TEARDOWN}"
            and refused["requested"]["adapter"] == PROFILE_TEARDOWN,
            "profile cleanup was not the known unavailable-adapter refusal",
        )


async def profile_refusal(peer, project, evidence, rows):
    name = CLEANUP_PROFILE_CASE
    row = rows[name] = {}
    plans = cleanup_profile_plans()
    before = await smoke.idle(peer)
    require(before["state"] == "idle", "profile refusal must run without a live target")
    result, run_id = await execute(peer, project, evidence, plans[name], name, "file", row)
    after = await smoke.idle(peer)
    check_profile_refusal(result, run_id)
    require(after["state"] == "idle", "unavailable teardown changed the idle debugger")
    row.update(observed=True, beforeState=before, afterState=after)
    for index, (detail, profile) in enumerate(CLEANUP_PROFILE_ROWS):
        rows[detail] = {
            "observed": True,
            "status": "BLOCKED",
            "parent": name,
            "runId": run_id,
            "profile": profile,
            "attemptIndex": index,
        }
    control = rows[CLEANUP_CONTROL] = {}
    await execute(
        peer,
        project,
        evidence,
        plans[CLEANUP_CONTROL],
        CLEANUP_CONTROL,
        "file",
        control,
        cleanup_blocked=True,
    )
    control.update(observed=True, previousRunId=run_id)


async def baseline_owned(receiver, decoy, desktop, project, evidence, rows):
    cell = Cell(
        "baseline-owned-invoke",
        {"kind": "ui.invoke", "selector": BUTTON},
        "invoke",
        "file",
        protected=True,
        classification="APP_DISPATCH_SAFE",
    )
    row: dict = {"expectedStatus": "PASS"}
    rows[cell.name] = row
    gates = {phase: project / f"{phase}-action-gate.json" for phase in ("before", "after")}
    app = {"name": "installed-action-observer"}
    declaration = {
        "schema": "netcoredbg.runtime_smoke.diagnostics.v1",
        "app": app,
        "status": "PASS",
        "observations": [],
        "redaction": {"omit_fields": ["raw_tree"]},
    }
    probes = tuple(
        ProbeCheck(
            {
                "kind": "app_diagnostics",
                "name": f"{phase}-witness",
                "phase": phase,
                **declaration,
                "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 8192},
                "wait_json": {
                    "path": str(gate),
                    "condition": {"jsonpath": "$.status", "expected": "PASS"},
                    "timeout_ms": 20_000,
                    "poll_interval_ms": 50,
                },
            }
        )
        for phase, gate in gates.items()
    )
    cell = Cell(
        cell.name,
        cell.action,
        cell.effect,
        cell.route,
        protected=True,
        classification=cell.classification,
        probes=probes,
    )
    plan = cell.plan()
    plan["baseline"] = {
        "steps": [
            {"id": "new-fixture", "kind": "isolated_profile.launch", "launch": receiver.launch}
        ]
    }
    plan["cleanup"] = {
        "steps": [
            {"kind": "debug.stop"},
            {"kind": "ui.disconnect"},
            {"kind": "process.registry.assert_empty"},
        ]
    }
    require(
        (await smoke.idle(receiver.peer))["state"] == "idle", "baseline launch did not start idle"
    )
    task = asyncio.create_task(
        execute(receiver.peer, project, evidence, plan, cell.name, cell.route, row)
    )
    try:
        with released(desktop, evidence, cell.name, receiver.peer):
            row["fixture"] = await receiver.bind(desktop)
            before = await receiver.sample(cell.name + "-before")
            untouched = await foreign_sample(decoy, evidence, cell.name + "-before", receiver.peer)
            require(
                before["pointer"]["buttonClicks"] == 0 and not task.done(),
                "baseline action crossed the unopened before gate",
            )
            install.save(gates["before"], declaration)
            after = await receiver.observe_invoke(cell.name, task)
            foreign_after = await foreign_sample(decoy, evidence, cell.name + "-after", receiver.peer)
            unchanged_decoy(untouched, foreign_after, receiver.bound)
            require(not task.done(), "baseline retired before the independent receiver read")
            install.save(gates["after"], declaration)
            result, run_id = await task
        _, action = check_result(cell, result, run_id)
        check_effect(cell, action, before, after, receiver.nonce)
        (launch,) = result["baseline"]["steps"]
        cleanup = result["cleanup"]
        require(
            launch["id"] == "new-fixture"
            and launch["kind"] == "isolated_profile.launch"
            and launch["status"] == "PASS"
            and launch["result"]["result"]["success"] is True
            and cleanup["attempted"]
            == ["ui.disconnect", "debug.stop:graceful", "process.registry.assert_empty"]
            and cleanup["debug_stop"]["status"] == "PASS"
            and cleanup["process_registry_after"] == 0,
            "baseline launch or reverse ordered UI/debug/registry cleanup was not confirmed",
        )
        await receiver.confirm_retired()
        survived = await foreign_sample(decoy, evidence, cell.name + "-cleanup", receiver.peer)
        unchanged_decoy(foreign_after, survived, receiver.bound, after_retirement=True)
        row.update(observed=True, actionStatus=action["status"], cleanup=cleanup["attempted"])
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


RELAUNCH = "v1-relaunch-window"


def check_relaunch(result):
    expected = ["launch", "ui.ensure_connected", "ui.text.assert", "debug.stop", "launch", "ui.text.assert"]
    steps = result["completed_steps"]
    require(
        result["status"] == result["cleanup"]["status"] == "PASS"
        and not result["failed_assertions"]
        and [step["name"] for step in steps] == expected
        and all(step["status"] == "PASS" for step in steps),
        "v1 did not stop and relaunch under the same plan",
    )
    for step, label in ((steps[2], "Pointer target"), (steps[5], "Invoke Me")):
        require(step["result"]["matched"] is True and label in step["result"]["text"],
                "v1 used a window from a different launch")


def relaunch_plan(program, wpf_fixture, directory):
    return {
        "schema": "netcoredbg.runtime_smoke.v1",
        "name": RELAUNCH,
        "launch": {
            "program": str(program), "cwd": str(program.parent), "pre_build": False,
            "env": {**POINTER, "NATIVE_DISCOVERY_ORACLE_DIR": str(directory)},
        },
        "steps": [
            {"op": "ui.text.assert", "args": {"selector": BUTTON, "contains": "Pointer target"}},
            {"name": "debug.stop", "args": {"mode": "graceful"}},
            {"op": "launch", "args": {"program": str(wpf_fixture), "cwd": str(wpf_fixture.parent), "pre_build": False}},
            {"op": "ui.text.assert", "args": {"selector": {"automation_id": "btnInvoke"}, "contains": "Invoke Me"}},
        ],
        "teardown": {"stop_debug": "graceful"},
    }


async def observe_relaunch(peer, program, wpf_fixture, scratch, project, evidence, report):
    directory = scratch / RELAUNCH
    directory.mkdir()
    plan = relaunch_plan(program, wpf_fixture, directory)
    row = report["rows"][RELAUNCH] = {"observed": False}
    try:
        result, _ = await execute(peer, project, evidence, plan, RELAUNCH, "file", row)
        check_relaunch(result)
    except (ValueError, KeyError, IndexError, TypeError) as error:
        row["failure"] = str(error)
        report["issues"].append(f"{RELAUNCH}: {error}")
    else:
        row["observed"] = True
    retired = await smoke.idle(peer)
    row["idleRequest"] = retired["requestId"]
    require(retired["state"] == "idle", "second launch did not return to idle")


def v1_invoke_plan():
    return {
        "schema": "netcoredbg.runtime_smoke.v1",
        "name": "v1-mixed-invoke-assert",
        "actions": [{"op": "ui.invoke", "selector": BUTTON}],
        "assertions": [
            {"name": "ui.text.assert", "args": {"selector": BUTTON, "contains": "Pointer target"}}
        ],
    }


async def v1_invoke(receiver, decoy, desktop, project, evidence, rows):
    name = "v1-mixed-invoke-assert"
    row = rows[name] = {}
    before = await receiver.sample(name + "-before")
    foreign_before = await foreign_sample(decoy, evidence, name + "-before", receiver.peer)
    with released(desktop, evidence, name, receiver.peer):
        result, run_id = await execute(
            receiver.peer, project, evidence, v1_invoke_plan(), name, "file", row
        )
        after = await receiver.sample(name + "-after")
        foreign_after = await foreign_sample(decoy, evidence, name + "-after", receiver.peer)
        unchanged_decoy(foreign_before, foreign_after, receiver.bound)
    invoke, assertion = result["completed_steps"]
    require(
        result["run_id"] == run_id
        and result["status"] == "PASS"
        and not result["failed_assertions"]
        and (invoke["phase"], invoke["name"], invoke["status"]) == ("action", "ui.invoke", "PASS")
        and (assertion["phase"], assertion["name"], assertion["status"])
        == ("assertion", "ui.text.assert", "PASS")
        and invoke["result"]["invoked"] is True
        and assertion["result"]["matched"] is True
        and "Pointer target" in assertion["result"]["text"],
        "retained v1 did not complete the mixed op/named real UI steps",
    )
    check_effect(
        Cell(name, {"kind": "ui.invoke"}, "invoke"), invoke["result"], before, after, receiver.nonce
    )
    row.update(observed=True, actionStatus="PASS", assertionStatus="PASS")


CUE_NAMES = tuple(
    "Fixture cue " + number
    for number in (
        "one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen "
        "seventeen eighteen nineteen twenty twenty-one twenty-two twenty-three twenty-four"
    ).split()
)
CUE_GRID = {"automation_id": "dataGrid"}
CUE_SOURCE, CUE_TARGET = CUE_NAMES[1], CUE_NAMES[18]


def held_cells():
    path = [{"relative_to": name, "x": 0.5, "y": 0.5} for name in ("source", "drop")]
    source = {"selector": CUE_GRID, "row_identity": CUE_SOURCE}
    viewport = {
        "kind": "ui.grid.viewport",
        "name": "cue-viewport",
        "selector": CUE_GRID,
        "identity": {"column": "Phrase"},
    }
    selected = {
        "kind": "ui.grid.select_row",
        "selector": CUE_GRID,
        "row": {"identity": CUE_SOURCE},
        "identity": {"column": "Phrase"},
        "columns": ["Phrase"],
    }
    cancel = {
        "kind": "ui.drag",
        "source": source,
        "path": path,
        "drop": {"selector": CUE_GRID, "row_identity": CUE_NAMES[4]},
        "identity": {"column": "Phrase"},
        "cancel": {"key": "escape"},
        "expect": {"no_op": True, "no_op_reason": "cancelled"},
        "duration_ms": 650,
    }
    drag = {
        "kind": "ui.drag",
        "source": source,
        "path": path,
        "identity": {"column": "Phrase"},
        "drop": {
            "selector": CUE_GRID,
            "row_identity": CUE_TARGET,
            "ensure_visible": True,
            "max_scrolls": 12,
            "scroll_settle_ms": 250,
            "columns": ["Phrase"],
        },
        "duration_ms": 650,
        "expect": {"selected_payload_preserved": True},
    }
    return (
        Cell("held-grid-select-source", selected),
        Cell(
            "drag-escape-no-reorder",
            cancel,
            probes=(ProbeCheck({**viewport, "expect": {"identity_order_preserved": True}}),),
        ),
        Cell(
            "drag-held-grid-reveal",
            drag,
            probes=(
                ProbeCheck({**viewport, "expect": {"row_count_preserved": True}}),
                ProbeCheck(
                    property_probe(
                        "cue-drop-receipt", {"automation_id": "txtOutput"}, "text", phase="after"
                    )
                ),
            ),
        ),
    )


def require_cancelled_selection(probes):
    for phase in ("before", "after"):
        selected = probes[phase][0]["value"]["selected_rows"]
        require([row["identity"] for row in selected] == [CUE_SOURCE],
                "cancelled drag changed the selected payload")


def check_cue_effect(name, action, probes, before, after, held):
    if name == "held-grid-select-source":
        require(
            before == after and action["result"]["confirmed_selection"] is True,
            "the source row was not selected without a reorder",
        )
        return
    evidence = action["result"]
    route = evidence["route_evidence"]
    require(
        held and evidence["cleanup"]["pointer_cleanup"]["left_button_released"] is True,
        "original WPF fixture did not hold and release one drag",
    )
    if name == "drag-escape-no-reorder":
        require_cancelled_selection(probes)
        require(
            before == after
            and evidence["dispatch_outcome"] == "aborted"
            and evidence["cancel"] == {"key": "escape", "sent": True}
            and evidence["no_op"]["reason"] == "cancelled"
            and probes["after"][0]["comparison"]["identity_order_preserved"] is True,
            "Escape did not leave the receiver file and visible order unchanged",
        )
        return
    reveal = evidence["drop_ensure_visible_result"]
    original = [entry["identity"] for entry in probes["before"][0]["value"]["visible_rows"]]
    require(
        CUE_SOURCE in original
        and CUE_TARGET not in original
        and reveal["already_visible"] is False
        and reveal["attempts"]
        and route["target_identity"] == CUE_TARGET
        and route["resolved_direction"] == "down"
        and evidence["selected_payload"]
        == {"before": [CUE_SOURCE], "after": [CUE_SOURCE], "preserved": True}
        and evidence["dispatch_outcome"] == "dropped",
        "held route did not establish the actual offscreen target and selected payload",
    )
    prefix = f"drag-reorder={CUE_SOURCE}->{CUE_TARGET};selected={CUE_SOURCE};order="
    require(after.startswith(prefix), "the fixture did not publish its own drop on the exact cue")
    actual = after.removeprefix(prefix).split(">")
    expected = list(CUE_NAMES)
    expected.remove(CUE_SOURCE)
    expected.insert(expected.index(CUE_TARGET) + 1, CUE_SOURCE)
    receipt = probes["after"][1]["value"]
    require(
        actual == expected
        and receipt.startswith(
            f"WpfWorkflow DragReorder sourceIdentity={CUE_SOURCE} targetIdentity={CUE_TARGET} "
        )
        and "edgeScrollDirection=down " in receipt
        and f"dropOriginTarget={CUE_TARGET} dropBoundsTarget={CUE_TARGET} " in receipt
        and receipt.endswith("orderFingerprint=" + ">".join(actual)),
        "receiver status and persisted file did not prove the single move and edge scroll",
    )


class GuiThreadInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("flags", wintypes.DWORD),
                *((name, wintypes.HWND) for name in ("active", "focus", "capture", "menu", "move", "caret")),
                ("caretBounds", wintypes.RECT)]


def covering_window(desktop, target, point):
    user = desktop.user
    user.GetTopWindow.argtypes = (wintypes.HWND,)
    user.GetTopWindow.restype = wintypes.HWND
    user.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
    user.GetWindow.restype = wintypes.HWND
    dwm = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
    dwm.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.DWORD)
    hwnd = user.GetTopWindow(None)
    rect, cloaked = wintypes.RECT(), wintypes.DWORD()
    for _ in range(1024):
        if hwnd == target:
            return None
        if not hwnd:
            break
        if (user.IsWindowVisible(hwnd) and user.GetWindowRect(hwnd, ctypes.byref(rect))
                and rect.left <= point.x < rect.right and rect.top <= point.y < rect.bottom
                and (dwm(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) or not cloaked.value)):
            name = create_unicode_buffer(256)
            user.GetClassNameW(hwnd, name, len(name))
            return {"hwnd": hwnd, "class": name.value, "pid": desktop.owner(hwnd),
                    "thread": user.GetWindowThreadProcessId(hwnd, None),
                    "bounds": [rect.left, rect.top, rect.right, rect.bottom]}
        hwnd = user.GetWindow(hwnd, 2)
    return {"unresolved": True}


def observe_capture(desktop, hwnd):
    user = desktop.user
    info = GuiThreadInfo(size=ctypes.sizeof(GuiThreadInfo))
    user.GetGUIThreadInfo.argtypes = (wintypes.DWORD, ctypes.POINTER(GuiThreadInfo))
    user.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user.IsWindowVisible.argtypes = (wintypes.HWND,)
    if not user.GetGUIThreadInfo(0, ctypes.byref(info)):
        return {"observed": False}
    name = create_unicode_buffer(256)
    capture = info.capture or 0
    if capture:
        user.GetClassNameW(capture, name, len(name))
    point = wintypes.POINT()
    user.GetPhysicalCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
    hit = user.WindowFromPoint(point) if user.GetPhysicalCursorPos(ctypes.byref(point)) else None
    return {"observed": True, "window": hwnd, "active": info.active, "focus": info.focus,
            "thread": user.GetWindowThreadProcessId(hwnd, None), "flags": info.flags,
            "capture": capture, "captureClass": name.value,
            "captureVisible": bool(capture and user.IsWindowVisible(capture)),
            "capturePid": desktop.owner(capture) if capture else 0,
            "captureThread": user.GetWindowThreadProcessId(capture, None) if capture else 0,
            "hit": hit, "point": [point.x, point.y] if hit else None,
            "cover": covering_window(desktop, hwnd, point) if hit else {"unresolved": True},
            "held": [key for key in (1, 2, 4, 5, 6, 16, 17, 18, 27, 91, 92) if user.GetAsyncKeyState(key) < 0]}


async def held_action(operation, desktop, identity, hwnd, evidence, name):
    held, changes = [], []
    pending = asyncio.create_task(operation)
    try:
        while not pending.done():
            require(Owned.live(identity) is not None and desktop.owner(hwnd) == identity[0],
                    "WPF receiver changed during the gesture")
            if desktop.left_down():
                require(desktop.foreground() == hwnd, "held input left its original foreground window")
                held.append(perf_counter_ns())
                current = observe_capture(desktop, hwnd)
                if not changes or changes[-1]["state"] != current:
                    changes.append({"sample": len(held) - 1, "state": current})
            await asyncio.wait({pending}, timeout=0.035)
        return await pending, held
    finally:
        try:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            install.save(evidence / f"{name}-custody.json", {"changes": changes, "heldSamplesNs": held})
        finally:
            if desktop.left_down():
                raise smoke.InputReleaseUnconfirmed(f"{name}: left button remained down after drag")


async def held_bracket(peer, desktop, decoy, evidence, name, identity, hwnd, mutable, run):
    bound = {"pid": identity[0], "windows": {"main": {"hwnd": str(hwnd)}}}

    def snapshot(phase, **extra):
        require(Owned.live(identity) is not None and desktop.owner(hwnd) == identity[0],
                "WPF receiver changed during the gesture")
        value = mutable.read_text(encoding="utf-8")
        install.save(evidence / f"{name}-{phase}.json", {
            "receiver": bound, "birth": identity[1], "file": value, "nextRequest": peer.next_id,
            "monotonicNs": perf_counter_ns(), **extra,
        })
        return value

    before = snapshot("before")
    untouched = await foreign_sample(decoy, evidence, name + "-before", peer)
    with released(desktop, evidence, name, peer):
        terminal, held = await held_action(run(), desktop, identity, hwnd, evidence, name)
        after = snapshot("after", heldSamplesNs=held, released=not desktop.left_down())
        foreign = await foreign_sample(decoy, evidence, name + "-after", peer)
        unchanged_decoy(untouched, foreign, bound)
    return terminal, before, after, held


async def observe_held(peer, owned, wpf_fixture, decoy, desktop, project, evidence, report, *, reference_run=None):
    owned.fixture = wpf_fixture
    mutable = project / "wpf-cue-order.txt"
    mutable.write_text("unmodified", encoding="utf-8")
    launch = {"program": str(wpf_fixture), "cwd": str(wpf_fixture.parent),
              "env": {"WPF_SMOKE_MUTABLE_FILE": str(mutable)}, "pre_build": False, "stop_at_entry": False}
    async with started_fixture(peer, launch) as start_id:
        window_text = desktop.user.GetWindowTextW
        window_text.argtypes = (wintypes.HWND, wintypes.LPWSTR, wintypes.INT)
        window_text.restype = wintypes.INT
        title = create_unicode_buffer(128)
        async with asyncio.timeout(15):
            while True:
                hwnd = desktop.foreground()
                pid = desktop.owner(hwnd)
                owned.capture()
                identities = [
                    key
                    for key, row in owned.rows.items()
                    if row["pid"] == pid and row["role"] == "debuggee"
                ]
                if (
                    identities
                    and window_text(hwnd, title, len(title))
                    and title.value == "WPF Smoke Test"
                ):
                    (identity,) = identities
                    break
                await asyncio.sleep(0.05)
        fixture = report["fixtures"]["held-drag"] = {
            "pid": pid, "birth": identity[1], "hwnd": hwnd, "launchRequest": start_id,
        }
        if reference_run is None:
            debug_id, debug_state = await tool(peer, smoke.STATE)
            require(debug_state.get("debuggeePid") == pid and Owned.live(identity) is not None,
                    "drag source PID is not the active debugger target")
            fixture["stateRequest"] = debug_id
        for cell in held_cells():
            name = cell.name
            row = report["rows"][name] = {}

            def run(cell=cell, row=row):
                if reference_run is not None:
                    return reference_run(peer, project, evidence, cell.plan(), cell.route, row)
                return execute(peer, project, evidence, cell.plan(), cell.name, cell.route, row)

            terminal, before, after, held = await held_bracket(
                peer, desktop, decoy, evidence, name, identity, hwnd, mutable, run,
            )
            if reference_run is None:
                try:
                    transition, action = check_result(cell, *terminal)
                    check_cue_effect(name, action, transition["probes"], before, after, held)
                except (ValueError, KeyError, IndexError, TypeError) as error:
                    row.update(observed=False, failure=str(error))
                    report["issues"].append(f"{name}: {error}")
                    break
                row["actionStatus"] = action["status"]
            row["observed"] = True
    await wait_retired(identity)


async def exercise(peer, owned, program, wpf_fixture, project, scratch, evidence, env, report, *, custody_only):
    nonce = uuid4().hex
    decoy_dir = scratch / "decoy"
    decoy_dir.mkdir()
    decoy = DecoyOracle(decoy_dir)
    foreign_env = {
        **env,
        **POINTER,
        **GRID_PROFILE,
        NONCE: nonce,
        "NATIVE_DISCOVERY_ORACLE_DIR": str(decoy_dir),
        "NATIVE_DISCOVERY_ROLE": "decoy",
        "NATIVE_DISCOVERY_PHYSICAL_CLICK_WITNESS": "1",
    }
    rows = report["rows"]
    if not custody_only:
        await headless(peer, project, evidence, rows)
    with (evidence / "decoy.stderr").open("xb") as stderr, DesktopWitness() as desktop:
        async with managed(
            [str(program.with_suffix(".exe"))],
            program.parent,
            foreign_env,
            stderr,
            report["decoyCleanup"],
            decoy_dir=decoy_dir,
        ):
            if not custody_only:
                for name, profile, cases in receiver_groups():
                    directory = scratch / name
                    directory.mkdir()
                    receiver = Receiver(peer, owned, directory, evidence, program, profile, nonce=nonce)
                    if profile is GRID_PROFILE:
                        receiver.launch["env"][NONCE] = nonce
                    async with bound_receiver(receiver, desktop, report["fixtures"], name):
                        if profile is DRAG:
                            cases = drag_cells(await receiver.sample("drag-geometry"))
                        for cell in cases:
                            if not await observe_cell(receiver, decoy, desktop, project, evidence, cell, rows):
                                report["issues"].append(f"{name}/{cell.name}: {rows[cell.name]['failure']}")
                                break
                        else:
                            if profile is POINTER:
                                await v1_invoke(receiver, decoy, desktop, project, evidence, rows)
                directory = scratch / "baseline"
                directory.mkdir()
                receiver = Receiver(peer, owned, directory, evidence, program, POINTER, nonce=nonce)
                await baseline_owned(receiver, decoy, desktop, project, evidence, rows)
            await observe_held(peer, owned, wpf_fixture, decoy, desktop, project, evidence, report)
            if not custody_only:
                await observe_relaunch(peer, program, wpf_fixture, scratch, project, evidence, report)
    require(
        exited_cleanly(report["decoyCleanup"]),
        "the unrelated fixture did not exit through its own command",
    )
    if not custody_only:
        await profile_refusal(peer, project, evidence, rows)


async def observe_actions(
    candidate: Path,
    stock: Path,
    provider_fixture: Path,
    scratch: Path,
    evidence: Path,
    *,
    wpf_fixture: Path,
    environment: dict[str, str] | None = None,
    custody_only: bool = False,
) -> dict:
    """Use the coordinator's installed host and its isolated Windows reservation."""
    require(
        sys.platform == "win32"
        and os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp",
        "the installed actions observer requires its hosted Windows executor",
    )
    candidate, stock, provider_fixture, wpf_fixture = (
        path.resolve(strict=True) for path in (candidate, stock, provider_fixture, wpf_fixture)
    )
    require(
        wpf_fixture.is_file() and wpf_fixture.name == "WpfSmokeApp.dll",
        "the drag receiver must be the published WpfSmokeApp DLL",
    )
    require(
        all(
            path.is_file()
            for path in (candidate, stock, provider_fixture, provider_fixture.with_suffix(".exe"))
        )
        and len({candidate, stock, provider_fixture}) == 3
        and provider_fixture.name == "ProviderAttachFixture.dll",
        "expected installed host, stock adapter and published WPF DLL and apphost",
    )
    scratch, evidence = scratch.resolve(), evidence.resolve()
    require(
        not scratch.exists()
        and not evidence.exists()
        and not scratch.is_relative_to(evidence)
        and not evidence.is_relative_to(scratch),
        "scratch and evidence must be fresh separate roots",
    )
    scratch.mkdir()
    evidence.mkdir()
    project = scratch / "project"
    project.mkdir()
    env = (
        dict(environment)
        if environment is not None
        else install.environment(scratch, candidate, stock)
    )
    env = install.hosted_windows_fixture_environment(env)
    bridge = candidate.parent / "bridge" / "FlaUIBridge.exe"
    require(bridge.is_file(), "the exact Windows package does not contain its owned UI provider")
    env["FLAUI_BRIDGE_PATH"] = str(bridge)
    env["NETCOREDBG_PATH"] = str(stock)
    env["NETCOREDBG_MCP_ARTIFACT_ROOT"] = str(scratch / "artifacts")
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONEXECUTABLE"):
        env.pop(key, None)
    command = [str(candidate), "--legacy-compat", "--project", str(project)]
    report = {
        "status": "UNPROVEN",
        "rows": {},
        "fixtures": {},
        "cleanup": {},
        "decoyCleanup": {},
        "issues": [],
        "command": command,
        "frozenSource": FROZEN,
        "comparison": "compare these native observations to the frozen wheel capture",
        "inputs": {
            str(path.name): install.sha256(path)
            for path in (
                candidate,
                stock,
                bridge,
                provider_fixture,
                provider_fixture.with_suffix(".exe"),
                wpf_fixture,
            )
        },
    }
    owned = ActionOwned(candidate, stock, provider_fixture)
    peer = None
    try:
        report["pythonFreePath"] = install.require_no_python(env)
        with (evidence / "actions.stderr").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=project,
                env=env,
                stdin=-1,
                stdout=-1,
                stderr=stderr,
                limit=4 * 1024 * 1024,
                **spawn_options(),
            )
            peer = Peer(process, project)
            sampler = None
            try:
                owned.bind(process.pid)
                (server,) = owned.rows.values()
                require(
                    same_path(server["executable"], candidate),
                    "running MCP is not the exact installed candidate",
                )
                report["host"] = server
                sampler = asyncio.create_task(smoke.sample(owned))
                peer.response_timeout = 90
                require(
                    (await peer.initialize()).get("protocolVersion") == smoke.PROTOCOL,
                    "installed MCP negotiation failed",
                )
                tools = await peer.load_tools()
                require(
                    {smoke.VALIDATE, smoke.RUN, smoke.RESULT, START, DIRECT} <= set(tools),
                    "missing advertised smoke tools",
                )
                async with asyncio.timeout(360):
                    await exercise(
                        peer,
                        owned,
                        provider_fixture,
                        wpf_fixture,
                        project,
                        scratch,
                        evidence,
                        env,
                        report,
                        custody_only=custody_only,
                    )
                require(not peer.late_replies, "uncorrelated late public reply")
            finally:
                try:
                    await smoke.close_peer(process, owned, report["cleanup"])
                finally:
                    if sampler is not None:
                        sampler.cancel()
                        await asyncio.gather(sampler, return_exceptions=True)
    except (AssertionError, OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
        report["issues"].append(str(error) or type(error).__name__)
        report["issues"].extend(smoke.cleanup_notes(error))
        if isinstance(error, smoke.InputReleaseUnconfirmed):
            raise
    finally:
        if peer is not None:
            install.save(evidence / "actions-frames.json", peer.frames)
        cleanup = report["cleanup"]
        if (
            cleanup.get("exitCode") != 0
            or cleanup.get("stdoutTail") != ""
            or not cleanup.get("lookalike_scan", {}).get("performed")
            or any(
                cleanup.get(key) != 0
                for key in ("remaining", "forced_terminations", "unowned_suspects")
            )
        ):
            report["issues"].append("natural MCP EOF and exact owned cleanup were not confirmed")
        report["status"] = "UNPROVEN" if report["issues"] else "OBSERVED"
        install.save(evidence / "actions-observations.json", report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("candidate", "stock", "provider_fixture", "wpf_fixture", "scratch", "evidence"):
        parser.add_argument("--" + name.replace("_", "-"), type=Path, required=True)
    return int(asyncio.run(observe_actions(**vars(parser.parse_args())))["status"] != "OBSERVED")


if __name__ == "__main__":
    raise SystemExit(main())
