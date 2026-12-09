"""Exercise installed transport refusals for stale Grid range and Realize commits."""

import argparse
import asyncio
import ctypes
import json
import os
import secrets
import shutil
import struct
import time
from contextlib import asynccontextmanager, nullcontext
from functools import partial
from pathlib import Path

import psutil

from .native_grid_reads_consumer import action_body
from .native_replacement_bootstrap import unpack
from .native_replacement_verify import identity, load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_virtualized_item_consumer import GRID, NAME, PROFILE, grid_sample
from .native_window_discovery_consumer import (
    DecoyOracle, Oracle, call, read_observation, require_fresh_pair, state, tree_facts, wait_for_phase,
)
from .native_window_discovery_runner import capture_side, exited_cleanly, fixture_runtime, managed, private_environment
from .native_window_read_pair import drained

RANGE = {"action": "select_range", "automation_id": GRID, "columns": ["Name"], "start_index": 1, "end_index": 2}
NAMES = ["Virtual row 1", "Virtual row 2"]
SCOPE = "DiscoveryVirtualGridScope"
REFUSAL = {"status": "refused", "code": "UI_ACTION_TARGET_CHANGED"}
MAX_FRAME = 8192
MAX_OBSERVATION_FRAME = 262144


def runtime_id(value):
    return isinstance(value, list) and 1 <= len(value) <= 64 and all(type(part) is int for part in value)


def prepared_id(response):
    require(response.get("status") == "ready" and runtime_id(response.get("elementRuntimeId")),
            f"the action helper did not prepare an eligible grid: {response}")
    return response["elementRuntimeId"]


def ready_grid(raw, *, replaced_later=False, read_grid=grid_sample):
    grid = read_grid(raw)
    rows = grid.get("rangeRows")
    if grid.get("generatorStatus") != "ContainersGenerated" or not isinstance(rows, list) or len(rows) != 2:
        raise ValueError("fixture did not publish the range's actual containers")
    for index, row in enumerate(rows, start=1):
        replaced = replaced_later and index == RANGE["end_index"]
        name = NAMES[index - 1] + (" replacement" if replaced else "")
        automation_id = f"VirtualRow{index}" + ("Replacement" if replaced else "")
        require(row.get("rowIndex") == index and row.get("name") == name and
                row.get("automationId") == automation_id and row.get("containerMatchesItem") is True and
                type(row.get("containerId")) is int and row["containerId"] > 0,
                f"row {index} was not present in the real generator")
    require(len({row["containerId"] for row in rows}) == len(rows), "the range reused one container")
    require(grid["selectedRowNames"] == [] and type(grid.get("selectionChanges")) is int,
            "the range was already selected or the selection counter was absent")
    return grid


def verify_commit(old_id, new_id, commit, response, before, after, terminal):
    require(runtime_id(old_id) and runtime_id(new_id) and old_id != new_id,
            "same-selector prepare did not resolve a different grid runtime identity")
    require(commit == {"operation": "action", "elementRuntimeId": old_id}, "commit did not echo the exact old identity")
    require(response == REFUSAL, f"expected an authenticated stale-target refusal, received {response}")
    require(before == after == terminal, "replacement or detached receiver changed across stale commit")


def offscreen_grid(grid):
    require(grid["anchor"]["containerId"] is not None and grid["target"]["containerId"] is None,
            f"grid did not preserve a realized anchor and offscreen {NAME}")
    return grid


async def commit_stale_realize(exchange, old_id, new_id, before, sample, sample_decoy, witness, bound, case):
    offscreen_grid(before)
    commit = {"operation": "action", "elementRuntimeId": old_id}
    post_commit = {}
    try:
        response = await exchange("commit", commit)
    finally:
        for label in ("afterRealizeCommit", "realizeSettled"):
            for receiver, capture in (("owned", sample), ("decoy", sample_decoy)):
                try:
                    post_commit[label, receiver] = await capture(label)
                except Exception as error:
                    case.setdefault("sampleErrors", {})[f"{label}/{receiver}"] = f"{type(error).__name__}: {error}"
    require("sampleErrors" not in case, "could not observe both receivers after Realize commit")
    after = offscreen_grid(grid_sample(post_commit["afterRealizeCommit", "owned"]))
    terminal = offscreen_grid(grid_sample(post_commit["realizeSettled", "owned"]))
    verify_commit(old_id, new_id, commit, response, before, after, terminal)

    foreign_after = post_commit["afterRealizeCommit", "decoy"]
    foreign_terminal = post_commit["realizeSettled", "decoy"]
    for baseline, observed in ((witness, foreign_after), (foreign_after, foreign_terminal)):
        require_fresh_pair(baseline, observed, bound)
        require({key: value for key, value in baseline[1].items() if key not in ("seq", "sampledSeq")} ==
                {key: value for key, value in observed[1].items() if key not in ("seq", "sampledSeq")},
                "the decoy changed across the stale Realize commit")
    case["status"] = "passed"
    return foreign_terminal


