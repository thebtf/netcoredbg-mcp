"""Capture one NCD-032 Windows ZIP through the installed MCP surface."""

import argparse
import asyncio
import json
import os
import re
import shutil
from functools import partial
from pathlib import Path, PureWindowsPath
from zipfile import ZipFile

from . import native_held_modifier_consumer as held
from . import native_keyboard_qualification_editor as keys
from . import native_scoped_keys_consumer as scoped
from . import native_text_keys_consumer as text
from . import native_theme_consumer as theme
from .installed_python_reference import DIGEST, RELEASE, fetch_wheel, install_reference, release_dependencies
from .native_pointer_qualification import MEMBERS, file_members, persist
from .native_replacement_bootstrap import unpack
from .native_replacement_verify import frozen, identity, load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_ui_qualification_pair import CARD as PAIRED_CARD
from .native_ui_qualification_pair import PLATFORM, PreparedPair, attachment_identity, staged_file
from .native_window_discovery_consumer import TITLES, Call
from .native_window_discovery_runner import capture_side, fixture_runtime
from .native_window_read_pair import drained

CARD = 'NCD-032'
THEME = 'ui_send_system_event'
TOOLS = (*text.TOOLS, scoped.TOOL, held.HOLD, held.GET, held.RELEASE, THEME)
CASES = ('AC-032-1', 'AC-032-2')
HEADER = ('card', 'sourceSha', 'platform', 'packageSha256', 'runnerImage', 'runId', 'attempt', 'jobId')
CLEANUP_CORRECTION = 'd34ddd85b42856e2dcee1112543330167510aa3c'
WPF_OBSERVER_CORRECTION = '050e6f9b55260ca3bf680473b6ccd79e2a701f9d'
DESCRIPTIONS = {
    text.TARGETED: 'Send text and named keys to a verified control in the selected window.',
    text.FOCUSED: 'Send text and named keys to the current verified focus without another selector search.',
    text.BATCH: 'Send ordered key strings to one verified receiver with a delay between nonempty entries.',
    scoped.TOOL: 'Send scoped keys while holding modifiers and report cleanup evidence. NUMPADENTER and ordinary ENTER use distinct scan-code flags.',
}
# Independent historical identities. Their original observations only describe those runs.
ORIGINALS = {
    'released-theme': ('16059897753', '87b6f4c598ff032df665025527a6a46a0d29fd4630063b4ce7be5b9727c1bf98',
                       47820753007, 146634351354, '9c14eeca1d989c43245661bb710ced3b3dc95a52'),
    'historic-delay': ('16083546187', 'abcd3f9f9974dbd78625057375589213a6a35ee47a19b8eb8e443be3e9c5ced1',
                       47871718491, 146812683988, 'e4655681123dbd1908662705bf0f8dcd40455bb9'),
    'historic-shortcuts': ('16083483523', '0d39871b3de1fe9da8d9dfdb7a548e77802fc39d61458c4243edae0be6fffda1',
                           47874926626, 146823957238, 'a6b6201e493b31a1ca3fdc49a5c1d29245079613'),
    'historic-retirement': ('16252999923', '5e3ca46a065084a50402bae8b67c4dcadbd9e30ff33f25ae136a70fa4480be66',
                            48240368803, 148085667295, 'ed89644abf3da51b3121bfeaa28fbcac18106c2c'),
}
STAGES = ('editor-primary', 'editor-fallback', 'editor-released', 'held-primary', 'theme-primary', 'theme-fallback')
SELECTOR_STAGES = ('editor-primary', 'editor-fallback', 'editor-wheel-primary', 'editor-wheel-fallback')
PAIRED_STAGES = (*SELECTOR_STAGES, 'editor-shortcut-fallback', 'editor-long-primary', 'editor-long-fallback',
                 'held-primary', 'held-wheel-primary', 'theme-primary', 'theme-fallback',
                 'theme-wheel-primary', 'theme-wheel-fallback')


def stage_route(stage):
    side = 'reference' if stage == 'editor-released' or '-wheel-' in stage else 'candidate'
    profile = 'primary' if stage.endswith('-primary') else 'fallback'
    prefix = ('fallback-' if profile == 'fallback' else '') + 'wpf-' + side
    return side, profile, prefix


def exchanges(frames, *, sequential=False):
    requests, replies, cancelled = {}, {}, {}
    active = None
    for frame in frames:
        row = json.loads(frame['text'])
        ident = row.get('id')
        require(row.get('jsonrpc') == '2.0', 'invalid original MCP frame')
        if frame['direction'] == 'sent':
            if row.get('method') == 'notifications/cancelled':
                request = row['params']['requestId']
                require(request in requests and request not in replies and request not in cancelled, 'unbound or repeated cancellation')
                require(not sequential or active == request, 'cancellation did not follow its original request')
                cancelled[request] = row
                active = None
            if ident is not None:
                require(type(ident) is int and ident not in requests, 'reused original MCP request id')
                require(not sequential or active is None, 'a new request preceded the original reply or cancellation')
                requests[ident] = row
                active = ident
        elif ident is not None:
            require(ident in requests and ident not in replies and ('result' in row) != ('error' in row), 'unbound or duplicate original MCP reply')
            require(not sequential or active == ident or ident in cancelled, 'reply did not follow its original request')
            replies[ident] = row
            if ident == active:
                active = None
    require(requests and set(requests) == set(replies) | set(cancelled), 'unaccounted original MCP request')
    return requests, replies, cancelled


def descriptors(requests, replies):
    tools = {}
    for ident, request in requests.items():
        if request['method'] == 'tools/list':
            for descriptor in replies[ident]['result']['tools']:
                name = descriptor['name']
                require(name not in tools, 'duplicate installed descriptor')
                tools[name] = descriptor
    require(set(TOOLS) <= tools.keys(), 'missing installed keyboard descriptor')
    return {name: tools[name] for name in TOOLS}


def frozen_profiles():
    catalog = frozen('catalog')['catalog']['tools']
    result = {tool: catalog[tool]['inputSchema']['properties'] for tool in TOOLS}
    require(sum(map(len, result.values())) == 21 and
            sum(len(catalog[tool]['inputSchema'].get('required', ())) for tool in TOOLS) == 8,
            'frozen keyboard operand coverage changed')
    return result, {tool: catalog[tool] for tool in TOOLS}


def compare_catalog(actual, expected, *, candidate):
    require(actual.keys() == expected.keys(), 'incomplete keyboard catalog')
    for name, released in expected.items():
        known_description = DESCRIPTIONS.get(name, released['description']) if candidate else released['description']
        require(actual[name] == {**released, 'description': known_description}, f'keyboard descriptor drift: {name}')


def retired_input_matches(last, terminal):
    # Closing the main window can activate and focus the decoy without delivering input.
    for section, inputs, focus in (
        ('events', {'key', 'mouse', 'invoke'}, {'activated', 'focus'}),
        ('childEvents', {'mouse'}, {'focus'}),
    ):
        before, after = last.get(section), terminal.get(section)
        if not isinstance(before, dict) or not isinstance(after, dict) or before.keys() != inputs | focus or before.keys() != after.keys():
            return False
        for field, previous in before.items():
            current = after[field]
            if type(previous) is not int or type(current) is not int or not 0 <= previous <= current:
                return False
            if field in inputs and previous != current:
                return False
    if 'keyboard' in terminal or 'keyboard' not in last:
        return last.get('keyboard', {}).get('packets') == terminal.get('keyboard', {}).get('packets')
    # A window-independent exit record has no editor. Bind it to the last live input sample.
    return (terminal.get('role') == last.get('role') == 'decoy' and terminal.get('exitRequested') is True
            and terminal.get('visible') is False and last['keyboard'].get('packets') == []
            and type(last.get('seq')) is int and type(terminal.get('seq')) is int
            and terminal.get('sampledSeq') == last.get('sampledSeq') == last['seq'] < terminal['seq'])


def check_decoy_exit(last, terminal):
    if 'keyboard' in terminal:
        text.unchanged_decoy(last, terminal)
        return
    require('keyboard' in last and retired_input_matches(last, terminal)
            and all(terminal[k] == last[k] for k in ('pid', 'processStartTicks', 'handle')),
            'incomplete or changed decoy at exit')


