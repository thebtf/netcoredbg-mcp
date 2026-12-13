import json
from types import SimpleNamespace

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


@pytest.mark.asyncio
@pytest.mark.parametrize('truncated', (False, True))
async def test_large_capture_checks_retention_separately_from_the_reply(tmp_path, monkeypatch, truncated):
    own = {'pid': 12, 'started': '1500', 'windows': {'main': {'hwnd': '77'}}}
    fingerprint = {'length': observer.LARGE_TEXT_LENGTH, 'sha256': observer.LARGE_TEXT_SHA256}
    foreign = {'pid': 13, 'processStartTicks': '1600', 'handle': '88'}
    before, after = ((seq, {**foreign, 'seq': seq, 'sampledSeq': seq}) for seq in (1, 2))
    samples = iter((before, after))
    text = 'L' * observer.LARGE_TEXT_LENGTH
    replies = {
        'start_debug': {'success': True},
        'get_debug_state': {'debuggeePid': 12},
        'large': {'status': 'PASS', 'snapshot': 'large', 'fields': ['text'],
                  'selector': {'automation_id': 'SnapshotLargeText'},
                  'elements': [{'element_id': 'SnapshotLargeText', 'text': text}]},
        'projection': {'status': 'PASS', 'elements': [{'element_id': 'SnapshotLargeText', 'enabled': True}]},
        'ui_diff': {'status': 'PASS', 'before': 'large', 'after': 'projection', 'fields': ['text'],
                    'added': [], 'removed': [], 'changed': [
                        {'element_id': 'SnapshotLargeText',
                         'changes': {'text': {'before': text[:-1] if truncated else text, 'after': None}}}]},
    }

    async def observe(*_args, **_kwargs):
        return own, fingerprint

    async def bracket():
        return next(samples)

    async def call(_wire, name, arguments=None):
        if name == 'ui_snapshot':
            assert arguments is not None
            return answer(name, replies.pop(arguments['snapshot']))
        return answer(name, replies.pop(name))

    monkeypatch.setattr(observer, 'wait_for_phase', observe)
    monkeypatch.setattr(observer, 'SnapshotOracle', lambda _: SimpleNamespace(observe=observe))
    monkeypatch.setattr(observer, 'DecoyOracle', lambda _: SimpleNamespace(bracket=bracket))
    monkeypatch.setattr(observer, 'call', call)
    journey = observer.large_snapshot_journey(SimpleNamespace(next_id=7), tmp_path / 'fixture.dll',
                                               tmp_path / 'owned', tmp_path, 'wpf', 'reference')
    if truncated:
        with pytest.raises(ObservationError, match='retained text differs'):
            await journey
        return
    report = await journey
    samples_seen = [json.loads(line) for line in (tmp_path / 'witnesses.jsonl').read_text().splitlines()]
    assert samples_seen[-1]['observation'] == after[1]
    assert report.rows['tool:ui_snapshot']['facts']['status'] == 'complete'
    assert report.rows['tool:ui_diff']['facts'] == {'stored': True}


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


def test_duplicate_refusal_preserves_all_and_only_stored_names():
    calls = [Call("ui_snapshot", {"snapshot": name}, {}, {}) for name in ("initial", "added-by-client")]
    calls.append(Call("ui_diff", {}, {}, {}))
    data = {"status": "FAIL", "reason": "snapshot name already exists",
            "available_snapshots": ["added-by-client", "initial"]}
    observer.check_duplicate(answer("ui_snapshot", data), calls)
    for names in (["initial"], ["added-by-client", "initial", "stale"]):
        with pytest.raises(ObservationError, match="preserve"):
            observer.check_duplicate(answer("ui_snapshot", {**data, "available_snapshots": names}), calls)


def test_focus_diff_must_report_the_transfer_even_when_enabled_is_unchanged():
    def sample(name, focused):
        return answer("ui_snapshot", {
            "status": "PASS", "snapshot": name, "fields": ["enabled", "focus"],
            "elements": [{"element_id": key, "enabled": True, "focus": key == focused}
                         for key in (observer.ROOT, observer.MUTABLE, observer.KEPT)],
        })

    body = {"status": "PASS", "before": "focus-a", "after": "focus-b", "fields": ["focus"],
            "added": [], "removed": [], "changed": [
                {"element_id": observer.MUTABLE, "changes": {"focus": {"before": True, "after": False}}},
                {"element_id": observer.KEPT, "changes": {"focus": {"before": False, "after": True}}},
            ]}
    a, b = sample("focus-a", observer.MUTABLE), sample("focus-b", observer.KEPT)
    observer.focus_transfer(a, b, answer("ui_diff", body))
    with pytest.raises(ObservationError, match="focus"):
        observer.focus_transfer(a, sample("focus-b", observer.MUTABLE), answer("ui_diff", body))
    for broken in ({"changed": []}, {"fields": ["enabled"]}, {"changed": body["changed"][:1]}):
        with pytest.raises(ObservationError, match="focus"):
            observer.focus_transfer(a, b, answer("ui_diff", {**body, **broken}))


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
