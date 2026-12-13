"""Compare named snapshots and polling events with the owned WPF fixture's own controls.

One launch, one wire: the session starts every event buffer before its single
``snapshot-change``, captures and diffs named snapshots on both sides of that change and of the
single ``snapshot-restore``, and stops every buffer. The two AC rows are composed at the end of
the same session, including the pre-start refusals and the post-stop retirement answers, because
the receipt admits exactly one trace file per key and refuses a profile outside the frozen card.
"""

import asyncio
import os
from hashlib import sha256

from .native_window_discovery_consumer import (
    Call,
    DecoyOracle,
    ObservationError,
    Oracle,
    Recorder,
    call,
    read_observation,
    require,
    require_fresh_pair,
    state,
    wait_for_phase,
    witness_log,
)

from .native_monitor_consumer import (
    BUFFER_NAMES,
    EventFlow,
    SessionRecorder,
    missing,
)

TOOLS = ("ui_snapshot", "ui_diff", "ui_events", "ui_monitor_events", "ui_monitor_poll",
         "ui_monitor_start", "ui_monitor_wait")
ROOT = "SnapshotGroup"
MUTABLE = "SnapshotChanged"
KEPT = "SnapshotKept"
ADDED = "SnapshotAdded"
FIELDS = ["enabled"]
LARGE_TEXT_LENGTH = 270_000
LARGE_TEXT_SHA256 = sha256(b"L" * LARGE_TEXT_LENGTH).hexdigest()
#: Every frozen selector property of <c>ui_snapshot</c> bound to the same named control,
#: so the primary and fallback peers each answer it rather than sharing one query path.
SNAPSHOT_SELECTORS = (
    ("by-id", {"automation_id": MUTABLE}),
    ("by-name", {"name": MUTABLE}),
    ("by-type", {"control_type": "Button", "name": MUTABLE, "root_id": ROOT}),
    ("by-xpath", {"xpath": f"//*[@AutomationId='{MUTABLE}']"}),
)


class SnapshotOracle(Oracle):
    commands = ("snapshot-sample", "snapshot-change", "snapshot-restore",
                "snapshot-focus-changed", "snapshot-focus-kept")

    def send(self, action: str) -> int:
        """Continue the published sequence, so a prior observer cannot make this one stale."""
        raw = read_observation(self.directory)
        latest = raw.get("seq") if isinstance(raw, dict) else None
        if type(latest) is int and latest >= self.sequence:
            self.sequence = latest
        return super().send(action)

    async def observe(self, action, next_request, *, large=False):
        seq = self.send(action)
        async with asyncio.timeout(25):
            while True:
                raw = read_observation(self.directory)
                if isinstance(raw, dict) and raw.get("seq") == seq:
                    require(
                        not any(r["seq"] == seq for r in raw["rejections"]),
                        f"the fixture refused {action}",
                    )
                    fixture = state(raw, required=("main",))
                    if large:
                        observed = raw.get("snapshotLargeText")
                        require(isinstance(observed, dict) and observed.get("length") == LARGE_TEXT_LENGTH
                                and observed.get("sha256") == LARGE_TEXT_SHA256,
                                "the owned UI field does not contain the expected text")
                        witness_log(self.directory, action, raw, next_request=next_request)
                        return fixture, {"length": observed["length"], "sha256": observed["sha256"]}
                    if action in ("snapshot-focus-changed", "snapshot-focus-kept"):
                        target = MUTABLE if action == "snapshot-focus-changed" else KEPT
                        require(raw.get("snapshotFocusedId") == target, "fixture did not transfer focus")
                    values = raw.get("snapshotControls")
                    if (
                        not isinstance(values, dict)
                        or not values
                        or not all(type(v) is bool for v in values.values())
                    ):
                        raise ObservationError(
                            "the owned fixture did not report its control states"
                        )
                    witness_log(self.directory, action, raw, next_request=next_request)
                    return fixture, values
                await asyncio.sleep(0.08)


def checked(result: Call, status: str) -> dict:
    require(
        result.response.get("result", {}).get("isError") is not True
        and result.error is None
        and result.body.get("status") == status,
        f"{result.name} returned {result.envelope}, expected {status}",
    )
    return result.body


