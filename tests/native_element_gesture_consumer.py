import asyncio
import json

from .installed_python_reference import REFERENCE
from .native_physical_click_consumer import SIGNATURE, DesktopWitness, button_packets, require_no_delivery
from .native_pointer_witness_check import command
from .native_window_discovery_consumer import DecoyOracle, Oracle, Recorder, call, require, wait_for_phase, witness_log

TOOLS = ('ui_right_click', 'ui_double_click')
TARGET = {'automation_id': 'PointerTarget'}


def require_catalog(catalog):
    frozen = json.loads((REFERENCE / 'catalog.json').read_bytes())['catalog']['tools']
    for name in TOOLS:
        require(catalog[name]['inputSchema'] == frozen[name]['inputSchema'] and
                catalog[name]['annotations'] == frozen[name]['annotations'], f'{name}: frozen public schema changed')


def require_element_delivery(before, after, point, *, client, dpi, right):
    packets = button_packets(before, after)
    kinds = [p['kind'] for p in packets]
    if right:
        require(kinds == ['right-down', 'right-up'], f'wrong right packet order: {kinds}')
        require(after['menuOpens'] == before['menuOpens'] + 1 and after['menuOpen'] and after['menuOwnsButton'] and
                after['buttonClicks'] == before['buttonClicks'] and after['doubleClicks'] == before['doubleClicks'],
                'the original button context menu did not open exactly once')
    else:
        # The class can translate the second press to WM_LBUTTONDBLCLK. WPF must raise MouseDoubleClick either way.
        require(kinds in (['left-down', 'left-up', 'left-double', 'left-up'],
                          ['left-down', 'left-up', 'left-down', 'left-up']), f'wrong double packet order: {kinds}')
        require(after['doubleClicks'] == before['doubleClicks'] + 1 and after['menuOpens'] == before['menuOpens'],
                'the original button did not raise MouseDoubleClick exactly once')
    for index, packet in enumerate(packets):
        held = index % 2 == 0
        require(packet['mapped'] and (packet['screenX'], packet['screenY']) == (point['x'], point['y']) and
                (packet['clientX'], packet['clientY']) == client and packet['dpi'] == dpi == before['dpi'] == after['dpi'] > 0 and
                packet['signature'] == SIGNATURE and packet['left'] == (held and not right) and packet['right'] == (held and right),
                f'wrong physical point, attribution, DPI or button state: {packet}')
    return packets


def no_gesture(before, after):
    require_no_delivery(before, after)
    require(all(before[key] == after[key] for key in ('menuOpens', 'menuOpen', 'doubleClicks')),
            'gesture effect reached a receiver without its expected packets')


