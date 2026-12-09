import json
from types import SimpleNamespace

import pytest

from . import native_debugger_qualification_controlled as controlled


def test_process_sample_queries_original_pid_and_birth_separately():
    def alive(pid, birth):
        return (pid, birth) == (24, 101.5)

    recorded = controlled.process_sample(((23, 100.5), (24, 101.5)), live_now=alive)
    assert recorded["adapterAlive"] is False and recorded["childAlive"] is True


def test_cached_evaluate_reply_uses_its_own_received_frame_not_the_latest_state():
    evaluation = {"jsonrpc": "2.0", "id": 3, "result": {"structuredContent": {"error": "uncertain"}}}
    state = {"jsonrpc": "2.0", "id": 4, "result": {"structuredContent": {"state": "unknown"}}}
    wire = SimpleNamespace(frames=[dict(direction="received", text=json.dumps(value))
                                   for value in (evaluation, state)])
    assert controlled.reply_frame(wire, evaluation) == 0
    wire.frames.append(wire.frames[0])
    with pytest.raises(ValueError, match="one original received frame"):
        controlled.reply_frame(wire, evaluation)


def request(command, sequence, arguments=None):
    return {
        "kind": "request",
        "command": command,
        "sequence": sequence,
        "arguments": json.dumps(arguments),
    }


def record(kind, **fields):
    return {"kind": kind, **fields}


def generation(pid):
    return [
        record("startup", processId=pid, processStartTimeUtcTicks=pid * 10),
        request("launch", 2),
        record("descendant", processId=pid + 1, processStartTimeUtcTicks=pid * 10 + 1),
        record("stopped-event"),
    ]


def fixture_transcript():
    disconnect = {"terminateDebuggee": True}
    return [
        *generation(10),
        request("evaluate", 6, {"expression": "fixture:hold", "frameId": 1}),
        record("evaluate-response-gated", sequence=6),
        record("evaluate-response-written", sequence=6),
        request("disconnect", 7, disconnect),
        record("disconnect-response", sequence=7),
        *generation(20),
        request("scopes", 6, {"frameId": 1}),
        request("disconnect", 7, disconnect),
        record("disconnect-response", sequence=7),
    ]


def test_restart_and_stop_match_reused_sequences_to_their_own_startup():
    assert controlled.verify_transcript(fixture_transcript(), 1, 1) == {
        "evaluate": 6,
        "restartDisconnect": 7,
        "stopDisconnect": 7,
    }


@pytest.mark.parametrize(
    ("index", "replacement", "message"),
    [
        (6, record("evaluate-response-written", sequence=99), "evaluate-response-written"),
        (8, record("disconnect-response", sequence=8), "disconnect-response"),
        (9, generation(10)[0], "startup birth"),
        (
            13,
            request("evaluate", 6, {"expression": "fixture:hold", "frameId": 1}),
            "dispatched again",
        ),
        (14, request("disconnect", 7, {"terminateDebuggee": False}), "terminate"),
        (15, generation(30)[0], "two generations"),
    ],
)
def test_transcript_rejects_unbound_or_replayed_effects(index, replacement, message):
    rows = fixture_transcript()
    rows[index] = replacement
    with pytest.raises(ValueError, match=message):
        controlled.verify_transcript(rows, 1, 1)


@pytest.mark.parametrize(
    ("index", "extra", "message"),
    [
        (6, request("evaluate", 8), "evaluate"),
        (7, request("continue", 8), "resumed"),
        (13, request("scopes", 8), "scopes"),
        (15, request("disconnect", 9, {"terminateDebuggee": True}), "disconnect"),
    ],
)
def test_transcript_rejects_extra_adapter_dispatches(index, extra, message):
    rows = fixture_transcript()
    rows.insert(index, extra)
    with pytest.raises(ValueError, match=message):
        controlled.verify_transcript(rows, 1, 1)


def reply(request_id, **body):
    return {"jsonrpc": "2.0", "id": request_id, "result": {"structuredContent": body}}


def test_evaluate_distinguishes_native_uncertainty_from_a_confirmed_value():
    uncertain = reply(
        5,
        error="Evaluation outcome is unknown; it may have executed. Do not retry automatically.",
        state="unknown",
    )
    confirmed = reply(5, data={"result": "private controlled evaluation payload"}, state="stopped")
    assert controlled.evaluation_outcome(uncertain, before_release=True) == "uncertain"
    assert controlled.evaluation_outcome(confirmed, before_release=False) == "confirmed-value"
    with pytest.raises(ValueError, match="before release"):
        controlled.evaluation_outcome(confirmed, before_release=True)