def stage_origin(root, stamp, stage, *, relative_to=None):
    folder = root / 'raw' / stage
    observed = load(folder / 'observations.json')
    require(load(folder / 'identity.json') == stamp, f'{stage}: evidence belongs to another qualification')
    side, profile, prefix = stage_route(stage)
    fallback = profile == 'fallback'
    originals = {kind: folder / f'{prefix}-{name}' for kind, name in (
        ('wire', 'wire.json'), ('fixture', 'fixture-witnesses.jsonl'), ('decoy', 'decoy-witnesses.jsonl'),
        ('processes', 'processes.json'), ('final', 'observation.json'), ('finalDecoy', 'decoy.json'),
    )}
    processes = load(originals['processes'])
    require(drained(processes), f'{stage}: process cleanup not proven')
    images = {str(PureWindowsPath(p)).casefold() for p in processes['peer']['images']}
    require(str(PureWindowsPath(stamp['stockDebugger'])).casefold() in images, f'{stage}: stock debugger did not serve')
    if side == 'candidate':
        originals['setup'] = folder / f'{prefix}-setup.json'
        originals['install'] = folder / 'install.json'
        setup = load(originals['setup'])['mcpServers']['netcoredbg']
        installation = stamp['installations']['fallback' if fallback else 'primary']
        extracted = load(originals['install'])
        require(extracted == {'host': installation['host'], 'hostSha256': stamp['hostSha256'],
                              'packageMembers': stamp['packageMembers'], 'bridgePresent': not fallback,
                              'bridgeBytes': str(PureWindowsPath(installation['host']).parent.parent / 'parked-verified-bridge.exe')
                              if fallback else installation['bridge']}, f'{stage}: wrong extracted package evidence')
        require(setup['command'] == installation['host'] and setup['args'] == ['--legacy-compat', '--project-from-cwd'] and
                setup['env'] == {'NETCOREDBG_PATH': stamp['stockDebugger'], **({'FLAUI_BRIDGE_PATH': installation['bridge']} if not fallback else {})} and
                str(PureWindowsPath(installation['host'])).casefold() in images and
                not any(PureWindowsPath(p).name.startswith(('python', 'pypy')) for p in images),
                f'{stage}: different effective native installation or Python served the session')
        require({p for p in images if PureWindowsPath(p).name == 'flauibridge.exe'} ==
                (set() if fallback else {str(PureWindowsPath(installation['bridge'])).casefold()}),
                f'{stage}: different bridge served the session')
    else:
        originals['install'] = root / 'reference/installed-wheel.json'
        expected_bridge = set() if fallback else {str(PureWindowsPath(stamp['releasedBridge'])).casefold()}
        require({p for p in images if PureWindowsPath(p).name == 'flauibridge.exe'} == expected_bridge and
                str(PureWindowsPath(stamp['releasedEntry'])).casefold() in images,
                'different executable or bridge served the released keyboard session')
    req, res, cancelled = exchanges(load(originals['wire']), sequential=True)
    operations = {ident: msg for ident, msg in req.items() if msg['method'] == 'tools/call'}
    require(operations, f'{stage}: missing original tool calls')
    if relative_to is not None:
        originals['identity'] = folder / 'identity.json'
        start = next(iter(operations.values()))['params']
        require(start['name'] == 'start_debug' and start['arguments']['program'] == stamp['fixture'] and
                start['arguments']['cwd'] == str(PureWindowsPath(stamp['fixture']).parent) and
                all(start['arguments'].get(key) is False for key in ('stealth_mode', 'stop_at_entry', 'pre_build')),
                f'{stage}: wrong staged fixture launch')
    fixture, decoy = (list(map(json.loads, originals[kind].read_text(encoding='utf-8').splitlines())) for kind in ('fixture', 'decoy'))
    require(originals['final'].is_file(), f'{stage}: missing final receiver observation')
    final, foreign = load(originals['final']), load(originals['finalDecoy'])
    fields = ('pid', 'processStartTicks', 'keyboard') if stage.startswith('editor-') else ('pid', 'processStartTicks')
    require(all(field in final for field in fields), f'{stage}: missing final receiver identity or keyboard observation')
    require(fixture and decoy and final['pid'] != foreign['pid'] == processes['decoy']['pid'] and
            final['processStartTicks'] != foreign['processStartTicks'] and
            all((row['observation']['pid'], row['observation']['processStartTicks']) == (foreign['pid'], foreign['processStartTicks'])
                for row in decoy), f'{stage}: missing or substituted independent decoy')
    for row in decoy:
        text.unchanged_decoy(decoy[0]['observation'], row['observation'])
    check_decoy_exit(decoy[-1]['observation'], foreign)
    for row in fixture:
        original = row['observation'].get('fixture', row['observation'])
        if stage.startswith('editor-') or 'pid' in original:
            require((original.get('pid'), original.get('processStartTicks', original.get('birth'))) ==
                    (final['pid'], final['processStartTicks']), f'{stage}: substituted original receiver')
        if stage.startswith('editor-'):
            keyboard = original['keyboard']
            require(keyboard['hwnd'] == final['keyboard']['hwnd'] and not (keyboard.get('sibling') or {}).get('packets'),
                    f'{stage}: substituted keyboard HWND or input reached the sibling')
    selectors = stamp.get('card') == PAIRED_CARD and stage in SELECTOR_STAGES
    call_ids = replay_stage(stage, StageProof(operations, res, cancelled, fixture, decoy), final, selectors=selectors)
    _check_final_effects(stage, fixture, final, selectors=selectors)
    indexed = {name: [pair['request']['id'] for pair in row['calls']] for name, row in observed.items()}
    expected = {name: [ident for ident in ids if ident not in cancelled] for name, ids in call_ids.items()}
    require(indexed == expected, f'{stage}: evidence index does not name the replayed original calls')
    for row in observed.values():
        for pair in row['calls']:
            ident = pair['request']['id']
            require(pair['request'] == operations[ident] and pair['response'] == res[ident], 'observation does not match raw MCP exchange')
    return {'files': {name: path.relative_to(relative_to or root).as_posix() for name, path in originals.items()},
            'sha256': {name: sha256(path) for name, path in originals.items()}, 'calls': call_ids,
            'descriptors': descriptors(req, res), 'requests': operations,
            'receiverSamples': [{'label': row['label'], 'nextRequest': row['nextRequest']} for row in fixture],
            'decoySamples': [{'label': row['label'], 'nextRequest': row['nextRequest']} for row in decoy]}


def sample(journal, label):
    matches = [row['observation'] for row in journal if row['label'] == label]
    require(len(matches) == 1, f'missing or repeated original receiver bracket: {label}')
    return matches[0]


def _same_key_history(before, after):
    return before == after or (len(before) == len(after) and all(
        {k: v for k, v in early.items() if k != 'observedMs'} == {k: v for k, v in late.items() if k != 'observedMs'}
        for early, late in zip(before, after)
    ))


def _check_final_effects(stage, journal, final, *, selectors=False):
    last_fallback_tool = keys.FALLBACK_CALLS[-1][0]
    label = {
        'editor-primary': 'scope-loss-settled-receiver',
        'editor-fallback': f'backend-{last_fallback_tool}',
        'editor-released': f'reference-{last_fallback_tool}',
        'editor-wheel-primary': 'wheel-editor-settled', 'editor-wheel-fallback': 'wheel-editor-settled',
        'editor-long-primary': 'long-batch-settled', 'editor-long-fallback': 'long-batch-settled',
        'editor-shortcut-fallback': 'shortcut-settled',
        'held-primary': held.GET_AFTER_EXTERNAL.label, 'held-wheel-primary': 'settled',
        'theme-primary': 'theme-restored', 'theme-wheel-primary': 'theme-restored',
        'theme-fallback': 'theme-refused-settled', 'theme-wheel-fallback': 'theme-refused-settled',
    }[stage]
    if selectors and stage in ('editor-primary', 'editor-fallback'):
        label = 'selectors-settled'
    settled = sample(journal, label)
    if stage.startswith('held-'):
        settled = settled['fixture']
    require(all(settled.get(field) == final[field] for field in ('pid', 'processStartTicks')),
            f'{stage}: final receiver lifetime does not match the last bracket')
    if stage.startswith('editor-'):
        before, after = settled['keyboard'], final['keyboard']
        effects = ('hwnd', 'text', 'nextText', 'submenuOpen', 'submenuInvocations', 'shortcutCommands')
        require(all(field in after and after[field] == before[field] for field in effects) and
                'packets' in after and _same_key_history(before['packets'], after['packets']) and 'sibling' in after,
                f'{stage}: final keyboard effects changed or are missing')
        early_sibling, late_sibling = before['sibling'], after['sibling']
        require((early_sibling is None and late_sibling is None) or
                (early_sibling is not None and late_sibling is not None and early_sibling['hwnd'] == late_sibling.get('hwnd') and
                 'packets' in late_sibling and _same_key_history(early_sibling['packets'], late_sibling['packets'])),
                f'{stage}: final sibling effects changed or are missing')
    elif stage.startswith('held-'):
        held.check_final_effects(settled, final)
    else:
        require(final.get('theme') == settled['theme'], f'{stage}: final receiver theme changed or is missing')


