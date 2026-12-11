"""Compare one installed provider action with the owned WPF receiver."""

import asyncio
import json
import os
from functools import partial
from math import isclose, isfinite
from time import get_clock_info, monotonic_ns

from .native_physical_click_consumer import (
    SIGNATURE, DesktopWitness, decoy_identity, foreground_observer, ready_flash_decoy, require_no_delivery,
)
from .native_pointer_witness_check import command, delta
from .native_window_discovery_consumer import (
    DecoyOracle, Oracle, Recorder, call, require, require_fresh_pair, wait_for_phase, witness_log,
)
from .native_window_read_pair import run

TOOL = 'ui_scroll'
CONTROL = 'PointerScroll'
FOREGROUND_ORDER = 'click-foreground-order'
FOREGROUND_CONTROL = 'click-foreground-control'
AXES = {
    'up': ('scrollOffset', 'scrollExtent', 'scrollViewport', -1),
    'down': ('scrollOffset', 'scrollExtent', 'scrollViewport', 1),
    'left': ('horizontalOffset', 'horizontalExtent', 'horizontalViewport', -1),
    'right': ('horizontalOffset', 'horizontalExtent', 'horizontalViewport', 1),
}


def expected_scroll(before, direction, amount):
    key, extent, page, sign = AXES[direction]
    return {name: max(0, min(before[extent], before[key] + sign * before[page] * amount))
            if name == key else before[name] for name in ('scrollOffset', 'horizontalOffset')}


def match_offsets(sample, expected):
    return all(isclose(sample[key], value, rel_tol=0, abs_tol=.5) for key, value in expected.items())


def require_effect(before, after, direction=None, amount=0):
    expected = expected_scroll(before, direction, amount) if direction else {
        k: before[k] for k in ('scrollOffset', 'horizontalOffset')
    }
    require(match_offsets(after, expected), f'wrong page displacement: {expected}')
    require(not any(row['kind'] != 'move' for row in delta(before, after)) and
            after['buttonClicks'] == before['buttonClicks'], 'unexpected input or click reached the fixture')
    require(all(before[key] == after[key] for key in ('scrollExtent', 'scrollViewport', 'horizontalExtent', 'horizontalViewport')),
            'the scroll provider changed dimensions while the receiver was being observed')


def require_stationary_pointer(before, after):
    rows = delta(before, after)
    cursor = before.get('cursor')
    require(isinstance(cursor, dict) and all(type(cursor.get(axis)) is int for axis in ('x', 'y')) and
            cursor == after.get('cursor'), 'provider click changed the observed cursor or its position is unknown')
    require(all(row['kind'] == 'move' and row['mapped'] is True and row['signature'] == 0 and
                (row['screenX'], row['screenY']) == (cursor['x'], cursor['y']) and
                row['left'] is False and row['right'] is False for row in rows),
            'provider click generated input or a non-stationary pointer record')
    return rows


def require_click_effect(before, after, applied, *, foreground_restored=False, foreground_preserved=False):
    require(after['buttonClicks'] == before['buttonClicks'] + int(applied), 'unexpected button activation count')
    rows = require_stationary_pointer(before, after)
    if foreground_restored:
        require(before['foregroundHwnd'] != before['hwnd'] and after['providerForegroundHwnd'] == after['hwnd'] and
                after['foregroundHwnd'] == before['foregroundHwnd'], 'provider did not change and restore foreground')
    if foreground_preserved:
        require(before['foregroundHwnd'] != before['hwnd'] and after['providerForegroundHwnd'] is None and
                after['foregroundHwnd'] == before['foregroundHwnd'], 'control provider did not preserve the original foreground')
    require(match_offsets(after, {k: before[k] for k in ('scrollOffset', 'horizontalOffset')}), 'click changed the viewport')
    return rows


def require_signed_packets(before, after, packets, desktop, hwnd, point):
    client, dpi = desktop.local(hwnd, point)
    require([p['kind'] for p in packets] == ['left-down', 'left-up'], 'wrong button packet count')
    for row, down in zip(packets, (True, False), strict=True):
        require(row['mapped'] and (row['screenX'], row['screenY']) == (point['x'], point['y']) and
                (row['clientX'], row['clientY']) == client and row['dpi'] == dpi == before['dpi'] == after['dpi'] and
                row['signature'] == SIGNATURE and row['left'] is down and not row['right'], 'wrong signed delivery')
    return {'x': packets[0]['clientX'], 'y': packets[0]['clientY']}