def test_evaluate_does_not_count_an_unrelated_refusal_or_a_value_as_uncertainty():
    response = reply(5, error="Bad expression", state="unknown")
    with pytest.raises(ValueError, match="uncertainty"):
        controlled.evaluation_outcome(response, before_release=False)
    response["result"]["structuredContent"].update(
        error="Evaluation outcome is unknown; it may have executed. Do not retry automatically.",
        data={"result": "private controlled evaluation payload"},
    )
    with pytest.raises(ValueError, match="uncertainty"):
        controlled.evaluation_outcome(response, before_release=False)


def test_stop_treats_eof_without_the_original_reply_as_unknown():
    assert controlled.stop_outcome({"replied": {}, "unknown": [8]}, 8, None) == {
        "kind": "eof-without-reply",
        "reply": None,
    }
    with pytest.raises(ValueError, match="original stop"):
        controlled.stop_outcome({"replied": {}, "unknown": [9]}, 8, None)


def test_stop_retains_the_correlated_cancellation_without_claiming_success():
    response = {"jsonrpc": "2.0", "id": 8, "error": {"code": 0, "message": "Request cancelled"}}
    tail = {"replied": {8: response}, "unknown": []}
    sample = {"frame": 12, "releaseSent": False, "adapterGone": False, "childGone": False}
    assert controlled.stop_outcome(tail, 8, sample, cancelled=10) == {
        "kind": "cancelled",
        "reply": response,
    }
    with pytest.raises(ValueError, match="matching cancellation"):
        controlled.stop_outcome(tail, 8, sample)
    with pytest.raises(ValueError, match="matching cancellation"):
        controlled.stop_outcome(tail, 8, sample, cancelled=13)


@pytest.mark.parametrize("unsafe", ["releaseSent", "adapterGone", "childGone"])
def test_stop_rejects_success_before_observed_release_and_retirement(unsafe):
    response = reply(8, data={"success": True}, state="idle")
    tail = {"replied": {8: response}, "unknown": []}
    sample = {"frame": 12, "releaseSent": True, "adapterGone": True, "childGone": True}
    assert controlled.stop_outcome(tail, 8, sample, cancelled=10)["kind"] == "success"
    with pytest.raises(ValueError, match="before release or full incarnation retirement"):
        controlled.stop_outcome(tail, 8, {**sample, unsafe: False}, cancelled=10)


@pytest.mark.parametrize(
    "response",
    [
        {"jsonrpc": "2.0", "id": 8, "error": {"code": -32603, "message": "Internal error"}},
        reply(8, error="Stop failed", state="stopped"),
    ],
)
def test_stop_rejects_an_unrelated_rpc_failure_or_tool_refusal(response):
    tail = {"replied": {8: response}, "unknown": []}
    sample = {"frame": 12, "releaseSent": True, "adapterGone": True, "childGone": True}
    with pytest.raises(ValueError):
        controlled.stop_outcome(tail, 8, sample, cancelled=10)


def test_fixture_environment_uses_only_new_owned_control_paths(tmp_path):
    adapter = tmp_path / "controlled-adapter"
    adapter.touch()
    control = controlled.Control(tmp_path / "owned", adapter)
    assert (
        control.journal.parent == control.evaluate_release.parent == control.graceful_release.parent
    )
    assert control.directory.is_dir() and not list(control.directory.iterdir())
    assert control.env["NETCOREDBG_PATH"] == str(adapter)
    assert control.env["CONTROLLED_DAP_TRANSCRIPT"] == str(control.journal)
    assert control.env["CONTROLLED_DAP_STACK_TRACE_RESPONSE_RELEASE"] == str(
        control.evaluate_release
    )
    assert control.env["CONTROLLED_DAP_GRACEFUL_RELEASE"] == str(control.graceful_release)


def test_fixture_environment_rejects_an_already_owned_directory(tmp_path):
    adapter = tmp_path / "controlled-adapter"
    adapter.touch()
    with pytest.raises(FileExistsError):
        controlled.Control(tmp_path, adapter)