class StageProof:
    """At each journal bracket, nextRequest names the first operation not yet sent."""

    def __init__(self, operations, replies, cancelled, fixture, decoy):
        self.operations = operations
        self.replies = replies
        self.cancelled = cancelled
        self.fixture = fixture
        self.decoy = decoy
        self.groups = {}
        self.sampled = (set(), set())
        self.fresh_seq = 0
        self.next_id = next(iter(operations))
        require(list(operations) == list(range(self.next_id, self.next_id + len(operations))),
                'original tool request IDs are not contiguous and ordered')
        for journal in (fixture, decoy):
            ids = [row['nextRequest'] for row in journal]
            require(all(type(ident) is int and ident in operations for ident in ids) and ids == sorted(ids),
                    'original receiver samples have unordered or unbound request brackets')

    def take(self, tool, arguments=None, *, abandon=False):
        ident = self.next_id
        request = self.operations.get(ident, {})
        params = request.get('params', {})
        require(params.get('name') == tool and (arguments is None or params.get('arguments') == arguments) and
                (ident in self.cancelled) == abandon, f'wrong original {tool} dispatch at request {ident}')
        self.next_id += 1
        if abandon:
            return ident
        return Call(tool, params['arguments'], request, self.replies[ident])

    def record(self, label, *calls):
        self.groups[label] = [reply if type(reply) is int else reply.request['id'] for reply in calls]

    def observe(self, label, *, foreign=False):
        journal = self.decoy if foreign else self.fixture
        observation = sample([row for row in journal if row['nextRequest'] == self.next_id], label)
        self.sampled[foreign].add((label, self.next_id))
        return observation

    def keyboard(self, label, *, fresh=False):
        row = self.observe(label)
        if fresh:
            action = 'keyboard-sibling-foreground' if label == 'wrong-focus-before-receiver' else 'snapshot-sample'
            seq = row['seq']
            require(type(seq) is int and seq > self.fresh_seq and row['appliedActions'][-1:] == [action] and
                    all(r['seq'] != seq for r in row['rejections']), f'{label}: the original fixture did not acknowledge a fresh snapshot')
            self.fresh_seq = seq
        return row['keyboard']

    def physical(self, label):
        raw = self.observe(label + '-receiver')
        keyboard = self.keyboard(label + '-receiver', fresh=True)
        physics = self.observe(label)
        hwnd, sibling = int(keyboard['hwnd']), int(keyboard['sibling']['hwnd'])
        require((physics['pid'], physics['birth'], physics['keyboard']) == (raw['pid'], raw['processStartTicks'], keyboard) and
                physics['owners'] == [raw['pid'], raw['pid']] and physics['roots'] == [hwnd, sibling] and hwnd != sibling,
                f'{label}: independent desktop sample and original receiver disagree')
        return physics


def replay_text(proof, before, *, primary):
    other = proof.observe('text-before', foreign=True)
    targeted = []
    selector = text.targeted_selector(primary, True)
    if not primary:
        before = proof.keyboard('fallback-before-exact-id', fresh=True)
        require(before['foreground'] == before['hwnd'], 'the fallback receiver was not already foreground')
        lookup = proof.take('ui_find_element', {'automation_id': scoped.EDITOR, 'control_type': 'Edit'})
        text.check_fallback_editor(lookup)
        targeted.append(lookup)
    contradict = proof.take(text.TARGETED, {**selector, 'xpath': "//*[@AutomationId='ScopedKeysNext']", 'keys': 'wrong'})
    steady = proof.keyboard('contradictory-selector', fresh=True)
    text.check_refusal(contradict, before, steady)
    typed = proof.take(text.TARGETED, {**selector, 'keys': text.TARGET_TEXT})
    typed_state = proof.keyboard('targeted-text')
    text.check_targeted(typed, steady, typed_state, primary)
    targeted.extend((contradict, typed))
    if not primary:
        args = {'control_type': 'Edit', 'keys': '{END}'}
        label = proof.take(text.TARGETED, {**args, 'name': text.EDITOR_LABEL})
        refused = proof.keyboard('fallback-accessible-label-refusal', fresh=True)
        text.check_refusal(label, typed_state, refused,
                           error='The requested control is not a verified keyboard recipient in the selected window.')
        end = proof.take(text.TARGETED, {**args, 'name': text.fallback_document_title(refused)})
        typed_state = proof.keyboard('fallback-document-title-delivered')
        text.check_fallback_end_reply(end)
        text.check_fallback_end(refused, typed_state)
        targeted.extend((label, end))

    focus = proof.take('ui_set_focus', {'automation_id': text.NEXT})
    focus_state = proof.keyboard('focused-before')
    text.check_focus(focus, typed_state, focus_state)
    focused = proof.take(text.FOCUSED, {'keys': text.FOCUSED_TEXT})
    focused_state = proof.keyboard('focused-text')
    text.check_focused(focused, focus_state, focused_state, primary)
    if primary:
        text.check_batch_topology(focused_state)
    args = text.batch_arguments(primary, True)
    batch = proof.take(text.BATCH, args)
    text.check_batch_reply(batch, primary)
    batched = proof.keyboard('ordered-batch')
    text.check_batch(focused_state, batched, args.get('delay_ms', 50))
    for recipient, label in (('MissingKeyboardEditor', 'missing-selector-refused'), ('ScopedKeysDisabled', 'disabled-selector-refused')):
        reply = proof.take(text.TARGETED, {'automation_id': recipient, 'keys': 'wrong'})
        text.check_refusal(reply, batched, proof.keyboard(label, fresh=True))
        targeted.append(reply)
    malformed = proof.take(text.BATCH, {'automation_id': scoped.EDITOR, 'keys': ['wrong', '{NoSuchKey}']})
    refused = proof.keyboard('before-focus-drift', fresh=True)
    text.check_refusal(malformed, batched, refused)
    drift = proof.take(text.BATCH, {'automation_id': scoped.EDITOR, 'keys': ['{TAB}', 'wrong', '{F8}']})
    moved = proof.keyboard('after-focus-drift')
    text.check_drift(drift, refused, moved)
    text.unchanged_decoy(other, proof.observe('text-after', foreign=True))
    require(proof.keyboard('text-settled') == moved, 'the interrupted prefix was replayed')
    proof.record('tool:' + text.TARGETED, *targeted)
    proof.record('tool:' + text.FOCUSED, focus, focused)
    proof.record('tool:' + text.BATCH, batch, malformed, drift)
    return moved


def replay_scope_loss(proof):
    decoy = proof.observe('scope-loss-before', foreign=True)
    before = proof.physical('scope-loss-before')
    reply = proof.take(scoped.TOOL, keys.LOSS_ARGS)
    failed = proof.physical('scope-loss-reply')
    keys.check_scope_debt(reply)
    pending = proof.physical('scope-loss-before-recovery')
    restore = proof.take('ui_bring_to_front', {})
    recovered = proof.physical('scope-loss-recovered')
    keys.check_scope_recovery(restore)
    keys.scope_loss(before, failed, pending, recovered)
    require(proof.physical('scope-loss-settled') == recovered, 'original replay shows keyboard input after recovery')
    text.unchanged_decoy(decoy, proof.observe('scope-loss-after', foreign=True))
    proof.record('scope-loss', reply, restore)
    return before['keyboard'], recovered['keyboard']


