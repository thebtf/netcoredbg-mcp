"""Exercise and replay the installed editor's original-window keyboard boundary."""

import asyncio
import re
from dataclasses import dataclass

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


SIBLING_ARGS = scoped.arguments({'xpath': "//*[@AutomationId='ScopedKeysSiblingOnly']"}, ['F8'])
LOSS_ARGS = scoped.arguments({'automation_id': text.NEXT}, ['F8', 'F9'], MODIFIERS)


@dataclass(frozen=True)
class SelectorDelivery:
    recipient: str
    appended_text: str = ''


@dataclass(frozen=True)
class SelectorRefusal:
    reason: str


@dataclass(frozen=True)
class SelectorCase:
    label: str
    tool: str
    field: str
    selector: dict[str, str]
    prior_focus: str
    native: SelectorDelivery | SelectorRefusal
    wheel: SelectorDelivery | SelectorRefusal
    comparison: str
    profile: str = 'primary'
    keystroke: str = '{F7}'

    def focus_arguments(self, previous):
        require(previous['foreground'] == previous['hwnd'], f'{self.label}: original keyboard window was not foreground')
        return None if previous['focus'] == self.prior_focus else {'automation_id': self.prior_focus}

    def arguments(self, before):
        if self.tool == text.TARGETED:
            selector = self.selector if self.field in self.selector else {**self.selector, 'name': text.fallback_document_title(before)}
            return {**selector, 'keys': self.keystroke}
        return scoped.arguments(self.selector, ['F7'])

    @property
    def before(self):
        return self.label + '-before'

    @property
    def after(self):
        return self.label + '-after'

    @property
    def group(self):
        return 'selector:' + self.label


_EDITOR_PACKET = SelectorDelivery(scoped.EDITOR)
_NEXT_PACKET = SelectorDelivery(text.NEXT)
_TEXT_REFUSAL = SelectorRefusal('The requested control is not a verified keyboard recipient in the selected window.')
_WRONG_XPATH = {'automation_id': scoped.EDITOR, 'xpath': f"//*[@AutomationId='{text.NEXT}']"}
SELECTOR_CASES = (
    SelectorCase('targeted-name', text.TARGETED, 'name', {'name': text.EDITOR_LABEL}, text.NEXT,
                 _EDITOR_PACKET, _NEXT_PACKET,
                 'Native selects the named editor. The wheel bridge ignores name and sends to the prior focus.'),
    SelectorCase('targeted-root', text.TARGETED, 'root_id', {'automation_id': scoped.EDITOR, 'root_id': text.NEXT}, text.NEXT,
                 _TEXT_REFUSAL, _EDITOR_PACKET,
                 'Native refuses an editor outside the requested subtree. The wheel bridge ignores root_id and follows the exact ID.'),
    SelectorCase('targeted-xpath', text.TARGETED, 'xpath', _WRONG_XPATH, text.NEXT, _TEXT_REFUSAL, _EDITOR_PACKET,
                 'Native refuses disagreeing ID and XPath. The wheel bridge ignores XPath and follows the exact ID.'),
    SelectorCase('scoped-name', scoped.TOOL, 'name', {'name': text.EDITOR_LABEL}, text.NEXT,
                 _EDITOR_PACKET, _EDITOR_PACKET, 'Both peers move focus to the named editor and deliver F7 there.'),
    SelectorCase('scoped-root', scoped.TOOL, 'root_id', {'root_id': text.NEXT}, scoped.EDITOR,
                 _NEXT_PACKET, _NEXT_PACKET, 'Both peers select the second editor by root_id alone and deliver F7 there.'),
    SelectorCase('scoped-xpath', scoped.TOOL, 'xpath', _WRONG_XPATH, text.NEXT,
                 SelectorRefusal('The scoped key XPath did not identify the requested control.'), _EDITOR_PACKET,
                 'Native refuses disagreeing ID and XPath. The wheel scoped bridge ignores XPath and follows the exact ID.'),
    SelectorCase('fallback-linked-root-miss', text.TARGETED, 'root_id', {'automation_id': scoped.EDITOR, 'root_id': text.NEXT}, text.NEXT,
                 _TEXT_REFUSAL, SelectorRefusal('timed out'),
                 'Both bridge-less peers refuse the editor in a different subtree before key delivery.', profile='fallback'),
    SelectorCase('fallback-linked-root', text.TARGETED, 'root_id', {'automation_id': scoped.EDITOR, 'root_id': 'ScopedRoot'}, text.NEXT,
                 SelectorDelivery(scoped.EDITOR, 'r'), SelectorDelivery(scoped.EDITOR, 'r'),
                 'Both bridge-less peers type r under the verified content root. The other existing root is refused.',
                 profile='fallback', keystroke='r'),
    SelectorCase('fallback-document-name', text.TARGETED, 'name', {'control_type': 'Edit'}, text.NEXT,
                 _EDITOR_PACKET, _EDITOR_PACKET,
                 'Both bridge-less peers target the editor by its current document title and send End there, not to the prior focus.',
                 profile='fallback', keystroke='{END}'),
)


