"""Exercise the Grid replay against retained installed MCP frames, not simulated providers."""

import json
import os
from pathlib import Path

import pytest

from .native_grid_reads_consumer import INVALID_ACTION, MISSING_COLUMN, TOOL, named_cell_facts, replay_aliases
from .native_provider_evidence import original_tool_pairs
from .native_replacement_verify import load
from .native_virtualized_item_consumer import GRID
from .native_window_discovery_consumer import Call


@pytest.fixture
def archive():
    directory = os.environ.get("NCD_034_GRID_ARCHIVE")
    if not directory:
        pytest.skip("set NCD_034_GRID_ARCHIVE to the installed Grid capture directory")
    return Path(directory)


@pytest.fixture(params=("reference", "candidate"))
def frames(archive, request):
    return load(archive / f"wpf-{request.param}-wire.json")


def grid_pairs(frames):
    for ident, pair in original_tool_pairs(frames).items():
        params = pair["request"]["params"]
        if params["name"] == TOOL:
            yield ident, params["arguments"], pair


def test_real_empty_cell_cannot_be_replaced_with_missing_column(frames):
    _, arguments, pair = next(row for row in grid_pairs(frames)
                              if row[1] == {"action": "visible_rows", "automation_id": GRID})
    body = Call(TOOL, arguments, pair["request"], pair["response"]).body
    named_cell_facts(body)
    anchor = next(row for row in body["visible_rows"] if row["row_index"] == 0)
    anchor["cells"][MISSING_COLUMN] = anchor["cells"].pop("Note")
    next(cell for cell in anchor["cell_values"] if cell["column"] == "Note")["column"] = MISSING_COLUMN
    with pytest.raises(ValueError, match="fabricated a value for the absent named column"):
        named_cell_facts(body)


def test_alias_replay_rejects_a_missing_literal_alias(archive, frames):
    pairs = list(grid_pairs(frames))
    if load(archive / "identity.json")["runId"] == 47558170486:
        # The retained original run started with visible_rows and cannot prove this slice.
        with pytest.raises(ValueError, match="missing exact Grid ROWS exchange"):
            replay_aliases(frames, pairs[0][0])
        return

    start = next((ident for ident, arguments, _ in pairs if arguments["action"] == INVALID_ACTION), None)
    assert start is not None, "new capture did not send the frozen action-catalog probe"
    evidence = replay_aliases(frames, start)
    omitted = next(call.request["id"] for call in evidence["selected_rows"][1] if call.arguments["action"] == "selected")
    remaining = [frame for frame in frames if json.loads(frame["text"]).get("id") != omitted]
    with pytest.raises(ValueError, match="missing exact Grid selected exchange"):
        replay_aliases(remaining, start)
