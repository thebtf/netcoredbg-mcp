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
from .installed_python_reference import DIGEST, RELEASE, fetch_wheel, install_reference, release_dependencies
from .native_pointer_qualification import MEMBERS, file_members, persist
from .native_replacement_bootstrap import unpack
from .native_replacement_verify import frozen, identity, load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_consumer import Call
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


def exchanges(frames):
    requests, replies, cancelled = {}, {}, {}
    for frame in frames:
        row = json.loads(frame['text'])
        ident = row.get('id')
        require(row.get('jsonrpc') == '2.0', 'invalid original MCP frame')
        if frame['direction'] == 'sent':
            if row.get('method') == 'notifications/cancelled':
                request = row['params']['requestId']
                require(request in requests and request not in replies and request not in cancelled, 'unbound or repeated cancellation')
                cancelled[request] = row
            if ident is not None:
                require(type(ident) is int and ident not in requests, 'reused original MCP request id')
                requests[ident] = row
        elif ident is not None:
            require(ident in requests and ident not in replies and ('result' in row) != ('error' in row), 'unbound or duplicate original MCP reply')
            replies[ident] = row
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


def stage_origin(root, stamp, stage):
    folder = root / 'raw' / stage
    observed = load(folder / 'observations.json')
    require(load(folder / 'identity.json') == stamp, f'{stage}: evidence belongs to another qualification')
    side = 'reference' if stage == 'editor-released' else 'candidate'
    fallback = stage.endswith(('-fallback', '-released'))
    prefix = ('fallback-' if fallback else '') + 'wpf-' + side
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
        require(not any(PureWindowsPath(p).name == 'flauibridge.exe' for p in images) and
                str(PureWindowsPath(stamp['releasedEntry'])).casefold() in images,
                'different executable or bridge served the released fallback')
    req, res, cancelled = exchanges(load(originals['wire']))
    operations = {ident: msg for ident, msg in req.items() if msg['method'] == 'tools/call'}
    require(operations and list(operations.values())[0]['params']['name'] == 'start_debug' and
            [msg['params']['name'] for msg in operations.values()].count('start_debug') == 1 and
            [msg['params']['name'] for msg in operations.values()].count('stop_debug') == 1 and
            list(operations.values())[-1]['params']['name'] == 'stop_debug', f'{stage}: expected one started and drained receiver')
    addressed = set()
    for row in observed.values():
        for pair in row['calls']:
            ident = pair['request']['id']
            require(pair['request'] == operations[ident] and pair['response'] == res[ident], 'observation does not match raw MCP exchange')
            addressed.add(ident)
    require({ident for ident, msg in operations.items() if msg['params']['name'] in TOOLS} ==
            {ident for ident in addressed | cancelled.keys() if operations[ident]['params']['name'] in TOOLS},
            f'{stage}: unaccounted installed keyboard input')
    fixture, decoy = (list(map(json.loads, originals[kind].read_text(encoding='utf-8').splitlines())) for kind in ('fixture', 'decoy'))
    final, foreign = load(originals['final']), load(originals['finalDecoy'])
    require(fixture and decoy and final['pid'] != foreign['pid'] == processes['decoy']['pid'] and
            final['processStartTicks'] != foreign['processStartTicks'] and
            all((row['observation']['pid'], row['observation']['processStartTicks']) == (foreign['pid'], foreign['processStartTicks'])
                for row in decoy), f'{stage}: missing or substituted independent decoy')
    text.unchanged_decoy(decoy[0]['observation'], decoy[-1]['observation'])
    text.unchanged_decoy(decoy[-1]['observation'], foreign)
    lifetime = [row["observation"].get('fixture', row['observation']) for row in fixture]
    require(any(row.get('processStartTicks') == final['processStartTicks'] for row in lifetime) and
            all(row.get('pid', final['pid']) == final['pid'] for row in lifetime), f'{stage}: substituted original receiver')
    call_ids = {name: [pair['request']['id'] for pair in row['calls']] for name, row in observed.items()}
    if stage == 'editor-primary':
        require(set(cancelled) == {observed['tool:' + scoped.TOOL]['facts']['cancelId']}, 'missing original cancellation notification')
        cancel_id, = cancelled
        prefix = {label: sample(fixture, label)['keyboard'] for label in (
            'submenu-invoked', 'cancel-accepted-prefix', 'cancel-released', 'settled')}
        planned = operations[cancel_id]['params']['arguments']['keys']
        key_map = dict(zip(('F8', 'F9', 'F7'), ((0x77, 0x42), (0x78, 0x43), (0x76, 0x41)), strict=True))
        expected = [edge for key in planned for edge in scoped.pair(*key_map[key])]
        start, commit, end, settled = (row['packets'] for row in prefix.values())
        hwnd = prefix['submenu-invoked']['hwnd']
        require(scoped.cancel_prefix(scoped.suffix(start, end), hwnd, expected) > 0 and
                4 <= len(scoped.suffix(start, commit)) <= len(end) - len(start) - 2 and
                end == settled, 'original cancellation did not bracket exactly one accepted prefix')
        loss_samples = [sample(fixture, 'scope-loss-' + label) for label in ('before', 'reply', 'before-recovery', 'recovered')]
        keys.scope_loss(*loss_samples)
        require(sample(fixture, 'scope-loss-settled') == loss_samples[-1], 'original replay shows keyboard input after recovery')
        failure_id, recovery_id = call_ids['scope-loss']
        expected_brackets = [failure_id, recovery_id, recovery_id, recovery_id + 1]
        actual_brackets = [next(row['nextRequest'] for row in fixture if row['observation'] is observation) for observation in loss_samples]
        require(expected_brackets == actual_brackets, 'scope-loss receiver samples do not bracket original dispatch and recovery')
        for label, original in (('same-window-failure-physical', sample(fixture, 'focus-changed')['keyboard']),
                                ('cancel-physical-clear', prefix['settled'])):
            physical = sample(fixture, label)
            require(physical['pressed'] == [] and physical['foreground'] == int(hwnd) and physical['keyboard'] == original,
                    'original same-window failure or cancellation did not leave released keys and correct foreground')
        call_ids['tool:' + scoped.TOOL] += [cancel_id]
    else:
        require(not cancelled, f'{stage}: unexpected abandoned input')
    if stage == 'theme-fallback':
        require(sample(fixture, 'registry-before') == sample(fixture, 'registry-after-refusal') and
                sample(fixture, 'theme-before')['theme'] == sample(fixture, 'theme-refused-settled')['theme'],
                'fallback changed the original registry or theme')
    if stage == 'theme-primary':
        require(sample(fixture, 'registry-before') == sample(fixture, 'registry-restored'), 'theme was not restored exactly')
        theme_sequence([Call(THEME, operations[ident]['params']['arguments'], operations[ident], res[ident])
                        for ident in call_ids['tool:' + THEME]], fixture)
    return {'files': {name: path.relative_to(root).as_posix() for name, path in originals.items()},
            'sha256': {name: sha256(path) for name, path in originals.items()}, 'calls': call_ids,
            'descriptors': descriptors(req, res), 'requests': operations,
            'receiverSamples': [{'label': row['label'], 'nextRequest': row['nextRequest']} for row in fixture],
            'decoySamples': [{'label': row['label'], 'nextRequest': row['nextRequest']} for row in decoy]}


