import pytest

from .native_grid_qualification import index_record, install_cell, paired, replay_range, require_dialog_refusal
from .native_replacement_verify import save
from .native_window_discovery_consumer import Call


def original_request(ident, arguments):
    return {ident: {"request": {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                                "params": {"name": "ui_grid", "arguments": dict(arguments)}},
                    "response": {"jsonrpc": "2.0", "id": ident, "result": {}}}}


@pytest.mark.parametrize("defect", [None, "missing", "different-request", "owned-as-decoy", "edited", "submitted"])
def test_dialog_refusal_requires_its_own_unchanged_foreign_picker(defect):
    path = r"C:\scratch\dialog-open-input.txt"
    label, ident = "stale-selection", 28
    own = dict(pid=1, processStartTicks="100", ownerHandle="10", dialogHandle="11", generation=1, openSeq=1,
               title="Discovery File Dialog", role="main", phase="open", dialogVisible=True, expectedPath=path,
               editStateHash="a" * 64, fileOkCount=0, acceptedPath=None, dialogResult=None)
    decoy = {**own, "role": "decoy", "pid": 2, "ownerHandle": "20", "dialogHandle": "21"}
    witnesses = {label + suffix: {"observation": {**row, "seq": seq}, "nextRequest": request}
                 for suffix, row, seq, request in ((":before", own, 3, ident), (":after", own, 4, ident + 1),
                     (":decoy-before", decoy, 8, ident), (":decoy-after", decoy, 9, ident + 1))}
    if defect == "missing":
        del witnesses[label + ":decoy-before"]
    elif defect == "different-request":
        witnesses[label + ":decoy-before"]["nextRequest"] = ident - 1
    elif defect == "owned-as-decoy":
        for suffix in (":decoy-before", ":decoy-after"):
            witnesses[label + suffix]["observation"].update(pid=own["pid"])
    elif defect in ("edited", "submitted"):
        after = witnesses[label + ":decoy-after"]["observation"]
        after.update({"editStateHash": "b" * 64} if defect == "edited" else {"fileOkCount": 1})
    call = Call("ui_file_dialog", {"path": path}, {"id": ident}, {"result": {"structuredContent": {
        "error": "The original target changed before dispatch.",
        "data": {"input_status": "not_dispatched", "application_outcome": "not_attempted"},
    }}})
    if defect:
        with pytest.raises(ValueError):
            require_dialog_refusal(witnesses, label, ident, call)
    else:
        require_dialog_refusal(witnesses, label, ident, call)


@pytest.mark.parametrize("defect", [None, "blocked", "wrong-index", "wrong-name", "receiver-did-not-select",
                                    "different-grid", "refusal-moved-selection"])
def test_range_replay_requires_the_original_reply_and_actual_receiver(defect):
    action = {"action": "select_range", "start_index": 1, "end_index": 2}
    calls = original_request(5, action) | original_request(6, {**action, "start_index": 120, "end_index": 121})
    names = ["Virtual row 1", "Virtual row 2"]
    kind = {"requested_action": "select_range", "canonical_action": "select_range"}
    accepted = {**kind, "status": "PASS", "confirmed_selection": True, "observed_selected_indices": [1, 2],
                "selected_rows": [{"cells": {"Name": name}} for name in names]}
    if defect == "blocked":
        accepted["status"] = "BLOCKED"
    if defect == "wrong-index":
        accepted["observed_selected_indices"] = [1, 3]
    if defect == "wrong-name":
        accepted["selected_rows"][1]["cells"]["Name"] = "Different row"
    calls[5]["response"]["result"]["structuredContent"] = accepted
    calls[6]["response"]["result"]["structuredContent"] = {**kind, "status": "AMBIGUOUS", "selection_mutated": False}

    def row(index):
        return {"rowIndex": index, "name": f"Virtual row {index}", "containerId": None, "containerMatchesItem": False}

    original = {"automationId": "DiscoveryVirtualGrid", "rowCount": 160, "gridInstance": 1,
                "anchor": row(0), "target": row(120), "selectedRowNames": []}
    selected = {**original, "selectedRowNames": [] if defect == "receiver-did-not-select" else names,
                "gridInstance": 2 if defect == "different-grid" else 1}
    settled = {**selected, "selectedRowNames": names[:1]} if defect == "refusal-moved-selection" else selected
    receiver = [{"label": f"range:{label}", "nextRequest": number, "observation": {"virtualGrid": grid}}
                for number, label, grid in ((5, "before", original), (6, "after", selected), (7, "out-of-viewport", settled))]
    if defect is None:
        replay_range(calls, receiver)
    else:
        with pytest.raises(ValueError):
            replay_range(calls, receiver)