def check_selector_focus(case, reply, previous, before):
    require((reply is None or not reply.error and reply.body.get('focused') is True) and
            before == {**previous, 'focus': case.prior_focus}, f'{case.label}: failed to establish contrasting focus without input')


def check_selector_effect(case, side, reply, before, after):
    effect = case.native if side == 'candidate' else case.wheel
    if isinstance(effect, SelectorRefusal):
        if case.tool == text.TARGETED:
            text.check_refusal(reply, before, after, error=effect.reason)
        else:
            scoped.check_scoped_reply(reply, 'FAIL', [])
            require(reply.body.get('reason') == effect.reason and reply.body.get('final_held_modifiers') == [] and
                    'focused' not in reply.body and after == before, f'{case.label}: selector did not refuse before dispatch')
        return
    if case.tool == text.TARGETED:
        expected = ({'sent': True, 'keys': case.keystroke, 'method': 'bridge'} if case.profile == 'primary' else
                    {'sent': case.keystroke, 'method': 'element_search'})
        require(not reply.error and reply.body == expected, f'{case.label}: wrong targeted reply: {reply.envelope}')
    else:
        scoped.check_scoped_reply(reply, 'PASS', ['F7'])
        focus = reply.body.get('focused', {})
        require(focus.get('automationId') == effect.recipient and focus.get('foreground_verified') is True and
                focus.get('target_focus_verified') is True and reply.body.get('final_held_modifiers') == [] and
                reply.body.get('release_result', {}).get('released') is True, f'{case.label}: unconfirmed scoped recipient or release')
    if case.profile == 'fallback' and side == 'reference':
        packets = scoped.suffix(before['packets'], after['packets'])
        vk = 0xE7 if effect.appended_text else 0x23
        require([(row['vk'], row['down']) for row in packets] == [(vk, True), (vk, False)] and
                all(packet['hwnd'] == before['hwnd'] and packet['focus'] == effect.recipient for packet in packets),
                f'{case.label}: released typing missed its original recipient')
    else:
        edges = (text.unicode_pairs(effect.appended_text) if effect.appended_text else
                 scoped.pair(0x23, 0x4F, True) if case.keystroke == '{END}' else scoped.pair(0x76, 0x41))
        packets = text.received(before, after, effect.recipient, edges)
    expected = dict(before, focus=effect.recipient, packets=after['packets'], text=before['text'] + effect.appended_text)
    if effect.appended_text:
        before_end = len(before['text'].encode('utf-16-le')) // 2
        after_end = len(expected['text'].encode('utf-16-le')) // 2
        for field, initial, final in (
            ('caretIndex', before_end, after_end), ('selectionStart', before_end, after_end), ('selectionLength', 0, 0)
        ):
            require(type(before.get(field)) is int and before[field] == initial and type(after.get(field)) is int,
                    f'{case.label}: missing or invalid append {field} witness')
            expected[field] = final
    require(all(packet['foreground'] == before['hwnd'] for packet in packets) and after == expected,
            f'{case.label}: input changed unexpected state or left the original HWND')


