"""Reconstruct pointer observations from MCP wire and independent WPF journals."""

import json
import math
from dataclasses import dataclass
from functools import partial
from pathlib import PureWindowsPath
from zipfile import ZipFile

from . import native_element_gesture_consumer as element
from . import native_fallback_pointer_consumer as fallback
from . import native_minimized_click_consumer as minimized
from . import native_owned_drag_consumer as drag
from . import native_owned_hover_consumer as hover
from . import native_physical_click_consumer as physical
from . import native_pointer_scroll_consumer as scroll
from .installed_python_reference import DIGEST, RELEASE
from .native_pointer_witness_check import delta
from .native_provider_evidence import original_tool_pairs
from .native_replacement_verify import frozen, load, require, sha256
from .native_window_discovery_consumer import Call
from .native_window_read_pair import drained

CARD = 'NCD-031'
TOOLS = ('ui_click', 'ui_click_at', 'ui_double_click', 'ui_right_click', 'ui_drag', 'ui_hover', 'ui_scroll')
CASES = ('AC-031-1', 'AC-031-2')
CLICK_ROUTES = {
    'flash': 'flash-focus',
    'stealth-provider': 'InvokePattern',
    'provider': 'InvokePattern',
    'exact': 'MouseClick',
    'ordinary-with-secondary': 'element_search',
    'scoped-compound': 'element_search',
    'new-name': 'element_search',
    'scoped-xpath': 'element_search',
}
HEADER = ('card', 'sourceSha', 'platform', 'packageSha256')
ORIGINALS = {
    'click': ('15830015678', 'bacaa4f3bcab0e530faf1f057740e8c924e2bb9338c13bd6095d4529dce4c8bf',
              47311555625, 144967945903, 'e72ab3542125fc18893b2090fa3984288246bb30'),
    'scroll': ('15827698144', '9a780a29814cb5c44767c67429c4283a56e7537d61971c24f002b5ec074c4697',
               47308324307, 144956929095, '15d8e3e5441f6dc1971fede6f87e43ba996db6b2'),
    'minimized': (str(minimized.ORIGINAL_ARTIFACT), minimized.ORIGINAL_SHA256,
                  47891842974, 146883902931, 'bd656030b7bf4c13008d06b5ea643c3725a12a53'),
    'fallback': (str(fallback.REFERENCE['archiveId']), fallback.REFERENCE['archiveSha256'],
                 fallback.REFERENCE['runId'], 146952522844, fallback.REFERENCE['sourceSha']),
}


def profiles():
    tools = frozen('catalog')['catalog']['tools']
    result = {tool: tools[tool]['inputSchema']['properties'] for tool in TOOLS}
    require(sum(map(len, result.values())) == 34, 'frozen pointer operands changed')
    return result


def as_call(pair):
    args = pair['request']['params']
    return Call(args['name'], args['arguments'], pair['request'], pair['response'])


def selected(rows, labels, number=None, *, last=False):
    matches = [row for row in rows if row['label'] in labels and (number is None or row['nextRequest'] == number)]
    require(matches and (last or len(matches) == 1), f'missing or ambiguous journal sample {labels} at {number}')
    return matches[-1] if last else matches[0]


def lifetime(row, handle='hwnd'):
    identity = (row['pid'], row['processStartTicks'], int(row[handle]))
    require(type(identity[0]) is int and identity[0] > 0 and int(identity[1]) > 0 and identity[2] > 0,
            'invalid process lifetime or window')
    return identity


def bind_target(before, after):
    require(lifetime(before) == lifetime(after) and before['seq'] < after['seq'], 'stale or substituted target')


def bind_decoy(before, after, target):
    first, last = before.get('pointer'), after.get('pointer')
    require(first and last and lifetime(before, 'handle') == lifetime(after, 'handle') == lifetime(first) == lifetime(last)
            and before['pid'] != target['pid'] and int(before['handle']) != int(target['hwnd'])
            and before['sampledSeq'] == first['seq'] and after['sampledSeq'] == last['seq'] == first['seq'] + 1,
            'stale or substituted decoy')
    require(all(before['events'][kind] == after['events'][kind] for kind in ('mouse', 'key', 'invoke')),
            'decoy received a pointer, key or provider effect')
    no_input(first, last)


