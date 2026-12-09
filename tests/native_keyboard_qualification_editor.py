"""Exercise and replay the installed editor's original-window keyboard boundary."""

from . import native_held_modifier_consumer as held
from . import native_scoped_keys_consumer as scoped
from . import native_text_keys_consumer as text
from .native_physical_click_consumer import DesktopWitness
from .native_window_discovery_consumer import (
    TITLES, Recorder, call, read_observation, require, switch_facts, witness_log,
)

MODIFIERS = ['ctrl', 'shift']
DOWNS = [(0x11, 0x1D, False, True), (0x10, 0x2A, False, True)]
UPS = [(*key[:3], False) for key in reversed(DOWNS)]
F8 = scoped.pair(0x77, 0x42)
CHECKED = (0x10, 0x11, 0x76, 0x77, 0x78, 0xA0, 0xA1, 0xA2, 0xA3)
OWED = [0x10, 0x11, 0xA0, 0xA2]
FALLBACK_REASON = 'FlaUI bridge required for scoped key sequence. The pywinauto backend cannot prove held modifiers across keys.'
FALLBACK_CALLS = (
    (scoped.TOOL, {'automation_id': scoped.EDITOR, 'modifiers': ['ctrl'], 'keys': ['{RETURN}']}),
    (held.HOLD, {'modifiers': ['ctrl']}), (held.GET, {}), (held.RELEASE, {'modifiers': ['ctrl']}),
)


def backend_refusal(reply, side):
    if reply.name == held.GET:
        require(not reply.error and reply.body == {'modifiers': []}, 'bridge-less modifier ledger is not empty')
    elif reply.name == scoped.TOOL:
        require(not reply.error and reply.body.get('status') == 'BLOCKED' and reply.body.get('unsupported') is True and
                reply.body.get('backend') == 'pywinauto' and reply.body.get('reason') == FALLBACK_REASON,
                f'wrong scoped fallback envelope: {reply.envelope}')
    else:
        reason = f'FlaUI bridge required for {reply.name[3:]}. The pywinauto backend does not track persistent modifier state.'
        require(reply.error == reason, f'wrong {side} modifier fallback envelope: {reply.envelope}')


def scope_loss(before, failure, pending, recovered):
    early, failed, late, final = (row['keyboard'] for row in (before, failure, pending, recovered))
    hwnd, sibling = early['hwnd'], early['sibling']['hwnd']
    pid, birth = before['pid'], before['birth']
    require(all((row['pid'], row['birth'], row['keyboard']['hwnd'], row['keyboard']['sibling']['hwnd']) ==
                (pid, birth, hwnd, sibling) and row['owners'] == [pid, pid] and row['roots'] == [int(hwnd), int(sibling)]
                for row in (before, failure, pending, recovered)) and hwnd != sibling,
            'substituted original or sibling window lifetime')
    require([row['foreground'] for row in (before, failure, pending, recovered)] == [int(hwnd), int(sibling), int(sibling), int(hwnd)] and
            [row['foreground'] for row in (early, failed, late, final)] == [hwnd, sibling, sibling, hwnd] and
            [row['pressed'] for row in (before, failure, pending, recovered)] == [[], OWED, OWED, []],
            'independent foreground or sided modifier state disagrees with the required transition')
    prefix = scoped.suffix(early['packets'], failed['packets'])
    released = scoped.suffix(late['packets'], final['packets'])
    require(scoped.transitions(prefix, hwnd) == DOWNS + F8 and scoped.transitions(released, hwnd) == UPS and
            failed == late and early['scopeLoss'] is None and
            all(row['sibling']['packets'] == early['sibling']['packets'] == [] for row in (failed, late, final)) and
            all(row['text'] == early['text'] and row['nextText'] == early['nextText'] for row in (failed, late, final)),
            'scope loss did not preserve exactly one prefix and owe only the two reverse releases')
    trigger = failed['scopeLoss']
    require(trigger and trigger == final['scopeLoss'] and trigger['ordinal'] == len(failed['packets']) and
            trigger['packetTick'] == prefix[-1]['observedMs'] <= trigger['transitionTick'] <= released[0]['observedMs'] and
            (trigger['before'], trigger['after'], trigger['originalRoot'], trigger['siblingRoot']) == (hwnd, sibling, hwnd, sibling) and
            trigger['originalPid'] == trigger['siblingPid'] == pid and trigger['focus'] == 'ScopedKeysSiblingOnly' and
            all(packet['focus'] == text.NEXT for packet in prefix) and
            all(packet['foreground'] == hwnd for packet in prefix + released),
            'no original signed F8-up transition into the pre-created sibling before release')


