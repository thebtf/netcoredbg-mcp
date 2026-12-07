import pytest

from .native_grid_qualification import index_record, install_cell, paired
from .native_replacement_verify import save


def original_request(ident, arguments):
    return {ident: {"request": {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                                "params": {"name": "ui_grid", "arguments": dict(arguments)}},
                    "response": {"jsonrpc": "2.0", "id": ident, "result": {}}}}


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
