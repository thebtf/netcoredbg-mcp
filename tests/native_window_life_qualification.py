"""Qualify NCD-029 on one installed package, preserving each actual stdio exchange and fixture sample."""
import json
import os
import re
import sys
from functools import partial
from pathlib import Path

from .native_foreground_consumer import MAINTAINED, classify, confirmed_guarded_refusal, native_receipt, provider_root
from .native_replacement_verify import check_equal, frozen, identity, load, require, save
from .native_target_binding_consumer import require_runner
from .native_window_discovery_consumer import Call
from .native_window_focus_consumer import journey as reads
from .native_window_read_pair import drained, run
from .native_window_state_consumer import TOOLS as STATES, journey as states, snapshot

READS = ('ui_focus', 'ui_get_focused_element')
CONTROLS = (*STATES, 'ui_set_focus', 'ui_move_window', 'ui_resize_window', 'ui_close_window')
FRONT = ('ui_bring_to_front',)
TOOLS = (*READS, *CONTROLS, *FRONT)
STAGES = ('reads', 'controls', 'foreground', 'foreground-denial')
CASES = ('AC-029-1', 'AC-029-2')


def capture():
    for stage in STAGES:
        os.environ['PARITY_STATE_CASE'] = stage
        front = stage.startswith('foreground')
        tools = READS if stage == 'reads' else FRONT if front else CONTROLS
        handler = reads if stage == 'reads' else partial(states, combined=not front, foreground=front)
        run('NCD-029', tools, partial(handler, profile='primary'), fallback=partial(handler, profile='fallback'),
            scope='owned-reads' if stage == 'reads' else 'owned-window-states',
            maintained_foreground=front, qualification_stage=stage)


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


def load_cell(raw, stage, profile, side):
    label = ('fallback-' if profile == 'fallback' else '') + 'wpf-' + side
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


def guard_samples(witnesses):
    require([s['label'] for s in witnesses] == ['initial-decoy', 'before-foreground', 'after-foreground', 'released-foreground'],
            'missing ordered foreground guard witnesses')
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
    data = Call(FRONT[0], {}, req, call['response']).body
    handles = {w['hwnd']: r for r, w in before['windows'].items()}
    facts = classify(data, before['pid'], handles, pre['focus'], end['focus'])
    if denied:
        witnesses = [json.loads(line) for line in file('decoy-witnesses.jsonl').read_text(encoding='utf-8').splitlines()]
        confirmed_guarded_refusal(data, pre, end, guard_samples(witnesses))
        facts.update(guardedRefusal=True, logicalTargetWindowBefore=pre['focus']['keyboardWindowRole'],
                     logicalTargetWindowAfter=end['focus']['keyboardWindowRole'])
    else:
        require(facts['receiverTransition'], 'no actual foreground transition in the positive scene')
    if profile == 'primary':
        tree = next(pair for pair in originals.values() if pair['request']['params']['name'] == 'ui_get_window_tree')
        facts['providerRoot'] = provider_root(Call('ui_get_window_tree', tree['request']['params']['arguments'], tree['request'], tree['response']).body)
    if side == 'candidate':
        trace = native_receipt(frames, file('peer.stderr').read_text(encoding='utf-8', errors='replace'), facts)
        check_equal(trace, load(file('foreground-execution.json')), 'foreground dispatch receipt')
    return facts


def collect(output, stamp):
    pools = {p: [] for p in ('primary', 'fallback')}
    for stage in STAGES:
        raw = output / 'raw' / stage
        summary = load(raw / 'summary.json')
        require(not summary['errors'] and summary['requestedProfiles'] == summary['comparedProfiles'] == list(pools), 'partial stage')
        require(summary['journey'] == stage, 'wrong captured scenario')
        for key, value in stamp.items():
            check_equal(summary[key], value, 'stage identity: ' + key)
        if stage.startswith('foreground'):
            ref = summary['activeReference']
            require(ref['sourceSha'] == MAINTAINED and ref['wheelSha256'] != stamp['wheelSha256'] and ref['bridgeSha256'], 'wrong active foreground reference')
        for profile, pool in pools.items():
            comparison = load(raw / (profile + '-comparison.json'))
            peers = {side: load_cell(raw, stage, profile, side) for side in ('reference', 'candidate')}
            if stage.startswith('foreground'):
                cells = {}
                for side, label in (('reference', 'maintained'), ('candidate', 'candidate')):
                    orig, frames, witnesses, file = peers[side]
                    facts = foreground_side(orig, frames, witnesses, file, profile, side, stage == 'foreground-denial')
                    check_equal(facts, comparison[label]['facts'], 'independent foreground replay')
                    calls = comparison[label]['raw']
                    bind_pairs(calls, orig)
                    cells[side] = {'calls': calls, 'facts': facts}
                require(cells['reference']['facts']['role'] == cells['candidate']['facts']['role'] and
                        cells['reference']['facts'].get('providerRoot') == cells['candidate']['facts'].get('providerRoot'), 'different foreground target or provider root')
                pool.append((stage, FRONT[0], {'observed': 'guarded OS refusal' if stage.endswith('denial') else 'witnessed foreground transition',
                                              'reference': cells['reference'], 'actual': cells['candidate']}))
            else:
                from .native_window_life_replay import reconstruct
                from .native_window_read_pair import compare_pair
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


def assemble(output, stamp, *, store):
    pools = collect(output, stamp)
    definitions = frozen('catalog')['catalog']['tools']
    header = {k: stamp[k] for k in ('card', 'platform', 'sourceSha', 'packageSha256')}
    def retain(path, value):
        if store: save(path, value)
        else: check_equal(load(path), value, 'reconstructed ' + path.name)
    if store: (output / 'traces').mkdir()
    def emit(key, rows):
        source = 'traces/' + key.replace(':', '-').replace('/', '-') + '.json'
        record = {'id': key, 'observed': '; '.join(f'{profile}: {", ".join(row[1] for row in chosen)}' for profile, chosen in rows.items())}
        for name in ('request', 'reference', 'actual'):
            record[name] = {profile: [({'calls': [p['request'] for p in row[2]['actual']['calls']]} if name == 'request' else row[2][name])
                                      for row in chosen] for profile, chosen in rows.items()}
        retain(output / source, {**header, 'records': [record]})
        return {'id': key, 'observed': record['observed'], 'status': 'PRODUCT_WORKS', 'source': source}
    profiles = []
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
            profiles.append(emit(key, rows))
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
