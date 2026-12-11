import asyncio
import ctypes
import json
import os
from pathlib import Path

import pytest

from .native_element_gesture_consumer import TOOLS, require_catalog, require_element_delivery
from .native_owned_drag_consumer import EXTERNAL_SIGNATURE, RIGHT_CTRL, require_drag, require_drift_abort
from .native_physical_click_consumer import require_delivery, require_no_delivery
from .native_window_read_pair import candidate_reference_frameworks
from .native_pointer_witness_check import check, command, delta


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows file sharing')
def test_pointer_sample_publishes_after_a_delete_sharing_reader_closes(tmp_path, monkeypatch):
    import msvcrt
    from ctypes import wintypes

    destination = tmp_path / 'command.json'
    previous = b'{"seq":6,"action":"pointer-sample"}'
    destination.write_bytes(previous)
    create = ctypes.WinDLL('kernel32', use_last_error=True).CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    generic_read, share_read, share_delete, open_existing = 0x80000000, 0x1, 0x4, 3
    handle = create(str(destination), generic_read, share_read | share_delete, None, open_existing, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    with open(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY), 'rb') as reader:
        replace = Path.replace

        def release_on_collision(source, target):
            try:
                return replace(source, target)
            except PermissionError as denied:
                assert denied.winerror == 5 and reader.read() == previous
                reader.close()
                raise

        monkeypatch.setattr(Path, 'replace', release_on_collision)
        command(tmp_path, 7, 'pointer-sample')
        assert reader.closed
    assert json.loads(destination.read_bytes()) == {'seq': 7, 'action': 'pointer-sample'}
    assert not (tmp_path / 'command.tmp').exists()


def sample(seq, cursor, dropped, numbers):
    return {'pid': 41, 'processStartTicks': '125000', 'hwnd': '98', 'seq': seq,
            'lastSequence': cursor, 'dropped': dropped, 'packets': [{'seq': n} for n in numbers]}


def test_interval_is_complete_when_only_older_events_were_dropped():
    before = sample(2, 4, 0, range(1, 5))
    assert delta(before, sample(3, 6, 4, (5, 6))) == [{'seq': 5}, {'seq': 6}]
    assert delta(before, sample(3, 4, 2, (3, 4))) == []


@pytest.mark.parametrize('changed', [{'pid': 42}, {'processStartTicks': '125001'}, {'hwnd': '99'}, {'seq': 2},
                                     {'packets': [{'seq': 5}, {'seq': 5}]}, {'dropped': 5, 'packets': [{'seq': 6}]},
                                     {'lastSequence': 1000000000000}])
def test_a_gap_or_replaced_receiver_cannot_prove_an_interval(changed):
    with pytest.raises(ValueError):
        delta(sample(2, 4, 0, range(1, 5)), {**sample(3, 6, 4, (5, 6)), **changed})


@pytest.mark.parametrize('decoy_exit', [False, True])
def test_off_worker_refusal_precedes_looking_for_the_executable(monkeypatch, decoy_exit):
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'self-hosted')
    with pytest.raises(ValueError, match='GitHub-hosted'):
        check('not-a-fixture.exe', decoy_exit=decoy_exit)


def physical_interval():
    before = {**sample(4, 0, 0, []), 'dpi': 144, 'buttonClicks': 0}
    packet = {'screenX': -2080, 'screenY': 152, 'clientX': 15, 'clientY': 30, 'mapped': True,
              'dpi': 144, 'signature': 0x4E434442, 'right': False}
    after = {**before, 'seq': 5, 'lastSequence': 2, 'buttonClicks': 1,
             'packets': [{**packet, 'seq': 1, 'kind': 'left-down', 'left': True},
                         {**packet, 'seq': 2, 'kind': 'left-up', 'left': False}]}
    return before, after