def sample(journal, label):
    matches = [row['observation'] for row in journal if row['label'] == label]
    require(len(matches) == 1, f'missing or repeated original receiver bracket: {label}')
    return matches[0]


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
    for stage in ('editor-fallback', 'editor-released'):
        item = stages[stage]
        wire = load(root / item['files']['wire'])
        requests, replies, _ = exchanges(wire)
        for tool, args in keys.FALLBACK_CALLS:
            number, = item['calls']['tool:' + tool]
            keys.backend_refusal(Call(tool, args, requests[number], replies[number]), 'reference' if stage.endswith('released') else 'candidate')
            require(requests[number]['params']['arguments'] == args, 'different candidate/reference fallback request')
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
    from . import native_theme_consumer as theme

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

    for stage in STAGES:
        folder = output / 'raw' / stage
        folder.mkdir(parents=True)
        save(folder / 'identity.json', stamp)
        side = 'reference' if stage == 'editor-released' else 'candidate'
        profile = 'primary' if stage.endswith('primary') else 'fallback'
        bridge = installed_bridge if profile == 'primary' else None
        host = Path(stamp['releasedEntry']) if side == 'reference' else native[profile]
        if side == 'candidate':
            save(folder / 'install.json', verify_install(host, bridge, parked, stamp))
        require(sha256(debugger) == stamp['stockDebuggerSha256'] and sha256(fixture) == stamp['fixtureSha256'] and
                sha256(fixture.with_suffix('.exe')) == stamp['fixtureExeSha256'], 'staged fixture or stock debugger drifted')
        decoy = {'NATIVE_DISCOVERY_SCOPED_KEYS': '1'}
        if stage == 'held-primary':
            decoy.update(held.PROFILE)
            journey = partial(held.journey, qualification=True)
        elif stage.startswith('theme-'):
            journey = partial(theme.journey, fallback=profile == 'fallback', qualification=True)
        else:
            journey = keys.released_fallback if side == 'reference' else partial(keys.editor, profile=profile)
        print(f'Capturing installed keyboard {stage}', flush=True)
        proof = {}
        args = side, 'wpf', (fixture, host, bridge, debugger, runtime), work / stage, folder, proof, profile
        if stage.startswith('theme-'):
            prefix = 'wpf-candidate' if profile == 'primary' else 'fallback-wpf-candidate'
            with theme.theme_capture(journey, folder / f'{prefix}-processes.json') as guarded:
                recorded = await capture_side(*args, journey=guarded, tools=TOOLS, decoy_environment=decoy)
        else:
            recorded = await capture_side(*args, journey=journey, tools=TOOLS, decoy_environment=decoy)
        require(drained({'peer': proof[side], 'decoy': proof[side + 'Decoy']}), f'{stage}: refusing next fixture after failed cleanup')
        save(folder / 'observations.json', {name: {'facts': row['facts'], 'calls': row['raw']} for name, row in recorded.rows.items()})
    indices(output, stamp, write=True)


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
