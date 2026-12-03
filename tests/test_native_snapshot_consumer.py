import pytest

from . import native_snapshot_consumer as observer
from .native_window_discovery_consumer import Call, ObservationError


def answer(name, data, *, outer_error=False):
    return Call(
        name, {}, {}, {"result": {"structuredContent": {"data": data}, "isError": outer_error}}
    )


@pytest.mark.asyncio
async def test_retirement_with_a_visible_old_name_is_not_an_empty_store(monkeypatch):
    async def visible_old_name(wire, name, args):
        return answer(
            name,
            {"status": "FAIL", "reason": "snapshot not found", "available_snapshots": ["initial"]},
        )

    monkeypatch.setattr(observer, "call", visible_old_name)
    with pytest.raises(ObservationError, match="after-stop"):
        await observer.Session.empty_store(None, "after-stop")


def test_a_capture_must_match_the_fixtures_own_fields_and_count():
    values = {observer.MUTABLE: False, observer.KEPT: True}
    data = {
        "status": "PASS",
        "snapshot": "s",
        "fields": ["enabled"],
        "selector": {"root_id": observer.ROOT},
        "element_count": 2,
        "returned_count": 2,
        "omitted_count": 0,
        "elements": [{"element_id": k, "enabled": v} for k, v in values.items()],
    }
    observer.capture_rows(answer("ui_snapshot", data), "s", values)
    with pytest.raises(ObservationError):
        observer.capture_rows(answer("ui_snapshot", data, outer_error=True), "s", values)
    with pytest.raises(ObservationError, match="effective WPF values"):
        observer.capture_rows(answer("ui_snapshot", data), "s", {**values, observer.MUTABLE: True})
    with pytest.raises(ObservationError, match="incomplete"):
        observer.capture_rows(answer("ui_snapshot", {**data, "element_count": 3}), "s", values)


def test_unchanged_control_must_not_appear_as_the_changed_one():
    data = {
        "status": "PASS",
        "before": "a",
        "after": "b",
        "fields": ["enabled"],
        "removed": [],
        "added": [{"element_id": observer.ADDED, "enabled": True}],
        "changed": [
            {
                "element_id": observer.MUTABLE,
                "changes": {"enabled": {"before": True, "after": False}},
            }
        ],
    }
    observer.changes(answer("ui_diff", data), "a", "b", changed=True)
    with pytest.raises(ObservationError, match="wrong diff"):
        observer.changes(answer("ui_diff", {**data, "changed": []}), "a", "b", changed=True)
    data["changed"][0]["element_id"] = observer.KEPT
    with pytest.raises(ObservationError, match="wrong diff"):
        observer.changes(answer("ui_diff", data), "a", "b", changed=True)