def verify_selection_unchanged(before, after):
    require(type(before.get("selectionChanges")) is int and type(after.get("selectionChanges")) is int and
            before["selectionChanges"] == after["selectionChanges"], "selection-change counter changed")
    require(before.get("selectedRowNames") == after.get("selectedRowNames") == [] and
            before["detachedSelection"] == after["detachedSelection"], "selected rows changed")


def verify_no_mutation(response, before, after):
    verify_selection_unchanged(before, after)
    result = response.get("result")
    require(response == REFUSAL or (response.get("status") == "succeeded" and isinstance(result, dict) and
            result.get("status") == "BLOCKED" and result.get("selection_mutated") is False),
            f"expected a no-mutation rejection, received {response}")


def verify_later_row_identity(before, after, original_grid, current_grid):
    require(runtime_id(original_grid) and original_grid == current_grid and
            before["gridInstance"] == after["gridInstance"] and before["rowCount"] == after["rowCount"],
            "later row control changed the grid identity or row count")
    first_before, later_before = before["rangeRows"]
    first_after, later_after = after["rangeRows"]
    require(first_before == first_after and first_after.get("visibleInViewport") is True,
            "first requested row did not stay unchanged and visible")
    require(later_before["name"] != later_after["name"] and later_before["automationId"] != later_after["automationId"] and
            later_before.get("visibleInViewport") is True and later_after.get("visibleInViewport") is True,
            "later requested row was not replaced by a visible row")


def scope_tree_ids(tree, target, expectation):
    require(tree.get("kind") == "ui_window_tree" and
            tree.get("process") == {key: target[key] for key in ("processId", "processIdentity")} and
            tree.get("window") == {"hwnd": expectation["hwnd"], "runtimeId": expectation["rootRuntimeId"]},
            "scope observation did not bind to the original window")
    nodes = tree["nodes"]
    scopes = [node for node in nodes if node["automationId"] == SCOPE]
    grids = [node for node in nodes if node["automationId"] == GRID]
    require(len(scopes) == len(grids) == 1, "scope observation did not return one public scope and grid")
    scope, grid = scopes[0], grids[0]
    node = grid
    while node["parentId"] is not None:
        parent = node["parentId"]
        require(0 <= parent < node["nodeId"], "scope observation contains an invalid ancestry")
        node = nodes[parent]
        if node == scope:
            require(runtime_id(scope["runtimeId"]) and runtime_id(grid["runtimeId"]), "scope or grid runtime ID is unreadable")
            return scope["runtimeId"], grid["runtimeId"]
    raise ValueError("the grid is not under the observed public root_id")


def verify_scope_identity(before, after, original_grid, current_grid):
    old_scope, old_observed_grid = before
    new_scope, new_observed_grid = after
    require(runtime_id(old_scope) and runtime_id(new_scope) and old_scope != new_scope and
            original_grid not in (old_scope, new_scope),
            "the same root_id did not identify a different UIA scope")
    require(runtime_id(original_grid) and old_observed_grid == original_grid == current_grid == new_observed_grid,
            "reparenting did not retain the same Grid UIA runtime ID")


def incarnation(sample):
    return sample["pid"], sample["started"], sample["windows"]["main"]["hwnd"]


class RangeOracle(Oracle):
    commands = ("virtual-grid-sample", "replace-virtual-grid", "replace-virtual-grid-later-row",
                "restore-virtual-grid-later-row", "wrap-virtual-grid", "replace-virtual-grid-scope",
                "scroll-virtual-grid-viewport")

    async def sample(self, bound, ledger, label, action="virtual-grid-sample"):
        sequence = self.send(action)
        async with asyncio.timeout(15):
            while True:
                raw = read_observation(self.directory)
                if isinstance(raw, dict) and raw.get("seq") == sequence:
                    ledger[label] = {"monotonicNs": time.monotonic_ns(), "action": action, "observation": raw}
                    require(not any(row["seq"] == sequence for row in raw["rejections"]), f"fixture rejected {action}")
                    require(incarnation(state(raw, required=("main",))) == incarnation(bound),
                            "the receiver process, birth or window changed")
                    return raw
                await asyncio.sleep(0.08)


