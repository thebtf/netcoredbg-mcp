"""Offline wire evidence checks. These tests never open a transport or start a product."""
import asyncio
import copy
import json

import pytest

from tests.native_protocol_negotiation import META, MODERN, capture, summary


def wire_frame(direction, number, **kv):
    msg = {"jsonrpc": "2.0", "id": number, **kv}
    return {"direction": direction, "text": json.dumps(msg) + "\n"}


def exchange(number, method, params, **outcome):
    return [wire_frame("sent", number, method=method, params=params), wire_frame("received", number, **outcome)]


def discovery(**outcome):
    return exchange(1, "server/discover", {"_meta": META}, **outcome)


def challenge(roots):
    frames = discovery(result={"resultType": "complete", "supportedVersions": [MODERN], "capabilities": {"tools": {}}})
    for seq, (root, line) in enumerate(roots):
        key = f"request-{seq}"
        context = {"name": "get_source_context", "arguments": {"file": "Marker.cs", "line": 1, "radius": 0},
                   "_meta": copy.deepcopy(META)}
        frames += exchange(len(frames) + 1, "tools/call", context,
                           result={"resultType": "input_required", "inputRequests": {key: {"method": "roots/list"}}})
        envelope = {"data": {"project_root": str(root), "lines": [{"line": 1, "text": line}]}}
        frames += exchange(len(frames) + 1, "tools/call", {**context, "inputResponses": {key: {"roots": [{"uri": root.as_uri()}]}}},
                           result={"resultType": "complete", "structuredContent": envelope,
                                   "content": [{"type": "text", "text": json.dumps(envelope)}]})
    return frames


def change(frames, idx, apply):
    msg = json.loads(frames[idx]["text"])
    apply(msg)
    frames[idx]["text"] = json.dumps(msg) + "\n"


def test_only_actual_returned_lines_confirm_both_roots(tmp_path):
    roots = [(tmp_path / "one", "class First {}"), (tmp_path / "two", "class Second {}")]
    frames = challenge(roots)
    assert summary(frames, roots)["observed"] == [True, True]
    def stale(msg):
        body = msg["result"]["structuredContent"]
        body["data"]["project_root"] = str(roots[0][0])
        msg["result"]["content"][0]["text"] = json.dumps(body)
    change(frames, -1, stale)
    result = summary(frames, roots)
    assert (result["outcome"], result["observed"]) == ("root_result_differs", [True, False])


@pytest.mark.parametrize(("idx", "apply", "reason"), [
    (-1, lambda m: m.update(id=True), "not correlated"),
    (2, lambda m: m["params"].pop("_meta"), "wrong initial context"),
    (4, lambda m: m["params"].update(inputResponses={"not-requested": {"roots": []}}), "supplied root"),
    (5, lambda m: m["result"]["content"][0].update(text='{"data": {}}'), "disagree"),
])
def test_altered_frames_cannot_confirm_the_exchange(tmp_path, idx, apply, reason):
    roots = [(tmp_path / "one", "first"), (tmp_path / "two", "second")]
    frames = challenge(roots)
    change(frames, idx, apply)
    with pytest.raises(ValueError, match=reason):
        summary(frames, roots)


def test_discovery_error_does_not_imply_observed_modern_support():
    failure = {"code": -32601, "message": "Method not found"}
    assert summary(discovery(error=failure), []) == {"outcome": "discovery_error", "error": failure}
    old = summary(discovery(result={"supportedVersions": ["2025-11-25"], "capabilities": {}}), [])
    assert old["outcome"] == "not_advertised"


@pytest.mark.parametrize(("reused", "timing"), [(False, "early"), (False, "late"), (False, "silent"), (True, "early")])
def test_legacy_recovery_uses_a_new_callback_and_observes_eof_boundary(tmp_path, reused, timing):
    from types import SimpleNamespace
    from tests.native_protocol_negotiation import PROTOCOL, legacy
    from tests.native_protocol_subscriptions import NotificationWire

    class Sink:
        def write(self, _):
            pass

        async def drain(self):
            pass

    async def observe():
        stdout = asyncio.StreamReader()
        body = {"data": {"project_root": str(tmp_path), "lines": [{"text": "expected source"}]}}
        received = [
            (1, {"result": {"protocolVersion": PROTOCOL}}), (31, {"method": "roots/list"}),
            (31 if reused else 32, {"method": "roots/list"}),
            (3, {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}}),
            (33, {"method": "roots/list"}), (4, {"error": {"code": 0, "message": "No roots"}}),
            (34, {"method": "roots/list"}),
        ]
        if timing != "silent":
            received.insert(2 if timing == "early" else 5, (2, {"error": {"code": 0, "message": "Request cancelled"}}))
        for seq, fields in received:
            stdout.feed_data(wire_frame("received", seq, **fields)["text"].encode())
        stdout.feed_eof()
        wire = NotificationWire(SimpleNamespace(stdin=Sink(), stdout=stdout))
        result = await legacy(wire, [(tmp_path, "expected source")])
        assert wire.frames is not None
        sent = [json.loads(r["text"]) for r in wire.frames if r["direction"] == "sent"]
        assert [r["params"]["requestId"] for r in sent if r.get("method") == "notifications/cancelled"] == [2]
        assert [r["result"] for r in sent if r.get("id") == 33] == [{"roots": []}]
        assert not any(r.get("id") == 34 for r in sent)
        return result

    if reused:
        with pytest.raises(ValueError, match="stale"):
            asyncio.run(observe())
    else:
        result = asyncio.run(observe())
        assert result["matchedReleasedCancellation"] == (timing != "silent")
        assert result["reads"][0]["recovered"]
        assert result["unansweredOnClose"] == {"clientRequest": 5, "rootsRequest": 34}