def no_input(before, after):
    physical.require_no_delivery(before, after)
    require(all(row['kind'] == 'move' and not row['left'] and not row['right'] and row['signature'] != physical.SIGNATURE
                for row in delta(before, after)), 'unaccounted signed or held input')
    for key in ('menuOpens', 'menuOpen', 'doubleClicks', 'nonInvokeClicks', 'independentChildClicks',
                'scrollOffset', 'horizontalOffset'):
        require(before.get(key) == after.get(key), f'receiver changed {key}')


def local(row, point):
    origin = row['clientOrigin']
    return tuple(point[axis] - origin[axis] for axis in ('x', 'y')), row['dpi']


@dataclass
class Cell:
    origin: dict
    frames: list
    target: list
    decoy: list
    processes: dict
    stamp: dict | None = None

    def __post_init__(self):
        require(drained(self.processes), 'peer, debugger, fixture or decoy did not retire normally')
        self.pairs = original_tool_pairs(self.frames)

    def bracket(self, first, after, foreign_first=None, foreign_after=None, *, historical=False):
        start = selected(self.target, (first,), 4 if historical and first in after else None)
        ident = start['nextRequest']
        end = selected(self.target, after, ident + 1, last=True)
        d0 = selected(self.decoy, (foreign_first or first,), ident)
        d1 = selected(self.decoy, (foreign_after or after[0],), ident + 1)
        t0, t1 = (mark['observation'].get('receiver', mark['observation']) for mark in (start, end))
        foreign = [mark['observation'] for mark in (d0, d1)]
        bind_target(t0, t1)
        if not historical:
            bind_decoy(*foreign, t0)
            require(self.processes['decoy']['pid'] == foreign[0]['pid'], 'decoy is not the separately launched process')
            records = self.processes['peer']['inventory']
            matching = [row for row in records if row['pid'] == t0['pid'] and
                        abs(round(row['birth'] * 10_000_000) - (int(t0['processStartTicks']) - 621355968000000000))
                        <= math.ceil(2 * math.ulp(row['birth']) * 10_000_000)]
            require(matching, 'target observations are not the lifetime launched by the installed peer')
            if self.stamp is not None:
                debugger = PureWindowsPath(self.stamp['stockDebugger'])
                parents = {row['pid'] for row in records if PureWindowsPath(row['imagePath']) == debugger}
                require(len(matching) == 1 and matching[0]['parent'] in parents and
                        PureWindowsPath(matching[0]['imagePath']) == PureWindowsPath(self.stamp['fixtureRuntime']),
                        'pointer receiver was not the prepared runtime under the stock debugger')
                require_process(self.processes['decoy'], foreign[0]['pid'], self.stamp['fixtureExe'],
                                birth=foreign[0]['processStartTicks'])
            boundaries = [as_call(pair) for i, pair in self.pairs.items()
                          if pair['request']['params']['name'] in ('start_debug', 'stop_debug')]
            preceding = [call for call in boundaries if call.request['id'] < ident]
            following = [call for call in boundaries if call.request['id'] > ident]
            require(preceding and following and preceding[-1].name == 'start_debug' and following[0].name == 'stop_debug'
                    and not preceding[-1].error and preceding[-1].body.get('success') is True and not following[0].error,
                    'request was not inside one original installed debug lifetime')
            if self.stamp is not None:
                launch = preceding[-1].arguments
                fixture = PureWindowsPath(self.stamp['fixture'])
                require(PureWindowsPath(launch['program']) == fixture and PureWindowsPath(launch['cwd']) == fixture.parent
                        and launch['pre_build'] is False and launch['stop_at_entry'] is False,
                        'pointer request did not use the exact staged WPF receiver')
        require(ident in self.pairs, 'no complete original MCP call at the receiver bracket')
        pair = self.pairs[ident]
        return as_call(pair), t0, t1, {'call': pair, 'target': [start, end], 'decoy': [d0, d1]}

    def checked(self, mark, check, *, first=None, end=None, d0=None, d1=None):
        reply, before, after, raw = self.bracket(first or mark + '/before', end or (mark + '/after',), d0, d1)
        outcome = check(reply, before, after)
        return {'scenario': mark, 'outcome': outcome, 'origin': self.origin, **raw}


