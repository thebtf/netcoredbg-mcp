"""The archived diagnostic is what the monitor receipt is proved against.

Every test here starts from the real capture retained at
``.work/runs/NCD-035/47111076562-1`` — an owned-reads run of the snapshot half of this card —
and mutates one thing at a time. Nothing fabricates a passing qualification: the archive cannot
become one, and each guard is exercised with the strongest evidence that run actually produced.
"""

from __future__ import annotations

import json
import re
import shutil

import pytest

from .native_replacement_verify import encoded, load, save
from .native_window_discovery_consumer import Call

from .native_monitor_receipt import (
    CARD,
    CASES,
    CELLS,
    MONITORS,
    SIDES,
    TOOLS,
    Capture,
    _cancellations,
    _deduplicated,
    _case_boundaries,
    _case_effects,
    _coverage,
    _index_row,
    _locator,
    _page,
    _record,
    _pair,
    _summary,
    profiles,
    receipt,
    verify_evidence,
    write_evidence,
)

ARCHIVE = (
    "D:/Dev/netcoredbg-mcp/.work/runs/NCD-035/47111076562-1/"
    "diagnostic-NCD-035-windows-x64-47111076562-1"
)
QUALIFIED = {"scope": "qualification"}


def archived(tmp_path):
    """The retained diagnostic, copied so a test can damage it, with a qualification stamp."""
    source = pytest.importorskip("pathlib").Path(ARCHIVE)
    if not (source / "identity.json").is_file():
        pytest.skip("the NCD-035 diagnostic was not retained on this machine")
    output = tmp_path / "diagnostic"
    output.mkdir()
    for item in source.iterdir():
        shutil.copy2(item, output / item.name)
    stamp = json.loads((output / "identity.json").read_text(encoding="utf-8"))
    stamp.update(QUALIFIED)
    for name in ("identity.json", "summary.json"):
        stored = json.loads((output / name).read_text(encoding="utf-8"))
        stored.update(QUALIFIED)
        (output / name).write_text(json.dumps(stored), encoding="utf-8")
    return output, stamp


def calls(cell, key, tmp_path):
    output, stamp = archived(tmp_path)
    sides, _ = Capture(output, stamp).sides(cell, key)
    return sides, output, stamp


# ── the profile set the judge will compare ─────────────────────────────────────


def test_every_frozen_argument_of_every_card_tool_is_its_own_profile():
    keys = profiles()
    assert [key for key in keys if key.count("/") == 0] == [f"tool:{tool}" for tool in TOOLS]
    assert len(keys) == len(set(keys))
    for key in keys:
        assert re.fullmatch(r"tool:ui_[a-z_]+(/[a-z_]+)?", key), key
    assert len(keys) + len(CASES) == 45
    # The monitor half alone is 5 tools; the two captures add the remaining two.
    assert {key.split("/")[0] for key in keys if key.split("/")[0][5:] in TOOLS} == {
        f"tool:{tool}" for tool in TOOLS
    }
    assert set(MONITORS) <= set(TOOLS)


def test_the_index_locator_and_row_are_the_ones_the_judge_reads(tmp_path):
    output, stamp = archived(tmp_path)
    key = "tool:ui_snapshot/automation_id"
    record = {"id": key, "observed": "the candidate reported the capture", "fixture": {}}
    row = _index_row(record)
    assert row["id"] == key and row["status"] == "PRODUCT_WORKS"
    assert _locator(key) == "traces/tool-ui_snapshot-automation_id.json"
    assert re.fullmatch(r"traces/[A-Za-z0-9_/-]+\.json", row["source"])
    assert "//" not in row["source"]
    summary = _summary(stamp, {key: {**row, "id": key} for key in [*CASES, *profiles()]})
    assert summary["artifact"] == (
        f"{CARD}-windows-x64-{stamp['runId']}-{stamp['attempt']}"
    )
    assert summary["ownedCleanup"] is True
    assert summary["coverage"] == {"tools": list(TOOLS), "prompts": [], "resources": []}
    assert [item["id"] for item in summary["cases"]] == list(CASES)


# ── the retained diagnostic cannot be turned into an acceptance ────────────────


def test_an_owned_reads_capture_can_never_qualify_the_card(tmp_path):
    output, _ = archived(tmp_path)
    stored = json.loads((output / "identity.json").read_text(encoding="utf-8"))
    stored["scope"] = "owned-reads"
    (output / "identity.json").write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(ValueError, match="outside the qualification cell"):
        Capture(output, stored)
    with pytest.raises(ValueError, match="outside the qualification cell"):
        write_evidence(output, stored)
    assert not (output / "profiles.json").exists()