async def journey(wire, fixture, directory, decoy_dir, framework, side, *, qualify=False):
    require(framework == 'wpf' and side == 'candidate' and directory != decoy_dir, 'wrong gesture fixture cell')
    catalog, _, _ = await wire.catalog('tools/list', 'tools', 'name')
    require_catalog(catalog)
    recorder = Recorder(framework, side)
    decoy = DecoyOracle(decoy_dir)
    calls = {tool: [] for tool in TOOLS}
    refusals = {tool: [] for tool in TOOLS}
    dispatches = {}

    async def foreign(mark):
        _, row = await decoy.bracket()
        witness_log(decoy_dir, mark, row, next_request=wire.next_id)
        require((row['pid'], row['processStartTicks'], row['handle']) ==
                (row['pointer']['pid'], row['pointer']['processStartTicks'], row['pointer']['hwnd']), 'wrong decoy receiver')
        return row

    def unchanged_decoy(before, after):
        require(after['sampledSeq'] == before['sampledSeq'] + 1, 'stale decoy bracketing sample')
        no_gesture(before['pointer'], after['pointer'])
        require(all(before['events'][key] == after['events'][key] for key in ('key', 'mouse', 'invoke')), 'decoy received input')

    async def start(root, *, stealth):
        root.mkdir(exist_ok=True)
        started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                             'env': {'NATIVE_DISCOVERY_POINTER': '1', 'NATIVE_DISCOVERY_ORACLE_DIR': str(root),
                                     'NATIVE_DISCOVERY_ELEMENT_GESTURES': '1', 'NATIVE_DISCOVERY_PHYSICAL_CLICK_BACKGROUND': '1'},
                             'pre_build': False, 'stop_at_entry': False, 'stealth_mode': stealth})
        require(not started.error and started.body.get('success') is True, 'could not start the owned gesture receiver')
        bound = await wait_for_phase(Oracle(root), 'main', required=('main',), next_request=wire.next_id)
        sequence = 0

        async def sample(mark, action='pointer-sample'):
            nonlocal sequence
            sequence += 1
            command(root, sequence, action)
            async with asyncio.timeout(10):
                while True:
                    try:
                        row = json.loads((root / 'pointer.json').read_bytes())
                        if row.get('seq') == sequence:
                            break
                    except (FileNotFoundError, PermissionError):
                        pass
                    await asyncio.sleep(.05)
            require((row['pid'], row['processStartTicks'], row['hwnd']) ==
                    (bound['pid'], bound['started'], bound['windows']['main']['hwnd']), 'wrong owned receiver lifetime')
            witness_log(directory, mark, row, next_request=wire.next_id)
            return row

        return sample

    with DesktopWitness() as desktop:
        def released():
            return not desktop.left_down() and desktop.user.GetAsyncKeyState(2) >= 0

        async def refuse(tool, selector, mark, reason=None):
            before = await sample(mark + '/before')
            other = await foreign(mark + '/before')
            foreground = desktop.foreground()
            denied = await call(wire, tool, selector)
            calls[tool].append(denied)
            error = (denied.error or '').lower()
            require(bool(error) and 'unknown' not in error and (reason is None or reason in error),
                    f'{mark}: expected pre-dispatch refusal: {denied.response}')
            no_gesture(before, await sample(mark + '/after'))
            unchanged_decoy(other, await foreign(mark + '/after'))
            require(released() and desktop.foreground() == foreground, f'{mark}: a button or foreground changed')
            refusals[tool].append(mark)

        sample = await start(directory / 'stealth', stealth=True)
        stealth = await sample('stealth/lifetime')
        for tool in TOOLS:
            await refuse(tool, TARGET, 'stealth/' + tool, 'not available in stealth mode')
        stopped = await call(wire, 'stop_debug', {})
        require(not stopped.error, 'could not stop the stealth receiver')
        async with asyncio.timeout(5):
            while desktop.owner(int(stealth['hwnd'])) == stealth['pid']:
                await asyncio.sleep(.05)

        sample = await start(directory, stealth=False)
        original = await sample('ordinary/lifetime')
        own, pid = int(original['hwnd']), original['pid']
        other = await foreign('ordinary/decoy')
        cover = int(other['handle'])
        require(original['processStartTicks'] != stealth['processStartTicks'] and pid != other['pid'] and own != cover and
                desktop.owner(cover) == other['pid'] and original['buttonPoint'] != other['pointer']['buttonPoint'],
                'original and decoy are not independently identified')
        require(released(), 'a button was held before testing gestures')
        initial_foreground = desktop.foreground()
        selected = await call(wire, 'ui_switch_window', {'automation_id': 'DiscoveryMainWindow'})
        require(not selected.error and selected.body.get('switched') is True and desktop.foreground() == initial_foreground != own,
                'read-only selection did not pin the background original')

        await refuse(TOOLS[0], {'x': 480, 'y': 323}, 'coordinate-arguments', 'unsupported or invalid argument')
        await refuse(TOOLS[0], {'automation_id': 'PointerAmbiguous'}, 'duplicate-id', 'ambiguous')
        await refuse(TOOLS[1], {'automation_id': 'DecoyAction'}, 'foreign-only-selector')
        await refuse(TOOLS[0], {'xpath': '//Button[1]'}, 'unsupported-xpath')
        await refuse(TOOLS[1], {**TARGET, 'name': 'wrong target'}, 'contradictory-selector')
        point = original['buttonPoint']
        left, top = desktop.location(cover)
        desktop.place(cover, other['pid'], point['x'] - 70, point['y'] - 70, -1)
        try:
            require(desktop.hit(point) == (cover, other['pid']), 'decoy did not really cover the original control')
            await refuse(TOOLS[0], TARGET, 'covered')
        finally:
            desktop.place(cover, other['pid'], left, top, -2)
        require(desktop.hit(point) == (own, pid), 'the original control remained covered')

        async def dispatch(tool, selector, *, right, cached_point=None, mark=None):
            mark = mark or 'ordinary/' + tool
            before = await sample(mark + '/before')
            other_before = await foreign(mark + '/before')
            point = before['buttonPoint']
            foreground = desktop.foreground()
            require(desktop.hit(point) == (own, pid) and released(), 'wrong pre-dispatch receiver or held button')
            require((foreground == own) == right, 'the double click must activate the original before the right click')
            client, dpi = desktop.local(own, point)
            result = await call(wire, tool, selector)
            calls[tool].append(result)
            expected = {'right_clicked' if right else 'double_clicked': True,
                        'method': 'element_search' if cached_point is None else 'cache'}
            if cached_point is not None:
                require(cached_point == point, 'cache point does not match independent control geometry')
                expected['position'] = cached_point
            require(not result.error and result.body == expected, f'{mark}: wrong public result: {result.response}')
            effect = 'menuOpens' if right else 'doubleClicks'
            after = await sample(mark + '/after')
            async with asyncio.timeout(3):
                while after[effect] == before[effect]:
                    after = await sample(mark + '/pending')
            packets = require_element_delivery(before, after, point, client=client, dpi=dpi, right=right)
            require(released() and desktop.foreground() == int(after['foregroundHwnd']) == own, 'gesture left the wrong foreground or button state')
            unchanged_decoy(other_before, await foreign(mark + '/after'))
            dispatches[mark] = {'pid': pid, 'birth': before['processStartTicks'], 'hwnd': own, 'dpi': dpi,
                                'foregroundBefore': foreground, 'foregroundAfter': own, 'position': point, 'packets': packets,
                                'effect': {'name': effect, 'before': before[effect], 'after': after[effect]}}

        async def tree():
            result = await call(wire, 'ui_get_window_tree', {'max_depth': 6})
            require(not result.error and 'gestureCache' not in result.envelope and 'gestureCache' not in result.body,
                    'installed tree failed or exposed private cache evidence')

        await tree()
        left, top = desktop.location(own)
        desktop.place(own, pid, left + 40, top, 0)
        moved = await sample('stale-cache/moved')
        require(moved['buttonPoint'] != point, 'fixture did not move after the tree observation')
        await refuse(TOOLS[0], TARGET, 'stale-cache', 'cached control changed')
        await dispatch(TOOLS[1], {**TARGET, 'name': 'Pointer target', 'control_type': 'Button', 'root_id': 'ScopedRoot',
                                  'xpath': "//*[@AutomationId='PointerTarget']"}, right=False)
        await tree()
        await dispatch(TOOLS[0], TARGET, right=True, cached_point=moved['buttonPoint'])
        if qualify:
            closed = await sample('compound-right/menu-closed', 'close-pointer-menu')
            require(closed['menuOpen'] is False and released(), 'fixture did not dismiss its original menu')
            await asyncio.sleep(desktop.user.GetDoubleClickTime() / 1000)
            await dispatch(TOOLS[0], {**TARGET, 'name': 'Pointer target', 'control_type': 'Button',
                                      'root_id': 'ScopedRoot', 'xpath': "//*[@AutomationId='PointerTarget']"},
                           right=True, mark='compound-right')

    for tool in TOOLS:
        evidence = {'dispatch': dispatches['ordinary/' + tool], 'refusals': refusals[tool]}
        if tool == TOOLS[0] and qualify:
            evidence['compoundDispatch'] = dispatches['compound-right']
        recorder.record('tool:' + tool, 'original WPF receiver observed signed physical packets and the gesture event',
                        evidence, calls[tool])
    return recorder