@pytest.mark.parametrize('window, accepted', [
    ((22, 288, (1360, 200, 2920, 1160)), True),
    ((22, 96, (1360, 200, 2920, 1160)), False),
    ((21, 288, (1360, 200, 2920, 1160)), False),
    ((22, 288, (1023, 200, 2920, 1160)), False),
    ((22, 288, (1360, 200, 4865, 1160)), False),
])
def test_click_window_must_fit_the_admitted_live_monitor(window, accepted):
    from .native_physical_click_consumer import Display, require_display

    secondary = Display(22, 288, (1024, 0, 4864, 2160))
    if accepted:
        require_display(Display(*window), secondary)
    else:
        with pytest.raises(ValueError, match='entirely within'):
            require_display(Display(*window), secondary)


def test_real_delivery_oracle_accepts_one_signed_pair_at_the_requested_physical_point():
    before, after = physical_interval()
    assert len(require_delivery(before, after, {'x': -2080, 'y': 152}, client=(15, 30), dpi=144)) == 2
    require_no_delivery(before, {**before, 'seq': 5})


@pytest.mark.parametrize('altered', [{'signature': 0}, {'dpi': 96}, {'screenX': 2080}, {'clientY': 31},
                                     {'kind': 'right-up'}, {'left': True}])
def test_click_oracle_does_not_credit_wrong_dispatch_even_if_the_button_activated(altered):
    before, after = physical_interval()
    after['packets'][1].update(altered)
    with pytest.raises(ValueError):
        require_delivery(before, after, {'x': -2080, 'y': 152}, client=(15, 30), dpi=144)


def test_refusal_oracle_detects_even_a_lone_release_at_the_wrong_receiver():
    before, after = physical_interval()
    after.update(lastSequence=1, buttonClicks=0, packets=[{**after['packets'][1], 'seq': 1}])
    with pytest.raises(ValueError, match='unexpected button input'):
        require_no_delivery(before, after)


@pytest.mark.parametrize('loss', [None, 'cursor', 'foregroundHwnd', 'focus'])
def test_hover_parking_waits_for_wpf_to_observe_departure_but_not_for_lost_authority(loss):
    from .native_owned_hover_consumer import FOCUS, wait_for_hover_origin

    origin = {'x': 570, 'y': 341}
    first = {'seq': 6, 'cursor': origin, 'foregroundHwnd': '98', 'focus': FOCUS, 'mouseOverTarget': True}
    second = {**first, 'seq': 7, 'mouseOverTarget': False}
    if loss is not None:
        first[loss] = None
    readings = iter((first, second))
    unsettled = []

    async def read():
        return next(readings)

    def parked():
        return asyncio.run(wait_for_hover_origin(read, origin=origin, hwnd='98', unsettled=unsettled.append))

    if loss is None:
        assert parked() == second
        assert unsettled == [first]
    else:
        with pytest.raises(ValueError, match='parked cursor or original hover focus changed'):
            parked()
        assert next(readings) == second


@pytest.mark.parametrize('changed', [None, 'focus', 'transient-focus', 'unsigned', 'wrong-pixel', 'button',
                                     'no-movement', 'stale-hover'])
def test_hover_requires_observed_motion_without_focus_or_click(changed):
    from .native_owned_hover_consumer import require_hover

    before, after = physical_interval()
    point = {'x': -2080, 'y': 152}
    before.update(cursor={'x': 0, 'y': 0}, focus='Input', focusChanges=2, foregroundHwnd='98', mouseOverTarget=False)
    move = {**after['packets'][0], 'kind': 'move', 'left': False}
    after.update(cursor=point, focus='Input', focusChanges=2, foregroundHwnd='98', mouseOverTarget=True,
                 lastSequence=1, packets=[move], buttonClicks=0)
    if changed == 'focus':
        after['focus'] = 'PointerTarget'
    elif changed == 'transient-focus':
        after['focusChanges'] += 2
    elif changed == 'unsigned':
        move['signature'] = 0
    elif changed == 'wrong-pixel':
        move['clientX'] += 1
    elif changed == 'button':
        move.update(kind='left-down', left=True)
    elif changed == 'no-movement':
        before['cursor'] = point
    elif changed == 'stale-hover':
        before['mouseOverTarget'] = True
    if changed is None:
        require_hover(before, after, point, client=(15, 30), dpi=144)
    else:
        with pytest.raises(ValueError):
            require_hover(before, after, point, client=(15, 30), dpi=144)


