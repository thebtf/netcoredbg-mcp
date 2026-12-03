"""Compare named snapshots with controls independently sampled by the owned WPF fixture."""

import asyncio
from functools import partial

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

from .native_monitor_consumer import journey as monitor_journey, missing

TOOLS = ("ui_snapshot", "ui_diff", "ui_events", "ui_monitor_events", "ui_monitor_poll",
         "ui_monitor_start", "ui_monitor_wait")
ROOT = "SnapshotGroup"
MUTABLE = "SnapshotChanged"
KEPT = "SnapshotKept"
ADDED = "SnapshotAdded"
FIELDS = ["enabled"]


class SnapshotOracle(Oracle):
    commands = ("snapshot-sample", "snapshot-change", "snapshot-restore")

    def send(self, action: str) -> int:
        """Continue the published sequence, so a prior observer cannot make this one stale."""
        raw = read_observation(self.directory)
        latest = raw.get("seq") if isinstance(raw, dict) else None
        if type(latest) is int and latest >= self.sequence:
            self.sequence = latest
        return super().send(action)

    async def observe(self, action, next_request):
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


def capture_rows(result: Call, name: str, expected: dict) -> None:
    data = checked(result, "PASS")
    rows = data.get("elements")
    require(
        data.get("snapshot") == name
        and data.get("fields") == FIELDS
        and data.get("selector") == {"root_id": ROOT},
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


async def empty_store(wire, recorder, at):
    result = await call(wire, "ui_diff", {"before": "initial", "after": "later", "fields": FIELDS})
    data = checked(result, "FAIL")
    require(
        data.get("reason") == "snapshot not found" and data.get("available_snapshots") == [],
        f"{at}: missing-name refusal exposed retained snapshots: {data}",
    )
    # Both event names the journey started and stopped are gone, and no reader can reach
    # them: a retired session keeps neither snapshots nor buffers.
    retired = await missing(wire, at, sender=call)
    for call_ in retired:
        require(
            call_.body.get("available_buffers") == [],
            f"{at}: {call_.name} listed a retired buffer: {call_.body}",
        )
    recorder.record(
        "tool:ui_diff/" + at,
        "the idle session reported no saved snapshot names",
        {"answer": result.envelope, "retiredBuffers": [item.envelope for item in retired]},
        [result, *retired],
    )


async def journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side, *, fallback=False):
    require(framework == "wpf" and oracle_dir != decoy_dir, "expected the owned WPF scene")
    oracle = SnapshotOracle(oracle_dir)
    recorder = Recorder(framework, side, "fallback" if fallback else "primary")
    decoy = DecoyOracle(decoy_dir)
    await empty_store(wire, recorder, "before-start")
    launch = await call(
        wire,
        "start_debug",
        {
            "program": str(fixture_dll),
            "cwd": str(fixture_dll.parent),
            "pre_build": False,
            "env": {
                "NATIVE_DISCOVERY_ORACLE_DIR": str(oracle_dir),
                "NATIVE_DISCOVERY_SNAPSHOTS": "1",
            },
        },
    )
    require(launch.error is None and launch.body.get("success") is True, "fixture did not start")
    live = await wait_for_phase(oracle, "main", required=("main",))
    bound = await call(wire, "get_debug_state")
    require(
        bound.error is None and bound.body.get("debuggeePid") == live["pid"],
        "peer did not bind the fixture it started",
    )
    foreign_before = await decoy.bracket()
    witness_log(decoy_dir, "before-snapshots", foreign_before[1], next_request=wire.next_id)
    base, values = await oracle.observe("snapshot-sample", wire.next_id)
    require(values == {ROOT: True, MUTABLE: True, KEPT: True}, "unexpected starting controls")

    # The event slice runs on this same launch and wire. It restores the scene before it
    # returns, so the named-snapshot captures below start from the same controls.
    events = await monitor_journey(
        wire, fixture_dll, oracle_dir, decoy_dir, framework, side,
        fallback=fallback, base=base,
    )
    for key, row in events.rows.items():
        recorder.record(key, row["observed"], row["facts"], row["calls"])
    restored_final, restored_values = await oracle.observe("snapshot-sample", wire.next_id)
    require(
        restored_final["pid"] == base["pid"]
        and restored_values == {ROOT: True, MUTABLE: True, KEPT: True},
        "the event slice left the fixture scene changed",
    )

    async def capture(name):
        return await call(
            wire, "ui_snapshot", {"snapshot": name, "fields": FIELDS, "root_id": ROOT}
        )

    async def diff(left, right):
        return await call(wire, "ui_diff", {"before": left, "after": right, "fields": FIELDS})

    initial = await capture("initial")
    if fallback:
        data = checked(initial, "BLOCKED")
        require(
            data.get("unsupported") is True
            and data.get("backend") == "pywinauto"
            and data.get("elements") == [],
            "bridge-less snapshot claimed field evidence",
        )
        missing = await diff("initial", "missing")
        refusal = checked(missing, "FAIL")
        require(
            refusal.get("reason") == "snapshot not found"
            and refusal.get("available_snapshots") == [],
            "a refused snapshot was stored",
        )
        expected_final = values
        snapshots, diffs = [initial], [missing]
    else:
        same = await capture("same")
        for item, name in ((initial, "initial"), (same, "same")):
            capture_rows(item, name, values)
        unchanged = await diff("initial", "same")
        changes(unchanged, "initial", "same", changed=False)
        affected, updated = await oracle.observe("snapshot-change", wire.next_id)
        require(
            affected["pid"] == base["pid"]
            and affected["started"] == base["started"]
            and updated == {**values, MUTABLE: False, ADDED: True},
            "the receiver did not change one property and insert one node",
        )
        later = await capture("later")
        capture_rows(later, "later", updated)
        delta = await diff("initial", "later")
        changes(delta, "initial", "later", changed=True)
        duplicate = await capture("initial")
        refusal = checked(duplicate, "FAIL")
        require(
            refusal.get("reason") == "snapshot name already exists"
            and refusal.get("available_snapshots") == ["initial", "later", "same"],
            "duplicate capture did not preserve the names",
        )
        retained = await diff("initial", "later")
        changes(retained, "initial", "later", changed=True)
        expected_final = updated
        snapshots, diffs = [initial, same, later, duplicate], [unchanged, delta, retained]
    final, final_values = await oracle.observe("snapshot-sample", wire.next_id)
    require(
        final["pid"] == base["pid"]
        and final["started"] == base["started"]
        and final_values == expected_final,
        "stale final fixture sample",
    )
    foreign_after = await decoy.bracket()
    require_fresh_pair(foreign_before, foreign_after, final)
    witness_log(decoy_dir, "after-snapshots", foreign_after[1], next_request=wire.next_id)
    for name, calls in (("ui_snapshot", snapshots), ("ui_diff", diffs)):
        recorder.record(
            "tool:" + name,
            "compared named evidence with sampled fixture state",
            {"answers": [item.envelope for item in calls]},
            calls,
        )
    return recorder


if __name__ == "__main__":
    from .native_window_read_pair import run

    run(
        "NCD-035",
        TOOLS,
        journey,
        fallback=partial(journey, fallback=True),
        after_stop=partial(empty_store, at="after-stop"),
    )