def server_pid(transport):
    from ctypes import wintypes

    get_pid = ctypes.WinDLL("kernel32", use_last_error=True).GetNamedPipeServerProcessId
    get_pid.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    get_pid.restype = wintypes.BOOL
    pid = wintypes.ULONG()
    if not get_pid(transport.get_extra_info("pipe").fileno(), ctypes.byref(pid)):
        raise ctypes.WinError(ctypes.get_last_error())
    return pid.value


@asynccontextmanager
async def bridge_pipe(paths, workspace, output, ledger, label, target, *, observe=False):
    from asyncio.windows_events import ProactorEventLoop

    _, host, bridge, debugger, dotnet = paths
    mode = "native-ui-observe" if observe else "native-ui-action"
    name = f"{mode}-{secrets.token_hex(16)}"
    nonce, correlation = secrets.token_hex(16), secrets.token_hex(16)
    trace = ledger[label] = {"mode": mode, "pipeName": name, "target": target, "frames": [], "process": {}}
    command = [bridge, f"--{mode}-pipe", name, nonce, str(target["processId"])]
    env = private_environment(workspace, host, debugger, bridge, dotnet)
    with (output / f"{label}.stderr").open("wb") as error:
        async with managed(command, bridge.parent, env, error, trace["process"],
                           on_eof=lambda tail: trace.update(stdout=tail.decode("utf-8", errors="replace"))) as (proc, _):
            trace["launchedPid"] = proc.pid
            loop = asyncio.get_running_loop()
            if not isinstance(loop, ProactorEventLoop):
                raise ValueError("Windows proactor loop required for bounded duplex pipe reads")
            frame_limit = MAX_OBSERVATION_FRAME if observe else MAX_FRAME
            reader = asyncio.StreamReader(limit=frame_limit)
            protocol = asyncio.StreamReaderProtocol(reader)
            async with asyncio.timeout(10):
                while True:
                    try:
                        transport, _ = await loop.create_pipe_connection(lambda: protocol, rf"\\.\pipe\{name}")
                        break
                    except FileNotFoundError:
                        require(proc.returncode is None, "the packaged helper exited before opening its pipe")
                        await asyncio.sleep(0.08)
            writer = asyncio.StreamWriter(transport, protocol, reader, loop)
            try:
                trace["pipeServerPid"] = server_pid(transport)
                require(trace["pipeServerPid"] == proc.pid and proc.returncode is None,
                        "the local pipe server was not the exact launched packaged helper")

                async def exchange(stage, request):
                    envelope = {"nonce": nonce, "correlationId": correlation, "request": request}
                    payload = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
                    require(0 < len(payload) <= MAX_FRAME, "request exceeded the one-shot frame limit")
                    frame = struct.pack("<i", len(payload)) + payload
                    trace["frames"].append({"stage": stage, "direction": "sent", "monotonicNs": time.monotonic_ns(),
                                            "rawHex": frame.hex(), "envelope": envelope})
                    received = {"stage": stage, "direction": "received", "rawHex": ""}
                    async def read_bytes(size):
                        try:
                            data = await reader.readexactly(size)
                        except asyncio.IncompleteReadError as exc:
                            received["rawHex"] += exc.partial.hex()
                            raise
                        received["rawHex"] += data.hex()
                        return data

                    async with asyncio.timeout(10):
                        writer.write(frame)
                        await writer.drain()
                        trace["frames"].append(received)
                        length, = struct.unpack("<i", await read_bytes(4))
                        require(0 < length <= frame_limit, f"invalid reply frame length {length}")
                        body = await read_bytes(length)
                    received["monotonicNs"] = time.monotonic_ns()
                    reply = json.loads(body)
                    received["envelope"] = reply
                    require(isinstance(reply, dict) and set(reply) == {"nonce", "correlationId", "response"} and
                            reply["nonce"] == nonce and reply["correlationId"] == correlation and
                            isinstance(reply["response"], dict), f"unauthenticated {stage} reply")
                    return reply["response"]

                yield exchange
            finally:
                trace["pipeCloseStartedNs"] = time.monotonic_ns()
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 5)
    require(exited_cleanly(trace["process"]), f"{label}: packaged helper did not exit cleanly")
    trace["helperExitedNs"] = time.monotonic_ns()


async def commit_with_immediate_sample(exchange, old_id, sample, before, *, scope=False):
    commit = {"operation": "action", "elementRuntimeId": old_id}
    try:
        response = await exchange("commit", commit)
    finally:
        raw = await sample("afterCommit")
    after = grid_sample(raw)
    verify_no_mutation(response, before, after)
    if scope:
        # A row-level BLOCKED result would not prove the old scope was rejected.
        require(response == REFUSAL, f"expected an authenticated scope refusal, received {response}")
    require(before == after, "the immediate post-commit receiver changed")
    settled = grid_sample(await sample("settled"))
    verify_selection_unchanged(before, settled)
    require(before == settled, "the settled post-commit receiver changed")


