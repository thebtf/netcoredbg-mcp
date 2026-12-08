"""Witness only Grid pointer gestures on the paired installed Windows products."""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
from contextlib import AsyncExitStack
from functools import partial
from pathlib import Path
from time import monotonic_ns
from zipfile import Path as ZipPath, ZipFile

from .native_grid_reads_consumer import action_body
from .native_grid_stale_consumer import RangeOracle, SCOPE, bridge_pipe, incarnation, runtime_id
from .native_pointer_witness_check import delta
from .native_replacement_verify import load, require, save
from .native_virtualized_item_consumer import GRID, PROFILE, grid_sample
from .native_window_discovery_consumer import (
    MARKER_ID, Call, DecoyOracle, Recorder, call, require_fresh_pair, state, wait_for_phase, witness_log,
)
from .native_window_discovery_runner import exited_cleanly
from .native_window_read_pair import drained, run

TOOL = "ui_grid"
SCENE = {**PROFILE, "NATIVE_DISCOVERY_GRID_GESTURES": "1"}
NONCE = "NATIVE_DISCOVERY_GRID_GESTURE_NONCE"
SIGNATURE = 0x4E434442
SELECTOR = {"automation_id": GRID, "columns": ["Name", "Note"], "identity": {"column": "Name"}}
REVEAL = {"ensure_visible": True, "max_scrolls": 40, "scroll_settle_ms": 100}
CLIPPED = {**SELECTOR, **REVEAL, "action": "double_click_row", "row_index": 4, "column": "Name", "max_scrolls": 0}
CLIPPED_CASES = {"clip-no-opt-in": {**CLIPPED, "ensure_visible": False}, "clip-covered": CLIPPED, "clip-aligned": CLIPPED}
CLIP_COMMAND = "clip-virtual-grid-gesture-viewport"
PAIRED_REFUSALS = {
    label: {**SELECTOR, "action": "right_click_row", **args}
    for label, args in (
        ("bad-column", {"row_index": 1, "column": "Missing named cell"}),
        ("wrong-root", {"row_index": 1, "column": "Note", "root_id": MARKER_ID}),
        ("no-opt-in", {"row_index": 120, "column": "Name", "ensure_visible": False}),
    )
}
GESTURES = (
    ("click_row", 2, None, {"row_key": "Virtual row 2"}),
    ("double_click_row", 120, "Name", {"row_index": 120, **REVEAL}),
)


def grid(raw):
    result = grid_sample(raw)
    require(result["gridInstance"] == 1 and result["gestures"]["eventsDropped"] == 0,
            "wrong Grid instance or incomplete WPF journal")
    return result


def finger(raw, nonce, *, decoy=False):
    pid, birth, hwnd = (raw["pid"], raw["processStartTicks"], raw["handle"]) if decoy else incarnation(
        state(raw, required=("main",)))
    pointer = raw["pointer"]
    require((pointer["pid"], pointer["processStartTicks"], pointer["hwnd"], pointer["seq"])
            == (pid, birth, hwnd, raw["seq"]) and pointer["dpi"] > 0 and pointer["clientOrigin"] is not None and
            grid(raw)["gestures"]["nonce"] == nonce, "HWND/WPF sample has the wrong origin")
    return pointer


def row(raw, index):
    value, = (item for item in grid(raw)["gestures"]["rows"] if item["rowIndex"] == index)
    return value


def cell(item, column):
    value, = (candidate for candidate in item.get("cells", []) if candidate["column"] == column)
    return value


def events(before, after):
    start = grid(before)["gestures"]["events"]
    end = grid(after)["gestures"]["events"]
    require(len(end) >= len(start) and start == end[:len(start)], "WPF event history changed")
    return end[len(start):]


def pointer_effects(before, after, nonce, *, decoy=False):
    changes = delta(finger(before, nonce, decoy=decoy), finger(after, nonce, decoy=decoy))
    return [packet for packet in changes
            if packet["signature"] == SIGNATURE or packet["kind"].startswith(("left-", "right-"))]


def require_reveal_start(raw):
    current = grid(raw)
    selected, target = row(raw, 2), row(raw, 120)
    gestures = current["gestures"]
    require(current["selectedRowNames"] == ["Virtual row 2"] and current["selectionChanges"] == 1 and
            gestures["offset"] == 0 and not gestures["menuOpen"] and
            selected["containerId"] is not None and selected["containerMatchesItem"] and selected["visibleInViewport"] and
            target["containerId"] is None and not target["visibleInViewport"],
            "fresh fixture did not reproduce the original reveal precondition")


def require_selection_same(before, after):
    for field in ("selectedRowNames", "selectionChanges"):
        require(grid(before)[field] == grid(after)[field], "the Grid selection changed")


def require_no_grid_effect(before, after, nonce):
    require(grid(before) == grid(after) and not pointer_effects(before, after, nonce),
            "refused gesture changed the viewport, selection, menu or receiver")


def require_no_effect(before, after, nonce):
    require_no_grid_effect(before, after, nonce)
    initial, final = before["pointer"], after["pointer"]
    require(all(initial.get(field) is not None and initial[field] == final.get(field)
                for field in ("cursor", "foregroundHwnd")),
            "refused gesture changed the cursor or foreground, or the observer could not read them")


def require_menu_closed(before, after, nonce):
    opened, closed = (grid(sample)["gestures"] for sample in (before, after))
    require(opened["menuOpen"] is True and opened["menuTarget"] is not None and
            closed["menuOpen"] is False and closed["menuTarget"] is None,
            "the original fixture menu did not close on its own control")
    # WPF can publish IsOpen=false before the Closed event runs.
    require([event["kind"] for event in events(before, after)] in ([], ["menu-close"]) and
            all(closed[key] == opened[key] for key in ("rows", "offset")) and not pointer_effects(before, after, nonce),
            "menu closure changed the Grid or delivered input")
    require_selection_same(before, after)


def in_bounds(bounds, point):
    return bounds is not None and bounds["left"] <= point[0] < bounds["right"] and bounds["top"] <= point[1] < bounds["bottom"]


