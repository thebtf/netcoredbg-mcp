import pytest

from .native_grid_qualification import index_record, install_cell, paired, require_dialog_refusal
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


def test_same_action_for_a_different_logical_row_is_not_a_counterpart():
    requested = {"action": "right_click_row", "row_index": 1, "column": "Note"}
    installed = original_request(9, requested), [], {}
    released = original_request(6, {**requested, "row_index": 2}), [], {}
    with pytest.raises(ValueError, match="paired input for right_click_row mismatch"):
        paired("right_click_row", installed, released, (9,), (6,))


@pytest.mark.parametrize("changed", ["sourceSha", "packageSha256"])
def test_candidate_cell_from_another_source_or_package_cannot_be_replayed(tmp_path, changed):
    stage = tmp_path / "raw" / "reads"
    stage.mkdir(parents=True)
    original = {"sourceSha": "a" * 40, "packageSha256": "b" * 64}
    save(stage / "identity.json", original)
    with pytest.raises(ValueError, match="reads installation identity mismatch"):
        install_cell(tmp_path, {**original, changed: "c" * len(original[changed])}, "reads", "candidate")
