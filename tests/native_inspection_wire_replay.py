"""Bind inspection report labels to the original installed MCP stdin/stdout stream."""

from __future__ import annotations

from dataclasses import dataclass
import json

from .installed_reference_consumer import PROTOCOL, require


def _unique_object(pairs):
    value = {}
    for key, entry in pairs:
        require(key not in value, f"Duplicate MCP field {key!r}")
        value[key] = entry
    return value


def _decode(text):
    require(isinstance(text, str), "MCP frame is not text")
    value = json.loads(text, object_pairs_hook=_unique_object)
    require(isinstance(value, dict), "MCP frame is not an object")
    return value


def tool_body(response):
    if "error" in response:
        error = response["error"]
        require(isinstance(error, dict) and type(error.get("code")) is int
                and isinstance(error.get("message"), str), "Malformed MCP protocol error")
        return {"protocolError": error}
    result = response.get("result")
    require(isinstance(result, dict), "Missing MCP tool result")
    content = result.get("content")
    require(isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)
            and content[0].get("type") == "text" and isinstance(content[0].get("text"), str),
            "The tool did not deliver a released text reply")
    require(type(result.get("isError", False)) is bool, "Invalid MCP tool error flag")
    text = content[0]["text"]
    try:
        body = _decode(text)
    except json.JSONDecodeError:
        require(result.get("isError") is True and bool(text.strip()), "Non-JSON success in inspection stream")
        return {"error": text}
    require(not result.get("isError") or "error" in body, "Tool error arrived without an explicit refusal")
    return body


@dataclass(frozen=True, slots=True)
class Call:
    request: dict
    response: dict
    sent: int
    received: int
    cancelled: int | None
    body: dict


def bind_calls(frames, index):
    """Return calls in wire order, keeping the envelope, IDs and cancellation order intact."""
    require(isinstance(index, dict) and bool(index), "Missing inspection call index")
    labels = {}
    for name, request_id in index.items():
        require(isinstance(name, str) and bool(name) and type(request_id) is int and request_id > 0
                and request_id not in labels, "Invalid or repeated inspection label ID")
        labels[request_id] = name
    require(isinstance(frames, list), "Missing inspection wire frames")
    pending, calls, cancelled = {}, {}, {}
    next_id = 1
    negotiated, initialized = False, False
    for ordinal, raw in enumerate(frames):
        require(isinstance(raw, dict) and raw.get("direction") in ("sent", "received"), "Unknown wire direction")
        message = _decode(raw.get("text"))
        require(message.get("jsonrpc") == "2.0", "Non-JSON-RPC wire frame")
        method, request_id = message.get("method"), message.get("id")
        params = message.get("params", {})
        if "method" in message:
            require(isinstance(method, str) and isinstance(params, dict)
                    and "result" not in message and "error" not in message, "Malformed MCP request or notification")
            if "id" in message:
                require(raw["direction"] == "sent" and type(request_id) is int and request_id == next_id,
                        "Unexpected, duplicate or reordered MCP request ID")
                if request_id == 1:
                    require(method == "initialize" and params.get("protocolVersion") == PROTOCOL,
                            "Missing released initialize request")
                else:
                    require(initialized and method == "tools/call" and request_id in labels
                            and isinstance(params.get("name"), str) and bool(params["name"])
                            and isinstance(params.get("arguments"), dict), "Unindexed or malformed MCP tool request")
                pending[request_id] = (ordinal, message)
                next_id += 1
            elif raw["direction"] == "sent":
                if method == "notifications/initialized":
                    require(negotiated and not initialized, "Invalid MCP initialized notification")
                    initialized = True
                else:
                    target = params.get("requestId")
                    require(method == "notifications/cancelled" and initialized and type(target) is int
                            and target in pending and target not in cancelled, "Unbound or duplicate MCP cancellation")
                    cancelled[target] = ordinal
            else:
                require(initialized and method.startswith("notifications/"), "Unexpected server notification")
            continue
        require(raw["direction"] == "received" and type(request_id) is int and request_id in pending
                and (("error" in message) != ("result" in message)), "Unbound, duplicate or malformed MCP response")
        sent, request = pending.pop(request_id)
        if request_id == 1:
            result = message.get("result")
            require(isinstance(result, dict) and result.get("protocolVersion") == PROTOCOL,
                    "The installed peer did not negotiate the released version")
            negotiated = True
        else:
            calls[labels[request_id]] = Call(request, message, sent, ordinal, cancelled.get(request_id), tool_body(message))
    require(not pending and initialized and calls.keys() == index.keys(), "Incomplete inspection exchange")
    return dict(sorted(calls.items(), key=lambda entry: entry[1].sent))