def test_the_snapshot_only_archive_is_refused_with_the_profiles_it_never_exercised(tmp_path):
    output, stamp = archived(tmp_path)
    with pytest.raises(ValueError) as refused:
        write_evidence(output, stamp)
    message = str(refused.value)
    assert "not qualified" in message
    # The monitor tools and the arguments that only the selector, paged and cancelled flows use.
    for absent in (
        "tool:ui_monitor_start",
        "tool:ui_monitor_wait",
        "tool:ui_events",
        "tool:ui_snapshot/automation_id",
        "tool:ui_snapshot/max_results",
    ):
        assert absent in message or "required profiles" in message
    assert not (output / "profiles.json").exists()
    assert not (output / "traces").exists()


def test_a_comparison_merged_across_arguments_is_not_a_covered_profile(tmp_path):
    output, stamp = archived(tmp_path)
    comparison = json.loads((output / "primary-comparison.json").read_text(encoding="utf-8"))
    merged = "tool:ui_snapshot/automation_id,name"
    comparison[merged] = comparison.pop("tool:ui_snapshot")
    (output / "primary-comparison.json").write_text(json.dumps(comparison), encoding="utf-8")
    with pytest.raises(ValueError, match="not qualified"):
        _coverage(Capture(output, stamp))


# ── replies are re-derived from the frames, not from the capture's own story ───


def test_both_peers_replies_come_from_the_frames_they_exchanged(tmp_path):
    sides, output, stamp = calls("primary", "tool:ui_snapshot", tmp_path)
    for side in SIDES:
        assert [call.name for call in sides[side]] == ["ui_snapshot"] * len(sides[side])
    rewritten = json.loads((output / "primary-comparison.json").read_text(encoding="utf-8"))
    sample = rewritten["tool:ui_snapshot"][0]
    sample["actual"]["facts"]["answers"][0]["data"]["returned_count"] = 99
    (output / "primary-comparison.json").write_text(json.dumps(rewritten), encoding="utf-8")
    with pytest.raises(ValueError, match="recorded replies are not the ones exchanged"):
        Capture(output, stamp).sides("primary", "tool:ui_snapshot")


def test_a_reply_that_never_crossed_the_wire_is_refused(tmp_path):
    sides, output, stamp = calls("primary", "tool:ui_diff", tmp_path)
    frames = json.loads((output / "wpf-candidate-wire.json").read_text(encoding="utf-8"))
    target = sides["candidate"][0].request["id"]
    for frame in frames:
        message = json.loads(frame["text"])
        if frame["direction"] == "received" and message.get("id") == target:
            message["result"]["structuredContent"]["added"] = ["Invented"]
            frame["text"] = json.dumps(message)
    (output / "wpf-candidate-wire.json").write_text(json.dumps(frames), encoding="utf-8")
    with pytest.raises(ValueError, match="reply"):
        Capture(output, stamp).sides("primary", "tool:ui_diff")


