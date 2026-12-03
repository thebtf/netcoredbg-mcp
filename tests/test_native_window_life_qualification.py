import json

import pytest

from .native_window_life_qualification import bind_pairs, wire_pairs


def exchange(value):
    request = {'id': 8, 'method': 'tools/call', 'params': {'name': 'ui_move_window', 'arguments': {'x': 99, 'y': 1}}}
    reply = {'id': 8, 'result': {'content': [{'type': 'text', 'text': json.dumps({'moved': value})}]}}
    return [{'direction': side, 'text': json.dumps(frame)} for side, frame in [('sent', request), ('received', reply)]]


def test_receipt_rejects_a_substituted_original_response():
    original = wire_pairs(exchange(False))
    with pytest.raises(ValueError, match='original MCP frames'):
        bind_pairs(list(wire_pairs(exchange(True)).values()), original)
    bind_pairs(list(original.values()), original)


def test_an_unanswered_or_twice_answered_window_call_has_no_receipt():
    frames = exchange(True)
    with pytest.raises(ValueError, match='incomplete'):
        wire_pairs(frames[:1])
    with pytest.raises(ValueError, match='duplicate'):
        wire_pairs(frames + [frames[1]])