def records(cell, stage, *, side='candidate', fallback_cases=None):
    def success(mark, check, **labels):
        return cell.checked(mark, check, **labels)

    def refused(mark, **labels):
        return cell.checked(mark, refusal, **labels)

    if fallback_cases is not None:
        facts = fallback.replay(cell.frames, cell.target, cell.decoy, fallback_cases)
        return [success(mark, lambda *_, mark=mark: facts[mark]['outcome']) for mark, *_ in fallback_cases]
    if stage == 'click':
        def selector(mark, check, *, require_settled=False):
            after = tuple(f'{mark}/{phase}' for phase in ('after', 'pending', 'settled'))
            row = cell.checked(mark, check, end=after)
            require(not require_settled or row['target'][-1]['label'] == after[-1],
                    f'{mark}: refusal lacks its final settled receiver witness')
            return row

        result = [selector(mark, partial(selector_click, route=route, stealth=mark == 'stealth-provider'))
                  for mark, route in CLICK_ROUTES.items()]
        return result + [selector(mark, refusal, require_settled=True) for mark in (
            'stale-name', 'independent-child', 'ambiguous', 'foreign', 'covered')]
    if stage in ('physical', 'offset'):
        if stage == 'offset':
            row = success('offset', coordinate_click, first='ordinary/after-placement', end=('ordinary/after',),
                          d0='ordinary/before', d1='ordinary/after')
            before = row['target'][0]['observation']
            other = row['decoy'][0]['observation']['pointer']
            require(before['dpi'] != other['dpi'], 'offset click lacks real unequal receiver DPI')
            row['placement'] = selected(cell.target, ('ordinary/offset-windows',), row['call']['request']['id'] + 1)
            return [row]
        rows = [success(mark, coordinate_click) for mark in ('flash', 'ordinary')]
        for mark in ('covered', 'outside-virtual-desktop', 'stale-point'):
            row = refused(mark, first='ordinary/' + mark + '-before', end=('ordinary/' + mark + '-after',),
                          d0=mark + '/before', d1=mark + '/after')
            request = row['call']['request']
            hit = selected(cell.target, (mark + '/hit',), request['id'])
            target, other = row['target'][0]['observation'], row['decoy'][0]['observation']
            data = hit['observation']
            require(data['point'] == request['params']['arguments'] and data['targetHwnd'] == int(target['hwnd']) and
                    data['targetPid'] == target['pid'] and data['decoyHwnd'] == int(other['handle']) and
                    data['decoyPid'] == other['pid'] and data['hit'][0] != data['targetHwnd'],
                    'negative click was not attributed to the original independent desktop hit')
            if mark == 'covered':
                require(data['hit'] == [int(other['handle']), other['pid']], 'the independent decoy did not cover the point')
            if mark == 'stale-point':
                require(target['buttonPoint'] != data['point'], 'the old button point did not move')
            row['hit'] = hit
            rows.append(row)
        return [*rows, retired_click(cell)]
    if stage == 'minimized':
        proofs = minimized.replay(cell.target, cell.decoy, cell.pairs, side=side)
        rows = []
        for mode in minimized.MODES:
            proof = proofs[minimized.receipt_key(mode)]
            _, _, _, raw = cell.bracket(f'{mode}/minimized', (f'{mode}/after',), f'{mode}/before')
            require(proof['facts']['outcome'] == 'restored-and-clicked', 'minimized coordinate click did not restore and deliver')
            rows.append({'scenario': f'minimized-{mode}', 'outcome': proof['facts']['outcome'], 'origin': cell.origin, **raw})
        return rows
    if stage == 'element':
        delivered = [success(mark, element_click) for mark in ('ordinary/ui_double_click', 'ordinary/ui_right_click', 'compound-right')]
        rejected = [refused(mark) for mark in ('stealth/ui_right_click', 'stealth/ui_double_click', 'coordinate-arguments',
                                               'duplicate-id', 'foreign-only-selector', 'unsupported-xpath',
                                               'contradictory-selector', 'covered')]
        return delivered + rejected + [cell.checked('stale-cache', stale_cache_refusal)]
    if stage == 'hover':
        moves = [success(mark, partial(hover_move, reference=side == 'reference'))
                 for mark in ('hover', 'automation-id', 'name-and-type')]
        if side == 'reference':
            return moves
        deadline = cell.checked(hover.DEADLINE_CASE, hover_deadline)
        hover.require_no_input(*(row['observation']['pointer'] for row in deadline['decoy']))
        return moves + [refused('ambiguous'), refused('covered'), deadline]
    if stage in ('drag', 'released-drag'):
        if stage == 'released-drag':
            return [success('released-cache', partial(drag_move, reference=True))]
        marks = ('absolute-default', 'cache-copy', 'absolute-to-cache')
        if side == 'reference':
            return [success(mark, partial(drag_move, reference=True)) for mark in marks]
        rows = [success(mark, drag_move) for mark in (*marks, 'after-cancel')]
        row = success('cancel', drag_cancel)
        ident = row['call']['request']['id']
        require(row['call']['request']['params']['name'] == drag.TOOL, 'cancelled call is not the original drag request')
        require_cancellation(cell.frames, ident)
        prefix = selected(cell.target, ('cancel/watching',), ident + 1, last=True)
        desk = selected(cell.target, ('cancel/desktop',), ident + 1)
        before, after = [sample['observation'] for sample in row['target']]
        require(lifetime(prefix['observation']) == lifetime(before) and before['seq'] < prefix['observation']['seq'] < after['seq']
                and prefix['observation']['drag']['captured'] is True
                and any(packet['kind'] == 'left-down' and packet['signature'] == physical.SIGNATURE
                        for packet in delta(before, prefix['observation']))
                and desk['observation'] == {'released': True, 'foregroundHwnd': int(before['hwnd'])},
                'cancellation lacks a signed captured prefix or independent post-release state')
        row.update(prefix=prefix, desktop=desk)
        return rows + [row, refused('cache-not-observed'), refused('interior-foreign-cover')]
    if stage == 'scroll':
        if side == 'reference':
            return [success(f'scroll-{i}', partial(released_scroll, positive=i < 5)) for i in range(8)]
        return [success(f'scroll-{i}', scroll_effect) for i in range(5)] + [refused(f'scroll-{i}') for i in range(5, 8)]
    raise ValueError(f'unknown pointer stage: {stage}')