def roots_fallback_frames(root):
    from tests.native_protocol_negotiation import LEGACY_ROOTS_INIT, PROTOCOL, ROOT_FALLBACK_CASES, fallback_lookup

    frames = exchange(1, "initialize", LEGACY_ROOTS_INIT, result={"protocolVersion": PROTOCOL})
    frames.append({"direction": "sent", "text": '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'})
    for number, (case, file, line) in enumerate(ROOT_FALLBACK_CASES, 2):
        callback = f"roots-{number}"
        frames += [wire_frame("sent", number, method="tools/call", params=fallback_lookup(file)),
                   wire_frame("received", callback, method="roots/list")]
        if case == "empty":
            frames.append(wire_frame("sent", callback, result={"roots": []}))
        body = {"data": {"project_root": str(root), "lines": [{"text": line}]}}
        frames.append(wire_frame("received", number, result={"isError": False,
                      "content": [{"type": "text", "text": json.dumps(body)}]}))
    return frames


def test_fallback_requires_real_source_from_the_startup_cwd(tmp_path):
    from tests.native_protocol_negotiation import roots_fallback_summary

    frames = roots_fallback_frames(tmp_path)
    assert all(row["observedStartupCwd"] for row in roots_fallback_summary(frames, tmp_path).values())
    def move_result(reply):
        block = reply["result"]["content"][0]
        body = json.loads(block["text"])
        body["data"]["project_root"] = str(tmp_path / "different-project")
        block["text"] = json.dumps(body)
    change(frames, -1, move_result)
    observed = roots_fallback_summary(frames, tmp_path)
    assert observed["empty"]["observedStartupCwd"] and not observed["silent"]["observedStartupCwd"]


def test_fallback_rejects_an_empty_result_sent_to_a_stale_callback(tmp_path):
    from tests.native_protocol_negotiation import roots_fallback_summary

    frames = roots_fallback_frames(tmp_path)
    change(frames, 5, lambda row: row.update(id="old-roots"))
    with pytest.raises(ValueError, match="exact callback"):
        roots_fallback_summary(frames, tmp_path)


def test_fallback_refuses_to_call_a_replied_callback_silent(tmp_path):
    from tests.native_protocol_negotiation import roots_fallback_summary

    frames = roots_fallback_frames(tmp_path)
    frames.insert(-1, wire_frame("sent", "roots-3", result={"roots": []}))
    with pytest.raises(ValueError, match="correlated root fallback frames"):
        roots_fallback_summary(frames, tmp_path)


def test_encoding_uses_the_wire_channel_not_an_application_error_key():
    from tests.native_protocol_encoding import outcome
    req = {"id": 10, "jsonrpc": "2.0", "method": "tools/call", "params": {"name": "get_source_context"}}
    def see(**reply):
        return outcome({"request": req, "response": {"id": 10, "jsonrpc": "2.0", **reply}})
    body = {"state": "idle", "error": "missing file"}
    content = [{"type": "text", "text": json.dumps(body)}]
    typed = see(result={"content": content, "structuredContent": body, "isError": False})
    assert typed["channel"] == "tool-result" and typed["decoded"] == body
    assert see(result={"content": [{"type": "text", "text": "No such tool"}], "isError": True})["channel"] == "tool-error"
    assert see(error={"code": -32601, "message": "unknown method"})["channel"] == "protocol-error"
    with pytest.raises(ValueError, match="differs from text"):
        see(result={"content": content, "structuredContent": None, "isError": False})