def hover_interval(*, signature=0, origin=(570, 341), endpoint=(480, 341), packets=None):
    before = {**sample(2, 0, 0, []), 'dpi': 96, 'cursor': {'x': origin[0], 'y': origin[1]},
              'focus': 'PointerHoverFocus', 'focusChanges': 3, 'foregroundHwnd': '98',
              'mouseOverTarget': False, 'buttonClicks': 0,
              'buttonPoint': {'x': endpoint[0], 'y': endpoint[1]}, 'clientOrigin': {'x': 228, 'y': 251}}
    move = {'kind': 'move', 'mapped': True, 'dpi': 96, 'left': False, 'right': False, 'control': False,
            'clientX': endpoint[0] - 228, 'clientY': endpoint[1] - 251,
            'screenX': endpoint[0], 'screenY': endpoint[1], 'signature': signature}
    rows = [{**move, **row, 'seq': index} for index, row in enumerate(packets or [move], 1)]
    after = {**before, 'seq': 3, 'lastSequence': len(rows), 'packets': rows,
             'cursor': {'x': endpoint[0], 'y': endpoint[1]}, 'mouseOverTarget': True}
    return before, after


def test_released_hover_observes_the_endpoint_that_the_strict_signed_rule_rejects():
    from .native_owned_hover_consumer import require_hover, require_released_hover

    before, after = hover_interval()
    point, client = {'x': 480, 'y': 341}, (252, 90)
    row = require_released_hover(before, after, point, client=client, dpi=96)
    assert (row['screenX'], row['screenY'], row['signature']) == (480, 341, 0)
    with pytest.raises(ValueError, match='exactly one signed move'):
        require_hover(before, after, point, client=client, dpi=96)


def test_released_hover_still_accepts_the_frozen_signed_marker_at_the_endpoint():
    from .native_owned_hover_consumer import require_hover, require_released_hover

    before, after = hover_interval(signature=0x4E434442)
    point, client = {'x': 480, 'y': 341}, (252, 90)
    assert require_released_hover(before, after, point, client=client, dpi=96)['signature'] == 0x4E434442
    require_hover(before, after, point, client=client, dpi=96)


def test_released_hover_allows_a_delayed_origin_packet_before_the_endpoint():
    from .native_owned_hover_consumer import require_released_hover

    origin = {'screenX': 570, 'screenY': 341, 'clientX': 342, 'clientY': 90}
    endpoint = {'screenX': 480, 'screenY': 341, 'clientX': 252, 'clientY': 90}
    before, after = hover_interval(packets=[origin, endpoint])
    row = require_released_hover(before, after, {'x': 480, 'y': 341}, client=(252, 90), dpi=96)
    assert (row['screenX'], row['screenY']) == (480, 341)
    returned = hover_interval(packets=[endpoint, origin])
    with pytest.raises(ValueError, match='drifted away'):
        require_released_hover(*returned, {'x': 480, 'y': 341}, client=(252, 90), dpi=96)
    alone = hover_interval(packets=[origin])
    with pytest.raises(ValueError, match='never observed the endpoint'):
        require_released_hover(*alone, {'x': 480, 'y': 341}, client=(252, 90), dpi=96)


@pytest.mark.parametrize('changed', ['foreign-marker', 'wrong-coordinate', 'button', 'repeated-signed',
                                     'signed-wrong-endpoint', 'no-movement', 'stale-hover', 'wrong-client', 'wrong-dpi'])