def require_clipped_start(raw, index, column):
    target = row(raw, index)
    gestures = grid(raw)["gestures"]
    viewport, outer, chrome = (gestures.get(key) for key in ("clipViewport", "clipGrid", "clipHorizontalScrollBar"))
    require(target["containerId"] is not None and target["containerMatchesItem"] and target["visibleInViewport"] and
            viewport is not None and outer is not None and chrome is not None,
            "no realized row in the measured WPF viewport with horizontal chrome")
    bounds = cell(target, column)["bounds"]
    left, right = int(bounds["left"]), int(bounds["right"])
    top, bottom = int(bounds["top"]), int(bounds["bottom"])
    x, y = left + (right - left) // 2, top + (bottom - top) // 2
    lanes = (x, left + (right - left) // 4)
    lower = bottom - 2
    require(target["bounds"]["bottom"] < outer["bottom"] and len(set(lanes)) == 2 and
            viewport["bottom"] < lower and all(in_bounds(viewport, (lane, y)) and
            in_bounds(chrome, (lane, lower)) for lane in lanes),
            "the two lower probes do not reach horizontal chrome past the inner WPF clip inside the Grid")
    return {"x": int(x), "y": int(y)}


def verified_delivery(action, index, column, before, after, nonce, *, signed, initially_clipped=False):
    packets = pointer_effects(before, after, nonce)
    kind = "right" if action == "right_click_row" else "left"
    double = action == "double_click_row"
    expected = [kind + "-down", kind + "-up"]
    kinds = [packet["kind"] for packet in packets]
    if double and kinds[2:3] == ["left-double"]:
        kinds[2] = "left-down"
    require(kinds == expected * (2 if double else 1), f"{action}: wrong physical button stream")
    point = (packets[0]["screenX"], packets[0]["screenY"])
    origin = after["pointer"]["clientOrigin"]
    require(all(packet["mapped"] is True and packet["dpi"] == before["pointer"]["dpi"] == after["pointer"]["dpi"] and
                (packet["screenX"], packet["screenY"]) == point and
                (packet["clientX"] + origin["x"], packet["clientY"] + origin["y"]) == point and
                packet[kind] is (ordinal % 2 == 0) and packet["left" if kind == "right" else "right"] is False and
                packet["control"] is False for ordinal, packet in enumerate(packets)),
            f"{action}: inconsistent physical coordinates, DPI or button flags")
    signature = all(packet["signature"] == SIGNATURE for packet in packets)
    require(not signed or signature, f"{action}: missing allowed input signature")

    changes = events(before, after)
    downs = [event for event in changes if event["kind"] == "down"]
    expected_click_counts = [1, 2] if double else [1]
    require([event["detail"]["clickCount"] for event in downs] == expected_click_counts,
            f"{action}: the original WPF Grid did not receive the single requested gesture")
    initial, final = row(before, index), row(after, index)
    require(final["name"] == initial["name"] == f"Virtual row {index}" and
            final["itemId"] == initial["itemId"] and final["visibleInViewport"], "wrong original WPF data item")
    requested_cell = cell(final, column) if column else None
    original_container = initial["containerId"]
    for event in downs:
        detail = event["detail"]
        hit = detail["row"]
        require(detail["button"] == kind.capitalize() and hit["rowIndex"] == index and hit["itemId"] == initial["itemId"] and
                hit["containerMatchesItem"] is True and hit["containerId"] == final["containerId"] and
                (double or hit["containerId"] == original_container) and in_bounds(hit["bounds"], point),
                f"{action}: WPF pointer was delivered to a different data row")
        if requested_cell is not None:
            require(detail["cell"] == requested_cell and in_bounds(requested_cell["bounds"], point),
                    f"{action}: WPF pointer was delivered to a different cell")
            if not double:
                require(requested_cell == cell(initial, column), "the original named cell changed before delivery")

    menu_opens = [event for event in changes if event["kind"] == "menu-open"]
    if action == "click_row":
        landed = downs[0]["detail"]["cell"]
        require(landed is not None and landed in initial["cells"] and landed in final["cells"] and
                in_bounds(landed["bounds"], point) and landed["bounds"]["bottom"] < initial["bounds"]["bottom"],
                "the default row click did not hit an original selectable cell above row details")
        require(grid(after)["selectedRowNames"] == [initial["name"]] and
                grid(after)["selectionChanges"] == grid(before)["selectionChanges"] + 1 and
                [event["kind"] for event in changes if event["kind"] in ("selection", "down")] == ["down", "selection"],
                "left click did not produce one WPF selection of the original item")
    if kind == "right":
        require(len(menu_opens) == 1 and menu_opens[0]["detail"] == requested_cell and
                changes.index(menu_opens[0]) > changes.index(downs[0]) and
                grid(after)["gestures"]["menuOpen"] is True and grid(after)["gestures"]["menuTarget"] == requested_cell,
                "right click did not open the menu of the original named cell")
    else:
        require(not menu_opens and not grid(after)["gestures"]["menuOpen"], "unrequested Grid menu opened")
    if double:
        prefix = changes[:changes.index(downs[0])]
        scrolls = [event for event in prefix if event["kind"] == "scroll"]
        if initially_clipped:
            require_clipped_start(before, index, column)
            original_cell = cell(initial, column)
            require(len(scrolls) == 1 and all(original_cell[key] == requested_cell[key]
                    for key in ("itemId", "containerId", "columnId", "cellId")),
                    "the originally clipped cell did not receive exactly one alignment")
        else:
            require(original_container is None and not initial["visibleInViewport"], "row 120 was already present")
            visible = [event for event in prefix if event["kind"] == "row-120-visible"]
            require(len(visible) == 1 and scrolls and visible[0]["detail"]["itemId"] == initial["itemId"] and
                    visible[0]["detail"]["containerId"] == final["containerId"],
                    "the original row did not become visible before the double click without a selection write")
        require(all(event["selectionChanges"] == grid(before)["selectionChanges"] and
                    event["selected"] == grid(before)["selectedRowNames"] for event in [*prefix, downs[0]]),
                "the original row did not become visible before the double click without a selection write")
        bounds = requested_cell["bounds"] if requested_cell is not None else None
        require(bounds is not None and bounds["left"] < point[0] < bounds["right"] - 1 and
                bounds["top"] < point[1] < bounds["bottom"] - 1,
                "the double click did not land in the original cell interior")
        after_first_down = changes[changes.index(downs[0]) + 1:]
        require(not any(event["kind"] == "scroll" for event in after_first_down),
                "the viewport moved after the first down")
        selection = [event for event in after_first_down if event["kind"] == "selection"]
        chosen = [initial["name"]]
        count = grid(before)["selectionChanges"] + 1
        require(len(selection) == 1 and selection[0]["selected"] == chosen and
                selection[0]["selectionChanges"] == count and grid(after)["selectedRowNames"] == chosen and
                grid(after)["selectionChanges"] == count,
                "the final selection was not one transition to the original item")
    return {"row": index, "column": column, "point": list(point), "signed": signature}


def require_reply(reply, observed, *, native, historical=False):
    action = reply.arguments["action"]
    result = action_body(reply, action, action)
    require(result.get("clicked") is True and [result.get("x"), result.get("y")] == observed["point"],
            "public success does not describe the originating receiver point")
    flag = {"click_row": "clicked", "right_click_row": "rightClicked", "double_click_row": "doubleClicked"}[action]
    require(result.get("click_result") == {flag: True, "x": observed["point"][0], "y": observed["point"][1]},
            "public success lost or mixed nested gesture flags")
    if observed["column"]:
        require(result.get("column") == result.get("actual_column") == observed["column"], "public result named a different cell")
    if action != "click_row":
        prefix = "right" if action == "right_click_row" else "double"
        require(result.get("click_kind") == prefix and result.get(prefix + "_clicked") is True,
                "public gesture result did not preserve its own action flag")
    if native:
        if not historical:
            require(result.get("pointer_submitted") is True and result.get("application_delivery_confirmed") is False
                    and result.get("target_evidence") == "pre_dispatch",
                    "public result confused pre-dispatch target evidence or input submission with application delivery")
        resolved = result.get("resolved_row", {})
        require(resolved.get("row_index") == observed["row"] and resolved.get("identity") == f"Virtual row {observed['row']}" and
                result.get("row_index") == result.get("row", {}).get("index"), "public result named a different logical row")
    if action == "double_click_row":
        reveal = result.get("ensure_visible_result", {})
        require(reveal.get("status") == "PASS" and reveal.get("already_visible") is not True and
                reveal.get("scroll_item_used") is True,
                "public double click did not report the opt-in row alignment")
        if native and historical:
            require(result.get("pointer_submitted") is True and result.get("application_delivery_confirmed") is False,
                    "historical double-click receipt lost its original submission and delivery flags")


def observed_case(reply, row_index, column, before, after, nonce, *, native, historical=False):
    try:
        delivery = verified_delivery(reply.arguments["action"], row_index, column, before, after, nonce, signed=native)
    except (ValueError, KeyError, TypeError) as error:
        delivery, delivery_error = None, str(error)
    else:
        delivery_error = None
    try:
        reported_success = reply.body.get("status") == "PASS" and reply.body.get("clicked") is True
        result_error = reply.error
    except ValueError as error:
        reported_success, result_error = False, str(error)
    if delivery:
        try:
            require_reply(reply, delivery, native=native, historical=historical)
        except ValueError as error:
            result_error = str(error)
    return {"requestId": reply.request["id"], "delivery": delivery, "receiverIssue": delivery_error,
            "reportedSuccess": reported_success, "resultIssue": result_error}


def compare_gestures(reference, candidate, tools):
    require(tools == (TOOL,) and tuple(reference.rows) == tuple(candidate.rows) == tuple(row[0] for row in GESTURES),
            "missing a paired public gesture")
    result = {}
    for action in candidate.rows:
        current, frozen = (peer.rows[action] for peer in (candidate, reference))
        native, wheel = current["facts"], frozen["facts"]
        require(native["delivery"] is not None and native["delivery"]["signed"] and native["reportedSuccess"] and
                native["resultIssue"] is None, f"{action}: native result lacks exact receiver evidence: {native}")
        difference = ("wheel-refused-or-unconfirmed" if not wheel["reportedSuccess"] else
                      "wheel-claimed-success-without-exact-effect" if wheel["delivery"] is None else
                      "wheel-different-signature" if not wheel["delivery"]["signed"] else
                      "wheel-result-difference" if wheel["resultIssue"] else None)
        result[action] = {"candidate": {"facts": native, "raw": current["raw"]},
                          "reference": {"facts": wheel, "raw": frozen["raw"]}, "difference": difference}
    return result


class GestureOracle(RangeOracle):
    commands = (*RangeOracle.commands, "close-virtual-grid-menu", "replace-virtual-grid-cell",
                "reset-virtual-grid-gesture-viewport", CLIP_COMMAND)


def require_refusal(response, action):
    result = response.get("result")
    if response.get("status") == "blocked":
        require(isinstance(result, dict) and result.get("status") == "BLOCKED" and result.get("action_skipped") is True
                and result.get("viewport_effect_unconfirmed") is False, f"{action}: no demonstrated pre-dispatch refusal")
    else:
        require(response.get("status") == "refused" and response.get("code") == "UI_ACTION_TARGET_CHANGED",
                f"{action}: not a genuine refusal: {response}")


def require_public_refusal(label, reply):
    if label == "wrong-root":
        error = reply.error
        require(isinstance(error, str) and any(term in error.lower() for term in ("root", "grid", "scoped")) and
                "unknown" not in error.lower() and "do not automatically retry" not in error.lower(),
                f"wrong-root request was not refused before dispatch: {reply.response}")
    else:
        blocked = action_body(reply, "right_click_row", "right_click_row", "BLOCKED")
        require(blocked.get("action_skipped") is True and blocked.get("viewport_effect_unconfirmed") is False,
                f"{label}: not a pre-effect refusal")


def ready(response, target, column):
    witness = response.get("row_witness")
    require(response.get("status") == "ready" and isinstance(witness, dict) and witness["selectedHwnd"] == target["hwnd"] and
            witness["receiverHwnd"] == target["hwnd"] and witness["gesture"] == "right_click_row" and
            all(runtime_id(witness[key]) for key in ("rootRuntimeId", "searchRootRuntimeId", "gridRuntimeId", "rowRuntimeId")) and
            witness["column"]["requested"] == witness["column"]["actual"] == column and
            runtime_id(witness["column"]["cellRuntimeId"]), f"not an original named-cell permit: {response}")
    return witness


def require_replacement(case, initial, replacement, old, fresh, index, column):
    require(old["rootRuntimeId"] == fresh["rootRuntimeId"] and old["gridRuntimeId"] == fresh["gridRuntimeId"],
            "control did not retain the original HWND root and Grid")
    require_selection_same(initial, replacement)
    previous, current = row(initial, index), row(replacement, index)
    require(previous["visibleInViewport"] and current["visibleInViewport"], "control did not replace a visible target")
    if case == "row":
        change = replacement["virtualGridLaterRowReplacement"]
        require(change["seq"] == replacement["seq"] and change["laterItemRemoved"] and change["replacementAtSameIndex"] and
                previous["itemId"] != current["itemId"] and previous["name"] != current["name"] and
                old["rowIdentityDigest"] != fresh["rowIdentityDigest"] and old["searchRootRuntimeId"] == fresh["searchRootRuntimeId"],
                "the same-index replacement did not invalidate the original data row")
    elif case == "cell":
        old_cell, current_cell = cell(previous, column), cell(current, column)
        require(current["itemId"] == previous["itemId"] and old["rowRuntimeId"] == fresh["rowRuntimeId"] and
                old["searchRootRuntimeId"] == fresh["searchRootRuntimeId"] and
                old_cell["columnId"] != current_cell["columnId"] and
                old["column"]["cellRuntimeId"] != fresh["column"]["cellRuntimeId"],
                "the same named cell was not replaced on the original row")
    else:
        change = replacement["virtualGridScopeReplacement"]
        require(change["seq"] == replacement["seq"] and change["sameGridReparented"] and change["oldScopeDetached"] and
                grid(initial)["scopeAutomationId"] == grid(replacement)["scopeAutomationId"] == SCOPE and
                old["searchRootRuntimeId"] != fresh["searchRootRuntimeId"] and previous["itemId"] == current["itemId"],
                "the same root_id did not resolve a replacement scope around the original Grid")


def require_reveal_scope(response, prepared):
    witness = response.get("reveal_witness")
    require(response.get("status") == "reveal_ready" and isinstance(witness, dict) and
            all(witness[key] == prepared[key] for key in ("selectedHwnd", "rootRuntimeId", "searchRootRuntimeId", "gridRuntimeId")) and
            witness["gesture"] == "double_click_row", "offscreen permit did not bind the original nested Grid scope")
    return witness


async def covered_control(pipe, prepare, target, trace, sample, foreign, nonce):
    from .native_physical_click_consumer import DesktopWitness

    async with pipe("covered") as exchange:
        witness = ready(await exchange("prepare", prepare), target, "Note")
        before = await sample("covered/before")
        foreign_before = await foreign("covered/decoy-before")
        decoy = foreign_before[1]
        point = witness["point"]
        hwnd, pid = int(decoy["handle"]), decoy["pid"]
        with DesktopWitness() as desktop:
            origin = desktop.location(hwnd)
            require(desktop.hit(point) == (target["hwnd"], target["processId"]), "permit point was already covered")
            try:
                desktop.place(hwnd, pid, point["x"] - 80, point["y"] - 80, -1)
                covered = desktop.hit(point)
                require(covered == (hwnd, pid), "foreign window did not cover the original permitted point")
                result = await exchange("commit", {"operation": "action", "row_witness": witness})
                still_covered = desktop.hit(point)
                require(still_covered == covered, "cover changed during the action")
                require_refusal(result, "covered")
            finally:
                desktop.place(hwnd, pid, *origin, -2)
        after = await sample("covered/after")
        await foreign("covered/decoy-after", foreign_before)
        require_no_effect(before, after, nonce)
        trace["controls"]["covered"] = {"point": point, "beforeHit": list(covered), "afterHit": list(still_covered)}


async def stale_controls(paths, workspace, output, trace, bound, sample, foreign, nonce, *, remaining):
    pid, birth, hwnd = incarnation(bound)
    target = {"processId": pid, "processIdentity": f"process_{pid}_start_{birth}", "hwnd": int(hwnd)}
    pipe = partial(bridge_pipe, paths, workspace, output, trace["pipes"], target=target)
    async with pipe("grid-root", observe=True) as exchange:
        root = await exchange("observe", {**target, "operation": "get_window_tree", "maxDepth": 0, "maxChildren": 1})
        require(root.get("kind") == "ui_window_tree" and root["window"]["hwnd"] == hwnd and
                root["process"] == {k: target[k] for k in ("processIdentity", "processId")} and
                runtime_id(root["window"]["runtimeId"]), "packaged observer did not resolve the original root")
    root_id = root["window"]["runtimeId"]
    expected = {"processIdentity": target["processIdentity"], "hwnd": hwnd, "rootRuntimeId": root_id,
                "anchorHwnd": hwnd, "anchorRuntimeId": root_id}
    await sample("controls/rewind", "reset-virtual-grid-gesture-viewport")
    await sample("controls/wrapped", "wrap-virtual-grid")
    for case, index, command in (("row", 2, "replace-virtual-grid-later-row"),
                                 ("cell", 1, "replace-virtual-grid-cell"),
                                 ("scope", 1, "replace-virtual-grid-scope")):
        prefix = "stale-" + case
        trace["controls"][prefix] = "incomplete"
        selector = {**SELECTOR, "action": "right_click_row", "column": "Note", "row_index": index, "root_id": SCOPE}
        prepare = {**target, "operation": "prepare_action", "action": "grid_right_click_row", "selector": selector,
                   "expectedTarget": expected}
        initial = await sample(prefix + "/before")
        old_foreign = await foreign(prefix + "/decoy-before")
        async with AsyncExitStack() as stack:
            exchange = await stack.enter_async_context(pipe(prefix + "-original"))
            old = ready(await exchange("prepare", prepare), target, "Note")
            stale_reveal = None
            if remaining and case == "scope":
                reveal = await stack.enter_async_context(pipe("stale-reveal"))
                reveal_request = {**prepare, "action": "grid_double_click_row", "selector": {
                    **SELECTOR, **REVEAL, "action": "double_click_row", "row_index": 120, "column": "Name", "root_id": SCOPE}}
                require(row(initial, 120)["containerId"] is None, "stale reveal did not start offscreen")
                permit = require_reveal_scope(await reveal("prepare", reveal_request), old)
                stale_reveal = (reveal, permit)
            require_no_effect(initial, await sample(prefix + "/prepared"), nonce)
            replaced = await sample(prefix + "/replacement", command)
            if stale_reveal is not None:
                reveal, permit = stale_reveal
                try:
                    refused = await reveal("reveal", {"operation": "reveal_grid_row", "reveal_witness": permit})
                finally:
                    reveal_after = await sample("stale-reveal/after")
                require_refusal(refused, "stale-reveal")
                require_no_effect(replaced, reveal_after, nonce)
                trace["controls"]["stale-reveal"] = "refused-without-effect"
            async with pipe(prefix + "-current") as get_fresh:
                fresh = ready(await get_fresh("prepare", prepare), target, "Note")
            require_replacement(case, initial, replaced, old, fresh, index, "Note")
            before = await sample(prefix + "/commit-before")
            require_no_effect(replaced, before, nonce)
            try:
                result = await exchange("commit", {"operation": "action", "row_witness": old})
            finally:
                immediate = await sample(prefix + "/immediate")
                immediate_foreign = await foreign(prefix + "/decoy-immediate", old_foreign)
            require_refusal(result, prefix)
            require_no_effect(before, immediate, nonce)
        settled = await sample(prefix + "/settled")
        await foreign(prefix + "/decoy-settled", immediate_foreign)
        require_no_effect(immediate, settled, nonce)
        trace["controls"][prefix] = "refused-without-effect"
    if remaining:
        selector = {**SELECTOR, "action": "right_click_row", "column": "Note", "row_index": 1, "root_id": SCOPE}
        await covered_control(pipe, {**target, "operation": "prepare_action", "action": "grid_right_click_row",
                           "selector": selector, "expectedTarget": expected}, target, trace, sample, foreign, nonce)


CANCEL_REASON = "fixture observed Grid motion; do not dispatch the pointer phase"


def cancel_arguments():
    return {**SELECTOR, **REVEAL, "action": "double_click_row", "row_index": 0, "column": "Note",
            "max_scrolls": 0, "scroll_settle_ms": 2500}


async def cancel_reveal(wire, sample, foreign, trace, nonce):
    before = await sample("cancel-reveal/before")
    foreign_before = await foreign("cancel-reveal/decoy-before")
    require(grid(before)["anchor"]["containerId"] is None, "the rewind target was not initially absent")
    sent_index = len(wire.frames)
    request_id = await wire.begin("tools/call", {"name": TOOL, "arguments": cancel_arguments()})
    wire.frames[sent_index]["monotonicNs"] = monotonic_ns()
    trace["cancelRequestId"] = request_id
    try:
        async with asyncio.timeout(12):
            while True:
                moved = await sample("cancel-reveal/waiting")
                if grid(moved)["anchor"]["visibleInViewport"] and (
                        grid(moved)["gestures"]["offset"] != grid(before)["gestures"]["offset"]):
                    trace["cancelObservedNs"] = monotonic_ns()
                    break
        require_selection_same(before, moved)
        require(not pointer_effects(before, moved, nonce), "the reveal reached pointer input before cancellation")
    finally:
        await wire.abandon(request_id, CANCEL_REASON)
        trace["cancelSentNs"] = wire.frames[-1]["monotonicNs"]
    await asyncio.sleep(5)
    after = await sample("cancel-reveal/settled")
    await foreign("cancel-reveal/decoy-settled", foreign_before)
    require_no_grid_effect(moved, after, nonce)
    trace["controls"]["cancel-reveal"] = "motion-observed-no-click"


def original_gesture(wire, request_id, *, cancelled=False):
    messages = [(item["direction"], json.loads(item["text"])) for item in wire]
    sent = [msg for direction, msg in messages if direction == "sent" and msg.get("id") == request_id]
    replies = [msg for direction, msg in messages if direction == "received" and msg.get("id") == request_id]
    cancels = [msg for direction, msg in messages if direction == "sent" and msg.get("method") == "notifications/cancelled"
               and msg["params"].get("requestId") == request_id]
    require(len(sent) == 1 and len(cancels) == int(cancelled) and
            (len(replies) <= 1 if cancelled else len(replies) == 1) and sent[0].get("method") == "tools/call" and
            sent[0]["params"]["name"] == TOOL, "missing, duplicated or misbound original Grid exchange")
    if cancelled:
        require(messages.index(("sent", sent[0])) < messages.index(("sent", cancels[0])) and
                (not replies or messages.index(("sent", cancels[0])) < messages.index(("received", replies[0]))),
                "cancellation did not target the original pending request")
        return sent[0]["params"]["arguments"]
    require(messages.index(("sent", sent[0])) < messages.index(("received", replies[0])) and
            ("result" in replies[0]) != ("error" in replies[0]), "invalid original Grid reply")
    return Call(TOOL, sent[0]["params"]["arguments"], sent[0], replies[0])


def check_clipped_call(label, reply, before, after, nonce, *, historical=False):
    require(reply.arguments == CLIPPED_CASES[label], "the original clipped-cell request changed")
    require_clipped_start(before, CLIPPED["row_index"], CLIPPED["column"])
    action = CLIPPED["action"]
    if label != "clip-aligned":
        blocked = action_body(reply, action, action, "BLOCKED")
        require(blocked.get("action_skipped") is True and blocked.get("viewport_effect_unconfirmed") is False,
                "clipped-cell refusal was not before any effect")
        require_no_effect(before, after, nonce)
        return
    delivery = verified_delivery(action, CLIPPED["row_index"], CLIPPED["column"], before, after, nonce,
                                 signed=True, initially_clipped=True)
    require_reply(reply, delivery, native=True, historical=historical)
    require(reply.body["ensure_visible_result"]["attempts"] == [], "an already-bound row was searched again")


async def clipped_controls(wire, bound, trace, sample, foreign, nonce):
    from .native_physical_click_consumer import DesktopWitness

    await sample("clip-setup", CLIP_COMMAND)
    for label, args in CLIPPED_CASES.items():
        before = await sample(label + "/before")
        point = require_clipped_start(before, CLIPPED["row_index"], CLIPPED["column"])
        other = await foreign(label + "/decoy-before")
        request_id = wire.next_id
        trace["initialClip"][label] = {"requestId": request_id}
        try:
            if label == "clip-covered":
                decoy = other[1]
                hwnd, pid = int(decoy["handle"]), decoy["pid"]
                with DesktopWitness() as desktop:
                    origin = desktop.location(hwnd)
                    require(desktop.hit(point) == (int(incarnation(bound)[2]), bound["pid"]), "clipped point already covered")
                    try:
                        desktop.place(hwnd, pid, point["x"] - 80, point["y"] - 80, -1)
                        covered = desktop.hit(point)
                        require(covered == (hwnd, pid), "the foreign HWND did not cover the clipped cell")
                        await call(wire, TOOL, args)
                        still_covered = desktop.hit(point)
                        require(still_covered == covered, "cover moved during the clipped request")
                        trace["initialClip"][label].update(point=point, beforeHit=list(covered), afterHit=list(still_covered))
                    finally:
                        desktop.place(hwnd, pid, *origin, -2)
            else:
                await call(wire, TOOL, args)
        finally:
            after = await sample(label + "/after")
            await foreign(label + "/decoy-after", other)
        check_clipped_call(label, original_gesture(wire.frames, request_id), before, after, nonce)


LEADING_GESTURES = (GESTURES[0], ("right_click_row", 1, "Note", {"row_index": 1}))


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side, *, paths, output, nonce, remaining, leading=False):
    require(framework == "wpf" and (not remaining or side == "candidate") and not (leading and remaining),
            "wrong installed Grid gesture receiver")
    schema = ("grid-row-gestures/leading-v1" if leading else
              "grid-row-gestures/reveal-v2" if remaining else "grid-row-gestures/v2")
    trace = {"schema": schema, "side": side, "nonce": nonce, "pipes": {}, "controls": {}, "public": {}}
    if remaining:
        trace["initialClip"] = {}
    try:
        return await exercise(wire, fixture, oracle_dir, decoy_dir, framework, side, paths, output, nonce, trace, remaining, leading)
    finally:
        save(output / f"wpf-{side}-grid-gestures.json", trace)