@pytest.mark.parametrize("modern", [False, True])
def test_bad_prompt_requests_keep_their_dialect_error_shape(modern):
    from tests.native_protocol_encoding import META, invalid_prompt_error

    params = {'name': 'investigate', 'arguments': {'symptom': 5}}
    if modern:
        params['_meta'] = META
    error = {'code': -32602, 'message': 'Invalid request parameters'}
    expected = error if modern else {**error, 'data': ''}

    def observe(data):
        call = {'request': {'id': 10, 'method': 'prompts/get', 'params': params},
                'response': {'jsonrpc': '2.0', 'id': 10, 'error': data}}
        return invalid_prompt_error(call, modern)

    assert observe(expected) == expected
    with pytest.raises(ValueError, match="malformed prompt refusal differs"):
        observe({**error, 'data': ''} if modern else error)


def test_prompt_container_refusal_cannot_be_proved_with_a_value_refusal():
    from tests.native_protocol_encoding import PROMPT_CONTAINER_PROBE, invalid_prompt_error

    call = {
        'request': {'id': 10, 'method': 'prompts/get', 'params': {'name': 'investigate', 'arguments': {'symptom': 5}}},
        'response': {'jsonrpc': '2.0', 'id': 10,
                     'error': {'code': -32602, 'message': 'Invalid request parameters', 'data': ''}},
    }
    with pytest.raises(ValueError, match='different request'):
        invalid_prompt_error(call, False, PROMPT_CONTAINER_PROBE)


def test_list_replay_follows_the_returned_cursor_and_preserves_absent_hints():
    from tests.native_protocol_encoding import listed_annotations
    frames = exchange(1, 'tools/list', {}, result={'tools': [{'name': 'read', 'annotations': {'readOnlyHint': True}}], 'nextCursor': 'opaque'})
    frames += exchange(2, 'tools/list', {'cursor': 'opaque'}, result={'tools': [{'name': 'no-hints'}, {'name': 'empty', 'annotations': {}}]})
    def replay(rows):
        messages = {(row['direction'], json.loads(row['text'])['id']): json.loads(row['text']) for row in rows}
        return listed_annotations(messages, False)
    assert replay(frames) == {'read': {'readOnlyHint': True}, 'no-hints': None, 'empty': {}}
    with pytest.raises(ValueError, match='incomplete'):
        replay(frames[:2])
    change(frames, 2, lambda m: m['params'].update(cursor='stale'))
    with pytest.raises(ValueError, match='cursor'):
        replay(frames)


@pytest.mark.parametrize('modern', (False, True))
def test_annotation_catalog_refuses_non_boolean_flags(modern):
    from tests.native_protocol_encoding import META as ENCODING_META, listed_annotations

    messages = {
        ('sent', 1): {'method': 'tools/list', 'params': {'_meta': ENCODING_META} if modern else {}},
        ('received', 1): {'jsonrpc': '2.0', 'result': {'tools': [
            {'name': 'configure_exceptions', 'annotations': {'idempotentHint': 0}},
        ]}},
    }
    with pytest.raises(ValueError, match='invalid annotation flag value'):
        listed_annotations(messages, modern)