def retired_click(cell):
    start = selected(cell.target, ('retired/before',))
    ident = start['nextRequest']
    end = selected(cell.target, ('retired/after',), ident + 1)
    original = start['observation']['receiver']
    require(all(row['observation']['ownerNow'] != original['pid'] and row['observation']['leftDown'] is False
                for row in (start, end)), 'retired target still owns its HWND or held a button')
    foreign = [selected(cell.decoy, (mark,), number) for mark, number in (
        ('retired/before', ident), ('retired/after', ident + 1))]
    bind_decoy(*(row['observation'] for row in foreign), original)
    pair = cell.pairs[ident]
    reply = as_call(pair)
    require(reply.name == 'ui_click_at' and reply.arguments == original['buttonPoint'] and reply.error and
            as_call(cell.pairs[ident - 1]).name == 'stop_debug', 'retired point was not an observed refusal')
    return {'scenario': 'retired', 'outcome': 'refused-without-effect', 'origin': cell.origin, 'call': pair,
            'target': [start, end], 'decoy': foreign}


def require_cancellation(frames, ident):
    order = []
    for frame in frames:
        message = json.loads(frame['text'])
        if frame['direction'] == 'sent':
            if message.get('method') == 'tools/call' and message.get('id') == ident:
                order.append('request')
            elif (message.get('method') == 'notifications/cancelled' and
                  message.get('params', {}).get('requestId') == ident):
                order.append('cancellation')
        elif frame['direction'] == 'received' and message.get('id') == ident:
            order.append('reply')
    require(order == ['request', 'cancellation', 'reply'],
            'the original drag cancellation is not exactly one matching notice between its request and reply')


def refusal(reply, before, after):
    if reply.name == 'ui_hover':
        require(not reply.error and reply.body.get('status') == 'BLOCKED' and
                reply.body.get('pointerMutationState') == 'not_started' and reply.body.get('reason'), 'hover did not refuse')
        require(before.get('cursor') is not None and before['cursor'] == after.get('cursor') != before['buttonPoint'] and
                before['foregroundHwnd'] == after.get('foregroundHwnd') == before['hwnd'] and
                before.get('mouseOverTarget') is after.get('mouseOverTarget') is False,
                'a refused hover moved the original cursor or foreground')
        hover.require_no_input(before, after)
    else:
        require(reply.error and 'unknown' not in reply.error.lower() and 'retry' not in reply.error.lower(),
                'reply does not establish a pre-dispatch refusal')
    no_input(before, after)
    return 'refused-without-effect'