def capture_rows(result: Call, name: str, expected: dict, arguments: dict | None = None) -> None:
    data = checked(result, "PASS")
    rows = data.get("elements")
    require(
        data.get("snapshot") == name
        and data.get("fields") == FIELDS
        and data.get("selector") == (arguments or {"root_id": ROOT}),
        "wrong named capture or selector",
    )
    if not isinstance(rows, list):
        raise ObservationError("no snapshot element rows")
    require(
        len(rows) == len(expected)
        and data.get("returned_count") == data.get("element_count") == len(expected)
        and data.get("omitted_count") == 0,
        "incomplete fixture control set",
    )
    observed = {}
    for row in rows:
        require(
            isinstance(row, dict)
            and set(row) == {"element_id", "enabled"}
            and type(row["enabled"]) is bool,
            "snapshot leaked or omitted a field",
        )
        observed[row["element_id"]] = row["enabled"]
    require(observed == expected, f"capture disagrees with effective WPF values: {observed}")


def check_duplicate(duplicate: Call, prior: list[Call]) -> None:
    refusal = checked(duplicate, "FAIL")
    names = sorted(item.arguments["snapshot"] for item in prior if item.name == "ui_snapshot")
    require(refusal.get("reason") == "snapshot name already exists"
            and refusal.get("available_snapshots") == names,
            "duplicate capture did not preserve the names")


def focus_transfer(first: Call, second: Call, diff: Call) -> None:
    for capture, name, target in ((first, "focus-a", MUTABLE), (second, "focus-b", KEPT)):
        data = checked(capture, "PASS")
        rows = data.get("elements", [])
        require(data.get("snapshot") == name and data.get("fields") == ["enabled", "focus"]
                and len(rows) == 3 and {row["element_id"] for row in rows} == {ROOT, MUTABLE, KEPT}
                and all(row.get("focus") is (row["element_id"] == target) and row.get("enabled") is True
                        for row in rows), "snapshot did not reflect the fixture's keyboard focus")
    data = checked(diff, "PASS")
    require(data.get("fields") == ["focus"] and data.get("before") == "focus-a" and data.get("after") == "focus-b"
            and data.get("added") == data.get("removed") == [] and data.get("changed") == [
                {"element_id": MUTABLE, "changes": {"focus": {"before": True, "after": False}}},
                {"element_id": KEPT, "changes": {"focus": {"before": False, "after": True}}},
            ], "diff did not report both ends of the focus transfer")


def changes(result: Call, baseline: str, later: str, *, changed: bool) -> None:
    data = checked(result, "PASS")
    require(
        data.get("before") == baseline
        and data.get("after") == later
        and data.get("fields") == FIELDS,
        "the diff belongs to a different capture",
    )
    added = [{"element_id": ADDED, "enabled": True}] if changed else []
    modified = (
        [{"element_id": MUTABLE, "changes": {"enabled": {"before": True, "after": False}}}]
        if changed
        else []
    )
    require(
        data.get("added") == added
        and data.get("changed") == modified
        and data.get("removed") == [],
        f"wrong diff: {data}",
    )


