from copy import deepcopy

import pytest

from .native_pointer_qualification import group_profiles
from .native_pointer_qualification_replay import bind_decoy, bind_target, profiles, selected


def observed_call(tool, arguments, outcome):
    return {'outcome': outcome, 'call': {'request': {'params': {'name': tool, 'arguments': arguments}}}}


def test_missing_operand_is_not_covered_by_accepted_refusal():
    schema = profiles()
    samples = [observed_call(tool, {key: 'value' for key in options}, 'observed-delivery')
               for tool, options in schema.items() if tool != 'ui_hover']
    samples.extend((
        observed_call('ui_hover', {'xpath': '//Button', 'root_id': 'Root', 'timeout_ms': 5000}, 'signed-hover-without-click'),
        observed_call('ui_hover', {'automation_id': 'Chosen'}, 'signed-hover-without-click'),
        observed_call('ui_hover', {'control_type': 'Button', 'name': 'Chosen'}, 'refused-without-effect'),
    ))
    with pytest.raises(ValueError, match=r'tool:ui_hover/control_type.*tool:ui_hover/name'):
        group_profiles(samples)

    samples[-1]['outcome'] = 'signed-hover-without-click'
    coverage = group_profiles(samples)
    assert len(coverage) == 41
    assert coverage['tool:ui_hover/name'] == [samples[-1]]


def test_a_cancelled_drag_cannot_fill_any_of_the_released_operands():
    samples = [observed_call(tool, {key: 'value' for key in options}, 'observed-delivery')
               for tool, options in profiles().items() if tool != 'ui_drag']
    samples.extend((
        observed_call('ui_drag', {'from_automation_id': 'Source', 'to_automation_id': 'End'}, 'signed-drag-with-drop'),
        observed_call('ui_drag', {'from_x': 9, 'from_y': 40, 'to_x': 80, 'to_y': 40,
                                 'speed_ms': 300, 'hold_modifiers': ['ctrl']}, 'unknown-with-observed-release'),
    ))
    with pytest.raises(ValueError, match=r'tool:ui_drag/from_x.*tool:ui_drag/hold_modifiers'):
        group_profiles(samples)


def test_only_after_samples_before_the_next_original_call_can_prove_delivery():
    early = {'label': 'scroll/after', 'nextRequest': 4, 'observation': 'wrong bracket'}
    later = {'label': 'scroll/after', 'nextRequest': 6, 'observation': 'different request'}
    actual = {'label': 'scroll/after', 'nextRequest': 5, 'observation': 'settled sample'}
    assert selected([early, actual, later], ('scroll/after',), 5, last=True) == actual
    with pytest.raises(ValueError, match='missing or ambiguous'):
        selected([early, later], ('scroll/after',), 5, last=True)


def pointer(pid, hwnd, seq):
    return {'pid': pid, 'processStartTicks': '639323009164218151', 'hwnd': str(hwnd), 'seq': seq,
            'lastSequence': 0, 'dropped': 0, 'packets': [], 'buttonClicks': 0}


def decoy(seq):
    return {'pid': 2, 'processStartTicks': '639323009164218151', 'handle': '12', 'sampledSeq': seq,
            'pointer': pointer(2, 12, seq), 'events': {'mouse': 0, 'key': 0, 'invoke': 0}}


def test_lifetime_and_decoy_effect_are_independent_of_the_positive_reply():
    before, after = pointer(1, 11, 1), pointer(1, 11, 2)
    d0, d1 = decoy(3), decoy(4)
    bind_target(before, after)
    bind_decoy(d0, d1, before)

    reused = {**after, 'processStartTicks': '639323009164218152'}
    with pytest.raises(ValueError, match='substituted target'):
        bind_target(before, reused)
    with pytest.raises(ValueError, match='stale or substituted decoy'):
        bind_decoy(d0, d0, before)
    clicked = deepcopy(d1)
    clicked['events']['mouse'] = 1
    with pytest.raises(ValueError, match='decoy received'):
        bind_decoy(d0, clicked, before)