def stale_cache_refusal(reply, before, after):
    require(reply.name == 'ui_right_click' and reply.arguments == element.TARGET and
            reply.error == 'The cached control changed. Refresh the window tree before retrying.',
            'expected the pre-dispatch stale-cache refusal')
    no_input(before, after)
    return 'refused-without-effect'


def selector_click(reply, before, after, *, route, stealth):
    require(reply.name == 'ui_click' and not reply.error and reply.body.get('clicked') is True, 'selector click failed')
    require(reply.body.get('method') == route, f'scenario did not use its expected {route} click route')
    if route == 'InvokePattern':
        require(reply.body.get('mode') == ('stealth' if stealth else None), 'wrong provider click mode')
        scroll.require_click_effect(before, after, True, foreground_restored=stealth)
        return 'provider-activation'
    if route == 'flash-focus':
        scroll.require_flash_focus_mode(reply.body)
        require(reply.arguments == {'automation_id': 'PointerNonInvoke'} and
                reply.body.get('automationId') == 'PointerNonInvoke',
                'flash scenario did not activate the PointerNonInvoke receiver')
        require(before['foregroundHwnd'] == after['foregroundHwnd'] != before['hwnd'],
                'flash did not restore the original foreground window')
    target = (reply.arguments.get('automation_id') == 'PointerTarget' or 'xpath' in reply.arguments)
    field = 'buttonClicks' if target else 'nonInvokeClicks'
    require(after[field] == before[field] + 1, 'original selector receiver did not activate once')
    for key in {'buttonClicks', 'nonInvokeClicks', 'independentChildClicks'} - {field}:
        require(before[key] == after[key], f'unintended click effect {key}')
    packets = physical.button_packets(before, after)
    require(len(packets) == 2, 'selector click did not deliver one physical press and release')
    point = drag.position(packets[0])
    if route != 'element_search':
        require({axis: reply.body.get(axis) for axis in ('x', 'y')} == point,
                'reported physical click point differs from the signed packets')
    if target:
        bounds = before['buttonBounds']
        require(bounds == after['buttonBounds'] and bounds['left'] < point['x'] < bounds['right'] and
                bounds['top'] < point['y'] < bounds['bottom'], 'signed click missed the selected Button')
    else:
        require(point == before['nonInvokePoint'], 'signed click missed the selected Edit')
    verify_signed_left(before, after, point)
    return 'signed-selector-click'


def verify_signed_left(before, after, point):
    class ObservedGeometry:
        def local(self, hwnd, candidate):
            require(hwnd == int(before['hwnd']), 'client mapping belongs to another window')
            return local(before, candidate)

    scroll.require_signed_packets(before, after, physical.button_packets(before, after), ObservedGeometry(), int(before['hwnd']), point)


def coordinate_click(reply, before, after):
    require(reply.name == 'ui_click_at' and not reply.error and reply.arguments == before['buttonPoint'] and
            reply.body == {'clicked': True, 'position': reply.arguments}, 'absolute click reply or physical point changed')
    client, dpi = local(before, reply.arguments)
    physical.require_delivery(before, after, reply.arguments, client=client, dpi=dpi)
    return 'signed-absolute-click'


def element_click(reply, before, after):
    right = reply.name == 'ui_right_click'
    require(reply.name in ('ui_right_click', 'ui_double_click') and not reply.error and
            reply.body.get('right_clicked' if right else 'double_clicked') is True, 'element gesture failed')
    point = before['buttonPoint']
    client, dpi = local(before, point)
    element.require_element_delivery(before, after, point, client=client, dpi=dpi, right=right)
    return 'signed-right-click' if right else 'signed-double-click'


def hover_move(reply, before, after, *, reference=False):
    require(reply.name == hover.TOOL and not reply.error and reply.body.get('status') == 'PASS' and
            reply.body.get('targetRootHwnd') == int(before['hwnd']) and reply.body.get('targetProcessId') == before['pid'] and
            reply.arguments.get('timeout_ms') == hover.QUALIFICATION_TIMEOUT_MS and
            reply.body.get('timeoutMs') == hover.QUALIFICATION_TIMEOUT_MS and
            reply.body.get('click') is False,
            'hover did not report owned motion')
    point = reply.body['actualPointer']
    require(point == reply.body['requestedPoint'] and all(abs(point[k] - before['buttonPoint'][k]) <= 1 for k in ('x', 'y')),
            'hover missed original control point')
    client, dpi = local(before, point)
    if reference:
        hover.require_released_hover(before, after, point, client=client, dpi=dpi)
        return 'released-observed-hover-without-click'
    hover.require_hover(before, after, point, client=client, dpi=dpi)
    return 'signed-hover-without-click'


