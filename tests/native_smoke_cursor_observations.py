"""Replay bounded durable cursor reads against independently collected source records."""

from .native_install_runner import require

SOURCES = frozenset(("debug_output", "trace_source", "app_diagnostics"))
TRACE_FIELDS = ("timestamp", "file", "line", "expression", "value", "thread_id", "tracepoint_id")


def require_live_marks(run_id, implicit, explicit):
    for mark, sources in ((implicit, SOURCES), (explicit, SOURCES - {"trace_source"})):
        cursor = mark["cursor"]
        require(mark["status"] == "PASS" and mark["final"] is False
                and mark["run_id"] == cursor["run_id"] == run_id,
                "Cursor mark is not from the original active run")
        require(cursor["sources"].keys() == sources, "Implicit defaults or explicit trace exclusion were lost")
    return implicit["cursor"]


def require_cursor_pages(run_id, initial, exchanges, *, tail, outputs, trace, diagnostic):
    """Compare a stable held interval before EOF; each exchange is (sent arguments, received data)."""
    events = []
    entries = {source: [] for source in SOURCES}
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
                    and result["stale_cursor"] is False and result["dropped_count"] in (0, None),
                    f"{name} exceeded its cap or lost retained entries")
            before, after = cursor["sources"][name], continuation["sources"][name]
            if "session" in before:
                require(after.get("session") == before["session"], f"{name} moved to a different debugger")
            if name == "debug_output":
                sequence = before["after_sequence"] + len(selected)
                require(after["after_sequence"] == sequence
                        and (not selected or selected[0]["sequence"] == sequence),
                        "Output page skipped or duplicated an original sequence")
            if name == "app_diagnostics":
                require(after["after_index"] == before["after_index"] + len(selected),
                        "Diagnostic page skipped or duplicated an original entry")
            entries[name].extend(selected)
        cursor = continuation

    last = exchanges[-1][1]
    require(not last["events"] and not any(source["available"] for source in last["source_deltas"].values()),
            "The final bounded read did not prove the held interval was drained")
    require(events and [(e["cursor"], e["kind"], e["status"]) for e in events] == [
        (e["cursor"], e["kind"], e["status"]) for e in tail if e["cursor"] > initial["after_cursor"]
    ], "Lifecycle pages do not match the independent tail read")
    for category, expected in outputs.items():
        received = "".join(e["text"] for e in entries["debug_output"] if e["category"] == category)
        require(received.splitlines() == expected, f"Paged {category} differs from ordinary output")
    require(trace and [tuple(e[key] for key in TRACE_FIELDS) for e in entries["trace_source"]]
            == [tuple(e[key] for key in TRACE_FIELDS) for e in trace],
            "Paged trace differs from the ordinary trace read")
    require(len(entries["app_diagnostics"]) == 1, "The original diagnostic was dropped or repeated")
    entry, = entries["app_diagnostics"]
    require(entry["phase"] == "after" and entry["status"] == "PASS"
            and entry["value"]["app"]["process_id"] == diagnostic["app"]["process_id"]
            and entry["value"]["observations"] == diagnostic["observations"],
            "Paged diagnostic differs from the original fixture JSON")
    return cursor