@pytest.mark.parametrize("defect", [None, "early-decoy", "missing-terminal", "cloned-terminal", "realized-after-last-read"])
def test_final_grid_selection_requires_a_post_reply_sample_from_both_receivers(defect):
    from .native_grid_qualification import replay_grid_effects
    from .native_grid_reads_consumer import ALPHA

    def row(index):
        return {"rowIndex": index, "name": f"Virtual row {index}", "containerId": None, "containerMatchesItem": False}

    grid = {"automationId": "DiscoveryVirtualGrid", "rowCount": 160, "gridInstance": 1,
            "anchor": row(0), "target": row(120), "selectedRowNames": []}
    final = {**grid, "target": {**row(120), "containerId": 10, "containerMatchesItem": True}} if defect == "realized-after-last-read" else grid

    def sample(label, request, seq, state=grid):
        return {"label": label, "nextRequest": request, "observation": {"seq": seq, "virtualGrid": state}}

    owned = [sample("before-grid-reads", 5, 1), sample("after-grid-reads", 19, 2)]
    if defect != "missing-terminal":
        owned.append(sample("after-final-selection", 20, 2 if defect == "cloned-terminal" else 3, final))
    foreign = [sample("before-grid-reads", 5, 1), sample("after-grid-reads", 5 if defect == "early-decoy" else 20, 2)]
    arguments = {"action": "selected_rows"}
    calls = original_request(11, arguments) | original_request(19, arguments)
    for request in calls.values():
        request["response"]["result"]["structuredContent"] = {
            "status": "PASS", "requested_action": "selected_rows", "canonical_action": "selected_rows",
            "selected_rows": [{"row_index": 0, "selected": True, "cells": {"Label": ALPHA}, "cell_values": [],
                               "bounds": {"x": 0, "y": 0, "width": 1, "height": 1}}],
        }
    if defect is None:
        replay_grid_effects("reads", calls, owned, foreign)
    else:
        with pytest.raises(ValueError, match="bracket|changed selection or realization"):
            replay_grid_effects("reads", calls, owned, foreign)


@pytest.mark.parametrize("when", [5, 9])
def test_grid_options_decoy_brackets_end_after_the_four_requests(when):
    from .native_grid_qualification import replay_grid_effects

    grid = {"automationId": "DiscoveryVirtualGrid", "rowCount": 160, "gridInstance": 1, "selectedRowNames": [],
            **{label: {"rowIndex": index, "name": f"Virtual row {index}", "containerId": None,
                       "containerMatchesItem": False} for label, index in (("anchor", 0), ("target", 120))}}

    def brackets(after):
        return [{"label": label, "nextRequest": request, "observation": {"seq": seq, "virtualGrid": grid}}
                for seq, (label, request) in enumerate((("options:before", 5), ("options:after", after)), 1)]

    if when == 9:
        replay_grid_effects("options", {}, brackets(9), brackets(9))
    else:
        with pytest.raises(ValueError, match="decoy.*bracket"):
            replay_grid_effects("options", {}, brackets(9), brackets(when))


def test_column_profile_cannot_be_covered_by_a_row_only_action():
    requested = {"action": "right_click_row", "row_index": 1, "column": "Note"}
    installed = original_request(9, requested), [], {"files": {"wire": "native.json"}}
    released = original_request(6, requested), [], {"files": {"wire": "released.json"}}
    proof = paired("right_click_row", installed, released, (9,), (6,))
    assert index_record("tool:ui_grid/column", "The original Note cell received the right click.", [proof])["id"] == "tool:ui_grid/column"

    for side in ("reference", "actual"):
        arguments = proof[side]["calls"][0]["request"]["params"]["arguments"]
        column = arguments.pop("column")
        with pytest.raises(ValueError, match=f"no {side} call for tool:ui_grid/column"):
            index_record("tool:ui_grid/column", "The original Note cell received the right click.", [proof])
        arguments["column"] = column


@pytest.mark.parametrize("kind", ["open", "save"])
@pytest.mark.parametrize("outcome", ["preserved", "wrong-prefilled-path", "refused-without-effect",
                                     "wrong-recipient", "closed-decoy", "wrong-file", "unknown"])
