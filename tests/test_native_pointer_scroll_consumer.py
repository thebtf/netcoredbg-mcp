import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from . import native_pointer_scroll_consumer as consumer
from .native_pointer_scroll_consumer import expected_scroll, require_click_effect, require_effect
from .native_window_discovery_consumer import ObservationError
from .native_window_read_pair import candidate_reference_frameworks


@pytest.mark.parametrize('case', ['click', 'click-remaining', 'click-window-name', consumer.FOREGROUND_ORDER, consumer.FOREGROUND_CONTROL])
def test_selector_click_slice_is_native_primary_wpf_only(case):
    args = ('NCD-031', ('ui_click',), ('primary',), ('wpf',), case)
    assert candidate_reference_frameworks(*args, None) == ()
    with pytest.raises(ValueError):
        candidate_reference_frameworks(*args, ('wpf',))
    with pytest.raises(ValueError):
        candidate_reference_frameworks(*args[:2], ('fallback',), *args[3:], None)


@pytest.mark.parametrize('change', [None, {'found': True}, {'processId': 43}, {'topLevelWindowCount': 2},
                                    {'searchRootName': 'Foreign window'}, {'searchRootAutomationId': 'Selected name'}],
                         ids=['distinct-name', 'descendant-id', 'foreign-pid', 'different-roots', 'foreign-name', 'name-is-id'])
def test_window_name_probe_requires_a_descendant_free_alias_of_the_original_root(change):
    main = {'title': 'Selected name', 'automationId': 'SelectedId'}
    body = {'found': False, 'processId': 42, 'topLevelWindowCount': 1,
            'searchRootName': main['title'], 'searchRootAutomationId': main['automationId']}
    reply = SimpleNamespace(error=None, body={**body, **(change or {})})
    if change is None:
        consumer.require_window_name_observation(reply, main, 42)
    else:
        with pytest.raises(ObservationError, match='descendant-free alias'):
            consumer.require_window_name_observation(reply, main, 42)


def test_stealth_click_waits_for_the_live_decoy_before_start_debug(tmp_path, monkeypatch):
    class StartObservedError(Exception):
        pass

    samples = []
    row = {'pid': 43, 'processStartTicks': '1600', 'handle': '88', 'activationAllowed': True,
           'pointer': {'pid': 43, 'processStartTicks': '1600', 'hwnd': '88', 'foregroundHwnd': '88'}}

    async def bracket(_):
        samples.append(len(samples) + 1)
        return samples[-1], row

    async def call(_, tool, args):
        assert tool == 'start_debug' and args['stealth_mode'] is True
        assert samples == [1, 2]
        raise StartObservedError

    desktop = SimpleNamespace(foreground=lambda: 77 if len(samples) == 1 else 88,
                              owner=lambda _: 43)
    monkeypatch.setattr(consumer, 'DesktopWitness', lambda: nullcontext(desktop))
    monkeypatch.setattr(consumer.DecoyOracle, 'bracket', bracket)
    monkeypatch.setattr(consumer, 'call', call)
    decoy = tmp_path / 'decoy'
    decoy.mkdir()
    with pytest.raises(StartObservedError):
        asyncio.run(consumer.owned_click_journey(SimpleNamespace(next_id=3), tmp_path / 'fixture.exe',
                                                tmp_path, decoy, 'wpf', 'candidate'))