async def exercise(wire, fixture, oracle_dir, decoy_dir, framework, side, paths, output, nonce, trace, remaining, leading):
    wire.response_timeout = 100
    own, decoy = GestureOracle(oracle_dir), DecoyOracle(decoy_dir)
    recorder = Recorder(framework, side)
    environment = {**SCENE, NONCE: nonce, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)}
    if remaining:
        environment["NATIVE_DISCOVERY_GRID_GESTURE_PRESELECT"] = "1"
    started = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": environment,
        "pre_build": False, "stop_at_entry": False, "stealth_mode": False})
    require(not started.error and started.body.get("success") is True, f"{side} did not launch the owned receiver")
    try:
        bound = await wait_for_phase(own, "main", required=("main",))
    except TimeoutError as error:
        if not remaining:
            raise
        raise TimeoutError("seeded Grid fixture did not publish its main window observation before any Grid call") from error
    debug = await call(wire, "get_debug_state")
    require(not debug.error and debug.body.get("debuggeePid") == bound["pid"], "adapter did not attest this fixture")
    trace["receiver"] = dict(zip(("pid", "birthTicks", "hwnd"), incarnation(bound)))

    async def sample(label, command="virtual-grid-sample"):
        ledger = {}
        raw = await own.sample(bound, ledger, label, command)
        trace.setdefault("receiverSamples", []).append({"label": label, "seq": raw["seq"], "monotonicNs": ledger[label]["monotonicNs"],
                                                        "nextRequest": wire.next_id, "command": command})
        witness_log(oracle_dir, label, raw, next_request=wire.next_id)
        finger(raw, nonce)
        return raw

    async def foreign(label, previous=None):
        observed = await decoy.bracket()
        witness_log(decoy_dir, label, observed[1], next_request=wire.next_id)
        finger(observed[1], nonce, decoy=True)
        if previous:
            require_fresh_pair(previous, observed, bound)
            before, after = previous[1], observed[1]
            require(grid(before) == grid(after) and not pointer_effects(before, after, nonce, decoy=True), "foreign receiver changed")
        return observed

    cases = LEADING_GESTURES if leading else GESTURES[1:] if remaining else GESTURES
    for action, index, column, options in cases:
        before = await sample(action + "/before")
        foreign_before = await foreign(action + "/decoy-before")
        if remaining:
            require_reveal_start(before)
        else:
            initial = row(before, index)
            require(not grid(before)["gestures"]["menuOpen"] and
                    (initial["containerId"] is None and not initial["visibleInViewport"] if index == 120 else initial["visibleInViewport"]),
                    f"{action}: not the initial owned receiver")
        args = {**SELECTOR, **options, "action": action, **({"column": column} if column else {})}
        request_id = wire.next_id
        trace["public"][action] = {"requestId": request_id}
        try:
            await call(wire, TOOL, args)
        finally:
            after = await sample(action + "/after")
            await foreign(action + "/decoy-after", foreign_before)
        reply = original_gesture(wire.frames, request_id)
        require(reply.arguments == args, "public Grid request did not match the fixture phase")
        result = observed_case(reply, index, column, before, after, nonce, native=side == "candidate")
        trace["public"][action] = result
        recorder.record(action, "Public gesture bracketed by the original and foreign receivers", result, [reply])
        issue = (result["resultIssue"] or "").lower()
        require(not any(marker in issue for marker in ("outcome is unknown", "do not automatically retry")),
                "original gesture outcome is unknown; no further writes authorized")
        if action == "right_click_row" and grid(after)["gestures"]["menuOpen"]:
            require_menu_closed(after, await sample(action + "/menu-closed", "close-virtual-grid-menu"), nonce)
    points = [tuple(value["delivery"]["point"]) for value in trace["public"].values() if value["delivery"]]
    require(len(set(points)) == len(points), "separate gestures used the same physical point")
    if side == "candidate":
        require(all(row["delivery"] is not None and row["reportedSuccess"] and row["resultIssue"] is None
                    for row in trace["public"].values()), "candidate gesture proof incomplete; no additional writes authorized")
        if leading:
            return recorder
        await cancel_reveal(wire, sample, foreign, trace, nonce)
        original_gesture(wire.frames, trace["cancelRequestId"], cancelled=True)
        await stale_controls(paths, oracle_dir.parent, output, trace, bound, sample, foreign, nonce, remaining=remaining)
        if remaining:
            await clipped_controls(wire, bound, trace, sample, foreign, nonce)
            return recorder
        for label, args in PAIRED_REFUSALS.items():
            before = await sample(label + "/before")
            foreign_before = await foreign(label + "/decoy-before")
            try:
                reply = await call(wire, TOOL, args)
            finally:
                after = await sample(label + "/after")
                await foreign(label + "/decoy-after", foreign_before)
            require_no_effect(before, after, nonce)
            require_public_refusal(label, reply)
            trace["controls"][label] = {"requestId": reply.request["id"], "status": "refused-without-effect"}
    return recorder