class Session:
    """One owned peer session: every call this peer makes, grouped by the case that needs it."""

    def __init__(self, wire, fixture, oracle: "SnapshotOracle", recorder: SessionRecorder,
                 fallback: bool):
        self.wire = wire
        self.fixture = fixture
        self.oracle = oracle
        self.recorder = recorder
        self.fallback = fallback

    @staticmethod
    async def empty_store(wire, at: str) -> list[Call]:
        """The released answered-from-data refusals, before a session exists and after it retires."""
        calls = [await call(wire, "ui_diff",
                            {"before": "initial", "after": "later", "fields": FIELDS})]
        data = checked(calls[0], "FAIL")
        require(
            data.get("reason") == "snapshot not found" and data.get("available_snapshots") == [],
            f"{at}: missing-name refusal exposed retained snapshots: {data}",
        )
        retired = await missing(wire, at)
        calls.extend(retired)
        for call_ in retired:
            require(
                call_.body.get("available_buffers") == [],
                f"{at}: {call_.name} listed a retired buffer: {call_.body}",
            )
        return calls

    async def capture(self, name: str, arguments: dict | None = None) -> Call:
        return await call(
            self.wire, "ui_snapshot",
            {"snapshot": name, "fields": FIELDS, **(arguments or {"root_id": ROOT})},
        )

    async def run(self) -> None:
        self.recorder.collect(await self.empty_store(self.wire, "before-start"), effects=False)

        launch = await call(
            self.wire,
            "start_debug",
            {
                "program": str(self.fixture),
                "cwd": str(self.fixture.parent),
                "pre_build": False,
                "env": {
                    "NATIVE_DISCOVERY_ORACLE_DIR": str(self.oracle.directory),
                    "NATIVE_DISCOVERY_SNAPSHOTS": "1",
                },
            },
        )
        require(launch.error is None and launch.body.get("success") is True, "fixture did not start")
        live = await wait_for_phase(self.oracle, "main", required=("main",))
        bound = await call(self.wire, "get_debug_state")
        require(
            bound.error is None and bound.body.get("debuggeePid") == live["pid"],
            "peer did not bind the fixture it started",
        )
        base, values = await self.oracle.observe("snapshot-sample", self.wire.next_id)
        require(values == {ROOT: True, MUTABLE: True, KEPT: True}, "unexpected starting controls")

        # Every event buffer starts before the one change, so each one can fold it later.
        flow = EventFlow(self.wire, fallback=self.fallback)
        self.recorder.collect(await flow.start(), effects=True)

        initial = await self.capture("initial")
        if self.fallback:
            self.recorder.collect(await self._fallback_body(initial, values), effects=True)
        else:
            effects, boundary = await self._primary_body(initial, values, flow)
            self.recorder.collect(effects, effects=True)
            self.recorder.collect(boundary, effects=False)

        self.recorder.collect([await self.capture("type-alone", {"root_id": ROOT, "control_type": "Button"})], effects=True)
        restored, restored_values = await self.oracle.observe("snapshot-sample", self.wire.next_id)
        require(
            restored["pid"] == base["pid"]
            and restored_values == {ROOT: True, MUTABLE: True, KEPT: True},
            "the session did not end at its documented controls",
        )

    async def _primary_body(self, initial: Call, values: dict,
                            flow: EventFlow) -> tuple[list[Call], list[Call]]:
        calls: list[Call] = [initial]
        same = await self.capture("same")
        calls.append(same)
        capture_rows(initial, "initial", values)
        capture_rows(same, "same", values)
        unchanged = await call(self.wire, "ui_diff",
                               {"before": "initial", "after": "same", "fields": FIELDS})
        calls.append(unchanged)
        changes(unchanged, "initial", "same", changed=False)

        focus_fields = {"root_id": ROOT, "fields": ["enabled", "focus"]}
        await self.oracle.observe("snapshot-focus-changed", self.wire.next_id)
        left = await self.capture("focus-a", focus_fields)
        await self.oracle.observe("snapshot-focus-kept", self.wire.next_id)
        right = await self.capture("focus-b", focus_fields)
        focus_diff = await call(self.wire, "ui_diff", {
            "before": "focus-a", "after": "focus-b", "fields": ["focus"],
        })
        focus_transfer(left, right, focus_diff)
        calls.extend((left, right, focus_diff))

        # The one change this peer performs; both cases and every buffer refer to it.
        changed_fixture, updated = await self.oracle.observe("snapshot-change", self.wire.next_id)
        require(
            updated == {**values, MUTABLE: False, ADDED: True},
            f"the receiver did not change one property and insert one node: {updated}",
        )
        forward, boundary_calls = await flow.after_change()
        calls.extend(forward)

        later = await self.capture("later")
        calls.append(later)
        capture_rows(later, "later", updated)
        delta = await call(self.wire, "ui_diff",
                           {"before": "initial", "after": "later", "fields": FIELDS})
        calls.append(delta)
        changes(delta, "initial", "later", changed=True)

        for name, selector in SNAPSHOT_SELECTORS:
            result = await self.capture(name, selector)
            calls.append(result)
            data = checked(result, "PASS")
            require(
                data.get("selector") == selector
                and [row["element_id"] for row in data["elements"]] == [MUTABLE],
                f"{name}: the selector did not resolve only {MUTABLE}: {data.get('elements')}",
            )
        paged = await call(self.wire, "ui_snapshot",
                           {"snapshot": "paged", "fields": FIELDS, "root_id": ROOT,
                            "max_results": 1})
        calls.append(paged)
        paged_data = checked(paged, "PASS")
        require(
            paged_data.get("returned_count") == 1
            and [row["element_id"] for row in paged_data["elements"]] == [ROOT]
            and paged_data.get("omitted_count") == paged_data.get("element_count", 0) - 1
            and paged_data.get("omitted_count", 0) > 0,
            f"max_results=1 did not bound the page to the root: {paged_data}",
        )
        duplicate = await self.capture("initial")
        check_duplicate(duplicate, calls)
        calls.append(duplicate)

        # The one restore, then the reverse half of every buffer and the retained history.
        restored_fixture, after = await self.oracle.observe("snapshot-restore", self.wire.next_id)
        require(
            restored_fixture["pid"] == changed_fixture["pid"]
            and after.get(MUTABLE) is True
            and ADDED not in after,
            f"the receiver did not restore the control: {after}",
        )
        reverse, retirement = await flow.after_restore()
        calls.extend(reverse)
        boundary_calls.extend(retirement)
        again = await self.capture("again")
        calls.append(again)
        capture_rows(again, "again", after)
        restarted = await call(self.wire, "restart_debug", {"rebuild": True})
        require(restarted.error == "Cannot rebuild on restart: no build_project in saved configuration",
                f"invalid rebuild did not refuse before retirement: {restarted.envelope}")
        return_capture = await call(self.wire, "ui_diff",
                                    {"before": "later", "after": "again", "fields": FIELDS})
        calls.append(return_capture)
        back = checked(return_capture, "PASS")
        require(
            back.get("removed") == [{"element_id": ADDED, "enabled": True}]
            and back.get("added") == []
            and back.get("changed") == [
                {"element_id": MUTABLE, "changes": {"enabled": {"before": False, "after": True}}}
            ],
            f"the retained reverse diff is wrong: {back}",
        )
        return calls, boundary_calls

    async def _fallback_body(self, initial: Call, values: dict) -> list[Call]:
        """Every selector and reader on a bridge-less peer answers the released refusal."""
        calls: list[Call] = [initial]
        require(
            checked(initial, "BLOCKED").get("unsupported") is True,
            "bridge-less snapshot claimed field evidence",
        )
        missing_capture = await call(self.wire, "ui_diff",
                                     {"before": "initial", "after": "missing", "fields": FIELDS})
        calls.append(missing_capture)
        refusal = checked(missing_capture, "FAIL")
        require(
            refusal.get("reason") == "snapshot not found"
            and refusal.get("available_snapshots") == [],
            "a refused snapshot was stored",
        )
        for name, selector in SNAPSHOT_SELECTORS:
            result = await self.capture(name, selector)
            calls.append(result)
            require(
                checked(result, "BLOCKED").get("unsupported") is True,
                f"{name}: the bridge-less peer did not refuse its selector",
            )
        paged = await call(self.wire, "ui_snapshot",
                           {"snapshot": "paged", "fields": FIELDS, "root_id": ROOT,
                            "max_results": 1})
        calls.append(paged)
        require(checked(paged, "BLOCKED").get("unsupported") is True,
                "the bridge-less peer answered a bounded page differently")
        calls.extend(await missing(self.wire, "fallback"))
        calls.extend(await self._refused_restore())
        return calls

    async def _refused_restore(self) -> list[Call]:
        """The reverse-side readers on a bridge-less peer, still real calls on its own wire."""
        calls = [await call(self.wire, "ui_diff",
                            {"before": "after", "after": "again", "fields": FIELDS})]
        require(
            checked(calls[0], "FAIL").get("reason") == "snapshot not found",
            "a bridge-less diff claimed a retained capture",
        )
        for name in BUFFER_NAMES:
            calls.append(await call(self.wire, "ui_events",
                                    {"action": "stop", "buffer_id": name}))
        for name in ("monitor", "mon-id"):
            calls.append(await call(self.wire, "ui_monitor_events",
                                    {"monitor_id": name, "after_cursor": 1}))
        for result in calls[1:]:
            require(
                result.body.get("reason") == "event buffer not found",
                f"{result.name} answered on a bridge-less peer: {result.body}",
            )
        return calls