def test_remaining_click_starts_at_the_failed_compound_selector(tmp_path, monkeypatch):
    class FirstClick(Exception):
        pass

    async def call(_, tool, args):
        if tool == 'ui_click':
            assert args == {'automation_id': 'PointerTarget', 'name': 'Pointer target'}
            raise FirstClick
        assert tool in ('start_debug', 'ui_bring_to_front')
        if tool == 'start_debug':
            assert args['stealth_mode'] is False
        return SimpleNamespace(error=None, body={'success': True, 'activated': True})

    async def wait_for_phase(*_, **__):
        return {'windows': {'main': {'hwnd': '77'}}, 'pid': 42, 'started': '1500'}

    async def bracket(_):
        return None, {'pid': 43, 'processStartTicks': '1600', 'handle': '88',
                      'pointer': {'pid': 43, 'processStartTicks': '1600', 'hwnd': '88'}}

    def command(root, sequence, _):
        (root / 'pointer.json').write_text(json.dumps({
            'seq': sequence, 'pid': 42, 'processStartTicks': '1500', 'hwnd': '77',
            'buttonPoint': {'x': 480, 'y': 340}, 'nonInvokePoint': {'x': 480, 'y': 368},
        }), encoding='utf-8')

    desktop = SimpleNamespace(foreground=lambda: 77, left_down=lambda: False,
                              hit=lambda _: (77, 42), owner=lambda _: 43)
    monkeypatch.setattr(consumer, 'DesktopWitness', lambda: nullcontext(desktop))
    monkeypatch.setattr(consumer, 'call', call)
    monkeypatch.setattr(consumer, 'command', command)
    monkeypatch.setattr(consumer, 'wait_for_phase', wait_for_phase)
    monkeypatch.setattr(consumer.DecoyOracle, 'bracket', bracket)
    decoy = tmp_path / 'decoy'
    decoy.mkdir()

    with pytest.raises(FirstClick):
        asyncio.run(consumer.owned_click_journey(SimpleNamespace(next_id=5), tmp_path / 'fixture.exe',
                                                tmp_path, decoy, 'wpf', 'candidate', remaining_only=True))


@pytest.mark.parametrize('change', [None, {'screenX': -121}, {'clientY': 84}, {'signature': 0}],
                         ids=['interior', 'outside-receiver', 'wrong-client', 'unsigned'])
def test_compound_button_witness_requires_signed_delivery_inside_independent_bounds(change):
    bounds = {'left': -120, 'top': 300, 'right': 0, 'bottom': 332}
    before = {'buttonBounds': bounds, 'dpi': 96}
    after = dict(before)
    down = {'kind': 'left-down', 'screenX': -105, 'screenY': 316, 'clientX': 20, 'clientY': 85,
            'mapped': True, 'dpi': 96, 'signature': 0x4E434442, 'left': True, 'right': False}
    down.update(change or {})
    packets = [down, {**down, 'kind': 'left-up', 'left': False}]
    desktop = SimpleNamespace(hit=lambda _: (77, 42), local=lambda *_: ((20, 85), 96))
    if change is None:
        assert consumer.require_button_delivery(before, after, packets, desktop, 77, 42) == (
            {'x': -105, 'y': 316}, {'x': 15, 'y': 16}, {'x': 20, 'y': 85})
    else:
        with pytest.raises(ObservationError):
            consumer.require_button_delivery(before, after, packets, desktop, 77, 42)


def test_page_displacement_stays_on_requested_axis_and_clamps_at_boundary():
    report = {'scrollOffset': 28, 'scrollExtent': 270, 'scrollViewport': 57,
              'horizontalOffset': 13, 'horizontalExtent': 240, 'horizontalViewport': 108}
    assert expected_scroll(report, 'down', 3) == {'scrollOffset': 199, 'horizontalOffset': 13}
    assert expected_scroll(report, 'left', 2) == {'scrollOffset': 28, 'horizontalOffset': 0}
    assert expected_scroll(report, 'right', 3) == {'scrollOffset': 28, 'horizontalOffset': 240}
    assert expected_scroll(report, 'up', 1) == {'scrollOffset': 0, 'horizontalOffset': 13}


def test_scroll_cannot_credit_a_click_or_movement_on_the_wrong_axis():
    before = {'pid': 42, 'processStartTicks': '1500', 'hwnd': '77', 'seq': 1, 'lastSequence': 0,
              'dropped': 0, 'packets': [], 'buttonClicks': 0, 'scrollOffset': 0, 'scrollExtent': 270,
              'scrollViewport': 57, 'horizontalOffset': 13, 'horizontalExtent': 240, 'horizontalViewport': 108}
    after = {**before, 'seq': 2, 'scrollOffset': 114}
    require_effect(before, after, 'down', 2)
    for wrong in ({'scrollOffset': 57}, {'horizontalOffset': 14}, {'buttonClicks': 1},
                  {'scrollViewport': 60}, {'packets': [{'seq': 1, 'kind': 'wheel'}], 'lastSequence': 1}):
        with pytest.raises(ObservationError):
            require_effect(before, {**after, **wrong}, 'down', 2)