def replay_scoped(proof, text_settled):
    selected = proof.take('ui_switch_window', {'name': TITLES['main']})
    keys.check_selection(selected)
    before = proof.keyboard('original-selected', fresh=True)
    require(all(before[key] == text_settled[key] for key in ('packets', 'text', 'nextText')), 'window selection changed keyboard input')
    decoy = proof.observe('focus-refusal-before', foreign=True)
    wrong = proof.physical('wrong-focus-before')
    keys.check_wrong_focus_start(before, wrong)
    refused = proof.take(text.FOCUSED, {'keys': 'wrong'})
    keys.check_wrong_focus_refusal(refused, wrong, proof.physical('wrong-focus-refused'))
    front = proof.take('ui_bring_to_front', {})
    restored = proof.physical('wrong-focus-restored')
    keys.check_focus_restored(front, before, restored)
    text.unchanged_decoy(decoy, proof.observe('focus-refusal-after', foreign=True))
    proof.record('focused-refusal', selected, refused, front)
    sibling = proof.take(scoped.TOOL, keys.SIBLING_ARGS)
    keys.check_sibling(sibling, restored, proof.physical('sibling-selector-refused'))
    proof.record('sibling-refusal', sibling)

    decoy = proof.observe('before', foreign=True)
    keypad = proof.take(scoped.TOOL, scoped.arguments(scoped.KEYPAD_SELECTOR, ['{numpadenter}']))
    typed = proof.keyboard('keypad')
    scoped.check_keypad(keypad, restored['keyboard'], typed)
    miss = proof.take(scoped.TOOL, scoped.arguments(scoped.MISSED_SELECTOR, ['ENTER']))
    unaffected = proof.keyboard('selector-refused')
    scoped.check_scoped_refusal(miss, typed, unaffected)
    disabled = proof.take(scoped.TOOL, scoped.arguments(scoped.DISABLED_SELECTOR, ['ENTER']))
    no_focus = proof.keyboard('focus-refused')
    scoped.check_scoped_refusal(disabled, unaffected, no_focus, disabled=True)
    change = proof.take(scoped.TOOL, scoped.arguments({'xpath': scoped.SCOPED_EDITOR_XPATH}, ['F2', 'F8'], keys.MODIFIERS))
    tabbed = proof.keyboard('focus-changed')
    scoped.check_focus_prefix(change, no_focus, tabbed, 'F2')
    scoped.check_physical_clear(proof.physical('same-window-failure-physical'), tabbed)
    closed = proof.take('ui_find_element', scoped.CHILD_SELECTOR)
    scoped.check_menu_closed(closed, tabbed)
    require(proof.keyboard('submenu-before-enter', fresh=True) == tabbed, 'submenu lookup affected the original receiver')
    ordinary = proof.take(scoped.TOOL, scoped.arguments(scoped.MENU_SELECTOR, ['ENTER']))
    opened = proof.keyboard('submenu-open')
    scoped.check_menu_enter(ordinary, tabbed, opened)
    child = proof.take('ui_find_element', scoped.CHILD_SELECTOR)
    scoped.check_menu_child(child)
    require(proof.keyboard('submenu-before-invoke', fresh=True) == opened, 'submenu child lookup affected the original receiver')
    invoke = proof.take('ui_invoke', scoped.CHILD_SELECTOR)
    exercised = proof.keyboard('submenu-invoked')
    scoped.check_menu_invoke(invoke, opened, exercised)
    cancel = proof.take(scoped.TOOL, scoped.arguments({'automation_id': scoped.EDITOR}, scoped.CANCEL_STROKES, keys.MODIFIERS), abandon=True)
    commit = proof.keyboard('cancel-accepted-prefix')
    released = proof.keyboard('cancel-released')
    settled = proof.keyboard('settled')
    scoped.check_cancel(exercised, commit, released, settled)
    scoped.check_physical_clear(proof.physical('cancel-physical-clear'), settled)
    text.unchanged_decoy(decoy, proof.observe('after', foreign=True))
    proof.record('tool:' + scoped.TOOL, keypad, miss, disabled, change, closed, ordinary, child, invoke, cancel)
    loss_start, recovered = replay_scope_loss(proof)
    require(loss_start == settled, 'receiver changed between scoped cancellation and scope-loss setup')
    return recovered


def replay_fallback(proof, before, side, *, decoy_brackets=True):
    released = side == 'reference'
    label = 'reference' if released else 'backend'
    if decoy_brackets:
        decoy = proof.observe(label + '-before', foreign=True)
    for tool, args in keys.FALLBACK_CALLS:
        reply = proof.take(tool, args)
        after = proof.keyboard(label + '-' + tool, fresh=True)
        keys.check_fallback_effect(reply, side, before, after)
        proof.record('tool:' + tool, reply)
    if decoy_brackets:
        text.unchanged_decoy(decoy, proof.observe(label + '-after', foreign=True))


def replay_selectors(proof, current, side, profile):
    for case in keys.SELECTOR_CASES:
        if case.profile != profile:
            continue
        focus_args = case.focus_arguments(current)
        focus = proof.take('ui_set_focus', focus_args) if focus_args is not None else None
        before = proof.keyboard(case.before, fresh=True)
        keys.check_selector_focus(case, focus, current, before)
        decoy = proof.observe(case.before, foreign=True)
        reply = proof.take(case.tool, case.arguments(before))
        after = proof.keyboard(case.after, fresh=True)
        keys.check_selector_effect(case, side, reply, before, after)
        decoy_after = proof.observe(case.after, foreign=True)
        before_seq, after_seq = decoy.get('sampledSeq'), decoy_after.get('sampledSeq')
        require(type(before_seq) is int and type(after_seq) is int and 0 < before_seq == after_seq - 1,
                f'{case.label}: decoy sample sequence is not consecutive')
        text.unchanged_decoy(decoy, decoy_after)
        proof.record(case.group, reply)
        current = after
    return current


def replay_wheel_editor(proof, before, *, primary, selectors=False):
    decoy = proof.observe('reference-before', foreign=True)
    require(before['foreground'] == before['hwnd'] and not before['packets'], 'released editor did not start clean in foreground')
    grouped = {}
    for label, tool, args in keys.wheel_steps(primary):
        reply = proof.take(tool, args)
        after = proof.keyboard(label, fresh=True)
        keys.check_wheel_step(label, reply, before, after, primary)
        grouped.setdefault(keys.wheel_group(label, tool), []).append(reply)
        before = after
    for tool, calls in grouped.items():
        proof.record('tool:' + tool, *calls)
    if not primary:
        replay_fallback(proof, before, 'reference', decoy_brackets=False)
    if selectors:
        before = replay_selectors(proof, before, 'reference', 'primary' if primary else 'fallback')
    require(proof.keyboard('wheel-editor-settled', fresh=True) == before, 'released editor received input after the final call')
    text.unchanged_decoy(decoy, proof.observe('reference-after', foreign=True))


def replay_editor_variant(proof, *, primary, shortcut):
    decoy = proof.observe('text-before', foreign=True)
    if not primary:
        before = proof.keyboard('fallback-before-exact-id', fresh=True)
        require(before['foreground'] == before['hwnd'], 'the fallback receiver was not already foreground')
    if shortcut:
        calls = []
        for chord in ('^S', '^s'):
            reply = proof.take(text.TARGETED, text.shortcut_arguments(chord))
            after = proof.keyboard('shortcut-' + chord, fresh=True)
            text.check_fallback_shortcut(reply, before, after)
            calls.append(reply)
            before = after
        prefix, tool = 'shortcut', text.TARGETED
    else:
        before = proof.keyboard('long-batch-before', fresh=True)
        refused = proof.take(text.BATCH, {**text.LONG_BATCH_ARGS, 'delay_ms': 2147483647})
        text.check_long_refusal(refused, before, proof.keyboard('long-batch-refused', fresh=True))
        sent = proof.take(text.BATCH, {**text.LONG_BATCH_ARGS, 'delay_ms': text.LONG_BATCH_DELAY})
        text.check_long_batch_reply(sent, primary)
        after = proof.keyboard('long-batch-complete', fresh=True)
        text.check_long_batch(before, after)
        calls, prefix, tool = [refused, sent], 'long-batch', text.BATCH
    require(proof.keyboard(prefix + '-settled', fresh=True) == after, 'editor input replayed after the final call')
    text.unchanged_decoy(decoy, proof.observe(prefix + '-after', foreign=True))
    proof.record('tool:' + tool, *calls)


def replay_held_clicks(proof, before, identity):
    held.check_sample(before, identity, 1, (), ())
    calls = []
    for seq, stage in enumerate(held.STAGES, 2):
        args, _ = stage.exchange(before)
        reply = proof.take(stage.tool, args)
        after = proof.observe(stage.label)
        held.check_reply(stage, reply, before)
        held.check_step(stage, before, after, identity, seq)
        before = after
        calls.append(reply)
    settled = proof.observe('settled')
    held.check_step(held.STAGES[-1], before, settled, identity, len(held.STAGES) + 2)
    return calls, settled


def replay_held(proof, launched, *, ownership=True):
    from .native_owned_drag_consumer import RIGHT_CTRL

    held.check_setup(proof.take('ui_find_element', held.LIST))
    decoy = proof.observe('before', foreign=True)
    before = proof.observe('before')
    identity = held.receiver_id(before['fixture'])
    require(held.receiver_id(launched) == identity, 'held list did not belong to the launched receiver')
    calls, settled = replay_held_clicks(proof, before, identity)
    after = proof.observe('after', foreign=True)
    held.check_decoy(decoy, after, settled['fixture'])
    before = settled
    steps = (*held.OWNERSHIP_STEPS, *held.external_steps(RIGHT_CTRL), held.GET_AFTER_EXTERNAL) if ownership else ()
    for step in steps:
        if step.label == 'refuse-foreign-ctrl' or step is held.GET_AFTER_EXTERNAL:
            down = step.label == 'refuse-foreign-ctrl'
            edge = proof.observe('foreign-ctrl-down' if down else 'external-released-own-key')
            held.check_external_edge(before, edge, identity, down)
            before = edge
        reply = proof.take(step.tool, step.args)
        edge = proof.observe(step.label)
        held.check_ownership_step(step, reply, before, edge, identity)
        before = edge
        calls.append(reply)
    if ownership:
        held.check_decoy(after, proof.observe('ownership-after', foreign=True), settled['fixture'])
    proof.record('held-modifier-sequence', *calls)
    for tool in (held.HOLD, held.GET, held.RELEASE):
        proof.record('tool:' + tool, *(reply for reply in calls if reply.name == tool))