def test_effective_annotations_do_not_hide_safety_or_display_changes():
    from tests.native_protocol_encoding import effective_annotations as effective
    assert effective(None) == effective({'openWorldHint': True, 'destructiveHint': True,
                                        'readOnlyHint': False, 'idempotentHint': False})
    assert effective({'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True}) == effective({'readOnlyHint': True})
    for field, value in [('openWorldHint', False), ('destructiveHint', False), ('readOnlyHint', True),
                         ('idempotentHint', True), ('title', 'Client label')]:
        assert effective(None) != effective({field: value})


def test_state_change_check_refuses_to_recommend_repeating_evaluation_or_clearing_output_as_additive():
    from tests.native_protocol_encoding import state_change_differences
    descriptors = {'remove_breakpoint': {'openWorldHint': False, 'idempotentHint': True},
                   'get_output': {'openWorldHint': False, 'destructiveHint': False},
                   'quick_evaluate': {'idempotentHint': True}, 'evaluate_expression': {'readOnlyHint': True},
                   'continue_execution': {'openWorldHint': False}, 'step_into': {'openWorldHint': False},
                   'step_over': {'openWorldHint': False, 'idempotentHint': True}, 'step_out': None}
    bad = set(state_change_differences(descriptors))
    assert {'remove_breakpoint', 'continue_execution', 'step_into'}.isdisjoint(bad)
    assert {'get_output', 'quick_evaluate', 'evaluate_expression', 'remove_function_breakpoint',
            'step_over', 'step_out', 'instrumentation_group_create'} <= bad
    descriptors['instrumentation_group_create'] = {'openWorldHint': False}
    assert 'instrumentation_group_create' not in state_change_differences(descriptors)


def test_breakpoint_configuration_is_bounded_but_not_promised_repeatable():
    from tests.native_protocol_encoding import state_change_differences

    names = {'add_breakpoint', 'add_function_breakpoint', 'add_tracepoint'}
    for bad_hint in (None, {'openWorldHint': False, 'idempotentHint': True}):
        assert names <= set(state_change_differences(dict.fromkeys(names, bad_hint)))
    assert names.isdisjoint(state_change_differences(dict.fromkeys(names, {'openWorldHint': False})))


@pytest.fixture
def encoding_catalogs():
    from tests.native_protocol_qualification import CATALOG

    tools = json.loads(CATALOG.read_text(encoding='utf-8'))['catalog']['tools']
    wheel = {name: tool.get('annotations') for name, tool in tools.items()}
    native = copy.deepcopy(wheel)
    for name in ('analyze_collection', 'attach_debug', 'create_snapshot', 'get_stop_context', 'get_variables',
                 'restart_debug', 'set_variable', 'start_debug', 'summarize_object'):
        native[name] = None
    for name in ('add_breakpoint', 'add_function_breakpoint', 'configure_exceptions', 'pause_execution'):
        native[name] = {'openWorldHint': False}
    for name in ('evaluate_expression', 'get_exception_context', 'quick_evaluate'):
        native[name] = {'destructiveHint': True, 'idempotentHint': False, 'readOnlyHint': False}
    native['get_output'] = {'destructiveHint': True, 'openWorldHint': False}
    native['run_runtime_smoke'] = {'destructiveHint': True, 'openWorldHint': False}
    return wheel, native


def test_annotation_comparison_keeps_advisory_and_raw_only_differences(encoding_catalogs):
    from tests.native_protocol_encoding import compare_annotations

    wheel, native = encoding_catalogs
    result = compare_annotations(wheel, native, copy.deepcopy(native), wheel)
    assert result['annotationContractDifferences'] == {}
    assert result['stateChangeDifferences'] == []
    assert result['missingTools'] == result['extraTools'] == []
    assert result['annotationDifferences']['configure_exceptions'] == {
        'reference': {'idempotentHint': True, 'openWorldHint': False}, 'candidate': {'openWorldHint': False},
    }
    assert 'run_runtime_smoke' in result['annotationDifferences']
    assert 'run_runtime_smoke' not in result['effectiveAnnotationDifferences']


@pytest.mark.parametrize('name, hints, field', [
    ('get_progress', {'readOnlyHint': False}, 'annotationContractDifferences'),
    ('configure_exceptions', {'openWorldHint': False, 'idempotentHint': True}, 'annotationContractDifferences'),
    ('get_output', {'openWorldHint': True}, 'annotationContractDifferences'),
    ('add_tracepoint', {'openWorldHint': False, 'idempotentHint': True}, 'stateChangeDifferences'),
    ('add_function_breakpoint', None, 'stateChangeDifferences'),
])
def test_annotation_comparison_reports_regressions(encoding_catalogs, name, hints, field):
    from tests.native_protocol_encoding import compare_annotations

    wheel, native = encoding_catalogs
    native[name] = hints
    result = compare_annotations(wheel, native, copy.deepcopy(native), wheel)
    assert name in result[field]


def test_annotation_comparison_checks_exact_inventory_and_absent_source_descriptor(encoding_catalogs):
    from tests.native_protocol_encoding import compare_annotations

    wheel, native = encoding_catalogs
    del native['add_breakpoint']
    native['extra_tool'] = None
    result = compare_annotations(wheel, native, copy.deepcopy(native), wheel)
    assert result['missingTools'] == ['add_breakpoint']
    assert result['extraTools'] == ['extra_tool']
    assert 'add_breakpoint' in result['stateChangeDifferences']


def test_annotation_comparison_rejects_changed_reference_and_native_dialect(encoding_catalogs):
    from tests.native_protocol_encoding import compare_annotations

    wheel, native = encoding_catalogs
    changed = {**wheel, 'configure_exceptions': {'openWorldHint': False}}
    with pytest.raises(ValueError, match='reference annotations differ'):
        compare_annotations(changed, native, copy.deepcopy(native), wheel)
    changed = {**native, 'attach_debug': {'openWorldHint': False}}
    with pytest.raises(ValueError, match='between dialects'):
        compare_annotations(wheel, native, changed, wheel)


def test_workstation_cannot_start_negotiation(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    target = tmp_path / "never-created"
    with pytest.raises(ValueError, match="hosted project runner required"):
        asyncio.run(capture(tmp_path / "not-executed", [], target, {}))
    assert not target.exists()