def test_released_hover_refuses_every_unproved_or_foreign_reference_move(changed):
    from .native_owned_hover_consumer import require_released_hover

    before, after = hover_interval()
    point, client = {'x': 480, 'y': 341}, (252, 90)
    packet = after['packets'][0]
    if changed == 'foreign-marker':
        packet['signature'] = 0x4E434458
    elif changed == 'wrong-coordinate':
        packet.update(screenX=481, clientX=253)
    elif changed == 'button':
        packet.update(kind='left-down', left=True)
    elif changed == 'repeated-signed':
        packet['signature'] = 0x4E434442
        after['packets'] = [packet, {**packet, 'seq': 2}]
        after['lastSequence'] = 2
    elif changed == 'signed-wrong-endpoint':
        packet.update(signature=0x4E434442, screenX=570, clientX=342)
        after['packets'] = [packet, {**packet, 'seq': 2, 'signature': 0, 'screenX': 480, 'clientX': 252}]
        after['lastSequence'] = 2
    elif changed == 'no-movement':
        before['cursor'] = dict(point)
    elif changed == 'stale-hover':
        before['mouseOverTarget'] = True
    elif changed == 'wrong-client':
        packet['clientY'] += 1
    else:
        packet['dpi'] = 144
    with pytest.raises(ValueError):
        require_released_hover(before, after, point, client=client, dpi=96)


def test_native_hover_never_accepts_the_released_unsigned_endpoint():
    from .native_owned_hover_consumer import require_hover

    before, after = hover_interval()
    with pytest.raises(ValueError, match='exactly one signed move'):
        require_hover(before, after, {'x': 480, 'y': 341}, client=(252, 90), dpi=96)


def test_hover_selector_schedules_only_the_installed_primary_wpf_cell():
    select = candidate_reference_frameworks
    assert select('NCD-031', ('ui_hover',), ('primary',), ('wpf',), 'owned-hover', None) == ()
    with pytest.raises(ValueError):
        select('NCD-031', ('ui_hover',), ('fallback',), ('wpf',), 'owned-hover', None)
    with pytest.raises(ValueError):
        select('NCD-031', ('ui_hover',), ('primary',), ('wpf',), 'owned-hover', ('wpf',))


def gesture_interval(right):
    before = {**sample(4, 0, 0, []), 'dpi': 144, 'buttonClicks': 0, 'doubleClicks': 0, 'menuOpens': 0,
              'menuOpen': False, 'menuOwnsButton': False}
    packet = {'screenX': -2080, 'screenY': 152, 'clientX': 15, 'clientY': 30, 'mapped': True,
              'dpi': 144, 'signature': 0x4E434442}
    kinds = ('right-down', 'right-up') if right else ('left-down', 'left-up', 'left-double', 'left-up')
    after = {**before, 'seq': 5, 'lastSequence': len(kinds), 'menuOpens': int(right), 'menuOpen': right,
             'menuOwnsButton': right, 'doubleClicks': int(not right),
             'packets': [{**packet, 'seq': n, 'kind': kind, 'left': not right and n % 2 == 1,
                          'right': right and n % 2 == 1} for n, kind in enumerate(kinds, 1)]}
    return before, after


@pytest.mark.parametrize('right', [False, True])
def test_gesture_oracle_requires_signed_packets_and_the_original_controls_actual_effect(right):
    before, after = gesture_interval(right)
    point = {'x': -2080, 'y': 152}
    assert len(require_element_delivery(before, after, point, client=(15, 30), dpi=144, right=right)) == (2 if right else 4)
    changed = {'menuOwnsButton': False} if right else {'doubleClicks': 0, 'buttonClicks': 2}
    with pytest.raises(ValueError):
        require_element_delivery(before, {**after, **changed}, point, client=(15, 30), dpi=144, right=right)
    after['packets'][-1]['signature'] = 0
    with pytest.raises(ValueError, match='wrong physical point'):
        require_element_delivery(before, after, point, client=(15, 30), dpi=144, right=right)


