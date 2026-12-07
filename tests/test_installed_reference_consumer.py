"""Protocol controls for the installed Python reference collector."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.installed_python_reference import (
    FILES,
    REFERENCE,
    publish_capture,
    read_json,
    release_counts,
)
from tests.installed_reference_consumer import Wire, diagnostic_log


def test_extra_template_cannot_be_frozen_into_the_released_catalog():
    catalog = read_json(REFERENCE / "catalog.json")["catalog"]
    catalog["resourceTemplates"]["debug://unexpected/{id}"] = {}
    with pytest.raises(ValueError, match="resourceTemplates"):
        release_counts(catalog)


def test_failed_second_file_copy_leaves_destination_available_for_retry(tmp_path):
    captured = tmp_path / "captured"
    captured.mkdir()
    target = tmp_path / "published"
    (captured / FILES[0]).write_bytes(b"first")
    with pytest.raises(FileNotFoundError):
        publish_capture(captured, target)
    assert not target.exists()
    (captured / FILES[1]).write_bytes(b"second")
    publish_capture(captured, target)
    assert [p.read_bytes() for p in (target / name for name in FILES)] == [b"first", b"second"]
    (captured / FILES[0]).write_bytes(b"cannot replace")
    with pytest.raises(OSError):
        publish_capture(captured, target)
    assert (target / FILES[0]).read_bytes() == b"first"


def test_cli_failure_exposes_a_bounded_stderr_tail(tmp_path, capsys):
    with pytest.raises(ValueError, match="lost stdout"):
        with diagnostic_log(tmp_path / "stderr") as stream:
            stream.write(b"old prefix" + b"x" * 5000 + b"actual startup failure")
            raise ValueError("lost stdout")
    stderr = capsys.readouterr().err
    assert "actual startup failure" in stderr and "old prefix" not in stderr


@pytest.mark.asyncio
async def test_catalog_follows_cursors_and_retains_all_item_metadata():
    first = {"name": "second", "inputSchema": {"required": ["field"]}, "_meta": {"flag": True}}
    last = {"name": "first", "annotations": {"readOnlyHint": False}}
    expected = deepcopy({"second": first, "first": last})
    wire = Wire(None)
    wire.request = AsyncMock(
        side_effect=[
            {"tools": [first], "nextCursor": "opaque"},
            {"tools": [last]},
        ]
    )
    catalog, order, pages = await wire.catalog("tools/list", "tools", "name")
    assert (catalog, order, pages) == (
        expected,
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
@pytest.mark.parametrize(
    "members", [{}, {"result": {}, "error": {"code": 0, "message": "Request cancelled"}}]
)
async def test_response_must_have_exactly_one_outcome(members):
    wire = Wire(None)
    wire.receive = AsyncMock(return_value={"id": 9, **members})
    with pytest.raises(ValueError, match="outcome"):
        await wire.response(9)


@pytest.mark.asyncio
@pytest.mark.parametrize("options, expected_timeout", [({}, 15), ({"response_timeout": 40}, 40)])
async def test_wire_uses_supplied_timeout_for_reading_response(monkeypatch, options, expected_timeout):
    stdout = asyncio.StreamReader()
    stdout.feed_data(b'{"jsonrpc":"2.0","id":1,"result":{}}\n')
    timed_read = AsyncMock(wraps=asyncio.wait_for)
    monkeypatch.setattr(asyncio, "wait_for", timed_read)
    wire = Wire(SimpleNamespace(stdout=stdout), **options)

    assert (await wire.response(1))["result"] == {}
    assert timed_read.await_args.args[1] == expected_timeout


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_id", [True, 1.0, "1", 2])
async def test_wrong_response_id_cannot_confirm_a_cancelled_call(reply_id):
    wire = Wire(None)
    wire.receive = AsyncMock(return_value={"id": reply_id, "error": {"message": "cancelled"}})
    with pytest.raises(ValueError, match="unexpected response"):
        await wire.response(1)