def hover_deadline(reply, before, after):
    hover.require_deadline_refusal(reply, before, after)
    return refusal(reply, before, after)


def drag_move(reply, before, after, *, reference=False):
    require(reply.name == drag.TOOL and not reply.error and reply.body.get('dragged') is True,
            'drag did not report completion')
    args = reply.arguments
    for role, endpoint in (('from', 'start'), ('to', 'end')):
        if role + '_automation_id' in args:
            require(args[role + '_automation_id'] == drag.SELECTORS[role + '_automation_id'],
                    'drag request selected a different original control')
        if role + '_x' in args or role + '_y' in args:
            require({axis: args.get(f'{role}_{axis}') for axis in ('x', 'y')} == before['drag'][endpoint],
                    'drag request coordinates do not match the independently observed endpoint')
    drag.require_drag(before, after, control=bool(args.get('hold_modifiers')), route=reply.body['path_points'],
                      local=lambda point: local(before, point), reference=reference)
    return 'released-observed-drag-with-drop' if reference else 'signed-drag-with-drop'


def drag_cancel(reply, before, after):
    error = reply.response.get('error', {}).get('message', '') or reply.error or ''
    require(reply.name == drag.TOOL and 'outcome is unknown' in error.lower() and 'do not automatically retry' in error.lower()
            and ('result' not in reply.response or not reply.body.get('dragged')),
            'cancelled drag reported a known or successful outcome')
    drag.require_drag(before, after, control=True, route=None, local=lambda point: local(before, point))
    return 'unknown-with-observed-release'


def scroll_effect(reply, before, after):
    args = reply.arguments
    direction, amount = args.get('direction', 'down'), args.get('amount', 3)
    require(reply.name == scroll.TOOL and not reply.error and args['automation_id'] == scroll.CONTROL and
            reply.body == {'scrolled': True, 'direction': direction, 'amount': amount}, 'scroll provider route failed')
    scroll.require_effect(before, after, direction, amount)
    require(not any(row['signature'] == physical.SIGNATURE for row in delta(before, after)), 'provider scroll emitted signed input')
    return 'provider-scroll'


RELEASED_SCROLL_REFUSAL = "'FlaUIBackend' object has no attribute '_app'"


def released_scroll(reply, before, after, *, positive):
    if not reply.error:
        require(positive, 'released scroll accepted invalid input')
        return scroll_effect(reply, before, after)
    require(reply.name == scroll.TOOL and reply.error == RELEASED_SCROLL_REFUSAL and
            reply.response.get('result', {}).get('isError') is False,
            'the current released bridge did not reproduce the documented scroll refusal')
    scroll.require_effect(before, after)
    no_input(before, after)
    return 'released-refusal-without-scroll'


def require_process(process, pid, image, *, birth=None):
    rows = [row for row in process['inventory'] if row['pid'] == pid and
            PureWindowsPath(row['imagePath']) == PureWindowsPath(image)]
    require(len(rows) == 1, 'pointer process image was not observed in its owned inventory')
    if birth is not None:
        observed = rows[0]['birth']
        require(abs(round(observed * 10_000_000) - (int(birth) - 621355968000000000)) <=
                math.ceil(2 * math.ulp(observed) * 10_000_000), 'pointer process lifetime was substituted')