@pytest.mark.parametrize('body', [
    {'mode': 'stealth', 'flash_ms': 15},
    {'mode': 'flash-focus'},
    {'mode': 'flash-focus', 'flash_ms': -1},
    {'mode': 'flash-focus', 'flash_ms': True},
])
def test_flash_focus_requires_its_released_mode_and_timing(body):
    consumer.require_flash_focus_mode({'mode': 'flash-focus', 'flash_ms': 15})
    with pytest.raises(ObservationError, match='flash-focus mode and elapsed time'):
        consumer.require_flash_focus_mode(body)


def test_stealth_provider_observer_requires_observed_activation_and_restoration():
    before = {'pid': 42, 'processStartTicks': '1500', 'hwnd': '77', 'seq': 1, 'lastSequence': 0,
              'dropped': 0, 'packets': [], 'buttonClicks': 0, 'providerForegroundHwnd': None,
              'foregroundHwnd': '88', 'scrollOffset': 0, 'horizontalOffset': 0,
              'cursor': {'x': 480, 'y': 368}}
    stationary = {'seq': 1, 'kind': 'move', 'mapped': True, 'signature': 0,
                  'screenX': 480, 'screenY': 368, 'left': False, 'right': False}
    after = {**before, 'seq': 2, 'buttonClicks': 1, 'providerForegroundHwnd': '77',
             'packets': [stationary], 'lastSequence': 1}
    require_click_effect(before, after, True, foreground_restored=True)
    control_after = {**after, 'providerForegroundHwnd': None}
    require_click_effect(before, control_after, True, foreground_preserved=True)
    for wrong_control in ({'foregroundHwnd': '77'}, {'foregroundHwnd': '99'}, {'providerForegroundHwnd': '77'}, {'buttonClicks': 0}):
        with pytest.raises(ObservationError):
            require_click_effect(before, {**control_after, **wrong_control}, True, foreground_preserved=True)
    for wrong in ({'providerForegroundHwnd': None}, {'providerForegroundHwnd': '99'},
                  {'foregroundHwnd': '77'}, {'foregroundHwnd': '99'}):
        with pytest.raises(ObservationError):
            require_click_effect(before, {**after, **wrong}, True, foreground_restored=True)


@pytest.mark.parametrize(('events', 'activated', 'final', 'expected'), [
    ([(77, 170)], 173, 77, 'first-activation-after-reply'),
    ([(77, 110), (88, 131), (77, 172)], 173, 77, 'reactivated-after-restoration'),
    ([(77, 110), (88, 131)], 110, 88, 'observed-restoration'),
    ([(77, 150)], 150, 77, 'ordering-inconclusive'),
    ([(77, 110), (32, 135), (77, 172)], 173, 77, 'foreign-foreground-change'),
])
def test_foreground_order_distinguishes_late_activation_from_restoration(events, activated, final, expected):
    assert consumer.foreground_order(events, sent=100, received=150, activated=activated, sampled=450,
                                     target=77, previous=88, final=final)['classification'] == expected


def test_foreground_order_keeps_short_windows_across_tick_rollover():
    args = dict(sent=0xfffffffa, received=0, activated=15, sampled=60, target=77, previous=88, final=77)
    assert consumer.foreground_order([(77, 15)], **args)['classification'] == 'first-activation-after-reply'
    with pytest.raises(ObservationError, match='outside'):
        consumer.foreground_order([(77, 15)], **{**args, 'activated': 0xfffffff0})