def test_released_dialog_requires_current_observed_effect(kind, outcome):
    from .native_file_dialog_consumer import FILES, released_submission

    file, marker_key, marker = FILES[kind]
    path = rf"C:\scratch\{file}"
    before = dict(pid=1, processStartTicks="100", ownerHandle="10", dialogHandle="11", generation=1,
                  openSeq=1, seq=1, title="Discovery File Dialog", role="main", kind=kind, phase="open",
                  dialogVisible=True, expectedPath=path, editStateHash="a" * 64, fileOkCount=0,
                  acceptedPath=None, dialogResult=None)
    foreign = {**before, "pid": 2, "role": "decoy", "ownerHandle": "20", "dialogHandle": "21"}
    after = {**before, "seq": 2, "phase": "closed", "dialogVisible": False, "dialogDestroyed": True,
             "dialogResult": True, "fileOkCount": 1, "outcome": "accepted", "returnedPath": path,
             "acceptedPath": path, marker_key: marker}
    foreign_after = {**foreign, "seq": 2}
    body = {"completed": True, "path": path}
    if outcome in ("wrong-prefilled-path", "wrong-file"):
        name = "not-the-requested-file.txt" if outcome == "wrong-prefilled-path" else "unrelated.txt"
        after.update(outcome="rejected", returnedPath=rf"C:\scratch\{name}", acceptedPath=None,
                     markerRead=None, markerWritten=None)
    elif outcome in ("refused-without-effect", "unknown"):
        after = {**before, "seq": 2}
        error = "Could not enter file path." if outcome == "refused-without-effect" else "Do not automatically retry."
        body = {"error": error}
    elif outcome == "wrong-recipient":
        foreign_after["fileOkCount"] = 1
    elif outcome == "closed-decoy":
        foreign_after.update(phase="closed", dialogVisible=False, dialogDestroyed=True)
    args = {"path": path, **({"accept_button": "Save"} if kind == "save" else {})}
    answer = Call("ui_file_dialog", args, {"id": 6}, {"result": {"structuredContent": body}})
    if outcome in ("wrong-recipient", "closed-decoy", "wrong-file", "unknown"):
        with pytest.raises(ValueError):
            released_submission(kind, answer, before, after, foreign, foreign_after)
    else:
        assert released_submission(kind, answer, before, after, foreign, foreign_after) == outcome


@pytest.mark.parametrize("defect", [None, "still-open", "foreign-submit", "wrong-terminal"])
def test_released_completion_cannot_replace_the_closed_open_witness(defect):
    from .native_file_dialog_consumer import released_closed

    path = r"C:\scratch\dialog-open-input.txt"
    opened = {"pid": 1, "processStartTicks": "100", "ownerHandle": "10", "dialogHandle": "11", "generation": 1,
              "openSeq": 1, "seq": 1, "title": "Discovery File Dialog", "role": "main", "kind": "open",
              "phase": "open", "dialogVisible": True, "expectedPath": path, "editStateHash": "a" * 64,
              "fileOkCount": 0, "acceptedPath": None, "dialogResult": None}
    closed = {**opened, "seq": 2, "closeSeq": 2, "phase": "closed", "dialogVisible": False,
              "dialogDestroyed": True, "dialogResult": False, "outcome": "closed"}
    terminal = {**closed, "seq": 3}
    foreign = {**opened, "pid": 2, "role": "decoy", "ownerHandle": "20", "dialogHandle": "21"}
    foreign_after = {**foreign, "seq": 2}
    if defect == "still-open":
        closed.update(dialogDestroyed=False, dialogVisible=True)
    elif defect == "foreign-submit":
        foreign_after["fileOkCount"] = 1
    elif defect == "wrong-terminal":
        terminal.update(dialogHandle="99")
    answer = Call("ui_file_dialog", {"path": path}, {"id": 6}, {"result": {"structuredContent": {
        "completed": True, "path": path}}})
    if defect:
        with pytest.raises(ValueError):
            released_closed(answer, opened, closed, terminal, foreign, foreign_after)
    else:
        assert released_closed(answer, opened, closed, terminal, foreign, foreign_after) == "completion-without-effect"


def test_same_action_for_a_different_logical_row_is_not_a_counterpart():
    requested = {"action": "right_click_row", "row_index": 1, "column": "Note"}
    installed = original_request(9, requested), [], {}
    released = original_request(6, {**requested, "row_index": 2}), [], {}
    with pytest.raises(ValueError, match="paired input for right_click_row mismatch"):
        paired("right_click_row", installed, released, (9,), (6,))


