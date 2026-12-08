"""Replay bounded durable cursor reads against independently collected source records."""

import asyncio
from shutil import copyfile

from .native_inspection_runner import data
from .native_install_runner import require, save
from .native_smoke_app_diagnostics import CONDITION, SCHEMA, read_document

JOURNEY = "smoke-live-cursors"
SOURCES: frozenset[str] = frozenset(("debug_output", "trace_source", "app_diagnostics"))
TRACE_FIELDS = ("timestamp", "file", "line", "expression", "value", "thread_id", "tracepoint_id")


def require_live_marks(run_id, implicit, explicit):
    for mark, sources in ((implicit, SOURCES), (explicit, SOURCES - {"trace_source"})):
        cursor = mark["cursor"]
        require(mark["status"] == "PASS" and mark["final"] is False
                and mark["run_id"] == cursor["run_id"] == run_id,
                "Cursor mark is not from the original active run")
        require(cursor["sources"].keys() == sources, "Implicit defaults or explicit trace exclusion were lost")
    return implicit["cursor"]


def require_cursor_pages(run_id, initial, exchanges, *, tail, outputs, trace, diagnostic, held_path):
    """Compare a stable held interval before EOF; each exchange is (sent arguments, received data)."""
    events = []
    entries = {source: [] for source in SOURCES}
    remaining = {}
    cursor = initial
    require(bool(exchanges), "No bounded cursor reads were observed")
    for sent, reply in exchanges:
        require(sent == {"cursor": cursor, "event_limit": 1}, "A request did not use the exact previous cursor")
        continuation = reply["cursor"]
        require(reply["status"] == "PASS" and reply["final"] is False
                and reply["run_id"] == continuation["run_id"] == run_id,
                "A delta did not read the original still-held run")
        page = reply["events"]
        window = reply["event_cursor"]
        event_position = cursor["after_cursor"] + len(page)
        require(window["after_cursor"] == cursor["after_cursor"] and window["limit"] == 1
                and window["stale_cursor"] is False and window["dropped_count"] == 0
                and len(page) <= 1 and continuation["after_cursor"] == event_position
                and (not page or page[0]["cursor"] == event_position and page[0]["run_id"] == run_id),
                "Lifecycle page skipped or duplicated an original event")
        events.extend(page)
        require(reply["source_deltas"].keys() == continuation["sources"].keys() == SOURCES,
                "A bounded read lost one of the marked sources")
        for name, result in reply["source_deltas"].items():
            selected = result["entries"]
            available = result["available"]
            require(type(available) is int and available >= 0 and result["limit"] == 1
                    and len(selected) == min(available, 1) and result["limited"] is (available > 1)
                    and result["stale_cursor"] is False
                    and type(result["dropped_count"]) is int and result["dropped_count"] == 0,
                    f"{name} exceeded its cap or lost retained entries")
            require(available == remaining.get(name, available), f"{name} reported the wrong remaining entries")
            remaining[name] = available - len(selected)
            before, after = cursor["sources"][name], continuation["sources"][name]
            if "session" in before:
                require(after.get("session") == before["session"], f"{name} moved to a different debugger")
            if name == "debug_output":
                sequence = before["after_sequence"] + len(selected)
                require(after["after_sequence"] == sequence
                        and (not selected or (selected[0]["sequence"] == sequence
                                              and type(selected[0].get("variables_reference")) is int
                                              and selected[0]["variables_reference"] >= 0)),
                        "Output page skipped or duplicated an original sequence")
            if name == "trace_source" and not selected:
                require(all(after[key] == value for key, value in before.items()
                            if key.startswith(("after_", "global_after_"))),
                        "An empty trace page advanced the original position")
            if name == "app_diagnostics":
                require(after["after_index"] == before["after_index"] + len(selected),
                        "Diagnostic page skipped or duplicated an original entry")
            entries[name].extend(selected)
        cursor = continuation

    last = exchanges[-1][1]
    require(not last["events"] and not any(source["available"] for source in last["source_deltas"].values()),
            "The final bounded read did not prove the held interval was drained")
    require([(e["cursor"], e["kind"], e["status"]) for e in events] == [
        (e["cursor"], e["kind"], e["status"]) for e in tail if e["cursor"] > initial["after_cursor"]
    ], "Lifecycle pages do not match the independent tail read")
    for category, expected in outputs.items():
        received = "".join(e["text"] for e in entries["debug_output"] if e["category"] == category)
        require(received.splitlines() == expected, f"Paged {category} differs from ordinary output")
    require(trace and [tuple(e[key] for key in TRACE_FIELDS) for e in entries["trace_source"]]
            == [tuple(e[key] for key in TRACE_FIELDS) for e in trace],
            "Paged trace differs from the ordinary trace read")
    require(len(entries["app_diagnostics"]) == 2, "The published report and held progress were not each read once")
    entry, waiting = entries["app_diagnostics"]
    require(entry["case_id"] == "published" and entry["phase"] == "after" and entry["status"] == "PASS"
            and entry["value"]["app"]["process_id"] == diagnostic["app"]["process_id"]
            and entry["value"]["observations"] == diagnostic["observations"],
            "Paged diagnostic differs from the original fixture JSON")
    require(waiting["case_id"] == "held" and waiting["status"] == "RUNNING" and waiting["phase"] == "after"
            and waiting["progress"]["field"] == "wait_json" and waiting["progress"]["metadata"]["path"] == held_path
            and waiting["progress"]["metadata"]["observed"] is False and "value" not in waiting,
            "The pending diagnostic progress substituted another case or claimed a completed observation")
    return cursor