def test_double_oracle_rejects_two_presses_without_both_releases():
    before, after = gesture_interval(False)
    after.update(lastSequence=3, packets=after['packets'][:3])
    with pytest.raises(ValueError, match='wrong double packet order'):
        require_element_delivery(before, after, {'x': -2080, 'y': 152}, client=(15, 30), dpi=144, right=False)


def test_gesture_catalog_oracle_rejects_coordinate_shaped_input():
    from .installed_python_reference import REFERENCE
    import json

    tools = json.loads((REFERENCE / 'catalog.json').read_bytes())['catalog']['tools']
    require_catalog(tools)
    tools[TOOLS[1]]['inputSchema']['properties']['x'] = {'type': 'integer'}
    with pytest.raises(ValueError, match='frozen public schema changed'):
        require_catalog(tools)


def test_gesture_diagnostic_does_not_schedule_the_coordinate_or_reference_runs():
    select = candidate_reference_frameworks
    assert select('NCD-031', TOOLS, ('primary',), ('wpf',), 'element-gestures', None) == ()
    with pytest.raises(ValueError):
        select('NCD-031', ('ui_click_at',), ('primary',), ('wpf',), 'element-gestures', None)
    with pytest.raises(ValueError):
        select('NCD-031', TOOLS, ('primary',), ('wpf',), 'element-gestures', ('wpf',))


def drag_interval(*, cancelled=False):
    start, end = {'x': 210, 'y': 20}, {'x': 250, 'y': 20}
    before = {**sample(8, 0, 0, []), 'dpi': 96, 'drag': {'start': start, 'end': end, 'drops': 0, 'effect': None,
              'targetContent': 'Empty', 'captured': False, 'threshold': False, 'keyCount': 0, 'keyPackets': []}}
    points = [start, {'x': 230, 'y': 20}] + ([] if cancelled else [end])
    packets = [{'seq': n, 'kind': kind, 'left': kind != 'left-up', 'right': False, 'control': True,
                'signature': 0x4E434442, 'dpi': 96, 'mapped': True, 'screenX': point['x'], 'screenY': point['y'],
                'clientX': point['x'] - 200, 'clientY': 10}
               for n, (kind, point) in enumerate([('left-down', start), *[('move', point) for point in points[1:]],
                                                  ('left-up', points[-1])], 1)]
    after = {**before, 'seq': 9, 'lastSequence': len(packets), 'packets': packets, 'drag': {
        **before['drag'], 'drops': int(not cancelled), 'effect': None if cancelled else 'copy',
        'targetContent': 'Empty' if cancelled else 'Token 1', 'keyCount': 2,
        'keyPackets': [{'seq': i, 'key': 17, 'down': i == 1, 'signature': 0x4E434442} for i in (1, 2)],
    }}
    return before, after, None if cancelled else points


def local_drag_point(point):
    return (point['x'] - 200, point['y'] - 10), 96


@pytest.mark.parametrize('changed', ['wrong-middle', 'unsigned-move', 'drop-not-observed', 'unreleased-modifier', 'wrong-window'])
def test_drag_oracle_rejects_incomplete_actual_delivery(changed):
    before, after, route = drag_interval()
    require_drag(before, after, control=True, route=route, local=local_drag_point)
    if changed == 'wrong-middle':
        after['packets'][1].update(screenX=232, clientX=32)
    elif changed == 'unsigned-move':
        after['packets'][1]['signature'] = 0
    elif changed == 'drop-not-observed':
        after['drag'].update(drops=0, effect=None, targetContent='Empty')
    elif changed == 'unreleased-modifier':
        after['drag']['keyPackets'].pop()
    else:
        after['hwnd'] = '99'
    with pytest.raises(ValueError):
        require_drag(before, after, control=True, route=route, local=local_drag_point)