def prepared_records(output, stamp, stage, replay_stage, side, profile, *, fallback_cases=None):
    relative = f'pointer/raw/{stage}'
    folder = output / relative
    require(load(folder / 'identity.json') == stamp, f'{stage}: wrong prepared pointer run')
    prefix = f'wpf-{side}-' if profile == 'primary' else f'{profile}-wpf-{side}-'
    origin = {'stage': stage, 'path': relative, 'prefix': prefix}
    cell = make_cell(origin, lambda name: (folder / name).read_bytes(), prefix, stamp=stamp)
    peer, decoy = (cell.processes[key] for key in ('peer', 'decoy'))
    selected_peer = stamp['profiles'][profile] if side == 'candidate' else stamp['released']
    host = selected_peer['entry']
    bridge = selected_peer['bridge'] if profile == 'primary' else None
    require_process(peer, peer['pid'], host)
    require_process(decoy, decoy['pid'], stamp['fixtureExe'])
    images = {PureWindowsPath(path) for path in peer['images']}
    require({PureWindowsPath(stamp[key]) for key in ('stockDebugger', 'fixtureRuntime')} <= images and
            {path for path in images if path.name.lower() == 'flauibridge.exe'} ==
            ({PureWindowsPath(bridge)} if bridge else set()), f'{stage}: wrong live debugger, fixture runtime or bridge')
    if side == 'candidate':
        setup = load(folder / (prefix + 'setup.json'))['mcpServers']['netcoredbg']
        require(setup['command'] == host and setup['args'] == ['--legacy-compat', '--project-from-cwd'] and
                setup['env'].get('FLAUI_BRIDGE_PATH') == bridge and
                setup['env']['NETCOREDBG_PATH'] == stamp['stockDebugger'] and
                not any(path.name.lower().startswith(('python', 'pypy')) for path in images),
                f'{stage}: wrong native installed entry')
    rows = records(cell, replay_stage, side=side, fallback_cases=fallback_cases)
    return accounted_records(cell, stage, rows)


def accounted_records(cell, stage, rows):
    accounted = [row['call']['request']['id'] for row in rows]
    originals = {ident for ident, pair in cell.pairs.items() if pair['request']['params']['name'] in TOOLS}
    require(len(accounted) == len(originals) and set(accounted) == originals,
            f'{stage}: missing or replayed original pointer call')
    return [{**row, 'stage': stage} for row in rows]


def make_cell(origin, read, prefix, *, stamp=None):
    return Cell(origin, json.loads(read(prefix + 'wire.json')), *(
        list(map(json.loads, read(prefix + kind + '-witnesses.jsonl').splitlines())) for kind in ('fixture', 'decoy')),
        json.loads(read(prefix + 'processes.json')), stamp)


def installed_cell(root, stamp, stage, *, side='candidate'):
    folder = root / 'raw' / stage
    require(load(folder / 'identity.json') == stamp, f'{stage}: wrong installed package or run identity')
    prefix = f'wpf-{side}-'
    origin = {'stage': stage, 'path': f'raw/{stage}', 'prefix': prefix}
    cell = make_cell(origin, lambda name: (folder / name).read_bytes(), prefix)
    if side == 'candidate':
        setup = load(folder / (prefix + 'setup.json'))['mcpServers']['netcoredbg']
        require(setup['command'] == stamp['installedHost'] and setup['env']['FLAUI_BRIDGE_PATH'] == stamp['installedBridge']
                and setup['env']['NETCOREDBG_PATH'] == stamp['stockDebugger'], 'wrong installed MCP command, bridge or debugger')
        images = {PureWindowsPath(path) for path in cell.processes['peer']['images']}
        require({PureWindowsPath(stamp[key]) for key in ('installedHost', 'installedBridge', 'stockDebugger', 'fixtureRuntime')} <= images
                and not any(path.name.lower().startswith(('python', 'pypy')) for path in images),
                'process observations do not corroborate the native install and fixture')
    require(PureWindowsPath(stamp['fixtureExe']) in {PureWindowsPath(path) for path in cell.processes['decoy']['images']},
            'the separate decoy did not use the staged WPF fixture')
    return cell


def reference_cell(root, stage, *, path=None):
    artifact, digest, run, job, source = ORIGINALS[stage]
    path = path or root / 'reference' / f'{artifact}.zip'
    require(sha256(path) == digest, f'{stage}: wrong original reference archive digest')
    with ZipFile(path) as archive:
        require(len(set(archive.namelist())) == len(archive.namelist()) and archive.testzip() is None,
                f'{stage}: duplicated or damaged original archive member')
        stamp = json.loads(archive.read('identity.json'))
        require(all(stamp[key] == val for key, val in {'card': CARD, 'platform': 'windows-x64', 'sourceSha': source,
                    'runId': run, 'jobId': job, 'attempt': 1, 'wheelSha256': DIGEST, 'referenceCommit': RELEASE}.items()),
                f'{stage}: original reference identity differs')
        prefix = 'fallback-wpf-reference-' if stage == 'fallback' else 'wpf-reference-'
        return make_cell({'path': f'reference/{artifact}.zip', 'artifactId': artifact, 'archiveSha256': digest,
                          'prefix': prefix, 'identity': stamp}, archive.read, prefix)