async def journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side, *, fallback=False):
    """One owned peer: one launch, one scene change, one restore, both AC rows at the end."""
    require(framework == "wpf" and oracle_dir != decoy_dir, "expected the owned WPF scene")
    oracle = SnapshotOracle(oracle_dir)
    recorder = SessionRecorder(framework, side, "fallback" if fallback else "primary")
    decoy = DecoyOracle(decoy_dir)
    foreign_before = await decoy.bracket()
    witness_log(decoy_dir, "before-snapshots", foreign_before[1], next_request=wire.next_id)

    session = Session(wire, fixture_dll, oracle, recorder, fallback)
    await session.run()

    foreign_after = await decoy.bracket()
    final, _ = await oracle.observe("snapshot-sample", wire.next_id)
    require_fresh_pair(foreign_before, foreign_after, final)
    witness_log(decoy_dir, "after-snapshots", foreign_after[1], next_request=wire.next_id)

    return recorder


async def compare_retained_field(wire, name, selector, field):
    projection = await call(wire, 'ui_snapshot', {'snapshot': 'projection', 'fields': ['enabled'], **selector})
    rows = checked(projection, 'PASS')['elements']
    require(len(rows) == 1 and field not in rows[0], 'comparator snapshot did not omit the measured field')
    diff = await call(wire, 'ui_diff', {'before': name, 'after': 'projection', 'fields': [field]})
    return projection, diff, rows[0]['element_id']