@pytest.mark.parametrize("cleanup", [None, "forced"])
@pytest.mark.parametrize("startup_failed", [False, True])
def test_prepared_capture_does_not_launch_another_cell_without_natural_cleanup(
    tmp_path, monkeypatch, cleanup, startup_failed,
):
    import asyncio

    from . import native_grid_qualification as grid

    launched = []

    async def failed_cleanup(side, framework, paths, workspace, output, proof, **kwargs):
        launched.append(side)
        if cleanup:
            retired = {"pid": 1, "exit_code": 0, "forced": False, "remaining_observed_processes": 0}
            save(output / f"{framework}-{side}-processes.json", {"peer": retired, "decoy": {**retired, "forced": True}})
        if startup_failed:
            raise RuntimeError("fixture launch failed")

    monkeypatch.setattr(grid, "capture_side", failed_cleanup)
    error = (pytest.raises(RuntimeError, match="fixture launch failed") if startup_failed
             else pytest.raises(ValueError, match="cleanup unconfirmed"))
    with error as failure:
        asyncio.run(grid.capture(tmp_path / "evidence", tmp_path / "work", {}, (), (), prepared=True))
    if startup_failed:
        assert "cleanup unconfirmed" in "\n".join(failure.value.__notes__)
    assert launched == ["reference"]


@pytest.mark.parametrize("change", [None, "host", "debugger", "receiver", "decoy", "birth"])
def test_prepared_cell_requires_exact_apphosts_and_original_incarnations(tmp_path, change):
    from .native_grid_qualification import require_prepared_cell

    stamp = {"installedHost": r"C:\run\primary\NetCoreDbg.Mcp.Stateless.exe",
             "installedBridge": r"C:\run\primary\bridge\FlaUIBridge.exe",
             "fixture": r"C:\run\fixture\ProviderAttachFixture.dll",
             "fixtureApphost": r"C:\run\fixture\ProviderAttachFixture.exe",
             "fixtureRuntime": r"C:\run\runtime\dotnet.exe",
             "stockDebugger": r"C:\run\stock\netcoredbg.exe"}
    peer = {"pid": 1, "images": [stamp["installedBridge"], stamp["stockDebugger"]], "inventory": [
        {"pid": 1, "imagePath": stamp["installedHost"]},
        {"pid": 2, "parent": 1, "imagePath": stamp["stockDebugger"]},
        {"pid": 3, "parent": 2, "imagePath": stamp["fixtureRuntime"], "birth": 1.0}]}
    decoy = {"pid": 4, "inventory": [{"pid": 4, "imagePath": stamp["fixtureApphost"], "birth": 2.0}]}
    if change == "host":
        peer["inventory"][0]["imagePath"] = r"C:\other\NetCoreDbg.Mcp.Stateless.exe"
    elif change == "debugger":
        peer["images"][1] = r"C:\other\netcoredbg.exe"
    elif change == "receiver":
        peer["inventory"][2]["imagePath"] = r"C:\other\dotnet.exe"
    elif change == "decoy":
        decoy["inventory"][0]["imagePath"] = r"C:\other\ProviderAttachFixture.exe"
    elif change == "birth":
        peer["inventory"][2]["birth"] = 0.5
    prefix = "wpf-candidate"
    save(tmp_path / (prefix + "-observation.json"), {"pid": 3, "processStartTicks": "621355968010000000"})
    save(tmp_path / (prefix + "-decoy.json"), {"pid": 4, "processStartTicks": "621355968020000000"})
    save(tmp_path / (prefix + "-setup.json"), {"mcpServers": {"netcoredbg": {"env": {"NETCOREDBG_PATH": stamp["stockDebugger"]}}}})
    start = {"program": stamp["fixture"], "cwd": r"C:\run\fixture", "pre_build": False}
    calls = original_request(3, start) | original_request(4, {}) | original_request(5, {})
    for ident, tool, body in ((3, "start_debug", {"success": True}), (4, "get_debug_state", {"debuggeePid": 3}),
                              (5, "stop_debug", {"success": True})):
        calls[ident]["request"]["params"]["name"] = tool
        calls[ident]["response"]["result"]["structuredContent"] = body
    args = (tmp_path, prefix, stamp, "candidate", calls, {"peer": peer, "decoy": decoy}, [], [])
    if change:
        with pytest.raises(ValueError, match="exact bridge and stock debugger|wrong installed process image"):
            require_prepared_cell(*args)
    else:
        require_prepared_cell(*args)


@pytest.mark.parametrize("changed", ["sourceSha", "packageSha256"])
def test_candidate_cell_from_another_source_or_package_cannot_be_replayed(tmp_path, changed):
    stage = tmp_path / "raw" / "reads"
    stage.mkdir(parents=True)
    original = {"sourceSha": "a" * 40, "packageSha256": "b" * 64}
    save(stage / "identity.json", original)
    with pytest.raises(ValueError, match="reads installation identity mismatch"):
        install_cell(tmp_path, {**original, changed: "c" * len(original[changed])}, "reads", "candidate")
