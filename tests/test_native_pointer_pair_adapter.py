import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from . import native_pointer_pair_adapter as adapter
from .native_pointer_pair_adapter import check_pair, display_pair, verified_display
from .native_pointer_qualification_replay import RELEASED_SCROLL_REFUSAL, prepared_records
from .native_replacement_verify import save
from .test_native_pointer_qualification import decoy, pointer


def monitors():
    observed = {'ObserverError': None, 'ObserverCloseError': None}
    left = {**observed, 'Name': 'primary', 'Primary': True, 'Monitor': 90, 'Dpi': 96, 'Hwnd': 80,
            'Left': 0, 'Top': 0, 'Right': 1024, 'Bottom': 768, 'Interfaces': ['primary-interface']}
    right = {**observed, 'Name': 'secondary', 'Primary': False, 'Monitor': 91, 'Dpi': 288, 'Hwnd': 81,
             'Left': -3840, 'Top': 0, 'Right': 0, 'Bottom': 2160, 'Interfaces': ['secondary-interface']}
    return left, right


@pytest.mark.parametrize('change', (None, 'foreign-job', 'other-monitor', 'layout-changed', 'not-restored'))
def test_offset_pair_must_match_the_cleaned_original_display_lease(tmp_path, change):
    primary, secondary = monitors()
    rows = [primary, secondary]
    stamp = dict(sourceSha='sha', runId=7, attempt=1, jobId=8)
    identity = dict(sha='sha', runId='7', attempt='1', jobId='8', controllerPid='120', leaseId='run-lease')
    after_release = [{**row, 'Hwnd': 180 + i} for i, row in enumerate(rows)]
    retirement = dict(status='completed', errors=[], deviceAbsent=change != 'not-restored',
                      packageAbsent=True, layoutRestored=True)
    final_identity = {**identity, 'jobId': '9'} if change == 'foreign-job' else identity
    if change == 'layout-changed':
        after_release[1]['Dpi'] = 192
    trace = dict(status='DISPLAY_LIFETIME_COMPLETED', mode='guest-publisher',
                 runner={**identity, 'job': 'parity', 'environment': 'github-hosted'}, edid={'admission': 'ADMITTED'},
                 publisher={'baselineRestored': True}, cleanup=retirement, before=[primary], during=rows, after=[primary],
                 lifetime=dict(identity=final_identity, pair=rows, release='completed', afterRelease=after_release))
    live = [primary, {**secondary, 'Monitor': 92}] if change == 'other-monitor' else rows
    (tmp_path / 'pointer').mkdir()
    save(tmp_path / 'pointer' / 'offset-displays.json', live)
    save(tmp_path / 'display-topology.json', trace)
    if change:
        with pytest.raises(ValueError):
            verified_display(tmp_path, stamp, trace)
    else:
        pair, cleanup = verified_display(tmp_path, stamp, trace)
        assert pair[1].bounds == (-3840, 0, 0, 2160)
        assert cleanup['path'] == 'display-topology.json'


def test_offset_requires_native_mixed_dpi_rows_not_a_serialized_environment_value():
    primary, secondary = monitors()
    with pytest.raises(ValueError):
        display_pair(json.dumps([primary, secondary]))
    with pytest.raises(ValueError):
        display_pair([primary, {**secondary, 'Dpi': primary['Dpi']}])