async def capture_selectors(wire, record, directory, observe, foreign, side, profile, current):
    for case in SELECTOR_CASES:
        if case.profile != profile:
            continue
        focus_args = case.focus_arguments(current)
        focus = await call(wire, 'ui_set_focus', focus_args) if focus_args is not None else None
        before = await observe(case.before)
        check_selector_focus(case, focus, current, before)
        decoy = await foreign(case.before)
        reply = await call(wire, case.tool, case.arguments(before))
        effect = case.native if side == 'candidate' else case.wheel
        acknowledged = not reply.error and (case.tool == text.TARGETED or reply.body.get('status') == 'PASS')
        if acknowledged and isinstance(effect, SelectorDelivery):
            async with asyncio.timeout(8):
                while True:
                    keyboard = (read_observation(directory) or {}).get('keyboard', {})
                    if (len(keyboard.get('packets', ())) >= len(before['packets']) + 2 and
                            keyboard.get('text') == before['text'] + effect.appended_text):
                        break
                    await asyncio.sleep(.025)
        after = await observe(case.after)
        check_selector_effect(case, side, reply, before, after)
        text.unchanged_decoy(decoy, await foreign(case.after))
        record.record(case.group, 'Exact selector reply and original receiver and decoy effects', {}, [reply])
        current = after
    return current


def check_selection(reply):
    require(not reply.error and switch_facts(reply).get('title') == TITLES['main'], 'the original window was not explicitly selected')


def check_wrong_focus_start(before, wrong):
    sibling = before['sibling']['hwnd']
    require(all(wrong['keyboard'][key] == before[key] for key in ('text', 'nextText')) and
            wrong['foreground'] == int(sibling) and wrong['pressed'] == [] and
            wrong['keyboard']['foreground'] == sibling and wrong['keyboard']['focus'] == 'ScopedKeysSiblingOnly' and
            wrong['keyboard']['scopeLoss'] is None and wrong['keyboard']['packets'] == before['packets'],
            'the sibling was not foreground without scoped debt')


def check_wrong_focus_refusal(refused, wrong, after):
    text.check_refusal(refused, wrong, after, error='The selected window does not own the current keyboard focus.')


def check_focus_restored(brought, before, restored):
    report = brought.body
    hwnd, pid = int(before['hwnd']), restored['pid']
    activated, api = report.get('activated'), report.get('activation_api_result')
    require(not brought.error and report.get('activation_requested') is True and
            report.get('activation_attempted') is True and type(api) is bool and
            (activated is True or activated is False and api is True) and
            report.get('hwnd') == hwnd and report.get('foreground_matches_target') is True and
            report.get('target') == {'hwnd': hwnd, 'expected_pid': pid, 'observed_pid': pid} and
            report.get('foreground') == {'hwnd': hwnd, 'pid': pid} and report.get('stealth_mode') is False and
            'scoped_key_release' not in report,
            'foreground restoration without debt did not report one request to the original window')
    keyboard = restored['keyboard']
    require(restored['foreground'] == hwnd and keyboard['hwnd'] == keyboard['foreground'] == before['hwnd'] and
            restored['owners'] == [pid, pid] and restored['roots'] == [hwnd, int(before['sibling']['hwnd'])] and
            keyboard['sibling']['hwnd'] == before['sibling']['hwnd'] and restored['pressed'] == [] and
            keyboard['scopeLoss'] is None and keyboard['packets'] == before['packets'] and
            not keyboard['sibling']['packets'] and all(keyboard[key] == before[key] for key in ('text', 'nextText')),
            'foreground restoration without debt changed the recipient or input stream')


def check_sibling(reply, before, after):
    scoped.check_scoped_reply(reply, 'FAIL', [])
    require(reply.body.get('reason') == 'The scoped key XPath did not identify the requested control.' and
            'focused' not in reply.body and after == before, 'same-process sibling selector changed the receiver')


def check_scope_debt(reply):
    scoped.check_scoped_reply(reply, 'FAIL', ['F8'])
    release = reply.body.get('release_result', {})
    blocked = 'Only the original foreground window can receive the owed key up.'
    require(reply.body.get('reason') == scoped.FOCUS_CHANGED and
            reply.body.get('unreleased_keys') == reply.body.get('final_held_modifiers') ==
            reply.body.get('held_modifiers_during_sequence') == MODIFIERS and
            release == {'released': False, 'modifiers': MODIFIERS,
                        'failures': ['shift: ' + blocked, 'ctrl: ' + blocked]}, f'wrong owed-release reply: {reply.envelope}')