def replay_theme(proof, *, fallback):
    initial = proof.observe('theme-before')
    original = proof.observe('registry-before')['values']
    decoy = proof.observe('theme-decoy-before', foreign=True)
    calls = []
    if fallback:
        reply = proof.take(THEME, theme.theme_arguments(None))
        theme.check_theme_refusal(reply, original, proof.observe('registry-refusal-reply')['values'])
        settled = proof.observe('theme-refused-settled')
        registry = proof.observe('registry-after-refusal')['values']
        theme.check_theme_unchanged(initial, settled, original, registry)
        calls.append(reply)
    else:
        before = initial
        for requested, target in theme.theme_modes(initial):
            reply = proof.take(THEME, theme.theme_arguments(requested))
            after = proof.observe('theme-applied-' + target)
            registry = proof.observe(f'registry-applied-{reply.request["id"]}')['values']
            theme.check_theme_reply(reply, before, target)
            theme.check_theme_application(before, after, registry, target)
            before = after
            calls.append(reply)
        pre_restore = proof.observe('theme-before-restore')
        require(pre_restore['theme']['notifications'] >= before['theme']['notifications'], 'theme restoration reused an older sample')
        theme.check_theme_restoration(initial, pre_restore, proof.observe('theme-restored'), original,
                                      proof.observe('registry-restored')['values'])
    text.unchanged_decoy(decoy, proof.observe('theme-decoy-after', foreign=True))
    proof.record('tool:' + THEME, *calls)


def replay_stage(stage, proof, final, *, selectors=False):
    start = proof.take('start_debug')
    require(not start.error and start.body.get('success') is True, 'the installed receiver did not start')
    side, profile, _ = stage_route(stage)
    if stage.startswith('editor-') and side == 'reference':
        opened = proof.observe('reference-before')
        proof.keyboard('reference-before', fresh=True)
    elif stage.startswith('editor-'):
        opened = proof.observe('text-before')
    elif stage.startswith('held-'):
        opened = proof.observe('main')
    owner = proof.take('get_debug_state', {})
    if stage.startswith('theme-'):
        opened = proof.observe('theme-before')
    require(not owner.error and owner.body.get('debuggeePid') == opened['pid'] == final['pid'] and
            opened['processStartTicks'] == final['processStartTicks'], 'the wire did not own the original receiver lifetime')
    if stage == 'editor-released':
        replay_fallback(proof, opened['keyboard'], 'reference')
    elif stage.startswith('editor-wheel-'):
        replay_wheel_editor(proof, opened['keyboard'], primary=profile == 'primary', selectors=selectors)
    elif stage.startswith(('editor-long-', 'editor-shortcut-')):
        replay_editor_variant(proof, primary=profile == 'primary', shortcut=stage == 'editor-shortcut-fallback')
    elif stage.startswith('editor-'):
        primary = profile == 'primary'
        before = replay_text(proof, opened['keyboard'], primary=primary)
        if primary:
            before = replay_scoped(proof, before)
        else:
            replay_fallback(proof, before, 'candidate')
        if selectors:
            before = replay_selectors(proof, before, side, profile)
            require(proof.keyboard('selectors-settled', fresh=True) == before, 'original editor received input after the final selector call')
    elif stage.startswith('held-'):
        replay_held(proof, opened, ownership=side == 'candidate')
    else:
        replay_theme(proof, fallback=profile == 'fallback')
    stopped = proof.take('stop_debug', {})
    require(not stopped.error and stopped.body.get('success') is True and proof.next_id == max(proof.operations) + 1,
            'receiver did not stop or original tool requests remain unchecked')
    require(tuple(len(checked) for checked in proof.sampled) == (len(proof.fixture), len(proof.decoy)),
            'unaccounted original receiver or decoy sample')
    return proof.groups


def theme_sequence(calls, journal):
    initial = sample(journal, 'theme-before')['theme']
    restored = sample(journal, 'theme-restored')['theme']
    applied = [row['observation']['theme'] for row in journal if row['label'].startswith('theme-applied-')]
    require(len(calls) == len(applied) == 3, 'explicit, default and explicit theme calls did not complete')
    mode = initial['marker'].lower()
    opposite = 'dark' if mode == 'light' else 'light'
    previous = initial
    for reply, observed, request_mode, target in zip(calls, applied, (opposite, None, mode), (opposite, mode, mode), strict=True):
        args = {'event': 'theme_change'} if request_mode is None else {'event': 'theme_change', 'mode': request_mode}
        require(reply.arguments == args and not reply.error and
                reply.body == {'event': 'theme_change', 'from': previous['marker'].lower(), 'to': target} and
                observed['marker'].lower() == target and observed['notifications'] > previous['notifications'] and
                observed['appsUseLightTheme'] == observed['systemUsesLightTheme'] == (target == 'light'),
                'installed theme reply did not match actual account and visual state')
        previous = observed
    require(restored['marker'] == initial['marker'] and restored['background'] == initial['background'] and
            restored['notifications'] > previous['notifications'], 'original visual theme did not recover')


def historical_key_examples(archive, kind):
    prefixes = ('fallback-wpf-candidate',) if kind == 'historic-shortcuts' else ('wpf-candidate',)
    if kind == 'historic-delay':
        prefixes += ('fallback-wpf-candidate',)
    originals = {}
    for prefix in prefixes:
        wire, journal = prefix + '-wire.json', prefix + '-fixture-witnesses.jsonl'
        req, res, _ = exchanges(json.loads(archive.read(wire)))
        rows = list(map(json.loads, archive.read(journal).splitlines()))
        if kind == 'historic-delay':
            early, refused, final = (sample(rows, 'long-batch-' + label)['keyboard'] for label in ('before', 'refused', 'complete'))
            packets = text.received(early, final, scoped.EDITOR, text.unicode_pairs('a') + scoped.pair(13, 0x1C) + text.unicode_pairs('b'))
            times = [packets[index]['observedMs'] for index in (0, 2, 4)]
            require(early == refused and min(b - a for a, b in zip(times, times[1:])) >= 7900 and
                    final['text'].replace('\r\n', '\n') == 'a\nb' and
                    req[5]['params']['arguments']['delay_ms'] == 2147483647 and req[6]['params']['arguments']['delay_ms'] == 8000,
                    'historical timer boundary was not observed at the original editor')
            ids = [5, 6]
        elif kind == 'historic-shortcuts':
            shifted, plain = (sample(rows, 'shortcut-' + chord)['keyboard'] for chord in ('^S', '^s'))
            require(shifted['shortcutCommands'] == [0, 1] and plain['shortcutCommands'] == [1, 1] and
                    scoped.transitions(scoped.suffix(shifted['packets'], plain['packets']), plain['hwnd']) ==
                    [keys.DOWNS[0], *scoped.pair(0x53, 0), keys.UPS[1]] and
                    [req[ident]['params']['arguments']['keys'] for ident in (5, 6)] == ['^S', '^s'],
                    'historical signed shortcut distinction was not observed')
            ids = [5, 6]
        else:
            before = sample(rows, 'held-before-exit')
            exited = sample(rows, 'original-exited-before-stop')
            stop = Call('stop_debug', {}, req[7], res[7])
            require(scoped.transitions(before['keyboard']['packets'], before['keyboard']['hwnd']) == [keys.DOWNS[0]] and
                    exited['pid'] == before['pid'] and exited['exitCode'] == 0 and exited['pressed'] == list(held.CTRL) and
                    not stop.error and bool(stop.envelope.get('modifier_cleanup_warning')),
                    'historical terminal warning or unreleased physical state was not observed')
            ids = [6, 7]
        originals[prefix] = {'wire': wire, 'fixtureJournal': journal, 'requestIds': ids}
    return originals


def retained_reference(root, stamp):
    result = {}
    for key, (artifact, digest, run, job, source) in ORIGINALS.items():
        path = root / 'reference' / f'{artifact}.zip'
        require(sha256(path) == digest and source != stamp['sourceSha'], f'{key}: wrong historical original')
        with ZipFile(path) as archive:
            require(archive.testzip() is None, f'{key}: corrupt original archive')
            original = json.loads(archive.read('identity.json'))
            require((original['card'], original['runId'], original['jobId'], original['attempt'], original['sourceSha']) ==
                    (CARD, run, job, 1, source) and original['packageSha256'] != stamp['packageSha256'],
                    f'{key}: wrong original run or candidate')
            if key == 'released-theme':
                retained = {}
                require(original['wheelSha256'] == DIGEST and original['referenceCommit'] == RELEASE, 'theme reference is not the frozen wheel')
                for prefix, requested in (('wpf-reference', [5, 6, 7]), ('fallback-wpf-reference', [5])):
                    req, res, _ = exchanges(json.loads(archive.read(prefix + '-wire.json')))
                    require([ident for ident, row in req.items() if row.get('params', {}).get('name') == THEME] == requested,
                            'historical theme request inventory changed')
                    calls = [Call(THEME, req[ident]['params']['arguments'], req[ident], res[ident]) for ident in requested]
                    reference_journal = list(map(json.loads, archive.read(prefix + '-fixture-witnesses.jsonl').splitlines()))
                    if prefix.startswith('fallback-'):
                        require(calls[0].error == 'FlaUI bridge required for send_system_event. The pywinauto backend cannot broadcast system events.',
                                'frozen wheel did not report the theme backend limitation')
                    else:
                        theme_sequence(calls, reference_journal)
                    retained[prefix] = {'wire': prefix + '-wire.json', 'fixtureJournal': prefix + '-fixture-witnesses.jsonl',
                                        'requestIds': requested}
            else:
                retained = historical_key_examples(archive, key)
        result[key] = {'archive': path.relative_to(root).as_posix(), 'artifactId': int(artifact), 'archiveSha256': digest,
                       'originals': retained,
                       **{field: original[field] for field in ('sourceSha', 'runId', 'jobId', 'attempt', 'packageSha256')}}
    return result