def require_button_delivery(before, after, packets, desktop, hwnd, pid):
    bounds = before.get('buttonBounds')
    require(bounds is not None and bounds == after.get('buttonBounds'), 'receiver bounds were missing or changed')
    require(packets and all(type(packets[0].get(axis)) is int for axis in ('screenX', 'screenY')),
            'missing signed receiver point')
    x, y = packets[0]['screenX'], packets[0]['screenY']
    require(bounds['left'] < x < bounds['right'] and bounds['top'] < y < bounds['bottom'],
            'signed point is outside the independent receiver interior')
    point = {'x': x, 'y': y}
    require(desktop.hit(point) == (hwnd, pid), 'signed point has the wrong native recipient')
    client = require_signed_packets(before, after, packets, desktop, hwnd, point)
    return point, {'x': x - bounds['left'], 'y': y - bounds['top']}, client


def require_window_name_observation(reply, main, pid):
    name, automation_id = main['title'], main['automationId']
    require(not reply.error and name and automation_id and name != automation_id and
            reply.body.get('found') is False and reply.body.get('processId') == pid and
            reply.body.get('topLevelWindowCount') == 1 and reply.body.get('searchRootName') == name and
            reply.body.get('searchRootAutomationId') == automation_id,
            'the selected root Name was not observed as a distinct, descendant-free alias')


def foreground_order(events, *, sent, received, activated, sampled, target, previous, final):
    def offset(tick):
        return (tick - sent) & 0xffffffff

    require(all(type(tick) is int and 0 <= tick <= 0xffffffff for tick in (sent, received, activated, sampled)),
            'foreground witness did not share the Windows tick clock')
    end, reply, action = offset(sampled), offset(received), offset(activated)
    require(0 <= reply <= end < 10_000 and 0 <= action <= end,
            'activation or reply is outside the single request witness window')
    transitions = [(hwnd, offset(tick)) for hwnd, tick in events if offset(tick) <= end]
    arrivals = [index for index, (hwnd, _) in enumerate(transitions) if hwnd == target]
    if any(hwnd not in (previous, target) for hwnd, _ in transitions):
        outcome = 'foreign-foreground-change'
    elif len(arrivals) > 1 and any(hwnd == previous for hwnd, _ in transitions[arrivals[0] + 1:arrivals[-1]]):
        outcome = 'reactivated-after-restoration'
    elif arrivals and transitions[arrivals[0]][1] > reply and action > reply:
        outcome = 'first-activation-after-reply'
    elif arrivals and final == previous:
        outcome = 'observed-restoration'
    else:
        outcome = 'ordering-inconclusive'
    return {'classification': outcome, 'sendTick': sent, 'replyTick': received, 'activationTick': activated,
            'lastSampleTick': sampled, 'events': events, 'target': target, 'previous': previous, 'final': final}


def require_flash_focus_mode(body):
    duration = body.get('flash_ms')
    require(body.get('mode') == 'flash-focus' and type(duration) is int and duration >= 0,
            'flash click did not report flash-focus mode and elapsed time')


def bridge_foreground_order(stderr, observation, pid):
    marker = "NATIVE_SELECTOR_INVOKE "
    rows = [json.loads(line.split(marker, 1)[1]) for line in stderr.splitlines() if marker in line]
    require(len(rows) == 1, "expected one bridge record for the admitted provider action")
    row, = rows
    require(row["targetPid"] == pid and row["targetHwnd"] == observation["target"]
            and type(row["pinnedHwnd"]) is int and row["pinnedHwnd"] > 0
            and type(row["restorationConfirmed"]) is bool, "bridge record does not identify the observed receiver")
    phases = [row[name] for name in ("dispatch", "returned", "restored")]
    require(all(type(phase["tick"]) is int and 0 <= phase["tick"] <= 0xffffffff
                and type(phase["hwnd"]) is int and phase["hwnd"] >= 0 for phase in phases),
            "bridge record did not use the Windows tick clock and HWNDs")
    sent = observation["sendTick"]
    dispatch, returned, restored = ((phase["tick"] - sent) & 0xffffffff for phase in phases)
    reply = (observation["replyTick"] - sent) & 0xffffffff
    require(dispatch <= returned <= restored <= reply,
            "bridge record is outside the original MCP request")
    previous = observation["previous"]
    outcome = observation["classification"]
    if row["pinnedHwnd"] != previous:
        outcome = "different-foreground-pinned"
    elif row["restorationConfirmed"] and row["restored"]["hwnd"] != previous:
        outcome = "foreground-moved-during-bridge-reply"
    elif row["restored"]["hwnd"] == previous and observation["final"] != previous:
        outcome = "foreground-moved-after-bridge-check"
    return {"classification": outcome, "caller": observation, "bridge": row}