def check_scope_recovery(reply):
    require(not reply.error and reply.body.get('activated') is True and
            reply.body.get('scoped_key_release') == {'released': True, 'unreleased_keys': []},
            f'same owner did not acknowledge exact recovery: {reply.envelope}')


def check_fallback_effect(reply, side, before, after):
    backend_refusal(reply, side)
    require(after == before, f'{reply.name}: fallback changed the receiver')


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


async def editor(wire, fixture, directory, decoy_directory, framework, side, *, profile, selectors=False):
    async def complete(record, observe, foreign, birth, hwnd, before):
        async def run_selectors(current):
            async def fresh(label):
                return await observe(label, fresh=True)

            current = await capture_selectors(wire, record, directory, fresh, foreign, side, profile, current)
            require(await fresh('selectors-settled') == current, 'original editor received input after the final selector call')

        if profile == 'fallback':
            decoy = await foreign('backend-before')
            for tool, args in FALLBACK_CALLS:
                reply = await call(wire, tool, args)
                check_fallback_effect(reply, side, before, await observe('backend-' + tool, fresh=True))
                record.record('tool:' + tool, 'Bridge-less limitation observed without a receiver effect', {}, [reply])
            text.unchanged_decoy(decoy, await foreign('backend-after'))
            if selectors:
                await run_selectors(before)
            return

        selected = await call(wire, 'ui_switch_window', {'name': TITLES['main']})
        check_selection(selected)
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
            check_wrong_focus_start(before, wrong)
            refused = await call(wire, text.FOCUSED, {'keys': 'wrong'})
            check_wrong_focus_refusal(refused, wrong, await sample('wrong-focus-refused'))
            brought = await call(wire, 'ui_bring_to_front')
            back = await sample('wrong-focus-restored')
            check_focus_restored(brought, before, back)
            text.unchanged_decoy(decoy, await foreign('focus-refusal-after'))
            record.record('focused-refusal', 'Focused input refused with a different original-process window in foreground', {}, [selected, refused, brought])

            refused_sibling = await call(wire, scoped.TOOL, SIBLING_ARGS)
            check_sibling(refused_sibling, back, await sample('sibling-selector-refused'))
            record.record('sibling-refusal', 'Scoped XPath could not select the sibling of the owned original', {}, [refused_sibling])
            await scoped.journey(wire, fixture, directory, decoy_directory, framework, side,
                                 editor=(record, observe, foreign, birth, hwnd, back['keyboard'], sample))
            decoy = await foreign('scope-loss-before')
            start = await sample('scope-loss-before')
            require(start['foreground'] == int(hwnd) and start['pressed'] == [], 'scope-loss case must start clean')
            reply = await call(wire, scoped.TOOL, LOSS_ARGS)
            failure = await sample('scope-loss-reply')
            check_scope_debt(reply)
            pending = await sample('scope-loss-before-recovery')
            restore = await call(wire, 'ui_bring_to_front')
            recovered = await sample('scope-loss-recovered')
            check_scope_recovery(restore)
            scope_loss(start, failure, pending, recovered)
            require(await sample('scope-loss-settled') == recovered, 'settled input replayed after recovery')
            text.unchanged_decoy(decoy, await foreign('scope-loss-after'))
            record.record('scope-loss', 'Original signed prefix, real sibling foreground, and same-owner reverse release', {}, [reply, restore])
        if selectors:
            await run_selectors(recovered['keyboard'])
    return await text.journey(wire, fixture, directory, decoy_directory, framework, side, profile=profile, qualification=complete)