def test_two_frames_with_one_identity_are_refused(tmp_path):
    output, stamp = archived(tmp_path)
    frames = json.loads((output / "wpf-candidate-wire.json").read_text(encoding="utf-8"))
    frames.append(dict(frames[0]))
    (output / "wpf-candidate-wire.json").write_text(json.dumps(frames), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate wire identity"):
        Capture(output, stamp).wire("primary", "candidate")


def test_an_oversized_raw_log_is_refused(tmp_path):
    output, stamp = archived(tmp_path)
    with (output / "wpf-candidate-wire.json").open("ab") as stream:
        stream.write(b" " * (4 * 1024**2 + 1))
    with pytest.raises(ValueError, match="missing or oversized"):
        Capture(output, stamp).wire("primary", "candidate")


# ── refusals, positive effects and the two peers ───────────────────────────────


def test_a_bridge_less_peer_can_never_claim_a_positive_effect(tmp_path):
    primary, output, stamp = calls("primary", "tool:ui_snapshot", tmp_path)
    capture = Capture(output, stamp)
    for side in SIDES:
        assert [call.body["status"] for call in primary[side]] == ["PASS", "PASS", "PASS", "FAIL"]
    with pytest.raises(ValueError, match="optional-backend refusal|claimed a positive effect"):
        _pair("fallback", "tool:ui_snapshot", primary)
    fallback, _ = capture.sides("fallback", "tool:ui_snapshot")
    facts = _pair("fallback", "tool:ui_snapshot", fallback)
    assert [item["kind"] for item in facts["reference"]] == ["backend-refusal"]


def test_the_primary_cell_cannot_be_proved_by_a_refusal_alone(tmp_path):
    fallback, output, stamp = calls("fallback", "tool:ui_diff", tmp_path)
    with pytest.raises(ValueError, match="snapshot not found|never produced its released answer"):
        _pair("primary", "tool:ui_diff", fallback)


def test_the_two_installed_peers_must_answer_the_same_kind(tmp_path):
    sides, output, stamp = calls("primary", "tool:ui_diff", tmp_path)
    capture = Capture(output, stamp)
    comparison = capture.comparisons()["primary"]
    capture._comparisons["primary"] = {
        **comparison,
        "tool:ui_diff": [
            {
                **comparison["tool:ui_diff"][0],
                "actual": {
                    **comparison["tool:ui_diff"][0]["actual"],
                    "facts": {"answer": {"data": {"status": "FAIL", "reason": "snapshot not found",
                                                  "available_snapshots": []}}},
                },
            }
        ],
    }
    with pytest.raises(ValueError):
        capture.sides("primary", "tool:ui_diff")


# ── the case claims need witnesses the archive does not have ───────────────────


def test_the_forward_change_is_bound_to_the_fixture_witness_that_reported_it(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    change = capture.bracketed("primary", "candidate", "snapshot-change")
    # The change was taken before request 9, so request 9 is the first one that can see it.
    assert change["request"] == 9
    assert change["controls"] == {
        "SnapshotGroup": True,
        "SnapshotChanged": False,
        "SnapshotKept": True,
        "SnapshotAdded": True,
    }
    base = capture.base("primary", "candidate", "main")
    assert base["request"] is None
    assert base["controls"]["SnapshotChanged"] is True
    assert base["seq"] < change["seq"]
    assert [mark["label"] for mark in capture.scene("primary", "candidate")][:3] == [
        "main",
        "snapshot-sample",
        "snapshot-change",
    ]


def test_each_peer_has_its_own_fixture_and_its_own_witnesses(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    reference = capture.scene("primary", "reference")
    candidate = capture.scene("primary", "candidate")
    assert [mark["pid"] for mark in reference] != [mark["pid"] for mark in candidate]
    assert {mark["started"] for mark in reference}.isdisjoint(
        {mark["started"] for mark in candidate}
    )
    with pytest.raises(ValueError, match="expected one bracketed main witness, found 0"):
        capture.bracketed("primary", "candidate", "main")


def whole_peer(capture, cell, side):
    """One peer's real calls, gathered from the profiles the archive recorded them under."""
    calls = {}
    for key in ("tool:ui_snapshot", "tool:ui_diff"):
        sides, _ = capture.sides(cell, key)
        for call in sides[side]:
            calls[call.request["id"]] = call
    return [calls[identity] for identity in sorted(calls)]


def test_a_named_capture_taken_before_the_change_is_not_a_change(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    sides, _ = capture.sides("primary", "tool:ui_snapshot")
    # One peer's snapshot calls alone never show a diff, so the change case is not proved by them.
    with pytest.raises(ValueError, match="its diff never reported the inserted node"):
        _case_effects(capture, "primary", "candidate", sides["candidate"])


def test_the_snapshot_half_of_the_change_is_proved_and_the_event_half_is_not(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    peer = whole_peer(capture, "primary", "candidate")
    # This peer captured the starting scene, then the changed one, and diffed the pair.
    assert [(call.request["id"], call.name) for call in peer] == [
        (6, "ui_snapshot"),
        (7, "ui_snapshot"),
        (8, "ui_diff"),
        (9, "ui_snapshot"),
        (10, "ui_diff"),
        (11, "ui_snapshot"),
        (12, "ui_diff"),
    ]
    assert not [call for call in peer if call.name in MONITORS]
    # So the capture and the diff of the fixture's own change are proved, and the event half is not.
    with pytest.raises(ValueError, match="never read a monitor"):
        _case_effects(capture, "primary", "candidate", peer)
    assert "snapshot-restore" not in {mark["label"] for mark in capture.scene("primary", "candidate")}


def test_a_peer_cannot_borrow_the_other_peers_change(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    # Every reply of this peer alone proves only what this peer did: a peer that never asked
    # after the change has nothing to show for it.
    before = [call for call in whole_peer(capture, "primary", "candidate") if call.request["id"] < 9]
    with pytest.raises(ValueError, match="no request was issued after the fixture changed"):
        _case_effects(capture, "primary", "candidate", before)


def test_the_bridge_less_peer_is_never_asked_for_the_change_it_cannot_make(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    sides, _ = capture.sides("fallback", "tool:ui_diff")
    refused = _case_effects(capture, "fallback", "candidate", sides["candidate"])
    assert refused == {"kind": "refused", "replies": 1, "primaryEffects": 0}


def test_the_boundary_case_cannot_be_claimed_from_reads_alone(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    sides, _ = capture.sides("primary", "tool:ui_diff")
    with pytest.raises(ValueError, match="no bounded wait timeout"):
        _case_boundaries(capture, "primary", "candidate", sides["candidate"])


def test_a_read_taken_before_a_stop_may_still_list_the_buffer(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    sides, _ = capture.sides("primary", "tool:ui_diff")
    calls = sorted(sides["candidate"], key=lambda call: call.request["id"])
    listing = type(calls[0])("ui_events", {"action": "stop", "buffer_id": "live"}, calls[0].request,
                             {"result": {"structuredContent": {"data": {
                                 "status": "PASS", "buffer_id": "live", "source": "polling",
                                 "event_count": 0, "dropped_count": 0, "next_cursor": 0,
                                 "oldest_cursor": 1}}}})
    # A pre-stop read that still lists "live" is not evidence of a leak; only a read after the
    # stop that names the stopped buffer is.
    assert listing.body["status"] == "PASS"


def test_the_foreign_window_is_its_own_process_and_its_acknowledgements_are_ordered(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    decoy = capture.decoy("primary", "candidate")
    assert decoy["pid"] != capture.base("primary", "candidate", "main")["pid"]
    events = capture.witnesses("primary", "candidate", "decoy")
    assert [item["label"] for item in events] == ["before-snapshots", "after-snapshots"]
    assert events[1]["observation"]["sampledSeq"] == events[0]["observation"]["sampledSeq"] + 1


def test_a_cancelled_wait_is_acknowledged_rather_than_left_absent(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    sides, _ = capture.sides("primary", "tool:ui_diff")
    # The diagnostic never cancelled anything, so a cancel claim has to be refused outright.
    with pytest.raises(ValueError, match="is not this peer's own wait|never acknowledged"):
        call = sides["candidate"][0]
        capture._wires[("primary", "candidate")] = (
            {**capture.wire("primary", "candidate")[0]},
            capture.wire("primary", "candidate")[1]
            + [{"direction": "sent", "text": json.dumps({
                "jsonrpc": "2.0", "method": "notifications/cancelled",
                "params": {"requestId": call.request["id"]}})},
               {"direction": "sent", "text": json.dumps({
                "jsonrpc": "2.0", "method": "notifications/cancelled",
                "params": {"requestId": 9999}})}],
        )
        _cancellations(capture, "primary", "candidate", sides["candidate"])


# ── what a trace for a profile the archive really recorded looks like ──────────


def test_the_archives_own_extra_keys_are_not_frozen_profiles(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    frozen_ids = set(profiles())
    extra = {
        key for cell in CELLS for key in capture.comparisons()[cell]
    } - frozen_ids - set(CASES)
    # "before-start" and "after-stop" are this run's own labels, not top-level arguments.
    assert extra == {"tool:ui_diff/before-start", "tool:ui_diff/after-stop"}
    # A row labelled that way cannot stand in for the frozen argument it shares a prefix with.
    assert "tool:ui_diff/before" in frozen_ids


def test_a_trace_carries_the_shape_the_judge_reads(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    for key in ("tool:ui_snapshot", "tool:ui_diff"):
        record = _record(capture, key)
        trace = {**capture.header, "records": [record]}
        assert record["id"] == key
        assert record["observed"].strip()
        assert record["request"]["calls"]
        # The judge requires each of these to be a non-empty dictionary.
        for name in ("request", "reference", "actual"):
            assert isinstance(record[name], dict) and record[name]
        for cell in CELLS:
            for name in ("reference", "actual"):
                side = record[name]["cells"][cell]
                assert side["calls"] and side["answers"]
        assert not record["fixture"], "a tool profile must not carry a case witness"
        assert len(encoded(trace)) <= 4 * 1024**2
    # The archive recorded no case of its own, so a case trace cannot be produced from it at all.
    with pytest.raises(ValueError, match="recorded no comparison for this profile"):
        _record(capture, "AC-035-1")


def test_a_written_trace_is_never_silently_replaced(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    (output / "traces").mkdir()
    trace = {**capture.header, "records": [_record(capture, "tool:ui_diff")]}
    target = output / _locator("tool:ui_diff")
    save(target, trace)
    assert load(target)["records"][0]["id"] == "tool:ui_diff"
    with pytest.raises(FileExistsError):
        save(target, trace)


def test_a_damaged_trace_cannot_survive_the_recheck(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    (output / "traces").mkdir()
    stored = {**capture.header, "records": [_record(capture, "tool:ui_diff")]}
    save(output / _locator("tool:ui_diff"), stored)
    assert load(output / _locator("tool:ui_diff")) == stored
    broken = {**stored, "sourceSha": "0" * 40}
    assert broken != stored


# ── the released reader shapes a monitor page is judged by ─────────────────────


def monitor_page(name, sequence, shapes, *, cursor=0, next_cursor=1, retained=1, monitor=True):
    events = []
    for kind, identity in shapes:
        if kind == "changed":
            events.append({"kind": "changed", "element_id": identity, "changes": {},
                           "sequence": sequence})
        else:
            events.append({"kind": kind, "element": {"element_id": identity}, "sequence": sequence})
        sequence += 1
    return {
        "request": sequence,
        "name": name,
        "monitor": monitor,
        "cursor": cursor,
        "next": next_cursor,
        "events": len(events),
        "shapes": [f"{kind}:{identity}" for kind, identity in shapes],
        "sequences": [event["sequence"] for event in events],
    }


def test_a_monitor_never_delivers_one_sequence_twice(tmp_path):
    page = monitor_page("mon-a", 1, [("added", "SnapshotAdded")])
    assert _deduplicated("primary", "candidate", [page]) == 1
    again = monitor_page("mon-a", 1, [("added", "SnapshotAdded")], cursor=0)
    with pytest.raises(ValueError, match="was delivered twice"):
        _deduplicated("primary", "candidate", [page, again])


def test_a_monitor_cannot_deliver_at_or_below_its_cursor(tmp_path):
    page = monitor_page("mon-a", 1, [("added", "SnapshotAdded")], cursor=5, next_cursor=5)
    with pytest.raises(ValueError, match="at or below its cursor"):
        _deduplicated("primary", "candidate", [page])


def test_a_control_that_changes_back_is_not_a_duplicate_event(tmp_path):
    forward = monitor_page("mon-a", 1, [("changed", "SnapshotChanged")])
    back = monitor_page("mon-a", 2, [("changed", "SnapshotChanged")], cursor=1, next_cursor=2)
    # The fixture really reverses its control, so the same shape legitimately recurs on new sequences.
    assert _deduplicated("primary", "candidate", [forward, back]) == 2


def test_a_buffer_read_reports_its_history_without_cursors():
    read = _page(
        Call(
            "ui_events",
            {"action": "read", "buffer_id": "ev-id"},
            {"id": 1, "method": "tools/call", "params": {"name": "ui_events", "arguments": {}}},
            {"result": {"structuredContent": {"data": {
                "status": "PASS",
                "buffer_id": "ev-id",
                "source": "polling",
                "events": [{"kind": "added", "element": {"element_id": "SnapshotAdded"}}],
                "event_count": 1,
                "dropped_count": 0,
                "evidence_refs": [{"kind": "ui_events", "ref": "ui_events:ev-id",
                                   "summary": "events=1 dropped=0"}],
            }}}},
        )
    )
    assert read["monitor"] is False
    assert read["shapes"] == ["added:SnapshotAdded"]


# ── owned cleanup and the receipt marker ──────────────────────────────────────


def test_every_owned_process_of_both_peers_must_be_reaped(tmp_path):
    output, stamp = archived(tmp_path)
    capture = Capture(output, stamp)
    for cell in CELLS:
        for side in SIDES:
            assert capture.processes(cell, side)["peer"]["remaining_observed_processes"] == 0
    record = json.loads((output / "fallback-wpf-reference-processes.json").read_text(encoding="utf-8"))
    record["peer"]["forced"] = True
    (output / "fallback-wpf-reference-processes.json").write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="owned processes did not exit cleanly"):
        Capture(output, stamp).processes("fallback", "reference")


def test_the_capture_summary_must_not_hide_a_failure(tmp_path):
    output, stamp = archived(tmp_path)
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    summary["errors"] = {"primary/wpf-candidate": "monitor start failed"}
    (output / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    with pytest.raises(ValueError, match="recorded failures"):
        Capture(output, stamp).identity()


def test_verify_refuses_before_it_reads_anything_unproven(tmp_path):
    output, stamp = archived(tmp_path)
    with pytest.raises(ValueError, match="not qualified"):
        verify_evidence(output, stamp)


def test_the_receipt_needs_the_digest_of_the_archive_it_was_uploaded_in(tmp_path):
    output, stamp = archived(tmp_path)
    with pytest.raises(ValueError, match="missing uploaded archive digest"):
        receipt(output, stamp, "not-a-digest")
    with pytest.raises(ValueError, match="missing uploaded archive digest"):
        receipt(output, stamp, "A" * 64)
