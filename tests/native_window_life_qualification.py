"""Capture and replay owned window and focus operations on installed peers."""
import asyncio
import json
import os
import re
import sys
from functools import partial
from pathlib import Path

from .installed_python_reference import DIGEST, RELEASE
from .native_foreground_consumer import (
    MAINTAINED,
    classify,
    compare_foreground,
    confirmed_guarded_refusal,
    maintained_install,
    native_receipt,
    provider_root,
)
from .native_replacement_verify import check_equal, frozen, identity, load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_consumer import Call, Recorder, require_fresh_pair
from .native_window_discovery_runner import capture_side
from .native_window_focus_consumer import journey as reads
from .native_window_read_pair import compare_pair, drained, run
from .native_window_state_consumer import TOOLS as STATES
from .native_window_state_consumer import journey as states
from .native_window_state_consumer import snapshot

READS = ('ui_focus', 'ui_get_focused_element')
CONTROLS = (*STATES, 'ui_set_focus', 'ui_move_window', 'ui_resize_window', 'ui_close_window')
FRONT = ('ui_bring_to_front',)
TOOLS = (*READS, *CONTROLS, *FRONT)
STAGES = ('reads', 'controls', 'foreground', 'foreground-denial')
CASES = ('AC-029-1', 'AC-029-2')


def _stage_journey(stage):
    if stage == 'reads':
        return READS, reads
    if stage.startswith('foreground'):
        return FRONT, partial(states, foreground=True, window_stage=stage)
    return CONTROLS, partial(states, combined=True)


def capture():
    for stage in STAGES:
        tools, handler = _stage_journey(stage)
        run('NCD-029', tools, partial(handler, profile='primary'), fallback=partial(handler, profile='fallback'),
            scope='owned-reads' if stage == 'reads' else 'owned-window-states',
            maintained_foreground=tools == FRONT, qualification_stage=stage)