async def editor(wire, fixture, directory, decoy_directory, framework, side, *, profile):
    async def complete(record, observe, foreign, birth, hwnd, before):
        if profile == 'fallback':
            decoy = await foreign('backend-before')
            for tool, args in FALLBACK_CALLS:
                reply = await call(wire, tool, args)
                backend_refusal(reply, side)
                require(await observe('backend-' + tool, fresh=True) == before, f'{tool}: fallback changed the receiver')
                record.record('tool:' + tool, 'Bridge-less limitation observed without a receiver effect', {}, [reply])
            text.unchanged_decoy(decoy, await foreign('backend-after'))
            return

        selected = await call(wire, 'ui_switch_window', {'name': TITLES['main']})
        require(switch_facts(selected).get('title') == TITLES['main'], 'the original window was not explicitly selected')
        before = await observe('original-selected', lambda row: (row.get('sibling') or {}).get('topology') is not None, fresh=True)
        with DesktopWitness() as desktop:
            async def sample(label, **options):
                keyboard = await observe(label + '-receiver', fresh=True, **options)
                sibling = int(keyboard['sibling']['hwnd'])
                handles = [int(hwnd), sibling]
                proof = {'keyboard': keyboard, 'pid': birth[0], 'birth': birth[1], 'foreground': desktop.foreground(),
                         'owners': [desktop.owner(handle) for handle in handles],
                         'roots': [desktop.user.GetAncestor(handle, 2) for handle in handles],
                         'pressed': [key for key in CHECKED if desktop.user.GetAsyncKeyState(key) < 0]}
                witness_log(directory, label, proof, next_request=wire.next_id)
                return proof

            decoy = await foreign('focus-refusal-before')
            wrong = await sample('wrong-focus-before', action='keyboard-sibling-foreground')
            require(wrong['foreground'] == int(before['sibling']['hwnd']) and wrong['pressed'] == [] and
                    wrong['keyboard']['scopeLoss'] is None and wrong['keyboard']['packets'] == before['packets'],
                    'the sibling was not foreground without scoped debt')
            refused = await call(wire, text.FOCUSED, {'keys': 'wrong'})
            require(refused.error == 'The selected window does not own the current keyboard focus.' and
                    await sample('wrong-focus-refused') == wrong, 'focused input reached an unselected window or refused for another reason')
            brought = await call(wire, 'ui_bring_to_front')
            back = await sample('wrong-focus-restored')
            require(not brought.error and brought.body.get('activated') is True and back['foreground'] == int(hwnd) and
                    back['pressed'] == [] and back['keyboard']['packets'] == before['packets'] and
                    not back['keyboard']['sibling']['packets'], 'foreground restoration without debt changed the input stream')
            text.unchanged_decoy(decoy, await foreign('focus-refusal-after'))
            record.record('focused-refusal', 'Focused input refused with a different original-process window in foreground', {}, [selected, refused, brought])

            refused_sibling = await call(wire, scoped.TOOL, {'xpath': "//*[@AutomationId='ScopedKeysSiblingOnly']",
                                         'keys': ['F8'], 'modifiers': []})
            require(not refused_sibling.error and refused_sibling.body.get('status') == 'FAIL' and
                    refused_sibling.body.get('sent_count') == 0 and
                    refused_sibling.body.get('reason') == 'The scoped key XPath did not identify the requested control.' and
                    await sample('sibling-selector-refused') == back, 'same-process sibling selector changed the receiver')
            record.record('sibling-refusal', 'Scoped XPath could not select the sibling of the owned original', {}, [refused_sibling])
            await scoped.journey(wire, fixture, directory, decoy_directory, framework, side,
                                 editor=(record, observe, foreign, birth, hwnd, back['keyboard'], sample))
            decoy = await foreign('scope-loss-before')
            start = await sample('scope-loss-before')
            require(start['foreground'] == int(hwnd) and start['pressed'] == [], 'scope-loss case must start clean')
            reply = await call(wire, scoped.TOOL, {'automation_id': text.NEXT, 'keys': ['F8', 'F9'], 'modifiers': MODIFIERS})
            failure = await sample('scope-loss-reply')
            require(not reply.error and reply.body.get('status') == 'FAIL' and reply.body.get('sent_keys') == ['F8'] and
                    reply.body.get('sent_count') == 1 and reply.body.get('unreleased_keys') == MODIFIERS and
                    reply.body.get('release_result', {}).get('released') is False, f'wrong owed-release reply: {reply.envelope}')
            pending = await sample('scope-loss-before-recovery')
            restore = await call(wire, 'ui_bring_to_front')
            recovered = await sample('scope-loss-recovered')
            require(not restore.error and restore.body.get('activated') is True and
                    restore.body.get('scoped_key_release') == {'released': True, 'unreleased_keys': []},
                    f'same owner did not acknowledge exact recovery: {restore.envelope}')
            scope_loss(start, failure, pending, recovered)
            require(await sample('scope-loss-settled') == recovered, 'settled input replayed after recovery')
            text.unchanged_decoy(decoy, await foreign('scope-loss-after'))
            record.record('scope-loss', 'Original signed prefix, real sibling foreground, and same-owner reverse release', {}, [reply, restore])
    return await text.journey(wire, fixture, directory, decoy_directory, framework, side, profile=profile, qualification=complete)


