"""Data-only checks for the handoff observer. No processes or debug adapters start."""

import asyncio
import json

import pytest

from .native_darwin_handoff import require_held, require_refusal, require_retirement_wire


def frame(message):
    body = json.dumps(message).encode()
    return f"Content-Length: {len(body)}\r\n\r\n".encode() + body


def request(sequence, command, **arguments):
    return frame({"type": "request", "seq": sequence, "command": command, "arguments": arguments})


def response(sequence, command, success=True):
    return frame({"type": "response", "request_seq": sequence, "command": command, "success": success})


SETUP = request(1, "initialize") + request(2, "setExceptionBreakpoints")
ATTACH = request(3, "attach", processId=42)
ACK = response(3, "attach")
PASSIVE = request(5, "disconnect", terminateDebuggee=False, restart=False)


def test_gate_retains_correlated_attach_after_in_flight_initialize_byte():
    incoming = response(1, "initialize")[1:] + ACK + b"Content-Len"
    reply = asyncio.run(require_held(SETUP + ATTACH, incoming, 42, 4))
    assert reply == {"type": "response", "request_seq": 3, "command": "attach", "success": True}


@pytest.mark.parametrize("outgoing,incoming,sequence", [
    (SETUP + ATTACH, response(99, "attach"), 4),
    (SETUP + ATTACH, response(3, "attach", success=False), 4),
    (SETUP + ATTACH, response(3, "configurationDone"), 4),
    (SETUP + ATTACH, ACK + ACK, 4),
    (SETUP + ATTACH, ACK[:-1], 4),
    (SETUP + request(3, "attach", processId=43), ACK, 4),
    (SETUP + ATTACH + request(4, "configurationDone"), ACK, 4),
    (SETUP + ATTACH, ACK, 5),
])
def test_gate_rejects_uncorrelated_attach_or_configuration_already_written(outgoing, incoming, sequence):
    with pytest.raises(ValueError):
        asyncio.run(require_held(outgoing, incoming, 42, sequence))


@pytest.mark.parametrize("suffix", [b"", PASSIVE])
def test_automatic_retirement_allows_at_most_one_passive_disconnect(suffix):
    held = SETUP + ATTACH
    asyncio.run(require_retirement_wire(held, held + suffix, 4))


@pytest.mark.parametrize("suffix", [
    PASSIVE + request(6, "disconnect", terminateDebuggee=False, restart=False),
    request(4, "configurationDone"), request(4, "configurationDone")[:17],
    request(5, "attach", processId=42), request(5, "terminate"),
    request(5, "disconnect", terminateDebuggee=True, restart=False),
    request(5, "disconnect", restart=False), request(5, "disconnect", terminateDebuggee=False, restart=True),
])
def test_retirement_rejects_config_write_attempt_retry_or_termination(suffix):
    held = SETUP + ATTACH
    with pytest.raises(ValueError):
        asyncio.run(require_retirement_wire(held, held + suffix, 4))


def test_attach_outcome_requires_host_refusal_rather_than_timed_out_call():
    body = {"state": "unknown", "error": "Attach outcome and cleanup are unconfirmed; do not retry automatically.",
            "data": {"diagnostic": "Debugger startup failed (phase: unrecorded; category: host-side; error: InvalidOperationException)."}}
    require_refusal({"isError": False, "structuredContent": body})
    body["data"]["diagnostic"] = "Debugger startup failed (phase: unrecorded; category: host-side; error: OperationCanceledException)."
    with pytest.raises(ValueError, match="Expected an uncertain attach refusal"):
        require_refusal({"isError": False, "structuredContent": body})