async def exercise_live_sources(call, program, workspace, evidence, nonce, pid, before_outputs, wait_outputs):
    async def read(tool, label, **arguments):
        return data(await call(tool, label, **arguments))

    project = program.parents[3]
    source = project / "Program.cs"
    line, = (number for number, text in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1)
             if text.startswith('Console.Error.WriteLine("NCD042 after '))
    armed = await read("add_tracepoint", "arm-cursor-tracepoint", file=str(source), line=line, expression="42")
    trace_id = armed["id"]
    ordinary_trace = (await read("mark_trace_cursor", "ordinary-trace-mark", tracepoint_id=trace_id))["cursor"]
    require(ordinary_trace["tracepoint_id"] == trace_id and ordinary_trace["buffer_size"] == 0,
            "The marked trace contains data from another fixture")

    path = project / f"{nonce}.diagnostic.json"
    release = project / f"{nonce}.terminal.json"
    initial = read_document(path, pid, False)

    def diagnostic_case(name, file):
        return {"id": name, "transitions": [{"id": "observe", "settle": {"idle_ms": 0}, "probes": [{
            "kind": "app_diagnostics", "name": name, "phase": "after", "schema": SCHEMA,
            "app": {"name": "NativeOutputApp"}, "status": "PASS", "observations": [],
            "redaction": {"omit_fields": ["raw_tree"]},
            "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32_768},
            "wait_json": {"path": str(file), "condition": {"jsonpath": CONDITION, "expected": True},
                          "timeout_ms": 18000, "poll_interval_ms": 40},
        }]}]}

    plan = {"schema": "netcoredbg.runtime_smoke.v2", "name": "held-cursor-sources",
            "budgets": {"max_actions": 2, "max_elapsed_seconds": 25},
            "cases": [diagnostic_case("published", path), diagnostic_case("held", release)]}
    save(evidence / "cursor-plan.json", plan)
    save(evidence / "cursor-initial-diagnostic.json", initial)
    started = await read("runtime_smoke_start", "start-held-run", plan=plan)
    run_id = started.get("run_id")
    require(isinstance(run_id, str) and bool(run_id) and started["final"] is False,
            "The installed product did not admit the requested durable run")
    async with asyncio.timeout(6):
        while True:
            baseline = await read("runtime_smoke_evidence_bundle", "await-initial-diagnostic-progress", run_id=run_id)
            require(baseline["final"] is False and baseline["run_id"] == run_id, "The first report was not held")
            position = baseline["event_cursor"].get("sources", {}).get("app_diagnostics", {})
            if position.get("entry_count"):
                require(position["entry_count"] == 1, "Repeated waiting polls were published as new diagnostics")
                break
            await asyncio.sleep(.04)
    implicit = await read("runtime_smoke_mark_event_cursor", "implicit-source-defaults", run_id=run_id, agent_mode=True)
    explicit = await read("runtime_smoke_mark_event_cursor", "explicit-trace-exclusion", run_id=run_id,
                          agent_mode=True, include_trace_source=False)
    initial_cursor = require_live_marks(run_id, implicit, explicit)
    explicit_defaults = await read("runtime_smoke_mark_event_cursor", "explicit-source-defaults", run_id=run_id,
                                   agent_mode=True, include_debug_output=True, include_app_diagnostics=True,
                                   include_trace_source=True)
    require_live_marks(run_id, explicit_defaults, explicit)
    first_release = workspace / f"{nonce}.after"

    def release_first():
        first_release.touch(exist_ok=False)
        (workspace / f"{nonce}.diagnostic-ready").touch(exist_ok=False)

    loop = asyncio.get_running_loop()
    # Both waits must return before the independent release. The advertised 1,000 ms
    # default would allow that release even if the reply still claims a timeout.
    guard = loop.call_later(.75, release_first)
    wait_clock = {"guardReleaseAt": guard.when()}
    try:
        started_at = wait_clock["plainSentAt"] = loop.time()
        plain = await read("runtime_smoke_wait_for_result", "plain-wait-deadline", run_id=run_id,
                           timeout_ms=40, poll_interval_ms=10)
        wait_clock["plainReplyAt"] = loop.time()
        require(wait_clock["plainReplyAt"] - started_at >= .030 and not first_release.exists(),
                "The ordinary wait returned immediately or waited through the fixture deadline")
        zero = await read("runtime_smoke_wait_for_result", "zero-wait-held", run_id=run_id, timeout_ms=0,
                          poll_interval_ms=0, after_cursor=initial_cursor["after_cursor"], event_limit=1, agent_mode=True)
        wait_clock["compactReplyAt"] = loop.time()
        require(all(reply["run_id"] == run_id and reply["status"] == "BLOCKED" and reply["final"] is False
                    and reply["reason"] == "runtime smoke wait timed out" for reply in (plain, zero))
                and zero["agent_mode"]["profile"] == "compact" and zero["events"] == []
                and not first_release.exists() and not release.exists() and read_document(path, pid, False) == initial,
                "Waiting advanced the fixture, replayed a consumed event or lost the requested deadline")
    finally:
        guard.cancel()
        save(evidence / "cursor-wait-clock.json", {**wait_clock, "guardReleased": first_release.exists()})
    release_first()
    stdout, stderr = await wait_outputs("NCD042 after barrier", "NCD042 final stderr")
    async with asyncio.timeout(5):
        while not (workspace / f"{nonce}.diagnostic-ready-published").is_file():
            await asyncio.sleep(.025)
    published = read_document(path, pid, True)
    require(published != initial, "The fixture did not publish a fresh observation")
    copyfile(path, evidence / "cursor-published-diagnostic.json")
    outputs = {"stdout": stdout[len(before_outputs[0]):], "stderr": stderr[len(before_outputs[1]):]}
    require(outputs == {"stdout": ["NCD042 before [β]", "NCD042 sample-01 Σ", "NCD042 sample-02 Σ", "NCD042 after barrier"],
                        "stderr": ["NCD042 after [β]", "NCD042 final stderr"]},
            "The actual fixture output does not match the released cursor interval")
    trace = (await read("get_trace_delta", "ordinary-trace-delta", cursor=ordinary_trace))["entries"]
    hit, = trace
    require(hit["tracepoint_id"] == trace_id and hit["line"] == line and hit["value"] == "42",
            "The released fixture did not hit its original tracepoint")

    async with asyncio.timeout(6):
        while True:
            ready = await read("runtime_smoke_get_event_delta", "await-live-diagnostic", cursor=initial_cursor, event_limit=0)
            require(ready["run_id"] == run_id and ready["final"] is False and not release.exists(),
                    "The run completed instead of publishing a diagnostic while held")
            if ready["source_deltas"]["app_diagnostics"]["available"] >= 2:
                break
            await asyncio.sleep(.04)

    exchanges = []
    cursor = initial_cursor
    for number in range(20):
        args = {"cursor": cursor, "event_limit": 1}
        reply = await read("runtime_smoke_get_event_delta", f"live-source-page-{number}", **args)
        exchanges.append((args, reply))
        cursor = reply["cursor"]
        if not reply["events"] and not any(item["available"] for item in reply["source_deltas"].values()):
            break
    tail = await read("runtime_smoke_tail_events", "tail-held-run", run_id=run_id)
    require(tail["run_id"] == run_id and tail["final"] is False and bool(tail["events"]),
            "Independent lifecycle tail lost the admitted run")
    drained = require_cursor_pages(run_id, initial_cursor, exchanges, tail=tail["events"], outputs=outputs,
                                   trace=trace, diagnostic=published, held_path=str(release))
    compact = await read("runtime_smoke_get_event_delta", "compact-cursor-read", cursor=drained,
                         event_limit=1, agent_mode=True)
    next_request = compact["agent_mode"]["next_request"]
    require(compact["run_id"] == run_id and compact["final"] is False and not compact["events"]
            and not any(item["available"] for item in compact["source_deltas"].values())
            and compact["agent_mode"]["profile"] == "compact"
            and next_request["tool"] == "runtime_smoke_get_event_delta"
            and next_request["arguments"]["agent_mode"] is True
            and next_request["arguments"]["cursor"] == compact["cursor"]
            and compact["cursor"]["after_cursor"] == drained["after_cursor"]
            and compact["cursor"]["sources"] == drained["sources"],
            "Compact guidance did not preserve the drained run and its complete source positions")

    copyfile(path, release)
    waited = await read("runtime_smoke_wait_for_result", "wait-after-release", run_id=run_id, timeout_ms=5000)
    retained = await read("runtime_smoke_get_result", "get-original-verdict", run_id=run_id)
    bundle = await read("runtime_smoke_evidence_bundle", "get-original-bundle", run_id=run_id)
    require(all(value["run_id"] == run_id and value["final"] is True and value["status"] == "PASS"
                for value in (waited, retained, bundle)) and retained["cleanup"]["status"] == "PASS",
            "The held run did not retain its final verdict after the controlled release")
    first, second = retained["cases"]
    require((first["id"], second["id"]) == ("published", "held"), "The final result lost the original execution order")
    pending = project / f"{nonce}.canceled.json"
    stop_plan = {**plan, "name": "durable-stop-while-held", "cases": [diagnostic_case("pending", pending)]}
    stopping = await read("runtime_smoke_start", "start-run-for-live-stop", plan=stop_plan)
    stopped_id = stopping["run_id"]
    require(stopped_id != run_id and stopping["final"] is False, "No distinct live run to stop")
    async with asyncio.timeout(6):
        while True:
            active = await read("runtime_smoke_evidence_bundle", "observe-run-for-live-stop", run_id=stopped_id)
            require(active["run_id"] == stopped_id and active["final"] is False and not pending.exists(),
                    "The second run finished before the consumer could stop it")
            if active["event_cursor"].get("sources", {}).get("app_diagnostics", {}).get("entry_count"):
                break
            await asyncio.sleep(.04)
    stopped = await read("runtime_smoke_stop", "stop-owned-held-run", run_id=stopped_id)
    late = await read("runtime_smoke_get_result", "fetch-stopped-run", run_id=stopped_id)
    stop_tail = await read("runtime_smoke_tail_events", "tail-stopped-run", run_id=stopped_id)
    require(all(reply["run_id"] == stopped_id and reply["final"] is True and reply["status"] == "IMPASSE"
                and reply["cleanup"]["status"] == "PASS" for reply in (stopped, late))
            and [event["kind"] for event in stop_tail["events"]].count("stop_requested") == 1
            and stop_tail["events"][-1]["kind"] == "stopped" and not pending.exists(),
            "The held plan did not stop once and retain its real late result")
    started_event, stop_event, stopped_event = stop_tail["events"]
    require((started_event["kind"], stop_event["kind"], stopped_event["kind"]) ==
            ("started", "stop_requested", "stopped"), "Expected two events eligible after the start cursor")
    after_start = started_event["cursor"]
    bounded = await read("runtime_smoke_tail_events", "bounded-tail", run_id=stopped_id,
                         after_cursor=after_start, limit=1)
    compact_bundle = await read("runtime_smoke_evidence_bundle", "bounded-bundle", run_id=stopped_id,
                                after_cursor=after_start, event_limit=1, agent_mode=True)
    require(all(reply["run_id"] == stopped_id and reply["final"] is True and reply["events"] == [stop_event]
                for reply in (bounded, compact_bundle))
            and compact_bundle["agent_mode"]["profile"] == "compact",
            "The bounded read skipped the first eligible event or returned the second")
    clean = await read("runtime_smoke_cleanup_contract", "cleanup-after-stop")
    require(clean["status"] == "PASS" and clean["contaminated"] is False,
            "Stopping a held plan left cleanup contamination")
    removed = await read("remove_tracepoint", "retire-original-tracepoint", tracepoint_id=trace_id)
    require(removed.get("removed") == trace_id, "The original tracepoint was not removed")
    return {"runId": run_id, "tracepointId": trace_id, "pageCount": len(exchanges)}