def indices(root, stamp, *, write):
    require(sha256(root / 'ProviderAttachFixture.dll') == stamp['fixtureSha256'] and
            sha256(root / 'ProviderAttachFixture.exe') == stamp['fixtureExeSha256'] and
            sha256(root / PureWindowsPath(stamp['stockDebugger']).name) == stamp['stockDebuggerSha256'],
            'captured fixture or stock debugger bytes do not match the recorded install')
    wheel = load(root / 'reference/installed-wheel.json')
    require(wheel['wheelSha256'] == DIGEST != stamp['packageSha256'] and wheel['commit'] == RELEASE and
            wheel['entry'] == stamp['releasedEntry'] and re.fullmatch('[0-9a-f]{64}', wheel['entrySha256']),
            'missing independently installed frozen wheel identity')
    profiles, expected = frozen_profiles()
    history = retained_reference(root, stamp)
    stages = {name: stage_origin(root, stamp, name) for name in STAGES}
    for stage, item in stages.items():
        compare_catalog(item['descriptors'], expected, candidate=stage != 'editor-released')
    sources = {field: stamp[field] for field in HEADER}
    rows, cases, paths = [], [], []

    def write_trace(name, records):
        path = f'traces/{name}.json'
        persist(root / path, {**sources, 'records': records}, write)
        paths.append(root / path)
        return path

    def origin(stage, ids):
        item = stages[stage]
        return {'requestIds': ids, 'files': item['files'], 'sha256': item['sha256'],
                'receiverSamples': item['receiverSamples'], 'decoySamples': item['decoySamples']}

    def locator(row, path):
        return {field: row[field] for field in ('id', 'observed')} | {'status': 'PRODUCT_WORKS', 'source': path}

    for tool, fields in profiles.items():
        label = 'tool:' + tool
        actual = {stage: origin(stage, item['calls'][label]) for stage, item in stages.items()
                  if stage != 'editor-released' and label in item['calls']}
        require(actual, f'missing installed behavior: {tool}')
        if tool == text.FOCUSED:
            actual['editor-primary']['requestIds'] += stages['editor-primary']['calls']['focused-refusal']
        if tool == scoped.TOOL:
            actual['editor-primary']['requestIds'] += (stages['editor-primary']['calls']['scope-loss'] +
                                                       stages['editor-primary']['calls']['sibling-refusal'])
        reference = {'frozenDescriptor': expected[tool], 'wheelSha256': DIGEST, 'referenceCommit': RELEASE}
        if label in stages['editor-released']['calls']:
            reference['releasedFallback'] = origin('editor-released', stages['editor-released']['calls'][label])
        prior = {text.TARGETED: 'historic-shortcuts', text.BATCH: 'historic-delay', held.HOLD: 'historic-retirement', THEME: 'released-theme'}.get(tool)
        if prior:
            reference['retainedOriginal'] = history[prior]
        if tool == THEME:
            reference['releasedWire'] = {'wpf-reference-wire.json': [5, 6, 7], 'fallback-wpf-reference-wire.json': [5]}
        records = []
        for field in (None, *fields):
            request = {}
            for stage, observed in actual.items():
                matching = [stages[stage]['requests'][ident] for ident in observed['requestIds']
                            if stages[stage]['requests'][ident]['params']['name'] == tool and
                            (field is None or field in stages[stage]['requests'][ident]['params']['arguments'])]
                if matching:
                    request[stage] = matching
            require(request, f'no public request exercised {tool}/{field}')
            records.append({'id': label if field is None else f'{label}/{field}',
                            'observed': 'Installed MCP exchange and original receiver brackets are retained',
                            'request': request, 'reference': reference,
                            'actual': {stage: {**actual[stage], 'descriptor': stages[stage]['descriptors'][tool]}
                                       for stage in request}})
        path = write_trace(tool, records)
        rows.extend(locator(row, path) for row in records)

    for criterion, description, selected in (
        (CASES[0], 'Observed signed targeted, focused, batched and scoped strokes, real Enter effects, Ctrl-held row selection and theme changes',
         {'editor-primary': tuple('tool:' + tool for tool in (*text.TOOLS, scoped.TOOL)),
          'editor-fallback': tuple('tool:' + tool for tool in text.TOOLS), 'held-primary': ('held-modifier-sequence',),
          'theme-primary': ('tool:' + THEME,)}),
        (CASES[1], 'Observed cancellation and focus refusals, one prefix across real foreground loss, reverse cleanup and no foreign input or replay',
         {'editor-primary': ('tool:' + scoped.TOOL, 'focused-refusal', 'sibling-refusal', 'scope-loss'),
          'editor-fallback': tuple('tool:' + tool for tool, _ in keys.FALLBACK_CALLS),
          'held-primary': ('held-modifier-sequence',), 'theme-fallback': ('tool:' + THEME,)}),
    ):
        actual = {stage: origin(stage, sorted({ident for key in labels for ident in stages[stage]['calls'][key]}))
                  for stage, labels in selected.items()}
        row = {'id': criterion, 'observed': description,
               'request': {stage: [stages[stage]['requests'][ident] for ident in item['requestIds']] for stage, item in actual.items()},
               'actual': actual, 'reference': {'retainedOriginals': history, 'releasedFallback': origin('editor-released',
                   sorted({ident for ids in stages['editor-released']['calls'].values() for ident in ids})),
                   'wheelSha256': DIGEST, 'referenceCommit': RELEASE,
                   'maintainedCleanup': {'commit': CLEANUP_CORRECTION, 'file': 'src/netcoredbg_mcp/ui/automation.py',
                       'boundary': 'Finish owned modifier releases on failure. This is not a retained release or a same-HWND recovery result.'},
                   'wpfObserver': {'commit': WPF_OBSERVER_CORRECTION, 'file': 'tests/fixtures/WpfSmokeApp/MainWindow.xaml.cs',
                       'boundary': 'Observe real WPF key messages before dispatch, including keypad Enter.'}}}
        cases.append(locator(row, write_trace(criterion, [row])))
    require(sum(path.stat().st_size for path in paths) <= 64 * 1024**2, 'formal traces exceed the independent judge budget')
    persist(root / 'profiles.json', {**sources, 'rows': rows}, write)
    return {**sources, 'hostSha256': stamp['hostSha256'], 'ownedCleanup': True,
            'coverage': {'tools': list(TOOLS), 'prompts': [], 'resources': []}, 'cases': cases,
            'artifact': f"{CARD}-windows-x64-{stamp['runId']}-{stamp['attempt']}"}