def released_scroll_capture(output, mutation):
    host = r'C:\scratch\release\Scripts\netcoredbg-mcp.exe'
    bridge = r'C:\scratch\reference\FlaUIBridge.exe'
    debugger = r'C:\scratch\stock\netcoredbg.exe'
    runtime = r'C:\scratch\runtime\dotnet.exe'
    fixture = r'C:\scratch\fixture\ProviderAttachFixture.dll'
    exe = r'C:\scratch\fixture\ProviderAttachFixture.exe'
    stamp = dict(released={'entry': host, 'bridge': bridge}, stockDebugger=debugger, fixture=fixture,
                 fixtureExe=exe, fixtureRuntime=runtime)
    folder = output / 'pointer' / 'raw' / 'released-scroll'
    folder.mkdir(parents=True)
    save(folder / 'identity.json', stamp)
    prefix = 'wpf-reference-'
    frames, target, other = [], [], []

    def exchange(ident, name, arguments, body):
        for direction, msg in (
            ('sent', {'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}}),
            ('received', {'result': {'structuredContent': body, 'isError': False}}),
        ):
            frames.append({'direction': direction, 'text': json.dumps({'jsonrpc': '2.0', 'id': ident, **msg})})

    exchange(3, 'start_debug', dict(program=fixture, cwd=r'C:\scratch\fixture', pre_build=False, stop_at_entry=False),
             {'success': True})
    before = dict(scrollOffset=0, horizontalOffset=0, scrollExtent=200, scrollViewport=20,
                  horizontalExtent=150, horizontalViewport=40)
    for i, args in enumerate([
        {'automation_id': 'PointerScroll'},
        *({'automation_id': 'PointerScroll', 'direction': d, 'amount': n} for d, n in (
            ('up', 3), ('up', 1), ('right', 1), ('left', 1))),
        {'automation_id': 'MissingPointerScroll'}, {'automation_id': 'PointerTarget'},
        {'automation_id': 'PointerScroll', 'direction': 'diagonal'},
    ]):
        ident = i + 4
        error = 'different installed refusal' if i == 0 and mutation == 'unmatched-refusal' else RELEASED_SCROLL_REFUSAL
        exchange(ident, 'ui_scroll', args, {'error': error})
        for k, phase in enumerate(('before', 'after')):
            seq = 2 * i + k + 1
            label = f'scroll-{i}/{phase}'
            receiver = {**pointer(1, 11, seq), **before}
            if i == 0 and k == 1 and mutation == 'scroll-moved':
                receiver['scrollOffset'] = 20
            target.append(dict(label=label, nextRequest=ident + k, observation=receiver))
            other.append(dict(label=label, nextRequest=ident + k, observation=decoy(seq)))
    exchange(12, 'stop_debug', {}, {'success': True})
    if mutation == 'duplicate-call':
        frames.insert(4, frames[2])
    save(folder / (prefix + 'wire.json'), frames)
    for name, journal in (('fixture', target), ('decoy', other)):
        (folder / (prefix + name + '-witnesses.jsonl')).write_text(
            '\n'.join(map(json.dumps, journal)), encoding='utf-8')
    birth = (int(target[0]['observation']['processStartTicks']) - 621355968000000000) / 10_000_000
    done = dict(exit_code=0, forced=False, remaining_observed_processes=0)
    image = r'C:\old\other-wheel.exe' if mutation == 'wrong-wheel' else host
    save(folder / (prefix + 'processes.json'), {
        'peer': {**done, 'pid': 4, 'images': [image, bridge, debugger, runtime], 'inventory': [
            {'pid': 4, 'imagePath': image}, {'pid': 3, 'imagePath': debugger},
            {'pid': 1, 'imagePath': runtime, 'parent': 3, 'birth': birth},
        ]},
        'decoy': {**done, 'pid': 2, 'images': [exe], 'inventory': [{'pid': 2, 'imagePath': exe, 'birth': birth}]},
    })
    return stamp


@pytest.mark.parametrize('mutation', (None, 'unmatched-refusal', 'scroll-moved', 'duplicate-call', 'wrong-wheel'))
def test_scroll_uses_the_current_wheel_replies_and_real_observation_brackets(tmp_path, mutation):
    stamp = released_scroll_capture(tmp_path, mutation)

    def replay():
        return prepared_records(tmp_path, stamp, 'released-scroll', 'scroll', 'reference', 'primary')

    if mutation:
        with pytest.raises(ValueError):
            replay()
    else:
        rows = replay()
        assert [row['call']['request']['id'] for row in rows] == list(range(4, 12))
        assert {row['outcome'] for row in rows} == {'released-refusal-without-scroll'}


def test_restored_reference_click_selectors_use_distinct_fixture_workspaces(monkeypatch):
    sent = []

    async def record(root, work, identity, cell, paths, journey, case, *, side, profile):
        if side == 'reference':
            sent.extend((work / cell, spec[0], spec[2]) for spec in journey.keywords['cases'])

    monkeypatch.setattr(adapter, 'capture_stage', record)
    entry = {'entry': 'peer', 'bridge': 'bridge'}
    identity = {'profiles': {'primary': entry}, 'released': entry, 'fixture': 'fixture',
                'stockDebugger': 'debugger', 'fixtureRuntime': 'runtime'}
    asyncio.run(adapter.capture(SimpleNamespace(work=Path('work')), Path('evidence'), identity, adapter.RESTORED))
    assert [(label, args) for _, label, args in sent] == [
        ('provider', {'automation_id': 'PointerTarget'}),
        ('ordinary-with-secondary', {'automation_id': 'PointerTarget', 'name': 'Pointer target'}),
        ('scoped-xpath', {'root_id': 'PointerClickScope',
                          'xpath': "//*[@AutomationId='PointerTarget' and @Name='Pointer target']"}),
    ]
    assert sent[0][0] == sent[1][0] != sent[2][0]


@pytest.mark.parametrize('second_birth', ('1234', '2345'))
def test_restored_reference_replay_requires_a_new_fixture_process(second_birth):
    def bracket(birth, hwnd):
        return {'target': [{'observation': {'receiver': {'pid': 7, 'processStartTicks': birth, 'hwnd': hwnd}}}]}

    ordinary, scoped = bracket('1234', '101'), bracket(second_birth, '102')
    if second_birth == '1234':
        with pytest.raises(ValueError, match='reused a fixture process lifetime'):
            adapter.require_separate_click_receivers(ordinary, scoped)
    else:
        adapter.require_separate_click_receivers(ordinary, scoped)


def test_a_different_released_option_cannot_fill_a_native_anchor():
    def row(amount):
        return {'stage': 'scroll', 'scenario': 'scroll-0', 'outcome': 'provider-scroll', 'call': {
            'request': {'params': {'name': 'ui_scroll', 'arguments': {'automation_id': 'PointerScroll', 'amount': amount}}},
            'response': {'result': {'structuredContent': {'scrolled': True}}},
        }}

    with pytest.raises(ValueError, match='unmatched original pointer selector or option'):
        check_pair(row(1), row(3))