@pytest.mark.parametrize(('pinned', 'restored', 'final', 'classification'), [
    (77, 77, 77, 'different-foreground-pinned'),
    (88, 77, 77, 'foreground-moved-during-bridge-reply'),
    (88, 88, 77, 'foreground-moved-after-bridge-check'),
    (88, 88, 88, 'observed-restoration'),
])
def test_bridge_sample_distinguishes_wrong_pin_from_late_foreground_change(pinned, restored, final, classification):
    fact = consumer.foreground_order([(77, 120), (88, 130)], sent=100, received=160,
                                     activated=120, sampled=400, target=77, previous=88, final=final)
    row = {'targetPid': 42, 'targetHwnd': 77, 'pinnedHwnd': pinned, 'dispatch': {'tick': 110, 'hwnd': pinned},
           'returned': {'tick': 122, 'hwnd': 77}, 'restored': {'tick': 133, 'hwnd': restored},
           'restorationConfirmed': True}
    stderr = '[FlaUIBridge] NATIVE_SELECTOR_INVOKE ' + json.dumps(row)
    assert consumer.bridge_foreground_order(stderr, fact, 42)['classification'] == classification
    with pytest.raises(ObservationError, match='observed receiver'):
        consumer.bridge_foreground_order(stderr, fact, 43)
    with pytest.raises(ObservationError, match='original MCP request'):
        consumer.bridge_foreground_order(stderr, {**fact, 'replyTick': 125}, 42)


def test_provider_click_requires_one_activation_without_pointer_input():
    before = {'pid': 42, 'processStartTicks': '1500', 'hwnd': '77', 'seq': 1, 'lastSequence': 0,
              'dropped': 0, 'packets': [], 'buttonClicks': 0, 'scrollOffset': 0, 'horizontalOffset': 0,
              'cursor': {'x': 480, 'y': 368}}
    valid = {**before, 'seq': 2, 'buttonClicks': 1}
    require_click_effect(before, valid, True)
    for invalid in ({'buttonClicks': 0}, {'buttonClicks': 2}, {'scrollOffset': 50},
                    {'cursor': {'x': 481, 'y': 368}}, {'cursor': None}):
        with pytest.raises(ObservationError):
            require_click_effect(before, {**valid, **invalid}, True)
    with pytest.raises(ObservationError):
        require_click_effect(before, valid, False)


@pytest.mark.parametrize('change', [
    {'signature': 0x4E434442}, {'signature': 1}, {'screenX': 481}, {'screenY': 367},
    {'left': True}, {'right': True}, {'mapped': False},
    {'kind': 'wheel'}, {'kind': 'horizontal-wheel'}, {'kind': 'left-down'}, {'kind': 'right-up'},
], ids=['product-signature', 'other-signature', 'horizontal-motion', 'vertical-motion',
        'left-held', 'right-held', 'unmapped', 'wheel', 'horizontal-wheel', 'press', 'release'])
def test_provider_click_rejects_active_pointer_records(change):
    before = {'pid': 42, 'processStartTicks': '1500', 'hwnd': '77', 'seq': 1, 'lastSequence': 0,
              'dropped': 0, 'packets': [], 'buttonClicks': 0, 'scrollOffset': 0, 'horizontalOffset': 0,
              'cursor': {'x': 480, 'y': 368}}
    stationary = {'seq': 1, 'kind': 'move', 'mapped': True, 'signature': 0,
                  'screenX': 480, 'screenY': 368, 'left': False, 'right': False}
    after = {**before, 'seq': 2, 'buttonClicks': 1, 'lastSequence': 1, 'packets': [{**stationary, **change}]}
    with pytest.raises(ObservationError):
        require_click_effect(before, after, True)


@pytest.mark.parametrize('change', [
    {'pid': 43}, {'processStartTicks': '1501'}, {'hwnd': '78'}, {'seq': 1},
    {'dropped': 1, 'lastSequence': 1}, {'lastSequence': 2},
], ids=['wrong-pid', 'wrong-birth', 'wrong-hwnd', 'stale-sample', 'dropped-packets', 'missing-packets'])
def test_provider_click_still_requires_fresh_contiguous_witness(change):
    before = {'pid': 42, 'processStartTicks': '1500', 'hwnd': '77', 'seq': 1, 'lastSequence': 0,
              'dropped': 0, 'packets': [], 'buttonClicks': 0, 'scrollOffset': 0, 'horizontalOffset': 0,
              'cursor': {'x': 480, 'y': 368}}
    after = {**before, 'seq': 2, 'buttonClicks': 1, **change}
    with pytest.raises(ValueError):
        require_click_effect(before, after, True)