def capture_prepared_window_life(prepared, debugger: Path, output: Path, *, maintained_requirements: Path):
    """Return replayed NCD-006 tool groups with raw locators relative to output.

    The foreground-only reference is built once using the prepared pair's frozen
    dependency export. Both ordinary stages use the original installed wheel.
    """
    from .native_ui_qualification_pair import (
        CARD,
        PLATFORM,
        PROFILES,
        attachment_identity,
        staged_file,
    )

    stamp = {key: prepared.boundary[key] for key in ('card', 'sourceSha', 'runnerImage', 'runId', 'attempt', 'jobId', 'platform')}
    require((stamp['card'], stamp['platform']) == (CARD, PLATFORM), 'wrong installed window qualification')
    output = output.resolve()
    require(output.is_relative_to(prepared.scratch) and output != prepared.scratch,
            'window evidence outside the run scratch')
    requirements = staged_file(maintained_requirements, prepared.scratch, 'frozen dependency export')
    require(requirements == prepared.scratch / 'lock' / 'dependencies.txt', 'wrong frozen dependency export')
    members = prepared.identity['members']
    primary, fallback = prepared.primary, prepared.fallback
    require(primary.bridge is not None and fallback.bridge is None and fallback.parked is not None,
            'wrong prepared window profiles')
    attached = attachment_identity(primary.root, members)
    parked = attachment_identity(fallback.root, members, parked_bridge=fallback.parked)
    check_equal([attached['host'], attached['bridge'], parked['host']],
                list(map(str, (primary.host, primary.bridge, fallback.host))), 'window entries vs prepared attachments')
    wheel = staged_file(Path(prepared.wheel['path']), prepared.scratch, 'frozen wheel')
    entry = staged_file(Path(prepared.wheel['entry']), prepared.scratch, 'released entry')
    bridge = staged_file(Path(prepared.reference_bridge['path']), prepared.scratch, 'released bridge')
    require(sha256(wheel) == prepared.wheel['sha256'] == DIGEST
            and sha256(entry) == prepared.wheel['entrySha256']
            and sha256(bridge) == prepared.reference_bridge['sha256'], 'released window inputs changed')
    debugger = staged_file(debugger, prepared.scratch, 'stock debugger')
    runtime = staged_file(prepared.fixture_runtime, prepared.scratch, 'fixture runtime')
    require(sha256(runtime) == prepared.record['fixtureRuntime']['sha256'], 'window fixture runtime changed')
    wpf = prepared.fixtures['wpf']
    fixture = staged_file(Path(wpf['dll']), prepared.scratch, 'WPF fixture')
    receiver = staged_file(fixture.with_suffix('.exe'), prepared.scratch, 'WPF fixture apphost')
    require(str(receiver) == wpf['exe'] and sha256(receiver) == wpf['exeSha256']
            and sha256(fixture) == wpf['dllSha256'], 'window receiver changed')
    stamp.update(packageSha256=prepared.identity['packageSha256'], hostSha256=attached['hostSha256'],
                 wheelSha256=DIGEST, referenceCommit=RELEASE, scope='qualification', requestedProfiles=list(PROFILES),
                 fixtureSha256=wpf['dllSha256'], stockDebuggerSha256=sha256(debugger),
                 candidateBridgeSha256=attached['bridgeSha256'], referenceBridgeSha256=prepared.reference_bridge['sha256'])
    root = prepared.work / 'window-life'
    root.mkdir()
    maintained_entry, maintained_bridge, delta = maintained_install(root, requirements, True)
    require(maintained_bridge is not None and maintained_entry != entry
            and delta['entry'] == str(maintained_entry) and sha256(maintained_entry) == delta['entrySha256']
            and sha256(maintained_bridge) == delta['bridgeSha256']
            and delta['bridgeSha256'] not in (stamp['candidateBridgeSha256'], stamp['referenceBridgeSha256'])
            and delta['sourceSha'] == MAINTAINED and delta['wheelSha256'] != DIGEST,
            'wrong maintained foreground inputs')

    for stage in STAGES:
        tools, handler = _stage_journey(stage)
        front = tools == FRONT
        output_stage = output / 'raw' / stage
        output_stage.mkdir(parents=True)
        stage_stamp = {**stamp, 'journey': stage, **({'activeReference': delta} if front else {})}
        save(output_stage / 'identity.json', stage_stamp)
        reference = (maintained_entry, maintained_bridge) if front else (entry, bridge)
        for profile, native in ((PROFILES[0], primary), (PROFILES[1], fallback)):
            left = (reference[0], reference[1] if profile == 'primary' else None)
            observed = []
            for side, peer in (('reference', left), ('candidate', (native.host, native.bridge))):
                label = _cell_label(profile, side)
                processes = output_stage / f'{label}-processes.json'
                paths = (fixture, *peer, debugger, runtime)
                try:
                    captured = asyncio.run(capture_side(
                        side, 'wpf', paths, root / stage / label, output_stage, {}, profile,
                        journey=partial(handler, profile=profile), tools=tools, window_stage=stage,
                    ))
                finally:
                    if processes.is_file():
                        require(drained(load(processes)), f'{label}: cleanup unconfirmed; no further fixture may start')
                require(processes.is_file(), f'{label}: missing cleanup evidence')
                observed.append(captured)
            left_result, right_result = observed
            comparison = (compare_foreground(left_result, right_result) if front
                          else compare_pair(left_result, right_result, tools))
            save(output_stage / f'{profile}-comparison.json', comparison)
        save(output_stage / 'summary.json', {**stage_stamp, 'errors': {}, 'comparedProfiles': list(PROFILES)})
    return _prepared_groups(output, stamp, delta)


def wire_pairs(frames):
    requests, responses = {}, {}
    for frame in frames:
        message = json.loads(frame['text'])
        ident = message.get('id')
        if frame['direction'] == 'sent' and message.get('method') == 'tools/call':
            require(type(ident) is int and ident not in requests, 'duplicate or invalid tool request ID')
            requests[ident] = message
        elif frame['direction'] == 'received' and ident in requests:
            require(ident not in responses and 'result' in message, 'duplicate or missing tool response')
            responses[ident] = message
    require(requests and requests.keys() == responses.keys(), 'incomplete installed tool exchange')
    return {i: {'request': q, 'response': responses[i]} for i, q in requests.items()}


def bind_pairs(samples, originals):
    require(isinstance(samples, list) and samples, 'missing actual calls for row')
    for pair in samples:
        check_equal(pair, originals.get(pair['request']['id']), 'archived row vs original MCP frames')


def _cell_label(profile, side):
    return ('fallback-' if profile == 'fallback' else '') + 'wpf-' + side


def load_cell(raw, stage, profile, side):
    label = _cell_label(profile, side)
    def file(suffix):
        return raw / (label + '-' + suffix)
    frames = load(file('wire.json'))
    require(drained(load(file('processes.json'))), 'fixture, client or decoy did not drain')
    samples = [json.loads(line) for line in file('fixture-witnesses.jsonl').read_text(encoding='utf-8').splitlines()]
    require(samples, 'missing receiver samples')
    if stage == 'controls' and side == 'candidate':
        from .native_control_focus_consumer import verify_executions
        executions = verify_executions(frames, file('peer.stderr').read_text(encoding='utf-8', errors='replace'),
                                       samples, load(file('observation.json'))['pid'], profile)
        check_equal(executions, load(file('focus-execution.json')), 'focus dispatch receipts')
    return wire_pairs(frames), frames, samples, file