@pytest.mark.parametrize('changed', ['valid', 'missing-endpoint', 'off-path', 'backwards', 'unsigned-up', 'no-drop'])
def test_released_drag_observes_ordered_motion_without_claiming_signed_waypoints(changed):
    before, after, route = drag_interval()
    down, first, end, up = after['packets']
    route.insert(2, {'x': 240, 'y': 20})
    first['signature'] = 0
    repeated = {**first, 'signature': 0x4E434442}
    end['signature'] = 0
    held = [first, repeated, end]
    if changed == 'missing-endpoint':
        held.pop()
    elif changed == 'off-path':
        held[0].update(screenX=231, clientX=31)
    elif changed == 'backwards':
        held = [end, first, end.copy()]
    elif changed == 'unsigned-up':
        up['signature'] = 0
    elif changed == 'no-drop':
        after['drag'] = {**after['drag'], 'drops': 0}
    after['packets'] = [{**row, 'seq': index} for index, row in enumerate([down, *held, up], 1)]
    after['lastSequence'] = len(after['packets'])
    if changed == 'valid':
        require_drag(before, after, control=True, route=route, local=local_drag_point, reference=True)
        with pytest.raises(ValueError, match='wrong drag attribution'):
            require_drag(before, after, control=True, route=route, local=local_drag_point)
    else:
        with pytest.raises(ValueError):
            require_drag(before, after, control=True, route=route, local=local_drag_point, reference=True)


def test_cancelled_drag_oracle_rejects_any_later_signed_motion():
    before, after, route = drag_interval(cancelled=True)
    require_drag(before, after, control=True, route=route, local=local_drag_point)
    after['lastSequence'] += 1
    after['packets'].append({**after['packets'][-1], 'kind': 'move', 'seq': after['lastSequence']})
    with pytest.raises(ValueError):
        require_drag(before, after, control=True, route=route, local=local_drag_point)


def drift_interval(*, completed=False):
    before, after, _ = drag_interval(cancelled=not completed)
    keys = after['drag']['keyPackets']
    keys[-1]['seq'] = 3
    keys.insert(1, {'seq': 2, 'key': RIGHT_CTRL, 'signature': EXTERNAL_SIGNATURE, 'down': True})
    after['drag']['keyCount'] = 3
    if not completed:
        press, _, release = after['packets']
        after.update(lastSequence=2, packets=[press, {**press, 'seq': 2, 'kind': release['kind'], 'left': False}])
    return before, after


def test_drift_oracle_rejects_the_old_completed_drop():
    before, after = drift_interval(completed=True)
    with pytest.raises(ValueError, match='changed the drop target'):
        require_drift_abort(before, after, local=local_drag_point)


@pytest.mark.parametrize('loss', ['none', 'owned-release', 'foreign-release', 'late-motion'])
def test_drift_oracle_requires_only_the_owed_releases_without_motion(loss):
    before, after = drift_interval()
    keys = after['drag']['keyPackets']
    if loss == 'none':
        require_drift_abort(before, after, local=local_drag_point)
        return
    if loss == 'owned-release':
        keys.pop()
    elif loss == 'foreign-release':
        keys[-1]['key'] = RIGHT_CTRL
    else:
        after['packets'].append({**after['packets'][-1], 'seq': 3, 'kind': 'move'})
        after['lastSequence'] = 3
    with pytest.raises(ValueError):
        require_drift_abort(before, after, local=local_drag_point)


@pytest.mark.parametrize('scope', ['owned-drag', 'drag-modifier-drift'])
def test_owned_drag_scope_requires_only_the_installed_primary_wpf_cell(scope):
    select = candidate_reference_frameworks
    assert select('NCD-031', ('ui_drag',), ('primary',), ('wpf',), scope, None) == ()
    with pytest.raises(ValueError):
        select('NCD-031', ('ui_drag',), ('primary', 'fallback'), ('wpf',), scope, None)
    with pytest.raises(ValueError):
        select('NCD-031', ('ui_drag',), ('primary',), ('wpf',), scope, ('wpf',))
