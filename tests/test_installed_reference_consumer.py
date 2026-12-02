"""Protocol controls for the installed Python reference collector."""

from unittest.mock import AsyncMock

import pytest

from tests.installed_reference_consumer import Wire


@pytest.mark.asyncio
async def test_catalog_follows_cursors_and_retains_all_item_metadata():
    first = {"name": "second", "inputSchema": {"required": ["field"]}, "_meta": {"flag": True}}
    last = {"name": "first", "annotations": {"readOnlyHint": False}}
    wire = Wire(None)
    wire.request = AsyncMock(
        side_effect=[
            {"tools": [first], "nextCursor": "opaque"},
            {"tools": [last]},
        ]
    )
    catalog, order, pages = await wire.catalog("tools/list", "tools", "name")
    assert (catalog, order, pages) == (
        {"second": first, "first": last},
        ["second", "first"],
        [1, 1],
    )
    assert wire.request.await_args.args == ("tools/list", {"cursor": "opaque"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second, reason",
    [
        ({"tools": [{"name": "same"}]}, "duplicate"),
        ({"tools": [], "nextCursor": "cycle"}, "cursor"),
    ],
)
async def test_corrupt_second_page_is_not_a_complete_capture(second, reason):
    wire = Wire(None)
    wire.request = AsyncMock(
        side_effect=[{"tools": [{"name": "same"}], "nextCursor": "cycle"}, second]
    )
    with pytest.raises(ValueError, match=reason):
        await wire.catalog("tools/list", "tools", "name")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_id", [True, 1.0, "1", 2])
async def test_wrong_response_id_cannot_confirm_a_cancelled_call(reply_id):
    wire = Wire(None)
    wire.receive = AsyncMock(return_value={"id": reply_id, "error": {"message": "cancelled"}})
    with pytest.raises(ValueError, match="unexpected response"):
        await wire.response(1)