def retained_before(result, name, field, element_id):
    data = checked(result, 'PASS')
    changes = data.get('changed')
    require(data.get('before') == name and data.get('after') == 'projection' and data.get('fields') == [field]
            and data.get('added') == data.get('removed') == [] and isinstance(changes, list) and len(changes) == 1
            and changes[0].get('element_id') == element_id, 'stored snapshot did not differ at the observed element')
    values = changes[0].get('changes', {}).get(field, {})
    require(set(values) == {'before', 'after'} and values['after'] is None, 'stored field comparison used another value')
    return values['before']


async def large_snapshot_journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side):
    require(framework == 'wpf' and oracle_dir != decoy_dir, 'expected a separate owned WPF fixture')
    oracle = SnapshotOracle(oracle_dir)
    decoy = DecoyOracle(decoy_dir)
    launch = await call(wire, 'start_debug', {
        'program': str(fixture_dll), 'cwd': str(fixture_dll.parent), 'pre_build': False,
        'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(oracle_dir), 'NATIVE_DISCOVERY_SNAPSHOTS': '1',
                'NATIVE_DISCOVERY_SNAPSHOT_LARGE': '1'},
    })
    require(not launch.error and launch.body.get('success') is True, 'large snapshot fixture did not start')
    await wait_for_phase(oracle, 'main', required=('main',))
    before, fingerprint = await oracle.observe('snapshot-sample', wire.next_id, large=True)
    owner = await call(wire, 'get_debug_state')
    require(not owner.error and owner.body.get('debuggeePid') == before['pid'], 'peer does not own the sampled fixture')
    foreign_before = await decoy.bracket()
    witness_log(decoy_dir, 'before-large-snapshot', foreign_before[1], next_request=wire.next_id)

    fields = ['text']
    selector = {'automation_id': 'SnapshotLargeText'}
    snapshot = await call(wire, 'ui_snapshot', {'snapshot': 'large', 'fields': fields, **selector})
    projection, compared, element_id = await compare_retained_field(wire, 'large', selector, 'text')
    after, actual = await oracle.observe('snapshot-sample', wire.next_id, large=True)
    require(actual == fingerprint and (after['pid'], after['started'], after['windows']['main']['hwnd']) ==
            (before['pid'], before['started'], before['windows']['main']['hwnd']), 'receiver changed during snapshot')
    foreign_after = require_fresh_pair(foreign_before, await decoy.bracket(), after)
    witness_log(decoy_dir, 'after-large-snapshot', foreign_after, next_request=wire.next_id)

    capture = snapshot.body
    result, observed = 'refused', None
    if not snapshot.error and capture.get('status') == 'PASS':
        require(capture.get('snapshot') == 'large' and capture.get('fields') == fields and
                capture.get('selector') == selector, 'capture does not identify the requested field')
        rows = capture.get('elements')
        if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) and isinstance(rows[0].get('text'), str):
            text = rows[0]['text']
            observed = {'length': len(text), 'sha256': sha256(text.encode()).hexdigest()}
        result = 'complete' if observed == fingerprint else 'incomplete'
    else:
        require(snapshot.error or capture.get('status') in ('FAIL', 'BLOCKED'), 'capture did not report a recognized outcome')
    stored = not compared.error and compared.body.get('status') == 'PASS'
    if stored:
        retained = retained_before(compared, 'large', 'text', element_id)
        require(isinstance(retained, str) and {'length': len(retained), 'sha256': sha256(retained.encode()).hexdigest()} == fingerprint,
                'retained text differs from the independently sampled field')
    else:
        diff = checked(compared, 'FAIL')
        require(result == 'refused' and diff.get('reason') == 'snapshot not found'
                and diff.get('available_snapshots') == ['projection'], 'diff did not establish the absence of the refused snapshot')

    recorder = Recorder(framework, side, 'primary')
    recorder.record('tool:ui_snapshot', 'one field observed independently in the original fixture', {
        'status': result, 'observed': observed, 'expected': fingerprint,
        'refusal': snapshot.error or capture.get('reason'),
    }, [snapshot])
    recorder.record('tool:ui_diff', 'stored text checked against the fixture with a field-omitting projection',
                    {'stored': stored}, [projection, compared])
    return recorder