async def replace_later_row(pipe, sample, prepare, case):
    before = ready_grid(await sample("beforePrepare"))
    async with pipe("later-row-old") as exchange:
        old_id = prepared_id(await exchange("prepare", prepare))
        frozen = ready_grid(await sample("afterPrepare"))
        require(frozen == before, "prepare changed the original rows")
        replacement = await sample("replaced", "replace-virtual-grid-later-row")
        after = ready_grid(replacement, replaced_later=True)
        change = replacement["virtualGridLaterRowReplacement"]
        require(change["seq"] == replacement["seq"] and change["before"] == frozen and change["after"] == after and
                all(change.get(key) is True for key in ("firstItemUnchanged", "laterItemRemoved", "replacementAtSameIndex")),
                "fixture did not replace exactly the later requested item at its original index")
        verify_selection_unchanged(frozen, after)
        async with pipe("later-row-current") as fresh:
            new_id = prepared_id(await fresh("prepare", prepare))
        pre_commit = ready_grid(await sample("beforeCommit"), replaced_later=True)
        require(pre_commit == after, "fresh prepare changed the replaced row or its receiver")
        verify_later_row_identity(frozen, pre_commit, old_id, new_id)
        await commit_with_immediate_sample(exchange, old_id, sample, pre_commit)
    case["status"] = "passed"


async def replace_scope(pipe, sample, target, prepare, case):
    scope_prepare = {**prepare, "selector": {**RANGE, "root_id": SCOPE}}
    expected = prepare["expectedTarget"]

    async def observe(label):
        async with pipe(label, observe=True) as exchange:
            return await exchange("observe", {**target, "operation": "get_window_tree", "maxDepth": 8, "maxChildren": 16})

    before = ready_grid(await sample("wrapped", "wrap-virtual-grid"), replaced_later=True)
    before_tree = await observe("scope-before")
    async with pipe("scope-old") as exchange:
        prepared = await exchange("prepare", scope_prepare)
        frozen = ready_grid(await sample("afterPrepare"), replaced_later=True)
        require(frozen == before, "scoped prepare changed the initial receiver")
        replacement = await sample("replaced", "replace-virtual-grid-scope")
        after = grid_sample(replacement)
        change = replacement["virtualGridScopeReplacement"]
        require(change["seq"] == replacement["seq"] and change["before"] == before and change["after"] == after,
                "scope replacement receipt did not match the observed transition")
        verify_selection_unchanged(before, after)
        after_tree = await observe("scope-after")
        async with pipe("scope-current") as fresh:
            fresh_prepared = await fresh("prepare", scope_prepare)
        pre_commit = grid_sample(await sample("beforeCommit"))
        require(pre_commit == after, "scope observation or fresh prepare changed the replacement receiver")
        try:
            require(change["oldScopeDetached"] is True and change["sameGridReparented"] is True and
                    before["scopeAutomationId"] == after["scopeAutomationId"] == SCOPE and
                    before["scopeInstance"] != after["scopeInstance"] and before["gridInstance"] == after["gridInstance"],
                    "fixture did not reparent the same grid from a distinct scope with the same public root_id")
            old_id, new_id = prepared_id(prepared), prepared_id(fresh_prepared)
            before_ids = scope_tree_ids(before_tree, target, expected)
            after_ids = scope_tree_ids(after_tree, target, expected)
            verify_scope_identity(before_ids, after_ids, old_id, new_id)
        except ValueError as error:
            case.update(status="unqualified", reason=str(error))
            raise
        await commit_with_immediate_sample(exchange, old_id, sample, pre_commit, scope=True)
    case["status"] = "passed"


def require_retained_row_refusal(response, before, immediate, settled):
    result = response.get("result")
    visibility = result.get("ensure_visible_result") if isinstance(result, dict) else None
    require(response.get("status") == "succeeded" and isinstance(result, dict) and
            result.get("status") == "BLOCKED" and result.get("selection_mutated") is False and
            result.get("action_skipped") is True and isinstance(visibility, dict) and
            visibility.get("status") == "BLOCKED" and
            visibility.get("reason") == "current grid visibility evidence is unavailable" and
            visibility.get("viewport_effect_unconfirmed") is None,
            "the prepared row did not return an explicit pre-effect visibility refusal")
    require(before == immediate == settled, "stale single-row commit changed the viewport or selection")