def guard_samples(witnesses, *, denied=True):
    expected = ['initial-decoy', 'before-foreground', 'after-foreground']
    if denied:
        expected.append('released-foreground')
    require([s['label'] for s in witnesses] == expected, 'missing ordered foreground guard witnesses')
    initial, *samples = (s['observation'] for s in witnesses)
    require(all(all(sample[k] == initial[k] for k in ('pid', 'processStartTicks', 'handle')) for sample in samples),
            'the foreground guard does not belong to the original receiver')
    return samples


def foreground_side(originals, frames, samples, file, profile, side, denied):
    calls = [pair for pair in originals.values() if pair['request']['params']['name'] == FRONT[0]]
    require(len(calls) == 1, 'no unique foreground request')
    call = calls[0]; req = call['request']; ident = req['id']
    def sample(label, next_request):
        matches = [s['observation'] for s in samples if s['label'] == label and s.get('nextRequest') == next_request]
        require(matches, 'missing independent foreground witness')
        return matches[-1]
    pre = sample('focus-sample', ident)
    end = sample('focus-sample', ident + 1)
    before = snapshot(pre)
    require(pre['seq'] < end['seq'] and before == snapshot(end), 'stale foreground witness or changed fixture windows')
    check_equal(req['params']['arguments'], {}, 'ordinary foreground arguments')
    activation = Call(FRONT[0], {}, req, call['response'])
    require(activation.error is None, 'foreground request failed')
    data = activation.body
    handles = {w['hwnd']: r for r, w in before['windows'].items()}
    facts = classify(data, before['pid'], handles, pre['focus'], end['focus'])
    witnesses = [json.loads(line) for line in file('decoy-witnesses.jsonl').read_text(encoding='utf-8').splitlines()]
    guard = guard_samples(witnesses, denied=denied)
    require_fresh_pair((guard[0]['seq'], guard[0]), (guard[1]['seq'], guard[1]), before)
    if denied:
        confirmed_guarded_refusal(data, pre, end, guard)
        facts.update(guardedRefusal=True, logicalTargetWindowBefore=pre['focus']['keyboardWindowRole'],
                     logicalTargetWindowAfter=end['focus']['keyboardWindowRole'])
    else:
        require(facts['receiverTransition'], 'no actual foreground transition in the positive scene')
    calls = [activation]
    if profile == 'primary':
        tree = originals.get(ident + 1)
        args = {'max_depth': 1, 'max_children': 2}
        require(tree is not None, 'missing primary provider read after foreground request')
        check_equal(tree['request']['params'], {'name': 'ui_get_window_tree', 'arguments': args}, 'foreground provider read')
        read = Call('ui_get_window_tree', args, tree['request'], tree['response'])
        require(read.error is None, 'foreground provider read failed')
        facts['providerRoot'] = provider_root(read.body)
        calls.append(read)
    if side == 'candidate':
        trace = native_receipt(frames, file('peer.stderr').read_text(encoding='utf-8', errors='replace'), facts)
        check_equal(trace, load(file('foreground-execution.json')), 'foreground dispatch receipt')
    observed = Recorder('wpf', side, profile)
    observed.record('tool:' + FRONT[0], 'MCP reply and original foreground witnesses', facts, calls)
    return observed


