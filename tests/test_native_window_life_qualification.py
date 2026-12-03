import json

import pytest

from .native_window_life_qualification import bind_pairs, guard_samples, wire_pairs


def test_denial_cannot_be_attested_by_a_replacement_or_missing_original_owner():
    witness = {'pid': 12, 'processStartTicks': '100', 'handle': '34'}
    labels = ['initial-decoy', 'before-foreground', 'after-foreground', 'released-foreground']
    rows = [{'label': label, 'observation': {**witness, 'seq': i}} for i, label in enumerate(labels)]
    assert [sample['seq'] for sample in guard_samples(rows)] == [1, 2, 3]
    with pytest.raises(ValueError, match='missing ordered'):
        guard_samples(rows[1:])
    rows[2]['observation']['processStartTicks'] = '101'
    with pytest.raises(ValueError, match='original receiver'):
        guard_samples(rows)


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