async def review_retained_visibility(wire, pipe, sample, prepare):
    from .native_grid_row_actions_consumer import witnessed

    args = {"automation_id": GRID, "columns": ["Name"], "identity": {"column": "Name"}, "max_scrolls": 0}
    read_grid = partial(grid_sample, row_count=24, target_index=20)
    before = ready_grid(await sample("retainedOffscreen", "scroll-virtual-grid-viewport"), read_grid=read_grid)
    old_row, target = before["rangeRows"][1], before["target"]
    visible = before["visibleIndices"]
    require(old_row["visibleInViewport"] is False and 2 not in visible and
            target["visibleInViewport"] is True and target["rowIndex"] in visible,
            "fixture did not keep row 2 realized outside the visible viewport")

    async def require_provider_row(receiver):
        row = receiver["rangeRows"][1]
        raw = await call(wire, "ui_grid", {"automation_id": GRID, "columns": ["Name"], "action": "visible_rows"})
        rows = action_body(raw, "visible_rows", "visible_rows")["visible_rows"]
        matches = [item for item in rows if item.get("row_index") == row["rowIndex"]]
        require(len(matches) == 1 and matches[0]["cells"].get("Name") == row["name"],
                "UIA did not expose the realized offscreen data row")

    await require_provider_row(before)
    viewport = await call(wire, "ui_grid", {"automation_id": GRID, "identity": args["identity"], "action": "viewport",
        "expect": {"selected_payload_preserved": True}})
    snapshot = action_body(viewport, "viewport", "viewport")["snapshot"]
    require([row["index"] for row in snapshot["visible_rows"]] == visible and
            (snapshot["first_visible_index"], snapshot["last_visible_index"]) == (visible[0], visible[-1]) and
            snapshot["selected_rows"] == [], "public viewport did not match the independently clipped grid")
    shown = await call(wire, "ui_grid", {**args, "action": "ensure_visible", "row_index": target["rowIndex"]})
    visibility = action_body(shown, "ensure_visible", "ensure_visible")
    require(visibility.get("already_visible") is True, "the visible target did not take the no-scroll path")
    witnessed(target["rowIndex"], before, visibility, select=False)
    require(read_grid(await sample("afterVisibleRead")) == before, "visibility reads changed the receiver")

    selector = {**args, "action": "select_row", "row_index": 2, "ensure_visible": True}
    prepare = {**prepare, "action": "grid_select_row", "selector": selector}
    async with pipe("offscreen-row-old") as exchange:
        old_id = prepared_id(await exchange("prepare", prepare))
        require(read_grid(await sample("afterPrepare")) == before, "offscreen prepare changed the receiver")
        raw = await sample("replaced", "replace-virtual-grid-later-row")
        replacement = ready_grid(raw, replaced_later=True, read_grid=read_grid)
        change = raw["virtualGridLaterRowReplacement"]
        require(change["seq"] == raw["seq"] and change["before"] == before and change["after"] == replacement and
                change["laterItemRemoved"] is True and change["replacementAtSameIndex"] is True and
                replacement["rangeRows"][1]["visibleInViewport"] is False and
                replacement["visibleIndices"] == visible and replacement["gridInstance"] == before["gridInstance"],
                "replacement did not leave a different realized offscreen row in the original slot and grid")
        await require_provider_row(replacement)
        async with pipe("offscreen-row-current") as fresh:
            require(prepared_id(await fresh("prepare", prepare)) == old_id, "fresh prepare resolved a different Grid")
        require(read_grid(await sample("beforeCommit")) == replacement, "fresh prepare changed the receiver")
        try:
            response = await exchange("commit", {"operation": "action", "elementRuntimeId": old_id})
        finally:
            immediate = read_grid(await sample("afterCommit"))
            settled = read_grid(await sample("settled"))
        require_retained_row_refusal(response, replacement, immediate, settled)

    selected = await call(wire, "ui_grid", selector)
    after = read_grid(await sample("freshSelection"))
    result = action_body(selected, "select_row", "select_row")
    row = after["rangeRows"][1]
    shown = result["ensure_visible_result"]
    require(shown.get("status") == "PASS" and shown.get("already_visible") is False and
            shown.get("resolved_row") == result.get("resolved_row") and
            after["gridInstance"] == replacement["gridInstance"] and row["visibleInViewport"] is True and
            after["selectedRowNames"] == [row["name"]] and after["selectionChanges"] == replacement["selectionChanges"] + 1 and
            result.get("confirmed_selection") is True and result["resolved_row"]["row_index"] == row["rowIndex"] and
            result["resolved_row"]["identity"] == row["name"],
            "fresh selection did not scroll to and select the exact replacement row once")