def collect(output, stamp, *, maintained_reference=None):
    pools = {p: [] for p in ('primary', 'fallback')}
    for stage in STAGES:
        raw = output / 'raw' / stage
        summary = load(raw / 'summary.json')
        require(not summary['errors'] and summary['requestedProfiles'] == summary['comparedProfiles'] == list(pools), 'partial stage')
        require(summary['journey'] == stage, 'wrong captured scenario')
        for key, value in stamp.items():
            check_equal(summary[key], value, 'stage identity: ' + key)
        front = stage.startswith('foreground')
        if front:
            ref = summary['activeReference']
            require(ref['sourceSha'] == MAINTAINED and ref['wheelSha256'] != stamp['wheelSha256'] and ref['bridgeSha256'], 'wrong active foreground reference')
        if maintained_reference is not None:
            expected = {**stamp, 'journey': stage, **({'activeReference': maintained_reference} if front else {})}
            check_equal(load(raw / 'identity.json'), expected, 'prepared window stage identity')
            check_equal(summary, {**expected, 'errors': {}, 'comparedProfiles': list(pools)}, 'prepared window stage summary')
        for profile, pool in pools.items():
            comparison = load(raw / (profile + '-comparison.json'))
            peers = {side: load_cell(raw, stage, profile, side) for side in ('reference', 'candidate')}
            if front:
                denied = stage == 'foreground-denial'
                observed = {side: foreground_side(*cell, profile, side, denied) for side, cell in peers.items()}
                rebuilt = compare_foreground(observed['reference'], observed['candidate'])
                check_equal(comparison, rebuilt, 'independent foreground replay')
                cells = {side: {'calls': rebuilt[label]['raw'], 'facts': rebuilt[label]['facts']}
                         for side, label in (('reference', 'maintained'), ('actual', 'candidate'))}
                pool.append((stage, FRONT[0], {**cells, 'observed': (
                    'guarded OS refusal' if denied else 'witnessed foreground transition')}))
            else:
                from .native_window_life_replay import reconstruct
                original = {side: reconstruct(stage, profile, side, data[0], data[2], data[3]) for side, data in peers.items()}
                rebuilt = compare_pair(original['reference'], original['candidate'], READS if stage == 'reads' else CONTROLS)
                check_equal(comparison, rebuilt, 'window results replayed from original MCP and receiver journals')
                for key, records in rebuilt.items():
                    require(len(records) == 1 and records[0]['framework'] == 'wpf', 'wrong window comparison')
                    row = records[0]
                    bind_pairs(row['reference']['calls'], peers['reference'][0]); bind_pairs(row['actual']['calls'], peers['candidate'][0])
                    check_equal(row['reference']['facts'], row['actual']['facts'], 'paired window facts')
                    check_equal([p['request']['params'] for p in row['reference']['calls']],
                                [p['request']['params'] for p in row['actual']['calls']], 'matched input arguments')
                    pool.append((stage, key, row))
    return pools


def _tool_rows(pools, *, include_denial=False):
    definitions = frozen('catalog')['catalog']['tools']
    for tool in TOOLS:
        for arg in (None, *definitions[tool]['inputSchema']['properties']):
            key = 'tool:' + tool + ('/' + arg if arg else '')
            rows = {}
            stage = 'reads' if tool in READS else 'foreground' if tool in FRONT else 'controls'
            for profile, pool in pools.items():
                matches = [r for r in pool if r[0] == stage and any(p['request']['params']['name'] == tool and
                           (arg is None or p['request']['params']['arguments'].get(arg) is not None) for p in r[2]['actual']['calls'])]
                require(matches, f'no paired {profile} call for {key}')
                if key == 'tool:ui_set_focus/xpath':
                    positive = 'optional-id-b' if profile == 'fallback' else 'tool:ui_set_focus'
                    wanted = {positive, 'tool:ui_set_focus/xpath' if profile == 'fallback' else 'missing-control-with-xpath'}
                    rows[profile] = [r for r in matches if r[1] in wanted]
                    require({r[1] for r in rows[profile]} == wanted, 'missing confirming or refused XPath focus call')
                else:
                    rows[profile] = sorted(matches, key=lambda r: (r[1] != key, not r[1].startswith('tool:'), r[1]))[:1]
                if include_denial and tool in FRONT:
                    denial, = (r for r in pool if r[0] == 'foreground-denial')
                    rows[profile].append(denial)
            yield key, rows


def _record(key, rows):
    record = {'id': key, 'observed': '; '.join(f'{profile}: {", ".join(row[1] for row in chosen)}' for profile, chosen in rows.items())}
    for name in ('request', 'reference', 'actual'):
        record[name] = {profile: [({'calls': [p['request'] for p in row[2]['actual']['calls']]} if name == 'request' else row[2][name])
                                  for row in chosen] for profile, chosen in rows.items()}
    return record


def _prepared_groups(output, stamp, maintained_reference):
    pools = collect(output, stamp, maintained_reference=maintained_reference)
    groups = {}
    for key, rows in _tool_rows(pools, include_denial=True):
        record = _record(key, rows)
        record['observed'] = '; '.join(f'{profile}: {", ".join(row[2]["observed"] for row in chosen)}'
                                       for profile, chosen in rows.items())
        for column, side in (('reference', 'reference'), ('actual', 'candidate')):
            for profile, chosen in rows.items():
                for i, (stage, _, _) in enumerate(chosen):
                    raw = f'raw/{stage}/{_cell_label(profile, side)}'
                    receiver = {name: f'{raw}-{suffix}' for name, suffix in (
                        ('wire', 'wire.json'), ('fixture', 'fixture-witnesses.jsonl'),
                        ('decoy', 'decoy-witnesses.jsonl'), ('processes', 'processes.json'),
                    )}
                    record[column][profile][i] = {**record[column][profile][i], 'receiver': receiver}
        tool = key.removeprefix('tool:').partition('/')[0]
        groups.setdefault(tool, []).append({**record, 'status': 'PRODUCT_WORKS'})
    return groups