def wheel_steps(primary):
    targeted = text.TARGET_TEXT if primary else '{NUMPADENTER}'
    batch = {'automation_id': scoped.EDITOR, 'keys': ['{ENTER}', '', '{NUMPADENTER}']}
    if not primary:
        batch['delay_ms'] = 70
    selector = {'automation_id': scoped.EDITOR} if primary else {'automation_id': scoped.EDITOR, 'control_type': 'Edit'}
    steps = [('wheel-targeted', text.TARGETED, {**selector, 'keys': targeted})]
    if primary:
        steps.append(('wheel-scoped', scoped.TOOL, scoped.arguments({'automation_id': scoped.EDITOR}, ['{numpadenter}'])))
        steps.extend((f'wheel-shortcut-{chord}', text.TARGETED, {'automation_id': scoped.EDITOR, 'keys': chord})
                     for chord in ('^S', '^s'))
    steps.extend((
        ('wheel-batch', text.BATCH, batch),
        ('wheel-focus', 'ui_set_focus', {'automation_id': text.NEXT}),
        ('wheel-focused', text.FOCUSED, {'keys': text.FOCUSED_TEXT if primary else '{F7}'}),
    ))
    if primary:
        steps.extend((
            ('wheel-menu-closed', 'ui_find_element', scoped.CHILD_SELECTOR),
            ('wheel-menu-open', scoped.TOOL, scoped.arguments(scoped.MENU_SELECTOR, ['ENTER'])),
            ('wheel-menu-child', 'ui_find_element', scoped.CHILD_SELECTOR),
            ('wheel-menu-invoked', 'ui_invoke', scoped.CHILD_SELECTOR),
        ))
    return steps


def wheel_group(label, tool):
    if label == 'wheel-focus':
        return text.FOCUSED
    if label.startswith('wheel-menu-'):
        return scoped.TOOL
    return tool


def check_legacy_keypad_failure(reply, before, after, *, recipient):
    error = rf'Cannot send keys to {recipient}: SendInput failed for NUMPADENTER down: Win32 error [0-9]+'
    require(re.fullmatch(error, reply.error or '') is not None and after == before,
            'legacy keypad failure must match the frozen wheel and deliver no input')


def check_wheel_step(label, reply, before, after, primary):
    require(after['hwnd'] == after['foreground'] == before['hwnd'], 'released keys left the original foreground')
    if label == 'wheel-targeted' and primary:
        text.check_targeted(reply, before, after, primary)
    elif label == 'wheel-targeted':
        check_legacy_keypad_failure(reply, {**before, 'focus': scoped.EDITOR}, after, recipient='element')
    elif label == 'wheel-batch' and not primary:
        check_legacy_keypad_failure(reply, before, after, recipient='focused element')
    elif label == 'wheel-scoped':
        scoped.check_keypad(reply, before, after)
        require(reply.body['final_held_modifiers'] == [] and reply.body['release_result'] == {'released': True, 'modifiers': []},
                'released scoped keypad did not confirm cleanup')
    elif label.startswith('wheel-shortcut-'):
        chord = reply.arguments['keys']
        require(not reply.error and reply.body == {'sent': True, 'keys': 'Ctrl+' + chord[1:], 'method': 'bridge'} and
                after['shortcutCommands'] == [before['shortcutCommands'][0] + 1, 0] and
                all(after[field] == before[field] for field in ('text', 'nextText')), 'released bridge did not deliver plain Ctrl+S')
        text.received(before, after, scoped.EDITOR, [held.CTRL_DOWN, *scoped.pair(0x53, None), held.CTRL_UP])
    elif label == 'wheel-menu-closed':
        scoped.check_menu_closed(reply, before)
        require(after == before, 'closed popup lookup changed the released receiver')
    elif label == 'wheel-menu-open':
        scoped.check_menu_enter(reply, before, after)
    elif label == 'wheel-menu-child':
        scoped.check_menu_child(reply)
        require(after == before, 'open popup lookup changed the released receiver')
    elif label == 'wheel-menu-invoked':
        scoped.check_menu_invoke(reply, before, after)
    elif label == 'wheel-focus':
        text.check_focus(reply, before, after)
    elif label == 'wheel-focused' and primary:
        require(not reply.error and reply.body == {'sent': text.FOCUSED_TEXT, 'target': 'focused', 'method': 'bridge'} and
                after['nextText'] == text.FOCUSED_TEXT and after['text'] == before['text'], 'released focused text missed its recipient')
        text.received(before, after, text.NEXT, text.unicode_pairs(text.FOCUSED_TEXT))
    elif label == 'wheel-focused':
        require(not reply.error and reply.body == {'sent': '{F7}', 'target': 'focused'} and after == before,
                'released focused F7 must acknowledge without delivering input on the bridge-less wheel')
    else:
        delay = reply.arguments.get('delay_ms', 50)
        expected = {'sent': True, 'count': 2, 'method': 'bridge_batch', 'delay_ms': delay}
        require(label == 'wheel-batch' and not reply.error and reply.body == expected and after['nextText'] == before['nextText'] and
                after['text'].replace('\r\n', '\n') == before['text'].replace('\r\n', '\n') + '\n\n',
                'released batch did not produce both line breaks on the original editor')
        packets = text.received(before, after, scoped.EDITOR, scoped.pair(13, 0x1C) + scoped.pair(13, 0x1C, True))
        gaps = text.batch_gaps_ms(packets, (0, 2))
        require(gaps[0] >= delay - 5, f'released batch ignored its delay: {gaps}')