async def journey(wire, fixture, oracle_dir, decoy_dir, framework, side, *, paths, output, trace, positive,
                  scope_replacement, visibility_review, range_only=False):
    require((framework, side) == ("wpf", "candidate"), "stale transport proof requires the packaged WPF candidate")
    owned = RangeOracle(oracle_dir)
    decoy = DecoyOracle(decoy_dir)
    owned_profile = {**PROFILE, "NATIVE_DISCOVERY_GRID_VIEWPORT_WITNESS": "1",
                     "NATIVE_DISCOVERY_GRID_RETAIN_ROWS": "1"} if visibility_review else PROFILE
    started = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent),
        "env": {**owned_profile, "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir)}, "pre_build": False, "stop_at_entry": False})
    require(not started.error and started.body.get("success") is True, "the installed host did not start its fixture")
    bound = await wait_for_phase(owned, "main", required=("main",))
    pid, birth, hwnd = incarnation(bound)
    debug = await call(wire, "get_debug_state")
    require(not debug.error and debug.body.get("debuggeePid") == pid and birth.isdecimal() and int(birth) > 0,
            "the installed adapter did not attest the fixture's process lifetime")
    receiver = psutil.Process(pid)
    require(receiver in psutil.Process(wire.process.pid).children(recursive=True),
            "the receiver is not an owned fixture descendant")
    trace["receiverProcess"] = {"pid": pid, "birthTicks": birth, "hwnd": hwnd, "image": receiver.exe()}
    peer_tree = await call(wire, "ui_get_window_tree", {"max_depth": 4, "max_children": 16})
    require(not peer_tree.error and tree_facts(peer_tree.body)["count"] == 1, "ordinary MCP did not observe one owned window")
    target = {"processId": pid, "processIdentity": f"process_{pid}_start_{birth}", "hwnd": int(hwnd)}
    pipes, samples, foreign = trace["pipes"], trace["owned"], trace["decoy"]

    async def sample_decoy(label):
        pair = await decoy.bracket()
        foreign[label] = {"monotonicNs": time.monotonic_ns(), "observation": pair[1]}
        return pair

    witness = await sample_decoy("before")
    ready_grid(witness[1])
    async with bridge_pipe(paths, oracle_dir.parent, output, pipes, "root", target, observe=True) as exchange:
        root = await exchange("observe", {**target, "operation": "get_window_tree", "maxDepth": 0, "maxChildren": 1})
        require(root.get("kind") == "ui_window_tree" and
                root.get("process") == {key: target[key] for key in ("processId", "processIdentity")} and
                root["window"].get("hwnd") == hwnd and runtime_id(root["window"].get("runtimeId")),
                f"packaged observer did not pin the owned root: {root}")
    expectation = {"processIdentity": target["processIdentity"], "hwnd": hwnd, "rootRuntimeId": root["window"]["runtimeId"]}
    prepare = {**target, "operation": "prepare_action", "action": "grid_select_range", "selector": RANGE,
               "expectedTarget": expectation}
    prepare_realize = {**prepare, "action": "realize_virtualized_item",
                       "selector": {"container_automation_id": GRID, "property": "Name", "value": NAME}}
    pipe = partial(bridge_pipe, paths, oracle_dir.parent, output, pipes, target=target)
    if visibility_review:
        await review_retained_visibility(wire, pipe, partial(owned.sample, bound, samples), prepare)
        observed = await sample_decoy("visibilityReview")
        require_fresh_pair(witness, observed, bound)
        require(grid_sample(witness[1]) == grid_sample(observed[1]), "visibility review changed the decoy Grid")
        trace["visibilityReview"]["status"] = "passed"
        return

    if not range_only:
        later = trace["laterRowReplacement"]
        await replace_later_row(pipe, partial(owned.sample, bound, later["owned"]), prepare, later)
    if scope_replacement:
        scope = trace["scopeReplacement"]
        await replace_scope(pipe, partial(owned.sample, bound, scope["owned"]), target, prepare, scope)

    sample = partial(owned.sample, bound, samples)
    baseline_command = "virtual-grid-sample" if range_only else "restore-virtual-grid-later-row"
    before = offscreen_grid(ready_grid(await sample("beforePrepare", baseline_command)))
    offscreen_grid(grid_sample(witness[1]))
    require(before["detachedSelection"] is None, "receiver started with a replaced grid")
    commit = None
    post_commit = {}

    async def capture_receivers(label):
        for receiver, capture in (("owned", sample), ("decoy", sample_decoy)):
            try:
                post_commit[label, receiver] = await capture(label)
            except Exception as error:
                trace.setdefault("postCommitErrors", {})[f"{label}/{receiver}"] = f"{type(error).__name__}: {error}"

    decoy_before_commit = witness
    realize_pipe = nullcontext() if range_only else pipe("realize-stale")
    try:
        async with pipe("stale") as exchange, realize_pipe as realize:
            old_id = prepared_id(await exchange("prepare", prepare))
            frozen = ready_grid(await owned.sample(bound, samples, "afterPrepare"))
            require(frozen == before, "prepare alone changed the original receiver")
            if realize is not None:
                realize_old_id = prepared_id(await realize("prepare", prepare_realize))
                require(realize_old_id == old_id, "Realize did not prepare the same old Grid as range selection")
                require(offscreen_grid(ready_grid(await sample("afterRealizePrepare"))) == frozen,
                        "Realize prepare changed the original receiver")
            replacement = await sample("replaced", "replace-virtual-grid")
            after = ready_grid(replacement)
            replaced = replacement["virtualGridReplacement"]
            require(replaced["seq"] == replacement["seq"] and replaced["oldGridDetached"] is True and
                    replaced["before"] == frozen and replaced["after"] == after and after["gridInstance"] != frozen["gridInstance"] and
                    after["detachedSelection"] == frozen["selectedRowNames"] and
                    {row["containerId"] for row in after["rangeRows"]}.isdisjoint(row["containerId"] for row in frozen["rangeRows"]),
                    "replacement did not detach the prepared grid and preserve the same observable range on a new grid")
            # A fresh prepare proves the replacement is eligible without authorizing a second commit.
            offscreen_grid(after)
            async with pipe("replacement") as fresh:
                new_id = prepared_id(await fresh("prepare", prepare))
            require(old_id != new_id, "replacement still reported the old provider runtime identity")
            if realize is not None:
                async with pipe("realize-replacement") as fresh:
                    realize_new_id = prepared_id(await fresh("prepare", prepare_realize))
                require(realize_new_id == new_id, "fresh Realize did not prepare the same replacement Grid as range selection")
                realize_before = offscreen_grid(ready_grid(await sample("beforeRealizeCommit")))
                require(realize_before == after, "fresh prepares changed the replacement or detached grid")
                decoy_before_commit = await commit_stale_realize(realize, realize_old_id, realize_new_id, realize_before,
                    sample, sample_decoy, witness, bound, trace["realizeReplacement"])
            pre_commit = ready_grid(await sample("beforeCommit"))
            require(pre_commit == after, "the range commit's fixture baseline changed")
            commit = {"operation": "action", "elementRuntimeId": old_id}
            try:
                response = await exchange("commit", commit)
            finally:
                await capture_receivers("afterCommit")
    finally:
        if commit is not None:
            await capture_receivers("settled")
    require("postCommitErrors" not in trace, "could not observe both receivers after commit")
    after_commit = ready_grid(post_commit["afterCommit", "owned"])
    terminal = ready_grid(post_commit["settled", "owned"])
    foreign_after = post_commit["afterCommit", "decoy"]
    foreign_terminal = post_commit["settled", "decoy"]
    require_fresh_pair(decoy_before_commit, foreign_after, bound)
    require_fresh_pair(foreign_after, foreign_terminal, bound)
    require(grid_sample(witness[1]) == grid_sample(foreign_after[1]) == grid_sample(foreign_terminal[1]),
            "the same-selector decoy grid changed during the internal proof")
    verify_commit(old_id, new_id, commit, response, pre_commit, after_commit, terminal)
    trace["internalTransportRefused"] = True

    if positive:
        reply = await call(wire, "ui_grid", RANGE)
        observed = grid_sample(await owned.sample(bound, samples, "ordinaryMcpControl"))
        positive_decoy = await sample_decoy("ordinaryMcpControl")
        field = action_body(reply, "select_range", "select_range")
        require(observed["gridInstance"] == terminal["gridInstance"] and observed["selectedRowNames"] == NAMES and
                observed["detachedSelection"] == terminal["detachedSelection"] and
                observed["selectionChanges"] > terminal["selectionChanges"] and field.get("confirmed_selection") is True and
                field.get("observed_selected_indices") == [1, 2] and [row["cells"]["Name"] for row in field["selected_rows"]] == NAMES,
                "ordinary MCP did not select the exact rows on the live replacement")
        require_fresh_pair(foreign_terminal, positive_decoy, bound)
        require(grid_sample(positive_decoy[1]) == grid_sample(foreign_terminal[1]), "ordinary MCP changed the decoy grid")
        trace["ordinaryMcpSelected"] = True


def run(positive, scope_replacement, visibility_review=False, *, range_only=False):
    env = os.environ
    sha = env["GITHUB_SHA"]
    require_runner(sha)
    require(env["PARITY_CARD"] == "NCD-034" and env["PARITY_MODE"] in ("grid-stale", "grid-selection"),
            "wrong hosted grid scope")
    require(not visibility_review or (env["PARITY_MODE"] == "grid-stale" and not positive and not scope_replacement),
            "visibility review must run alone in the hosted grid-stale scope")
    require(not range_only or (env["PARITY_MODE"] == "grid-stale" and not any((visibility_review, positive, scope_replacement))),
            "range-only proof must run alone in the hosted grid-stale scope")
    run_id, attempt, job_id = (int(env[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "PARITY_JOB_ID"))
    scratch = Path(env["PARITY_SCRATCH"]).resolve(strict=True)
    require(scratch == Path(env["RUNNER_TEMP"]).resolve(strict=True) / f"native-replacement-{run_id}-{attempt}", "unowned scratch")

    def staged(path):
        resolved = Path(path).resolve(strict=True)
        require(resolved.is_file() and resolved.is_relative_to(scratch), f"unowned staged input: {resolved.name}")
        return resolved

    package, debugger = staged(env["PARITY_PACKAGE"]), staged(env["PARITY_DEBUGGER"])
    fixture = staged(scratch / "ProviderAttachFixture/ProviderAttachFixture.dll")
    staged(fixture.with_suffix(".exe"))
    stamp = identity(package, sha, env["PARITY_RUNNER_IMAGE"], run_id, attempt, job_id, paired=False)
    output = scratch / "read-diagnostic" / "grid-stale"
    output.mkdir(parents=True)
    root = scratch / "installed-grid-stale"
    root.mkdir()
    trace = {"scope": "internal-packaged-action-transport", "pipes": {}, "owned": {}, "decoy": {},
             "internalTransportRefused": False, "ordinaryMcpSelected": False,
             "realizeReplacement": {"status": "incomplete", "scope": "internal-packaged-action-transport"},
             "laterRowReplacement": {"status": "incomplete", "owned": {}},
             "scopeReplacement": {"status": "incomplete" if scope_replacement else "not-requested", "owned": {}}}
    if visibility_review:
        trace["visibilityReview"] = {"status": "incomplete"}
    if range_only:
        trace["rangeOnly"] = True
        for case in ("realizeReplacement", "laterRowReplacement"):
            trace[case]["status"] = "not-requested"
    try:
        host = unpack(package, root / "candidate")
        bridge = staged(host.parent / "bridge/FlaUIBridge.exe")
        require(sha256(host) == stamp["hostSha256"], "wrong installed candidate")
        save(output / "identity.json", {**stamp, "card": "NCD-034", "bridgeSha256": sha256(bridge),
             "debuggerSha256": sha256(debugger), "fixtureSha256": sha256(fixture),
             "fixtureAppHostSha256": sha256(fixture.with_suffix(".exe")), "ordinaryMcpControlRequested": positive,
             "scopeReplacementRequested": scope_replacement, **({"visibilityReviewRequested": True} if visibility_review else {}),
             **({"rangeOnlyRequested": True} if range_only else {})})
        sdk = shutil.which("dotnet")
        if sdk is None:
            raise ValueError("missing hosted fixture runtime")
        runtime = fixture_runtime(Path(sdk).resolve(strict=True), root / "fixture-runtime")
        paths = fixture, host, bridge, debugger, runtime
        callback = partial(journey, paths=paths, output=output, trace=trace, positive=positive,
                           scope_replacement=scope_replacement, visibility_review=visibility_review, range_only=range_only)
        asyncio.run(capture_side("candidate", "wpf", paths, root / "session", output, {}, journey=callback,
                                 tools=("ui_grid", "ui_get_window_tree"), decoy_environment=PROFILE))
        require(drained(load(output / "wpf-candidate-processes.json")), "installed peer or decoy cleanup unconfirmed")
        trace["cleanExit"] = True
    except Exception as error:
        trace["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        save(output / "stale-range-evidence.json", trace)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-positive", action="store_true", help="after refusal, select the same range through ordinary installed MCP")
    parser.add_argument("--scope-replacement", action="store_true", help="qualify a replaced root_id wrapper around the same Grid UIA element")
    parser.add_argument("--visibility-review", action="store_true", help="prove retained offscreen row binding and viewport evidence")
    parser.add_argument("--range-only", action="store_true", help="prove only stale range refusal and receiver capture ordering")
    args = parser.parse_args()
    run(args.mcp_positive, args.scope_replacement, args.visibility_review, range_only=args.range_only)