async def released_fallback(wire, fixture, directory, decoy_directory, framework, side):
    from .native_window_discovery_consumer import DecoyOracle

    require(side == 'reference', 'the fallback reference must be the separately installed wheel')
    start = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                      'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False,
                      'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_SCOPED_KEYS': '1'}})
    require(not start.error and start.body.get('success') is True, 'released fallback fixture did not start')
    oracle = text.KeyboardSnapshotOracle(directory)
    decoy = DecoyOracle(decoy_directory)

    async def sample(label):
        import asyncio

        number = oracle.send('snapshot-sample')
        async with asyncio.timeout(8):
            while not (row := read_observation(directory)) or row.get('seq') != number:
                await asyncio.sleep(.025)
        require(row['appliedActions'][-1:] == ['snapshot-sample'] and not row['rejections'], 'reference sample was not acknowledged')
        witness_log(directory, label, row, next_request=wire.next_id)
        return row

    before = await sample('reference-before')
    owner = await call(wire, 'get_debug_state')
    require(not owner.error and owner.body.get('debuggeePid') == before['pid'], 'released fallback does not own the receiver')
    _, other = await decoy.bracket()
    require(other['pid'] != before['pid'], 'released fallback decoy is not independent')
    witness_log(decoy_directory, 'reference-before', other, next_request=wire.next_id)
    record = Recorder(framework, side, 'fallback')
    for tool, args in FALLBACK_CALLS:
        reply = await call(wire, tool, args)
        backend_refusal(reply, side)
        after = await sample('reference-' + tool)
        require((after['pid'], after['processStartTicks'], after['keyboard']) ==
                (before['pid'], before['processStartTicks'], before['keyboard']), f'{tool}: released fallback changed the receiver')
        record.record('tool:' + tool, 'Released backend limitation without receiver input', {}, [reply])
    _, last = await decoy.bracket()
    text.unchanged_decoy(other, last)
    witness_log(decoy_directory, 'reference-after', last, next_request=wire.next_id)
    return record