def journal(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def bracket(receiver, action, request_id, *, decoy=False):
    prefix = action + ("/decoy-" if decoy else "/")
    labels = (prefix + "before", prefix + "after")
    matches = [row for row in receiver if row["label"] in labels]
    require(len(matches) == 2 and tuple(row["label"] for row in matches) == labels and
            matches[0]["nextRequest"] == request_id and matches[1]["nextRequest"] == request_id + 1,
            "fixture observations did not bracket this request")
    before, after = matches
    return before["observation"], after["observation"]


def require_no_extra_input(receiver, nonce, allowed):
    first, last = (receiver[i]["observation"] for i in (0, -1))
    require(pointer_effects(first, last, nonce) == allowed, "the owned receiver recorded unrequested input")


def replay_decoy(receiver, decoy, nonce):
    bound = state(receiver[0]["observation"], required=("main",))
    pairs = [row["observation"] for row in decoy]
    require(len(pairs) >= 4, "missing independent foreign receiver brackets")
    for before, after in zip(pairs, pairs[1:]):
        require_fresh_pair((before["seq"], before), (after["seq"], after), bound)
        require(grid(before) == grid(after) and not pointer_effects(before, after, nonce, decoy=True),
                "replay detected a foreign Grid or pointer effect")


def replay_public(wire, receiver, trace, *, decoy=(), remaining=False, historical=False):
    nonce = trace["nonce"]
    native = trace["side"] == "candidate"
    allowed = []
    leading = trace["schema"] == "grid-row-gestures/leading-v1"
    cases = LEADING_GESTURES if leading else GESTURES[1:] if remaining else GESTURES
    require(set(trace["public"]) == {case[0] for case in cases}, "wrong public Grid gesture set")
    for action, number, column, options in cases:
        i = trace["public"][action]["requestId"]
        actual = original_gesture(wire, i)
        args = {**SELECTOR, **options, "action": action, **({"column": column} if column else {})}
        require(actual.arguments == args, "raw MCP request does not match the original gesture")
        before, after = bracket(receiver, action, i)
        if remaining:
            require_reveal_start(before)
        assert_observed = observed_case(actual, number, column, before, after, nonce, native=native, historical=historical)
        require(assert_observed == trace["public"][action], "replayed gesture differs from its original MCP and WPF observations")
        if native:
            require(assert_observed["delivery"] is not None and assert_observed["reportedSuccess"] and
                    assert_observed["resultIssue"] is None, "native replay did not prove its original gesture")
        allowed.extend(pointer_effects(before, after, nonce))
        if leading and action == "right_click_row":
            close, = (sample for sample in receiver if sample["label"] == action + "/menu-closed")
            require(close["nextRequest"] == i + 1 and receiver[-1] == close, "right menu cleanup was not observed")
            require_menu_closed(after, close["observation"], nonce)
    clipped = trace["schema"] == "grid-row-gestures/reveal-v2"
    if clipped:
        require(set(trace["initialClip"]) == set(CLIPPED_CASES), "missing initially clipped row controls")
        setup, = (entry for entry in trace["receiverSamples"] if entry["label"] == "clip-setup")
        require(setup["command"] == CLIP_COMMAND, "the fixture did not establish the initial WPF clip")
        for label in CLIPPED_CASES:
            receipt = trace["initialClip"][label]
            request_id = receipt["requestId"]
            before, after = bracket(receiver, label, request_id)
            check_clipped_call(label, original_gesture(wire, request_id), before, after, nonce, historical=historical)
            if label == "clip-covered":
                other, = (entry["observation"] for entry in decoy if entry["label"] == label + "/decoy-before")
                covered = [int(other["handle"]), other["pid"]]
                require(receipt["point"] == require_clipped_start(before, CLIPPED["row_index"], CLIPPED["column"]) and
                        receipt["beforeHit"] == receipt["afterHit"] == covered, "cover did not bracket the clipped cell")
            allowed.extend(pointer_effects(before, after, nonce))
    require_no_extra_input(receiver, nonce, allowed)
    attempts = [json.loads(frame["text"]) for frame in wire if frame["direction"] == "sent"]
    actions = [msg["params"]["arguments"]["action"] for msg in attempts if msg.get("method") == "tools/call"
               and msg["params"].get("name") == TOOL]
    expected = [case[0] for case in cases]
    if native and not leading:
        expected += ["double_click_row"]
        if not remaining:
            expected += ["right_click_row"] * 3
        elif clipped:
            expected += [CLIPPED["action"]] * len(CLIPPED_CASES)
    require(actions == expected, "a gesture was missing, replayed or added to the installed journey")
    if native and not leading:
        replay_cancel_reveal(wire, receiver, trace)


def replay_cancel_reveal(wire, receiver, trace):
    request_id, nonce = trace["cancelRequestId"], trace["nonce"]
    require(original_gesture(wire, request_id, cancelled=True) == cancel_arguments(),
            "the original cancellation did not target the bounded rewind")
    cancellations = [(frame, message) for frame in wire if frame["direction"] == "sent"
                     if (message := json.loads(frame["text"])).get("method") == "notifications/cancelled"]
    require(len(cancellations) == 1, "missing or extra original cancellation notification")
    frame, message = cancellations[0]
    require(message == {"jsonrpc": "2.0", "method": "notifications/cancelled",
                        "params": {"requestId": request_id, "reason": CANCEL_REASON}} and
            frame["monotonicNs"] == trace["cancelSentNs"], "cancellation did not match the original MCP notification")

    labels = ("cancel-reveal/before", "cancel-reveal/waiting", "cancel-reveal/settled")
    samples = [entry for entry in receiver if entry["label"] in labels]
    stamps = [entry for entry in trace["receiverSamples"] if entry["label"] in labels]
    require(len(samples) == len(stamps) >= 3 and
            [entry["label"] for entry in samples] == [labels[0], *[labels[1]] * (len(samples) - 2), labels[2]],
            "missing or unordered cancellation fixture observations")
    seq = samples[0]["observation"]["seq"]
    for index, (sample, stamp) in enumerate(zip(samples, stamps)):
        next_request = request_id + 1 if index else request_id
        require(stamp["label"] == sample["label"] and stamp["command"] == "virtual-grid-sample" and
                stamp["seq"] == sample["observation"]["seq"] == seq + index and
                stamp["nextRequest"] == sample["nextRequest"] == next_request,
                "cancellation fixture observation did not match the original sample")
    dispatch, = (item for item in wire if item["direction"] == "sent" and json.loads(item["text"]).get("id") == request_id)
    if "monotonicNs" in dispatch:
        dispatch_ns = dispatch["monotonicNs"]
        require(type(dispatch_ns) is int and stamps[0]["monotonicNs"] <= dispatch_ns <= stamps[1]["monotonicNs"],
                "the first waiting observation preceded the original request")
    # The driver reads the final waiting sample before abandoning the request, even within one clock tick.
    require(all(left["monotonicNs"] <= right["monotonicNs"] for left, right in zip(stamps, stamps[1:])) and
            stamps[-2]["monotonicNs"] <= trace["cancelObservedNs"] <= frame["monotonicNs"] <= stamps[-1]["monotonicNs"],
            "cancellation was not after fixture-observed movement")

    before, *waiting, settled = (entry["observation"] for entry in samples)
    initial = grid(before)
    require(initial["anchor"]["containerId"] is None, "the rewind target was not initially absent")
    for index, sample in enumerate(waiting):
        current = grid(sample)
        anchor = current["anchor"]
        moved = anchor["visibleInViewport"] and current["gestures"]["offset"] != initial["gestures"]["offset"]
        require(moved == (index == len(waiting) - 1) and anchor["name"] == initial["anchor"]["name"] and
                anchor["rowIndex"] == initial["anchor"]["rowIndex"], "no original observed rewind")
        require_selection_same(before, sample)
        require(current["gestures"]["menuOpen"] == initial["gestures"]["menuOpen"] and
                not pointer_effects(before, sample, nonce), "cancelled rewind already dispatched physical input")
    require_no_grid_effect(waiting[-1], settled, nonce)
    require(not pointer_effects(before, settled, nonce), "cancelled rewind dispatched physical input after cancellation")


def pipe_messages(trace):
    require(trace["launchedPid"] == trace["pipeServerPid"] == trace["process"]["pid"] and exited_cleanly(trace["process"]),
            "wrong packaged helper or incomplete drain")
    rows = []
    previous_ns = None
    for frame in trace["frames"]:
        raw = bytes.fromhex(frame["rawHex"])
        require(4 < len(raw) and int.from_bytes(raw[:4], "little", signed=True) == len(raw) - 4,
                "lost or partial authenticated helper frame")
        original = json.loads(raw[4:])
        tick = frame["monotonicNs"]
        require(original == frame["envelope"] and (previous_ns is None or previous_ns <= tick) and
                tick <= trace["pipeCloseStartedNs"], "helper trace disagrees with original frames")
        previous_ns = tick
        rows.append((frame["stage"], frame["direction"], original))
    require(len({(row[2]["nonce"], row[2]["correlationId"]) for row in rows}) == 1 and
            trace["pipeCloseStartedNs"] <= trace["helperExitedNs"], "helper protocol lifetime changed")
    return rows


def replay_controls(wire, receiver, trace, *, decoy=(), remaining=False):
    nonce = trace["nonce"]
    samples = {entry["label"]: entry["observation"] for entry in receiver if entry["label"] != "cancel-reveal/waiting"}
    pipes = {label: pipe_messages(pipe) for label, pipe in trace["pipes"].items()}
    cases = {"grid-root", *(f"stale-{case}-{version}" for case in ("row", "cell", "scope")
                           for version in ("original", "current"))}
    if remaining:
        cases.update(("stale-reveal", "covered"))
        require(set(trace["controls"]) == {"stale-row", "stale-cell", "stale-scope", "stale-reveal", "covered", "cancel-reveal"},
                "wrong corrective refusal set")
    require(set(pipes) == cases, "missing or extra packaged action exchange")
    require([row[:2] for row in pipes["grid-root"]] == [("observe", "sent"), ("observe", "received")],
            "missing or repeated packaged Grid root observation")
    for case, index in (("row", 2), ("cell", 1), ("scope", 1)):
        prefix = "stale-" + case
        original, current = (pipes[f"{prefix}-{version}"] for version in ("original", "current"))
        separate = [("prepare", "sent"), ("prepare", "received")]
        require([row[:2] for row in original] == [*separate, ("commit", "sent"), ("commit", "received")] and
                [row[:2] for row in current] == separate, "a stale or current permit was sent out of order or replayed")
        old, fresh = (ready(rows[1][2]["response"], trace["pipes"][f"{prefix}-{version}"]["target"], "Note")
                      for rows, version in ((original, "original"), (current, "current")))
        require(original[2][2]["request"] == {"operation": "action", "row_witness": old},
                "final commit did not use the exact original one-shot permit")
        require_replacement(case, samples[prefix + "/before"], samples[prefix + "/replacement"], old, fresh, index, "Note")
        for name, later in (("before", "prepared"), ("replacement", "commit-before"),
                            ("commit-before", "immediate"), ("immediate", "settled")):
            require_no_effect(samples[prefix + "/" + name], samples[prefix + "/" + later], nonce)
        require_refusal(original[3][2]["response"], prefix)
    if remaining:
        reveal, cover = (pipes[label] for label in ("stale-reveal", "covered"))
        start = [("prepare", "sent"), ("prepare", "received")]
        require([frame[:2] for frame in reveal] == [*start, ("reveal", "sent"), ("reveal", "received")] and
                [frame[:2] for frame in cover] == [*start, ("commit", "sent"), ("commit", "received")],
                "missing or repeated stale reveal or covered pointer phase")
        stale = pipes["stale-scope-original"][1][2]["response"]["row_witness"]
        permit = require_reveal_scope(reveal[1][2]["response"], stale)
        require(reveal[2][2]["request"] == {"operation": "reveal_grid_row", "reveal_witness": permit} and
                row(samples["stale-scope/before"], 120)["containerId"] is None,
                "stale reveal did not exercise the original offscreen permit")
        require_refusal(reveal[3][2]["response"], "stale-reveal")
        require_no_effect(samples["stale-scope/replacement"], samples["stale-reveal/after"], nonce)
        witness = ready(cover[1][2]["response"], trace["pipes"]["covered"]["target"], "Note")
        other, = (entry["observation"] for entry in decoy if entry["label"] == "covered/decoy-before")
        covered = [int(other["handle"]), other["pid"]]
        require(trace["controls"]["covered"] == {"point": witness["point"], "beforeHit": covered, "afterHit": covered} and
                cover[2][2]["request"] == {"operation": "action", "row_witness": witness},
                "foreign cover did not bracket the original physical point")
        require_refusal(cover[3][2]["response"], "covered")
        require_no_effect(samples["covered/before"], samples["covered/after"], nonce)
    else:
        replay_paired_refusals(wire, receiver, decoy, trace)


def replay_paired_refusals(wire, receiver, decoy, trace):
    nonce = trace["nonce"]
    for label, args in PAIRED_REFUSALS.items():
        ident = trace["controls"][label]["requestId"]
        reply = original_gesture(wire, ident)
        require(reply.arguments == args, f"{label}: wrong original public refusal request")
        require_public_refusal(label, reply)
        before, after = bracket(receiver, label, ident)
        if label == "no-opt-in":
            require(grid(before)["target"]["visibleInViewport"] is False, "no-opt-in target was already visible")
        require_no_effect(before, after, nonce)
        foreign_before, foreign_after = bracket(decoy, label, ident, decoy=True)
        require_fresh_pair((foreign_before["seq"], foreign_before), (foreign_after["seq"], foreign_after),
                           state(before, required=("main",)))
        require(grid(foreign_before) == grid(foreign_after) and
                not pointer_effects(foreign_before, foreign_after, nonce, decoy=True),
                f"{label}: the independently sampled foreign receiver changed")


def replay_archive(output):
    _replay_archive(output)


def _replay_archive(output, *, historical=False):
    stamp = load(output / "identity.json")
    references = stamp["requestedReferenceFrameworks"]
    require(stamp["scope"] == "grid-row-gestures" and stamp["card"] == "NCD-034" and stamp["productStatus"] == "NOT_QUALIFIED" and
            references in ([], ["wpf"]), "not original Grid gesture evidence")
    remaining = not references
    schemas = ("grid-row-gestures/reveal-v1", "grid-row-gestures/reveal-v2") if remaining else ("grid-row-gestures/v2",)
    for side in (("candidate",) if remaining else ("reference", "candidate")):
        label = "wpf-" + side
        trace = load(output / f"{label}-grid-gestures.json")
        require(trace["schema"] in schemas and trace["side"] == side and
                drained(load(output / f"{label}-processes.json")),
                "wrong installation or unnatural cleanup")
        wire = load(output / f"{label}-wire.json")
        receiver = journal(output / f"{label}-fixture-witnesses.jsonl")
        decoy = journal(output / f"{label}-decoy-witnesses.jsonl")
        replay_public(wire, receiver, trace, decoy=decoy, remaining=remaining, historical=historical)
        if side == "candidate":
            replay_controls(wire, receiver, trace, decoy=decoy, remaining=remaining)
        replay_decoy(receiver, decoy, trace["nonce"])


def replay_original_remaining(path):
    with path.open("rb") as source:
        require(hashlib.file_digest(source, "sha256").hexdigest() ==
                "4bd705f5623e6fb2c4b83742e97cf197bba954401a07fac55991b918bd9e74e2",
                "wrong original hosted remaining Grid archive")
        source.seek(0)
        with ZipFile(source) as archive:
            require(archive.testzip() is None, "damaged original hosted remaining Grid archive")
            _replay_archive(ZipPath(archive), historical=True)


def replay_original_right(path):
    with path.open("rb") as source:
        require(hashlib.file_digest(source, "sha256").hexdigest() ==
                "be5671029a1a4f30492569791d17bb33f5000d0dd10a97992f7de973f640e301",
                "wrong original hosted Grid archive")
        source.seek(0)
        with ZipFile(source) as archive:
            stamp = json.loads(archive.read("identity.json"))
            result = {"sourceSha": stamp["sourceSha"], "runId": stamp["runId"],
                      "attempt": stamp["attempt"], "productStatus": stamp["productStatus"], "rightClick": {}}
            for side in ("reference", "candidate"):
                label = "wpf-" + side
                trace = json.loads(archive.read(f"{label}-grid-gestures.json"))
                wire = json.loads(archive.read(f"{label}-wire.json"))
                receiver, decoy = ([json.loads(line) for line in archive.read(f"{label}-{name}-witnesses.jsonl").splitlines()]
                                   for name in ("fixture", "decoy"))
                require(drained(json.loads(archive.read(f"{label}-processes.json"))), "original peers did not drain")
                action, nonce = "right_click_row", trace["nonce"]
                left_before, left_after = bracket(receiver, "click_row", 5)
                before, after = bracket(receiver, action, 6)
                reply = original_gesture(wire, 6)
                require(reply.arguments == {**SELECTOR, "action": action, "row_index": 1, "column": "Note"},
                        "wrong retained right-click request")
                delivery = verified_delivery(action, 1, "Note", before, after, nonce, signed=True)
                require_reply(reply, delivery, native=side == "candidate", historical=True)
                command = trace["receiverSamples"][-1]
                close = receiver[-1]
                require(close["label"] == command["label"] == action + "/menu-closed" and
                        close["nextRequest"] == command["nextRequest"] == 7 and
                        command["command"] == "close-virtual-grid-menu" and command["seq"] == close["observation"]["seq"],
                        "missing original fixture menu-close control")
                require_menu_closed(after, close["observation"], nonce)
                left = pointer_effects(left_before, left_after, nonce)
                require([packet["kind"] for packet in left] == ["left-down", "left-up"] and
                        all(packet["signature"] == SIGNATURE for packet in left), "extra input during original left request")
                require_no_extra_input(receiver, nonce, left + pointer_effects(before, after, nonce))
                replay_decoy(receiver, decoy, nonce)
                result["rightClick"][side] = {**delivery, "requestId": 6, "fixtureClosed": True}
            return result


def replay_original_reveal(path):
    with path.open("rb") as source:
        require(hashlib.file_digest(source, "sha256").hexdigest() ==
                "6ca90fdf21ec50df4393b09f34543159ce007b046bb4f35f3ede720f30f1ea75", "wrong original hosted reveal archive")
        source.seek(0)
        with ZipFile(source) as archive:
            require(archive.testzip() is None, "damaged original hosted reveal archive")
            stamp = json.loads(archive.read("identity.json"))
            evidence = {"sourceSha": stamp["sourceSha"], "runId": stamp["runId"], "attempt": stamp["attempt"], "sides": {}}
            for side in ("reference", "candidate"):
                label = "wpf-" + side
                trace = json.loads(archive.read(f"{label}-grid-gestures.json"))
                wire = json.loads(archive.read(f"{label}-wire.json"))
                receiver, decoy = ([json.loads(line) for line in archive.read(f"{label}-{name}-witnesses.jsonl").splitlines()]
                                   for name in ("fixture", "decoy"))
                require(drained(json.loads(archive.read(f"{label}-processes.json"))), "original peers did not drain")
                nonce = trace["nonce"]
                allowed = []
                results = evidence["sides"][side] = {}
                for request_id, (action, index, column, options) in enumerate(GESTURES, 5):
                    before, after = bracket(receiver, action, request_id)
                    reply = original_gesture(wire, request_id)
                    require(reply.arguments == {**SELECTOR, **options, "action": action, **({"column": column} if column else {})},
                            "wrong original gesture request")
                    if side == "candidate" and column:
                        offsets = [grid(sample)["gestures"]["offset"] for sample in (before, after)]
                        require(offsets[0] == 0 < offsets[1] and not row(after, index)["visibleInViewport"] and
                                "viewport may have moved" in (reply.error or "").lower() and
                                "do not automatically retry" in (reply.error or "").lower() and
                                not pointer_effects(before, after, nonce), "original attempt was not a genuine partial reveal")
                        require_selection_same(before, after)
                        results[action] = {"requestId": request_id, "offsets": offsets, "pointerDispatched": False,
                                           "outcome": "viewport-effect-unconfirmed"}
                    else:
                        delivery = verified_delivery(action, index, column, before, after, nonce, signed=True)
                        require_reply(reply, delivery, native=side == "candidate", historical=True)
                        allowed.extend(pointer_effects(before, after, nonce))
                        results[action] = {**delivery, "requestId": request_id}
                require_no_extra_input(receiver, nonce, allowed)
                replay_decoy(receiver, decoy, nonce)
            return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    replay = parser.add_mutually_exclusive_group()
    replay.add_argument("--remaining", action="store_true", help="run only the native reveal and outstanding refusal controls")
    replay.add_argument("--replay", type=Path, help="verify extracted diagnostics without opening any window")
    replay.add_argument("--replay-original-right", type=Path, help="verify the right-click effect in the unchanged hosted RED ZIP")
    replay.add_argument("--replay-original-reveal", type=Path, help="verify retained left clicks, frozen double click and the partial native reveal")
    replay.add_argument("--replay-original-remaining", type=Path, help="verify the unchanged hosted reveal and controls ZIP")
    args = parser.parse_args()
    if args.replay_original_right:
        print(json.dumps(replay_original_right(args.replay_original_right)))
    elif args.replay_original_reveal:
        print(json.dumps(replay_original_reveal(args.replay_original_reveal)))
    elif args.replay_original_remaining:
        replay_original_remaining(args.replay_original_remaining)
    elif args.replay:
        replay_archive(args.replay)
    else:
        nonce = secrets.token_hex(16)
        run("NCD-034", (TOOL,), partial(journey, nonce=nonce, remaining=args.remaining), profiles=("primary",),
            reference_frameworks=() if args.remaining else None, scope="grid-row-gestures",
            decoy_environment={**SCENE, NONCE: nonce}, compare_observations=compare_gestures)
        replay_archive(Path(os.environ["PARITY_SCRATCH"]) / "grid-row-gestures-raw")