async def released_fallback(wire, fixture, directory, decoy_directory, framework, side):
    return await released_editor(wire, fixture, directory, decoy_directory, framework, side, profile='fallback', paired=False)


async def released_editor(wire, fixture, directory, decoy_directory, framework, side, *, profile, paired=True):
    from .native_window_discovery_consumer import DecoyOracle

    require(side == 'reference' and framework == 'wpf' and directory != decoy_directory, 'wrong released editor cell')
    primary = profile == 'primary'
    start = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                      'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False,
                      'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_SCOPED_KEYS': '1',
                              **({'NATIVE_DISCOVERY_SHORTCUT_COMMANDS': '1'} if primary else {})}})
    require(not start.error and start.body.get('success') is True, 'released fallback fixture did not start')
    oracle = text.KeyboardSnapshotOracle(directory)
    decoy = DecoyOracle(decoy_directory)
    identity = None

    async def sample(label):
        nonlocal identity

        number = oracle.send('snapshot-sample')
        async with asyncio.timeout(8):
            while not (row := read_observation(directory)) or row.get('seq') != number:
                await asyncio.sleep(.025)
        require(row['appliedActions'][-1:] == ['snapshot-sample'] and not row['rejections'], 'reference sample was not acknowledged')
        observed = row['pid'], row['processStartTicks'], row['keyboard']['hwnd']
        if identity is None:
            identity = observed
        require(observed == identity, 'released editor substituted the receiver lifetime')
        witness_log(directory, label, row, next_request=wire.next_id)
        return row

    before = await sample('reference-before')
    owner = await call(wire, 'get_debug_state')
    require(not owner.error and owner.body.get('debuggeePid') == before['pid'], 'released fallback does not own the receiver')
    _, other = await decoy.bracket()
    require(other['pid'] != before['pid'], 'released fallback decoy is not independent')
    witness_log(decoy_directory, 'reference-before', other, next_request=wire.next_id)
    record = Recorder(framework, side, profile)
    current = before['keyboard']
    if paired:
        require(current['foreground'] == current['hwnd'] and not current['packets'], 'released editor did not start clean in foreground')
        grouped = {}
        for label, tool, args in wheel_steps(primary):
            reply = await call(wire, tool, args)
            after = (await sample(label))['keyboard']
            check_wheel_step(label, reply, current, after, primary)
            grouped.setdefault(wheel_group(label, tool), []).append(reply)
            current = after
        for tool, replies in grouped.items():
            record.record('tool:' + tool, 'Original wheel reply and owned editor effect', {}, replies)
    if not primary:
        for tool, args in FALLBACK_CALLS:
            reply = await call(wire, tool, args)
            after = await sample('reference-' + tool)
            check_fallback_effect(reply, side, current, after['keyboard'])
            record.record('tool:' + tool, 'Released backend limitation without receiver input', {}, [reply])
    if paired:
        async def fresh(label):
            return (await sample(label))['keyboard']

        async def foreign(label):
            _, row = await decoy.bracket()
            witness_log(decoy_directory, label, row, next_request=wire.next_id)
            return row

        current = await capture_selectors(wire, record, directory, fresh, foreign, side, profile, current)
        settled = await sample('wheel-editor-settled')
        require(settled['keyboard'] == current, 'released editor received input after the final call')
    _, last = await decoy.bracket()
    text.unchanged_decoy(other, last)
    witness_log(decoy_directory, 'reference-after', last, next_request=wire.next_id)
    return record