async def owned_click_journey(wire, fixture, directory, decoy_dir, framework, side, *, remaining_only=False,
                              window_name_only=False, foreground_order_only=False, foreground_control_only=False):
    require(framework == 'wpf' and side == 'candidate', 'wrong installed selector click cell')
    recorder = Recorder(framework, side, 'primary')
    decoy = DecoyOracle(decoy_dir)
    records, calls = [], []
    tool, receiver, scope = 'ui_click', 'PointerNonInvoke', 'PointerClickScope'
    foreground_probe = foreground_order_only or foreground_control_only
    with DesktopWitness() as desktop:
        for stealth in ((True,) if foreground_probe else (False,) if remaining_only or window_name_only else (True, False)):
            root = directory / 'flash' if stealth and not foreground_probe else directory
            root.mkdir(exist_ok=True)
            env = {'NATIVE_DISCOVERY_POINTER': '1', 'NATIVE_DISCOVERY_SELECTOR_CLICK': '1',
                   'NATIVE_DISCOVERY_ORACLE_DIR': str(root)}
            if stealth:
                env['NATIVE_DISCOVERY_PHYSICAL_CLICK_BACKGROUND'] = '1'
            if foreground_order_only:
                env['NCD031_FOREGROUND_ORDER'] = '1'
            if foreground_control_only:
                env['NCD031_DISABLE_PROVIDER_SELF_ACTIVATION'] = '1'
            baseline = await ready_flash_decoy(decoy, desktop) if stealth else None
            if baseline is not None:
                witness_log(decoy_dir, 'flash/before-launch', baseline, next_request=wire.next_id)
            started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                                 'env': env, 'pre_build': False, 'stop_at_entry': False, 'stealth_mode': stealth})
            require(not started.error and started.body.get('success') is True, 'could not start the owned click fixture')
            bound = await wait_for_phase(Oracle(root), 'main', required=('main',), next_request=wire.next_id)
            hwnd, pid = int(bound['windows']['main']['hwnd']), bound['pid']
            sequence = 0

            async def sample(label, action='pointer-sample'):
                nonlocal sequence
                sequence += 1
                command(root, sequence, action)
                async with asyncio.timeout(5):
                    while True:
                        try:
                            reading = json.loads((root / 'pointer.json').read_bytes())
                            if reading.get('seq') == sequence:
                                break
                        except (FileNotFoundError, PermissionError):
                            pass
                        await asyncio.sleep(.05)
                require((reading['pid'], reading['processStartTicks'], int(reading['hwnd'])) ==
                        (pid, bound['started'], hwnd), 'wrong click receiver lifetime')
                witness_log(directory, label, reading, next_request=wire.next_id)
                return reading

            async def foreign(label):
                _, row = await decoy.bracket()
                witness_log(decoy_dir, label, row, next_request=wire.next_id)
                require((row['pid'], row['processStartTicks'], row['handle']) ==
                        (row['pointer']['pid'], row['pointer']['processStartTicks'], row['pointer']['hwnd']) and
                        desktop.owner(int(row['handle'])) == row['pid'] != pid, 'wrong foreign click receiver')
                return row

            if not stealth:
                brought = await call(wire, 'ui_bring_to_front', {})
                require(not brought.error and brought.body.get('activated') is True, 'normal target did not acquire foreground')

            async def click(label, selector, *, route=None, counter='nonInvokeClicks', covered=False):
                before = await sample(label + '/before')
                other = await foreign(label + '/before')
                point_key = 'nonInvokePoint' if counter == 'nonInvokeClicks' else 'buttonPoint'
                point = before['childParentPoint'] if label == 'independent-child' else before[point_key]
                cover = int(other['handle'])
                foreground = desktop.foreground()
                require(not desktop.left_down(), 'left button held before click')
                if label == 'independent-child':
                    require(before['independentChildInterceptsParent'] is True, 'parent center did not hit the non-focusable child')
                if baseline is not None:
                    require(foreground == cover and other['activationAllowed'] is True and
                            decoy_identity(other) == decoy_identity(baseline),
                            'the original pre-launch foreground did not grant flash setup')
                if covered:
                    require(desktop.hit(point) == (cover, other['pid']), 'target point is not actually covered')
                elif route != 'invoke':
                    require(desktop.hit(point) == (hwnd, pid), 'fixture point has the wrong recipient')
                probe = foreground_order_only and label == 'stealth-provider'
                fact = None
                if probe:
                    require(get_clock_info('monotonic').implementation == 'GetTickCount64()',
                            'qualification requires the configured Windows Python clock')

                    def tick():
                        return (monotonic_ns() // 1_000_000) & 0xffffffff

                    with foreground_observer() as events:
                        sent = tick()
                        reply = await call(wire, tool, selector)
                        received = tick()
                        after = await sample(label + '/after')
                        if not reply.error:
                            async with asyncio.timeout(3):
                                while after[counter] == before[counter]:
                                    after = await sample(label + '/after')
                            await asyncio.sleep(.3)
                            after = await sample(label + '/settled')
                        sampled = tick()
                    if not reply.error:
                        fact = foreground_order(
                            events, sent=sent, received=received,
                            activated=after['providerActivationTick'], sampled=sampled,
                            target=hwnd, previous=foreground, final=int(after['foregroundHwnd']),
                        )
                        witness_log(directory, 'foreground-order', fact, next_request=wire.next_id)
                else:
                    reply = await call(wire, tool, selector)
                    after = await sample(label + '/after')
                calls.append(reply)
                if label == 'selected-window-name' and reply.error:
                    route = None
                if route:
                    if reply.error:
                        await foreign(label + '/after')
                    require(not reply.error, f'{label}: {reply.error}')
                    async with asyncio.timeout(3):
                        while after[counter] == before[counter]:
                            after = await sample(label + '/pending')
                    if window_name_only:
                        after = await sample(label + '/settled')
                else:
                    require(reply.error and 'do not automatically retry' not in reply.error.lower(), f'{label}: not a pre-dispatch refusal')
                    if label == 'ambiguous':
                        require('ambiguous' in reply.error.lower(), 'duplicate selector did not report ambiguity')
                    after = await sample(label + '/settled')
                other_after = await foreign(label + '/after')
                require_no_delivery(other['pointer'], other_after['pointer'])
                if window_name_only:
                    require_fresh_pair((other['sampledSeq'], other), (other_after['sampledSeq'], other_after), bound)
                    require(all(row['signature'] == 0 for row in delta(other['pointer'], other_after['pointer'])),
                            'signed input reached the decoy')
                    if label == 'foreign-window-name':
                        require(selector['root_id'] == other['title'], 'the negative root is not the live decoy Name')
                require(other_after['sampledSeq'] == other['sampledSeq'] + 1 and
                        all(other['events'][name] == other_after['events'][name] for name in ('key', 'mouse', 'invoke')),
                        'the foreign recipient observed an action')
                for key in ('buttonClicks', 'nonInvokeClicks', 'independentChildClicks'):
                    require(after[key] == before[key] + int(route is not None and key == counter), f'{label}: wrong activation count')
                receiver_evidence = {}
                if route == 'invoke':
                    expected = {'clicked': True, 'automationId': 'PointerTarget', 'method': 'InvokePattern'}
                    if stealth:
                        expected['mode'] = 'stealth'
                    require(reply.body == expected, 'InvokePattern returned an unexpected route')
                    rows = require_click_effect(before, after, True, foreground_restored=stealth and not foreground_probe,
                                                foreground_preserved=foreground_control_only)
                    if fact is not None:
                        require(int(after['providerForegroundHwnd']) == hwnd, 'the original provider never activated its own HWND')
                        receiver_evidence['foregroundOrder'] = fact
                    require_stationary_pointer(other['pointer'], other_after['pointer'])
                elif route:
                    rows = delta(before, after)
                    if route == 'element_search':
                        require(reply.body == {'clicked': True, 'method': route}, 'compound click returned the wrong route')
                    else:
                        require(reply.body.get('clicked') is True and reply.body.get('automationId') == receiver and
                                reply.body.get('method') == route, 'exact physical click returned the wrong route')
                        if stealth:
                            require_flash_focus_mode(reply.body)
                        point = {key: reply.body.get(key) for key in ('x', 'y')}
                        require(all(type(value) is int for value in point.values()), 'no signed physical point in exact click reply')
                    packets = [row for row in rows if row['kind'] != 'move']
                    if route == 'element_search' and counter == 'buttonClicks':
                        point, receiver_offset, client = require_button_delivery(before, after, packets, desktop, hwnd, pid)
                        receiver_evidence = {'receiverBounds': before['buttonBounds'], 'receiverOffset': receiver_offset,
                                             'clientOffset': client}
                    else:
                        require_signed_packets(before, after, packets, desktop, hwnd, point)
                else:
                    rows = delta(before, after)
                    require(not rows, f'{label}: refusal generated pointer input')
                if window_name_only:
                    require(before['cursor'] is not None and after['cursor'] == (point if route else before['cursor']) and
                            match_offsets(after, {key: before[key] for key in ('scrollOffset', 'horizontalOffset')}) and
                            all(row['mapped'] and row['signature'] == 0 and not row['left'] and not row['right'] and
                                (row['screenX'], row['screenY']) == (point['x'], point['y'])
                                for row in rows if row['kind'] == 'move'), f'{label}: unexpected cursor input')
                    receiver_evidence.update(refusal=reply.error, rootName=selector['root_id'])
                expected_front = int(after['foregroundHwnd']) if probe else (
                    foreground if stealth or route in (None, 'invoke') else hwnd)
                require(desktop.foreground() == int(after['foregroundHwnd']) == expected_front and not desktop.left_down(),
                        f'{label}: wrong final foreground or button state')
                records.append({'case': label, 'route': route, 'point': point, 'dpi': after['dpi'],
                                'receiverOrigin': desktop.location(hwnd), 'foregroundBefore': foreground,
                                'foregroundAfter': expected_front, 'packets': rows, **receiver_evidence})

            if window_name_only:
                main = bound['windows']['main']
                alias = await call(wire, 'ui_find_element', {'automation_id': main['title']})
                require_window_name_observation(alias, main, pid)
                calls.append(alias)
                other = await foreign('window-names')
                require(other['title'] and other['title'] not in (main['title'], main['automationId']) and
                        other['title'] != other['automationId'], 'the decoy has no distinct foreign Name')
                selector = {'automation_id': receiver, 'name': 'Pointer receiver', 'control_type': 'Edit'}
                await click('foreign-window-name', {**selector, 'root_id': other['title']})
                await click('selected-window-name', {**selector, 'root_id': main['title']}, route='element_search')
                continue

            if stealth:
                await click('flash', {'automation_id': receiver}, route='flash-focus')
                await click('stealth-provider', {'automation_id': 'PointerTarget'}, route='invoke', counter='buttonClicks')
                if not foreground_probe:
                    stopped = await call(wire, 'stop_debug', {})
                    require(not stopped.error, 'could not retire flash click fixture')
                continue

            if not remaining_only:
                await click('provider', {'automation_id': 'PointerTarget'}, route='invoke', counter='buttonClicks')
                await click('exact', {'automation_id': receiver}, route='MouseClick')
            await click('ordinary-with-secondary', {'automation_id': 'PointerTarget', 'name': 'Pointer target'},
                        route='element_search', counter='buttonClicks')
            by_name = {'automation_id': receiver, 'name': 'Pointer receiver', 'control_type': 'Edit', 'root_id': scope}
            await click('scoped-compound', by_name, route='element_search')
            previous_point = records[-1]['point']
            changed = await sample('rename', 'rename-pointer-receiver')
            require(changed['nonInvokeName'] == 'Renamed pointer receiver' and changed['nonInvokePoint'] != previous_point,
                    'fixture did not rename and move the original receiver')
            await click('stale-name', by_name)
            await click('new-name', {**by_name, 'name': 'Renamed pointer receiver'}, route='element_search')
            await click('scoped-xpath', {'root_id': scope, 'xpath': "//*[@AutomationId='PointerTarget' and @Name='Pointer target']"},
                        route='element_search', counter='buttonClicks')
            await click('independent-child', {'automation_id': 'PointerChildParent', 'control_type': 'Group'})
            await click('ambiguous', {'automation_id': 'PointerAmbiguous'}, counter='buttonClicks')
            await click('foreign', {'automation_id': 'DecoyAction'}, counter='buttonClicks')
            original = await sample('cover-setup')
            other = await foreign('cover-setup')
            point, cover = original['nonInvokePoint'], int(other['handle'])
            left, top = desktop.location(cover)
            desktop.place(cover, other['pid'], point['x'] - 70, point['y'] - 70, -1)
            try:
                await click('covered', {'automation_id': receiver}, covered=True)
            finally:
                desktop.place(cover, other['pid'], left, top, -2)

    recorder.record('tool:ui_click', 'selector results and WPF receiver effects' if window_name_only else
                    'the selected WPF element received exactly one provider or one signed pointer action',
                    {'cases': records}, calls)
    return recorder


async def journey(wire, fixture, directory, decoy_dir, framework, side, *, profile, action='scroll', qualify=False):
    require(framework == 'wpf' and directory != decoy_dir, 'wrong owned fixture or foreign witness')
    recorder = Recorder(framework, side, profile)
    started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                         'env': {'NATIVE_DISCOVERY_POINTER': '1', 'NATIVE_DISCOVERY_ORACLE_DIR': str(directory)},
                         'pre_build': False, 'stop_at_entry': False})
    require(not started.error and started.body.get('success') is True, 'could not start the owned scroll fixture')
    bound = await wait_for_phase(Oracle(directory), 'main', required=('main',), next_request=wire.next_id)
    decoy = DecoyOracle(decoy_dir)
    witness = await decoy.bracket()
    witness_log(decoy_dir, 'before-' + action, witness[1], next_request=wire.next_id)
    sequence = 0

    async def sample(label=action + '-sample'):
        nonlocal sequence
        sequence += 1
        command(directory, sequence, 'pointer-sample')
        async with asyncio.timeout(10):
            while True:
                try:
                    reading = json.loads((directory / 'pointer.json').read_bytes())
                    if reading.get('seq') == sequence:
                        break
                except (FileNotFoundError, PermissionError):
                    pass
                await asyncio.sleep(.05)
        require((reading['pid'], reading['processStartTicks'], reading['hwnd']) ==
                (bound['pid'], bound['started'], bound['windows']['main']['hwnd']), 'wrong fixture lifetime or root')
        for key in {part for axis in AXES.values() for part in axis[:3]}:
            require(type(reading[key]) in (int, float) and isfinite(reading[key]) and reading[key] >= 0,
                    f'missing or invalid scroll observation {key}')
        witness_log(directory, label, reading, next_request=wire.next_id)
        return reading

    previous = await sample()

    require(previous['scrollOffset'] == previous['horizontalOffset'] == 0 and
            previous['scrollExtent'] > 3 * previous['scrollViewport'] > 0 and
            previous['horizontalExtent'] > previous['horizontalViewport'] > 0, 'not a fresh, scrollable two-axis fixture')
    calls = []
    cases = [({'automation_id': CONTROL}, 'down', 3)]
    if side == 'candidate' or qualify:
        cases += [({'automation_id': CONTROL, 'direction': d, 'amount': n}, d, n)
                  for d, n in (('up', 3), ('up', 1), ('right', 1), ('left', 1))]
        cases += [({'automation_id': name, **extra}, None, 0) for name, extra in
                  (('MissingPointerScroll', {}), ('PointerTarget', {}), (CONTROL, {'direction': 'diagonal'}))]
    default = None
    for index, (args, direction, amount) in enumerate(cases):
        mark = f'scroll-{index}'
        if qualify:
            previous = await sample(mark + '/before')
            other = await decoy.bracket()
            witness_log(decoy_dir, mark + '/before', other[1], next_request=wire.next_id)
        reply = await call(wire, TOOL, args)
        calls.append(reply)
        if reply.error:
            require(side == 'reference' or direction is None, f'native scroll refused {args}: {reply.error}')
            direction = None
        else:
            require(direction is not None, f'invalid scroll accepted: {args}')
            require(reply.body == {'scrolled': True, 'direction': direction, 'amount': amount},
                    f'unexpected scroll reply: {reply.body}')
        label = mark + '/after' if qualify else action + '-sample'
        after = await sample(label)
        if direction is not None:
            expected = expected_scroll(previous, direction, amount)
            async with asyncio.timeout(3):
                while not match_offsets(after, expected):
                    after = await sample(label)
        else:
            require_effect(previous, after)
            after = await sample(label)
        require_effect(previous, after, direction, amount)
        if qualify:
            foreign_after = require_fresh_pair(other, await decoy.bracket(), bound)
            require_effect(other[1]['pointer'], foreign_after['pointer'])
            witness_log(decoy_dir, mark + '/after', foreign_after, next_request=wire.next_id)
        if default is None:
            default = {'error': reply.error, 'result': reply.body if not reply.error else None,
                       'movedDown': after['scrollOffset'] > previous['scrollOffset']}
        previous = after
    if not qualify:
        after = require_fresh_pair(witness, await decoy.bracket(), bound)
        witness_log(decoy_dir, 'after-scroll', after, next_request=wire.next_id)
    recorder.record('tool:' + TOOL, 'the WPF receiver observed the actual scroll offset after each call', default, calls)
    return recorder