def assemble(output, stamp, *, store):
    pools = collect(output, stamp)
    header = {k: stamp[k] for k in ('card', 'platform', 'sourceSha', 'packageSha256')}
    def retain(path, value):
        if store: save(path, value)
        else: check_equal(load(path), value, 'reconstructed ' + path.name)
    if store: (output / 'traces').mkdir()
    def emit(key, rows):
        source = 'traces/' + key.replace(':', '-').replace('/', '-') + '.json'
        record = _record(key, rows)
        retain(output / source, {**header, 'records': [record]})
        return {'id': key, 'observed': record['observed'], 'status': 'PRODUCT_WORKS', 'source': source}
    profiles = [emit(key, rows) for key, rows in _tool_rows(pools)]
    case_rows = []
    for case in CASES:
        rows = {}
        for profile, pool in pools.items():
            needed = ({'tool:ui_maximize_window','tool:ui_minimize_window','tool:ui_restore_window','tool:ui_move_window','tool:ui_resize_window',
                       'tool:ui_close_window','tool:ui_set_focus','tool:ui_get_focused_element','AC-029-1'} if case == CASES[0] else
                      {'invalid-width', 'invalid-height', 'refused:Discovery', 'refused:Discovery Decoy', 'refused-foreign-geometry', 'AC-029-2'})
            if case == CASES[0] and profile == 'primary':
                needed.update(('default-before-selection','initial/named-b','focus-before-default','initial/tool:ui_maximize_window',
                               'initial/tool:ui_restore_window','initial/switched-b','initial/reselected-a','minimized-control-focus','realized-control-focus','realized-background-focus','clipped-realized-focus'))
            if case == CASES[1] and profile == 'primary': needed.add('stale-secondary')
            selected = [r for r in pool if r[1] in needed]
            require({r[1] for r in selected} == needed, 'missing transition or refusal witnesses for ' + case)
            if case == CASES[0] and profile == 'fallback':
                positive = [r for r in pool if r[1] == 'optional-id-b' and r[2]['actual']['facts']['beforeControl'] != r[2]['actual']['facts']['afterControl']]
                require(positive, 'no successful optional control focus transition')
                selected.extend(positive)
            front_stage = 'foreground' if case == CASES[0] else 'foreground-denial'
            front, = (r for r in pool if r[0] == front_stage)
            rows[profile] = [*selected, front]
        case_rows.append(emit(case, rows))
    retain(output / 'profiles.json', {**header, 'rows': profiles})
    result = {**stamp, 'coverage': {'tools': list(TOOLS), 'prompts': [], 'resources': []}, 'ownedCleanup': True,
              'artifact': f"NCD-029-windows-x64-{stamp['runId']}-{stamp['attempt']}", 'cases': case_rows}
    retain(output / 'summary.json', result)
    return result


def main():
    mode, = sys.argv[1:]
    env = os.environ
    require(mode in ('capture','receipt') and env.get('PARITY_MODE') == 'qualification' and env.get('PARITY_CARD') == 'NCD-029', 'wrong qualification invocation')
    require_runner(env['GITHUB_SHA'])
    scratch = Path(env['PARITY_SCRATCH']).resolve(strict=True)
    require(scratch == Path(env['RUNNER_TEMP']).resolve(strict=True) / f"native-replacement-{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}", 'unowned qualification directory')
    stamp = identity(Path(env['PARITY_PACKAGE']), env['GITHUB_SHA'], env['PARITY_RUNNER_IMAGE'], int(env['GITHUB_RUN_ID']), int(env['GITHUB_RUN_ATTEMPT']), int(env['PARITY_JOB_ID']))
    stamp['card'] = 'NCD-029'
    if mode == 'capture': capture()
    result = assemble(scratch / 'evidence', stamp, store=mode == 'capture')
    if mode == 'receipt':
        digest = env['PARITY_ARCHIVE_DIGEST'].removeprefix('sha256:')
        require(re.fullmatch('[0-9a-f]{64}', digest), 'missing uploaded archive digest')
        print('NATIVE_REPLACEMENT_EVIDENCE ' + json.dumps({**result, 'archiveSha256': digest}, separators=(',', ':')))


if __name__ == '__main__': main()
