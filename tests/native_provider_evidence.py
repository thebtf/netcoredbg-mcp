"""Bind composed provider rows to the original MCP and independent decoy journals."""

import json

from .native_replacement_verify import require
from .native_window_discovery_consumer import Call, require_fresh_pair


def stage_for(key):
    if key.startswith("selected-selectors/"):
        return "selected-selectors"
    if key.startswith("selectors/"):
        return "selectors/before-selector-reads", "selectors/after-selector-reads"
    if key.startswith("selector-precedence/"):
        return "selector-precedence/before-selector-reads", "selector-precedence/after-selector-reads"
    if key.startswith("edges/tool:"):
        return "pattern-edges"
    if key.startswith("candidate-safety/tool:"):
        return "duplicate-actions"
    if key == "candidate-safety/held-invoke":
        return "invoke-reply-loss"
    if key == "candidate-safety/hidden-root":
        return "hidden-root"
    if key in ("candidate-safety/foreign-invoke", "candidate-safety/wrong-root-invoke"):
        return "foreign-invoke"
    if key.startswith(("tool:ui_property", "tool:ui_read_text", "AC-030-")):
        return "reads"
    require(key.startswith("tool:") or key == "candidate-safety/stale-pin", f"unrecognized provider stage row {key}")
    return "patterns"


def original_tool_pairs(frames):
    pairs = {}
    for frame in frames:
        message = json.loads(frame["text"])
        ident = message.get("id")
        if frame["direction"] == "sent" and message.get("method") == "tools/call":
            require(type(ident) is int and ident not in pairs and message.get("jsonrpc") == "2.0",
                    "invalid or duplicate staged tool request")
            pairs[ident] = {"request": message}
        if frame["direction"] == "received" and type(ident) is int and ident in pairs:
            require("response" not in pairs[ident] and "method" not in message and message.get("jsonrpc") == "2.0"
                    and (("error" in message) != ("result" in message)), "invalid or duplicate staged tool reply")
            pairs[ident]["response"] = message
    require(pairs and all("response" in pair for pair in pairs.values()), "incomplete staged tool exchange")
    return pairs


def require_single_lifetime(originals, origins):
    controls = {}
    for ident, pair in originals.items():
        params = pair["request"].get("params", {})
        tool = params.get("name")
        if tool not in ("start_debug", "stop_debug"):
            continue
        require(tool not in controls, f"multiple {tool} calls in one provider cell")
        reply = Call(tool, params.get("arguments", {}), pair["request"], pair["response"])
        require(not reply.error and (tool != "start_debug" or reply.body.get("success") is True),
                f"provider lifetime {tool} failed")
        controls[tool] = ident
    require(set(controls) == {"start_debug", "stop_debug"}, "expected one launched and stopped target")
    start, stop = controls["start_debug"], controls["stop_debug"]
    require(origins and all(start < row["firstRequest"] < row["nextStageRequest"] <= stop for row in origins.values()),
            "provider stages were not bracketed by the same launch and stop")
    return controls


def bind_stage_rows(rows, originals, decoy_journal, bound):
    """Use each wire occurrence only in the stage it actually reached."""
    marks = {}
    for mark in decoy_journal:
        label = mark["label"]
        require(label not in marks, f"duplicate decoy sample {label}")
        marks[label] = mark

    def bounds(stage):
        left, right = ("before-" + stage, "after-" + stage) if isinstance(stage, str) else stage
        require(left in marks and right in marks, f"missing receiver bracket: {left} / {right}")
        before, after = marks[left], marks[right]
        start, end = before["nextRequest"], after["nextRequest"]
        require(type(start) is int and type(end) is int and 0 < start < end, f"invalid request bracket: {left} / {right}")
        first, last = before["observation"], after["observation"]
        require_fresh_pair((first["seq"], first), (last["seq"], last), bound)
        return start, end

    brackets = {}
    origins = {}
    require(rows, "no staged observations")
    for key, row in rows.items():
        stage = stage_for(key)
        if stage not in brackets:
            brackets[stage] = bounds(stage)
        start, end = brackets[stage]
        ids = []
        for pair in row["calls"]:
            ident = pair["request"].get("id")
            require(type(ident) is int and start <= ident < end and (not ids or ids[-1] < ident)
                    and originals.get(ident) == pair,
                    f"{key}: request or reply is not the original occurrence from its stage")
            ids.append(ident)
        require(ids, f"{key}: missing installed call")
        origins[key] = {"requestIds": ids, "firstRequest": start, "nextStageRequest": end}
    return origins