def environment():
    env = os.environ
    source = env['GITHUB_SHA']
    require_runner(source)
    require(env['GITHUB_EVENT_NAME'] == 'workflow_dispatch' and env['GITHUB_JOB'] == 'parity' and
            env['RUNNER_OS'] == 'Windows' and env['PARITY_CARD'] == CARD and env['PARITY_MODE'] == 'qualification' and
            env['PARITY_INSTALL_PLATFORM'] == 'windows-x64' and env['PARITY_DISPATCH_MODE'] == 'qualification' and
            env['PARITY_READ_PROFILE'] == 'both', 'wrong formal keyboard qualification job')
    run, attempt, job = (int(env[key]) for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT', 'PARITY_JOB_ID'))
    scratch = Path(env['PARITY_SCRATCH']).resolve(strict=True)
    require(scratch == Path(env['RUNNER_TEMP']).resolve(strict=True) / f'native-replacement-{run}-{attempt}', 'unowned qualification scratch')

    def staged(path):
        path = Path(path).resolve(strict=True)
        require(path.is_file() and path.is_relative_to(scratch), f'unowned staged file: {path.name}')
        return path

    package, debugger = staged(env['PARITY_PACKAGE']), staged(env['PARITY_DEBUGGER'])
    fixture = staged(scratch / 'ProviderAttachFixture/ProviderAttachFixture.dll')
    executable = staged(fixture.with_suffix('.exe'))
    work = scratch / 'installed-keyboard-qualification'
    stamp = {**identity(package, source, env['PARITY_RUNNER_IMAGE'], run, attempt, job), 'card': CARD,
             'packageMembers': {name: digest for name, digest in file_members(package).items() if name != MEMBERS[0]},
             'stockDebugger': str(debugger), 'stockDebuggerSha256': sha256(debugger),
             'fixtureSha256': sha256(fixture), 'fixtureExeSha256': sha256(executable),
             'releasedEntry': str(work / 'released/env/Scripts/netcoredbg-mcp.exe'),
             'installations': {profile: {'host': str(work / profile / MEMBERS[0]),
                                         'bridge': str(work / profile / MEMBERS[-1]) if profile == 'primary' else None}
                               for profile in ('primary', 'fallback')}}
    return scratch, work, package, fixture, debugger, stamp


def verify_install(host, bridge, parked, stamp):
    bridge_bytes = bridge or parked
    observed = {'host': str(host), 'hostSha256': sha256(host), 'bridgeBytes': str(bridge_bytes),
                'bridgePresent': (host.parent / MEMBERS[-1]).exists(), 'packageMembers': {
                    member: sha256(host.parent / member if member != MEMBERS[-1] else bridge_bytes)
                    for member in stamp['packageMembers']}}
    require(observed['hostSha256'] == stamp['hostSha256'] and observed['packageMembers'] == stamp['packageMembers'] and
            observed['bridgePresent'] == (bridge is not None), 'extracted keyboard profile does not match the exact candidate ZIP')
    return observed


async def capture(scratch, work, package, fixture, debugger, stamp):
    output = scratch / 'evidence'
    retained = output / 'reference'
    retained.mkdir(parents=True)
    for artifact, *_ in ORIGINALS.values():
        name = artifact + '.zip'
        shutil.copyfile(scratch / 'keyboard-originals' / name, retained / name)
    retained_reference(output, stamp)
    save(output / 'identity.json', stamp)
    work.mkdir()
    native = {profile: unpack(package, work / profile) for profile in ('primary', 'fallback')}
    installed_bridge = native['primary'].parent / MEMBERS[-1]
    fallback_bridge = native['fallback'].parent / MEMBERS[-1]
    parked = work / 'parked-verified-bridge.exe'
    verify_install(native['fallback'], fallback_bridge, parked, stamp)
    fallback_bridge.rename(parked)
    wheel = fetch_wheel(work)
    require(sha256(wheel) == DIGEST and sha256(wheel) != stamp['packageSha256'], 'reference wheel is not independent of the candidate')
    _, entry = install_reference(work / 'released', wheel, release_dependencies(work))
    require(entry == Path(stamp['releasedEntry']), 'wrong released console entry point')
    save(retained / 'installed-wheel.json', {'file': wheel.name, 'wheelSha256': DIGEST, 'commit': RELEASE,
                                            'entry': str(entry), 'entrySha256': sha256(entry)})
    sdk = shutil.which('dotnet')
    require(sdk is not None, 'no hosted fixture runtime')
    runtime = fixture_runtime(Path(sdk).resolve(strict=True), work / 'fixture-runtime')
    for source in (fixture, fixture.with_suffix('.exe'), debugger):
        shutil.copyfile(source, output / source.name)

    profiles = {'primary': (native['primary'], installed_bridge), 'fallback': (native['fallback'], None)}
    await capture_stages(output, work, stamp, (fixture, debugger, runtime), profiles, parked, STAGES)
    indices(output, stamp, write=True)


async def long_batch_timeout(wire, _catalog, _side):
    wire.response_timeout = 40


async def capture_stages(output, work, stamp, inputs, profiles, parked, stages):
    fixture, debugger, runtime = inputs
    for stage in stages:
        folder = output / 'raw' / stage
        folder.mkdir(parents=True)
        save(folder / 'identity.json', stamp)
        side, profile, prefix = stage_route(stage)
        if side == 'reference':
            host = Path(stamp['releasedEntry'])
            bridge = Path(stamp['releasedBridge']) if profile == 'primary' else None
        else:
            host, bridge = profiles[profile]
            save(folder / 'install.json', verify_install(host, bridge, parked, stamp))
        require(sha256(debugger) == stamp['stockDebuggerSha256'] and sha256(fixture) == stamp['fixtureSha256'] and
                sha256(fixture.with_suffix('.exe')) == stamp['fixtureExeSha256'], 'staged fixture or stock debugger drifted')
        decoy = {'NATIVE_DISCOVERY_SCOPED_KEYS': '1'}
        at_idle = None
        if stage.startswith('held-'):
            decoy.update(held.PROFILE)
            journey = partial(held.capture_owned, ownership=side == 'candidate', tool_rows=True)
        elif stage.startswith('theme-'):
            journey = partial(theme.journey, fallback=profile == 'fallback', qualification=True)
        elif stage == 'editor-released':
            journey = keys.released_fallback
        elif side == 'reference':
            journey = partial(keys.released_editor, profile=profile)
        elif stage.startswith('editor-long-'):
            journey = partial(text.journey, profile=profile, long_only=True)
            at_idle = long_batch_timeout
        elif stage == 'editor-shortcut-fallback':
            journey = partial(text.journey, profile=profile, shortcut_only=True)
        else:
            journey = partial(keys.editor, profile=profile, selectors=stamp['card'] == PAIRED_CARD)
        print(f'Capturing installed keyboard {stage}', flush=True)
        proof = {}
        args = side, 'wpf', (fixture, host, bridge, debugger, runtime), work / stage, folder, proof, profile
        if stage.startswith('theme-'):
            with theme.theme_capture(journey, folder / f'{prefix}-processes.json') as guarded:
                recorded = await capture_side(*args, journey=guarded, tools=TOOLS, decoy_environment=decoy)
        else:
            recorded = await capture_side(*args, journey=journey, tools=TOOLS, decoy_environment=decoy, at_idle=at_idle)
        require(drained({'peer': proof[side], 'decoy': proof[side + 'Decoy']}), f'{stage}: refusing next fixture after failed cleanup')
        save(folder / 'observations.json', {name: {'facts': row['facts'], 'calls': row['raw']} for name, row in recorded.rows.items()})


MAINTAINED_DELTAS = {
    text.TARGETED: 'Native requires selector agreement and verifies the receiver effect. The wheel bridge tests exact ID. The bridge-less wheel focuses the editor but rejects NUMPADENTER before input. Native fallback ^S and ^s invoke different commands; both wheel bridge chords invoke plain Ctrl+S.',
    text.FOCUSED: 'The wheel bridge delivers focused input. The bridge-less wheel acknowledges F7 without delivering it. Native tests also require wrong-window refusal and recovery.',
    text.BATCH: 'The wheel bridge delivers the bounded batch. The bridge-less wheel refuses the keypad entry without delivering the ordinary Enter prefix. Native also rejects an unrepresentable delay and stops after an owned focus-changing prefix.',
    scoped.TOOL: 'Both peers verify keypad Enter and real popup invocation with the bridge, and refuse without it. Cancellation and same-owner reverse release after focus loss are native observations only.',
    held.HOLD: 'Native refuses an already-down foreign Ctrl without claiming it. The released wheel is used for ordinary owned hold and the bridge-less refusal.',
    held.GET: 'Native reads its owned ledger through the foreign-key refusal. The wheel is observed for the ordinary owned ledger and bridge-less empty state.',
    held.RELEASE: 'Native subset and all-release checks do not credit the separately observed wheel with foreign-key or terminal-debt handling.',
    THEME: 'Each peer changes and restores the real account theme only with its verified bridge; each bridge-less peer must refuse without an effect.',
}


def paired_calls(item, stage, tool):
    calls = item['calls'].get('tool:' + tool, [])
    if stage == 'editor-primary':
        related = {text.FOCUSED: ('focused-refusal',), scoped.TOOL: ('scope-loss', 'sibling-refusal')}
        calls = [*calls, *(ident for label in related.get(tool, ()) for ident in item['calls'][label])]
    return [*calls, *(ident for case in keys.SELECTOR_CASES if case.tool == tool for ident in item['calls'].get(case.group, ()))]


def paired_groups(root, stamp, *, relative_to, selectors_only=False):
    wheel = load(root / 'reference/installed-wheel.json')
    require((wheel['wheelSha256'], wheel['commit'], wheel['entry'], wheel['entrySha256'], wheel['bridge'], wheel['bridgeSha256']) ==
            (DIGEST, RELEASE, stamp['releasedEntry'], stamp['releasedEntrySha256'], stamp['releasedBridge'], stamp['releasedBridgeSha256']),
            'current keyboard wheel provenance does not match the prepared pair')
    profiles, expected = frozen_profiles()
    stage_names = SELECTOR_STAGES if selectors_only else PAIRED_STAGES
    stages = {stage: stage_origin(root, stamp, stage, relative_to=relative_to) for stage in stage_names}
    for stage, item in stages.items():
        compare_catalog(item['descriptors'], expected, candidate=stage_route(stage)[0] == 'candidate')

    def locate(item, ids, tool):
        return {'requestIds': ids, 'descriptor': item['descriptors'][tool],
                **{field: item[field] for field in ('files', 'sha256', 'receiverSamples', 'decoySamples')}}

    groups = {}
    for tool, fields in profiles.items():
        tool_cases = [case for case in keys.SELECTOR_CASES if case.tool == tool]
        if selectors_only and not tool_cases:
            continue
        candidates, references = {}, {}
        for stage, item in stages.items():
            ids = paired_calls(item, stage, tool)
            if ids:
                (candidates if stage_route(stage)[0] == 'candidate' else references)[stage] = ids
        require(candidates and references, f'keyboard tool {tool} has no current installed pair')
        rows = []
        for field in (fields if selectors_only else (None, *fields)):
            cases = [case for case in tool_cases if case.field == field]
            if selectors_only and not cases:
                continue
            actual, requests, wheel = {}, {}, {}
            for stage, ids in (*candidates.items(), *references.items()):
                item = stages[stage]
                matched = [ident for ident in ids if item['requests'][ident]['params']['name'] == tool and
                           (field is None or item['requests'][ident]['params']['arguments'].get(field) is not None)]
                if not matched:
                    continue
                locator = {**locate(item, matched, tool), 'relatedRequestIds': [ident for ident in ids if ident not in matched]}
                if stage in candidates:
                    if stage.startswith('held-'):
                        locator['relatedRequestIds'] += [ident for ident in item['calls']['held-modifier-sequence'] if ident not in ids]
                    actual[stage] = locator
                    requests[stage] = [item['requests'][ident] for ident in matched]
                else:
                    wheel[stage] = {**locator, 'suppliedFieldRequestIds': matched}
            require(requests, f'no current public request exercised {tool}/{field}')
            require(wheel, f'no current released request exercised {tool}/{field}')
            comparisons = []
            for case in cases:
                candidate, released = f'editor-{case.profile}', f'editor-wheel-{case.profile}'
                links = {}
                for stage in (candidate, released):
                    ids = stages[stage]['calls'].get(case.group, [])
                    locators = actual if stage == candidate else wheel
                    matched = locators.get(stage, {}).get('requestIds', ())
                    require(len(ids) == 1 and ids[0] in matched, f'{case.label}: missing exact replayed selector in {stage}')
                    brackets = {'before': case.before, 'after': case.after}
                    links[stage] = {'requestId': ids[0], 'receiver': brackets, 'decoy': brackets}
                comparisons.append({'label': case.label, 'comparison': case.comparison, 'cells': links})
            reference = {'wheelSha256': DIGEST, 'commit': RELEASE, 'cells': wheel}
            rows.append({'id': f'tool:{tool}' if field is None else f'tool:{tool}/{field}', 'status': 'PRODUCT_WORKS',
                         'observed': ' '.join(case.comparison for case in cases) if cases else MAINTAINED_DELTAS[tool],
                         'request': requests, 'actual': actual, 'reference': reference,
                         **({'selectorCases': comparisons} if comparisons else {})})
        groups[tool] = rows
    return groups


def capture_prepared_keyboard(prepared: PreparedPair, debugger: Path, output: Path, *, selectors_only=False) -> dict:
    """Capture and replay the current WPF keyboard/theme pair under the integrated admission."""
    stamp = {key: prepared.boundary[key] for key in HEADER if key != 'packageSha256'}
    require((stamp['card'], stamp['platform']) == (PAIRED_CARD, PLATFORM), 'wrong prepared keyboard qualification')
    require_runner(stamp['sourceSha'])
    output = output.resolve()
    require(output.is_relative_to(prepared.scratch) and output != prepared.scratch, 'keyboard evidence outside the run scratch')
    members = prepared.identity['members']
    wheel = staged_file(Path(prepared.wheel['path']), prepared.scratch, 'frozen keyboard wheel')
    entry = staged_file(Path(prepared.wheel['entry']), prepared.scratch, 'released keyboard entry')
    bridge = staged_file(Path(prepared.reference_bridge['path']), prepared.scratch, 'released keyboard bridge')
    require(sha256(wheel) == prepared.wheel['sha256'] == DIGEST and sha256(entry) == prepared.wheel['entrySha256'] and
            sha256(bridge) == prepared.reference_bridge['sha256'] != members[MEMBERS[-1]], 'released keyboard inputs changed')
    fixture_info = prepared.fixtures['wpf']
    fixture = staged_file(Path(fixture_info['dll']), prepared.scratch, 'WPF keyboard fixture')
    apphost = staged_file(fixture.with_suffix('.exe'), prepared.scratch, 'WPF keyboard fixture apphost')
    runtime = staged_file(prepared.fixture_runtime, prepared.scratch, 'fixture runtime')
    debugger = staged_file(debugger, prepared.scratch, 'stock debugger')
    require(fixture.name == 'ProviderAttachFixture.dll' and str(apphost) == fixture_info['exe'] and
            sha256(fixture) == fixture_info['dllSha256'] and sha256(apphost) == fixture_info['exeSha256'] and
            sha256(runtime) == prepared.record['fixtureRuntime']['sha256'], 'prepared keyboard receiver or runtime changed')
    package = staged_file(prepared.package, prepared.scratch, 'candidate keyboard ZIP')
    require(sha256(package) == prepared.identity['packageSha256'] != DIGEST, 'prepared keyboard candidate ZIP changed')
    native = {}
    installs = {}
    for profile in (prepared.primary, prepared.fallback):
        attached = attachment_identity(profile.root, members, parked_bridge=profile.parked)
        path = str(profile.bridge) if profile.bridge is not None else None
        require(attached['host'] == str(profile.host) and attached['bridge'] == path and
                (path is not None) == (profile.name == 'primary'), 'wrong prepared keyboard profile')
        native[profile.name] = (profile.host, profile.bridge)
        installs[profile.name] = {'host': str(profile.host), 'bridge': path}
    stamp.update(packageSha256=prepared.identity['packageSha256'], hostSha256=members[MEMBERS[0]],
                 packageMembers={name: members[name] for name in MEMBERS[1:]}, installations=installs,
                 releasedEntry=str(entry), releasedEntrySha256=prepared.wheel['entrySha256'],
                 releasedBridge=str(bridge), releasedBridgeSha256=prepared.reference_bridge['sha256'],
                 fixture=str(fixture), fixtureSha256=fixture_info['dllSha256'], fixtureExeSha256=fixture_info['exeSha256'],
                 stockDebugger=str(debugger), stockDebuggerSha256=sha256(debugger))
    root = output / 'keyboard'
    (root / 'reference').mkdir(parents=True)
    save(root / 'reference/installed-wheel.json', {'file': wheel.name, 'wheelSha256': DIGEST, 'commit': RELEASE,
                                                 'entry': str(entry), 'entrySha256': sha256(entry),
                                                 'bridge': str(bridge), 'bridgeSha256': stamp['releasedBridgeSha256']})
    stages = SELECTOR_STAGES if selectors_only else PAIRED_STAGES
    asyncio.run(capture_stages(root, prepared.work / 'keyboard', stamp, (fixture, debugger, runtime), native,
                               prepared.fallback.parked, stages))
    return paired_groups(root, stamp, relative_to=output, selectors_only=selectors_only)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('originals', 'capture', 'receipt', 'replay'))
    parser.add_argument('--output', type=Path)
    parser.add_argument('--package', type=Path)
    parser.add_argument('--source-sha')
    args = parser.parse_args()
    if args.action == 'originals':
        print(*(value[0] for value in ORIGINALS.values()), sep='\n')
        return
    if args.action == 'replay':
        if args.output is None or args.package is None or args.source_sha is None:
            parser.error('replay requires --output, --package and --source-sha')
        stamp = load(args.output / 'identity.json')
        require(stamp['sourceSha'] == args.source_sha and stamp['packageSha256'] == sha256(args.package) and
                file_members(args.package) == {MEMBERS[0]: stamp['hostSha256'], **stamp['packageMembers']}, 'wrong exact replay candidate')
        print(json.dumps(indices(args.output, stamp, write=False), indent=2))
        return
    scratch, work, package, fixture, debugger, stamp = environment()
    if args.action == 'capture':
        asyncio.run(capture(scratch, work, package, fixture, debugger, stamp))
        return
    result = indices(scratch / 'evidence', stamp, write=False)
    digests = {field: os.environ[key].removeprefix('sha256:') for field, key in (
        ('archiveSha256', 'PARITY_ARCHIVE_DIGEST'), ('packageArchiveSha256', 'PARITY_PACKAGE_ARCHIVE_DIGEST'))}
    require(all(re.fullmatch('[a-f0-9]{64}', value) for value in digests.values()), 'missing exact uploaded evidence or package digest')
    result.update(**digests, packageArtifact=f"package-{result['artifact']}", packageFile=package.name, packageMembers=stamp['packageMembers'])
    print('NATIVE_REPLACEMENT_EVIDENCE ' + json.dumps(result, separators=(',', ':')))


if __name__ == '__main__':
    main()