async def late_selection_journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side):
    oracle = SnapshotOracle(oracle_dir)
    decoy = DecoyOracle(decoy_dir)
    launch = await call(wire, 'start_debug', {
        'program': str(fixture_dll), 'cwd': str(fixture_dll.parent), 'pre_build': False,
        'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(oracle_dir), 'NATIVE_DISCOVERY_SNAPSHOTS': '1',
                'NATIVE_DISCOVERY_SNAPSHOT_LARGE': 'selection'},
    })
    require(not launch.error and launch.body.get('success') is True, 'selection fixture did not start')
    await wait_for_phase(oracle, 'main', required=('main',))
    before, _ = await oracle.observe('snapshot-sample', wire.next_id)
    field = read_observation(oracle_dir)['snapshotLargeText']
    require(field['selectionStart'] > 1_048_576 and field['selectionLength'] == 1, 'fixture does not have a late selection')
    owner = await call(wire, 'get_debug_state')
    require(not owner.error and owner.body.get('debuggeePid') == before['pid'], 'peer does not own the selection fixture')
    foreign = await decoy.bracket()
    witness_log(decoy_dir, 'before-late-selection', foreign[1], next_request=wire.next_id)
    args = {'snapshot': 'late', 'automation_id': 'SnapshotLargeText', 'fields': ['selection']}
    reply = await call(wire, 'ui_snapshot', args)
    projection, compared, element_id = await compare_retained_field(
        wire, 'late', {'automation_id': 'SnapshotLargeText'}, 'selection')
    after, _ = await oracle.observe('snapshot-sample', wire.next_id)
    require(read_observation(oracle_dir)['snapshotLargeText'] == field, 'fixture selection changed across reads')
    require((after['pid'], after['started'], after['windows']['main']['hwnd']) ==
            (before['pid'], before['started'], before['windows']['main']['hwnd']), 'receiver changed during selection')
    witness_log(decoy_dir, 'after-late-selection', require_fresh_pair(foreign, await decoy.bracket(), after),
                next_request=wire.next_id)
    capture = checked(reply, 'PASS')
    require(capture.get('snapshot') == 'late' and capture.get('fields') == ['selection'] and
            len(capture.get('elements', [])) == 1, 'snapshot did not identify one requested selection')
    selection = capture['elements'][0].get('selection', {})
    require(selection.get('selected_text') == 'L' and selection.get('start') == field['selectionStart'] and
            selection.get('end') == field['selectionStart'] + field['selectionLength'], 'selection text or offset differs from the fixture')
    require(retained_before(compared, 'late', 'selection', element_id) == selection,
            'retained selection text or offsets differ from the independently sampled field')
    recorder = Recorder(framework, side, 'primary')
    recorder.record('tool:ui_snapshot', 'one character selected after a large document prefix', selection, [reply])
    recorder.record('tool:ui_diff', 'stored selection checked against the fixture with a field-omitting projection',
                    {'stored': True}, [projection, compared])
    return recorder


async def after_stop(wire, recorder):
    recorder.collect(await Session.empty_store(wire, "after-stop"), effects=False)
    recorder.finish()


if __name__ == "__main__":
    from functools import partial
    from .native_window_read_pair import run

    case = os.environ.get('PARITY_SNAPSHOT_CASE', 'normal')
    require(case in ('normal', 'large', 'selection'), 'unknown snapshot experiment case')
    if case == 'large':
        run('NCD-035', ('ui_snapshot', 'ui_diff'), large_snapshot_journey, primary_only=True)
    elif case == 'selection':
        run('NCD-035', ('ui_snapshot', 'ui_diff'), late_selection_journey, primary_only=True, prior_bridge=True)
    else:
        run("NCD-035", TOOLS, journey, fallback=partial(journey, fallback=True), after_stop=after_stop)