if __name__ == '__main__':
    action = os.environ.get('PARITY_POINTER_CASE', 'scroll')
    from .native_minimized_click_consumer import CASE as MINIMIZED_CLICK, CORRECTIVE_CASE, TOOL as CLICK_AT, journey as minimized_click
    from .native_owned_drag_consumer import DRIFT_CASE
    from .native_owned_hover_consumer import CASE as HOVER_CASE

    require(action in ('scroll', 'click', 'click-remaining', 'click-window-name', FOREGROUND_ORDER, FOREGROUND_CONTROL, 'physical-click',
                       MINIMIZED_CLICK, CORRECTIVE_CASE, 'element-gestures', 'owned-drag', DRIFT_CASE, HOVER_CASE), 'unknown pointer provider case')
    if action in (MINIMIZED_CLICK, CORRECTIVE_CASE):
        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'minimized click requires the installed primary route')
        run('NCD-031', (CLICK_AT,), minimized_click, candidate_slice=CORRECTIVE_CASE if action == CORRECTIVE_CASE else None)
    elif action == 'physical-click':
        from .native_physical_click_consumer import Display, journey as physical_click

        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'the physical click proof requires the installed primary profile')
        live_topology = os.environ.get('NCD031_LIVE_TOPOLOGY')
        topology = tuple(map(Display.from_witness, json.loads(live_topology))) if live_topology is not None else None
        run('NCD-031', ('ui_click_at',), partial(physical_click, topology=topology), candidate_slice='physical-click')
    elif action in ('owned-drag', DRIFT_CASE):
        from .native_owned_drag_consumer import TOOL as drag_tool, journey as owned_drag

        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'owned drag requires the installed primary profile')
        run('NCD-031', (drag_tool,), partial(owned_drag, modifier_drift=action == DRIFT_CASE), candidate_slice=action)
    elif action == HOVER_CASE:
        from .native_owned_hover_consumer import TOOL as hover_tool, journey as owned_hover

        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'owned hover requires the installed primary profile')
        run('NCD-031', (hover_tool,), partial(owned_hover, qualify=True), candidate_slice=HOVER_CASE)
    elif action == 'element-gestures':
        from .native_element_gesture_consumer import TOOLS, journey as element_gestures

        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'element gestures require the installed primary profile')
        run('NCD-031', TOOLS, element_gestures, candidate_slice='element-gestures')
    elif action in ('click', 'click-remaining', 'click-window-name', FOREGROUND_ORDER, FOREGROUND_CONTROL):
        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'selector click requires the installed primary profile')
        run('NCD-031', ('ui_click',), partial(owned_click_journey, remaining_only=action == 'click-remaining',
            window_name_only=action == 'click-window-name', foreground_order_only=action == FOREGROUND_ORDER,
            foreground_control_only=action == FOREGROUND_CONTROL), candidate_slice=action)
    else:
        run('NCD-031', (TOOL,), partial(journey, profile='primary', action=action),
            fallback=partial(journey, profile='fallback', action=action))
