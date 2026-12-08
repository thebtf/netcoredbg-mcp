"""Replay the two installed plan-file observations without starting either product."""

from __future__ import annotations

import json
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from . import native_smoke_plan_files as smoke
from .installed_reference_consumer import require
from .native_expression_receipt import transactions


def read_json(path: Path) -> dict:
    return json.loads(path.read_bytes())


class PlanWire:
    def __init__(self, evidence: Path, platform: str, *, consumer_inside_project: bool = False):
        self.observation = read_json(evidence / 'observations.json')
        self.rows = self.observation['rows']
        path = PureWindowsPath if platform == 'windows-x64' else PurePosixPath
        self.cwd = path(self.observation['cwd'])
        self.project = path(self.observation['project'])
        scoped = self.cwd == self.project / 'consumer' if consumer_inside_project else self.project == self.cwd / 'project'
        require(self.cwd.is_absolute() and scoped, 'wrong captured project scope')
        calls = transactions(read_json(evidence / 'frames.json'), single_session=True)
        ids = [call['request']['id'] for call in calls]
        require(bool(ids) and sorted(set(ids)) == ids, 'reused or unordered MCP call ID')
        self.calls = dict(zip(ids, calls))
        self.used: set[int] = set()

    def take(self, ident, tool, arguments):
        require(type(ident) is int and ident in self.calls and ident not in self.used,
                f'{tool}: missing or reused original request')
        self.used.add(ident)
        call = self.calls[ident]
        require(call['request']['params'] == {'name': tool, 'arguments': arguments},
                f'{tool}: original request {ident} has different arguments')
        reply = (call['response'] or {}).get('result')
        require(isinstance(reply, dict) and reply.get('isError') is not True,
                f'{tool}: original request {ident} did not return an application result')
        data, envelope = smoke.tool_envelope(reply)
        require(bool(data) and not envelope.get('error'), f'{tool}: request {ident} has no decoded result')
        return data, envelope

    def idle(self, labels):
        for label in labels:
            _, envelope = self.take(self.observation[label]['requestId'], smoke.STATE, {})
            state = envelope.get('state')
            require((state.get('event') if isinstance(state, dict) else state) == 'idle',
                    f'{label}: raw debugger state not idle')
        cleanup = self.observation['cleanup']
        require(cleanup.get('exitCode') == 0 and cleanup.get('stdoutTail') == ''
                and cleanup.get('remaining') == cleanup.get('forced_terminations') == cleanup.get('unowned_suspects') == 0
                and cleanup.get('lookalike_scan', {}).get('performed') is True
                and not {'debugger', 'debuggee'}.intersection(cleanup.get('roles', [])),
                'natural EOF and a clean debugger-idle lifetime were not observed')

    def validate(self, label, arguments, source, refusal=None):
        row = self.rows[label]
        data, _ = self.take(row['requestId'], smoke.VALIDATE, arguments)
        require(not (error := smoke.validation_error(data, source, refusal)), f'{label}: {error}')

    def run(self, label, arguments, source, *, marker: PurePath | None = None, value: str | None = None, refusal=None):
        row = self.rows[label]
        request = row['requestId']
        data, _ = self.take(request, smoke.RUN, arguments)
        if refusal is not None:
            require(not (error := smoke.validation_error(data, source, refusal)), f'{label}: {error}')
            return None
        run_id = smoke.run_id_of(data)
        if run_id is None or marker is None or value is None:
            raise ValueError(f'{label}: missing durable run ID or fixture witness')
        require(not (error := smoke.validation_error(data.get('validation') or {}, source)), f'{label}: {error}')
        polls = row['resultRequestIds']
        require(bool(polls) and all(type(ident) is int for ident in polls) and sorted({request, *polls}) == [request, *polls],
                f'{label}: missing, duplicate or unordered result polls')
        for ident in polls[:-1]:
            pending, _ = self.take(ident, smoke.RESULT, {'run_id': run_id})
            require(pending.get('run_id') == run_id and pending.get('final') is False,
                    f'{label}: intermediate poll does not describe the original in-flight run')
        result, _ = self.take(polls[-1], smoke.RESULT, {'run_id': run_id})
        require(not (error := smoke.result_error(result, run_id, marker, value)), f'{label}: {error}')
        return run_id

    def complete(self):
        require(self.used == self.calls.keys(), 'plan-file capture contains transactions not bound to the intended rows')
        return {label: row['requestId'] for label, row in self.rows.items()}


def replay_plan_files(evidence: Path, platform: str):
    wire = PlanWire(evidence, platform)
    require(wire.rows.keys() == set(smoke.ROW_NAMES), 'missing or extra plan-file row')
    wire.idle(('beforeValidation', 'afterValidation', 'afterRuns'))
    marker = wire.project / 'sentinel.json'
    value = read_json(evidence / marker.name)['run_id']
    require(isinstance(value, str) and bool(value), 'missing independently archived sentinel')
    plan = read_json(evidence / 'plan.json')
    probes = plan['cases'][0]['transitions'][0]['probes']
    require(len(probes) == 1 and probes[0].get('path') == str(marker), 'archived plan points to a different sentinel')
    require((evidence / 'plan.yaml').read_text(encoding='utf-8') ==
            f"schema: {plan['schema']}\ncases:\n  - {json.dumps(plan['cases'][0])}\n",
            'archived YAML does not describe the JSON plan')
    outside = wire.cwd / 'outside.json'
    same_relative = str((wire.project / 'plan.json').relative_to(wire.cwd))
    inputs = {
        'inline': ({'plan': plan}, None),
        'json': ({'plan_path': str(wire.project / 'plan.json')}, smoke.plan_source(wire.project / 'plan.json', 'json')),
        'yaml': ({'plan_path': str(wire.project / 'plan.yaml')}, smoke.plan_source(wire.project / 'plan.yaml', 'yaml')),
        'relative-in-project': ({'plan_path': same_relative}, smoke.plan_source(wire.project / 'plan.json', 'json')),
        'bad-json': ({'plan_path': str(wire.project / 'bad.json')}, smoke.plan_source(wire.project / 'bad.json', 'json')),
        'bad-yaml': ({'plan_path': str(wire.project / 'bad.yaml')}, smoke.plan_source(wire.project / 'bad.yaml', 'yaml')),
        'outside': ({'plan_path': str(outside)}, smoke.plan_source(outside, 'json')),
        'relative-outside': ({'plan_path': 'plan.json'}, smoke.plan_source(PurePosixPath('plan.json'), 'json')),
    }
    require((evidence / 'bad.json').read_bytes() == b'{' and (evidence / 'bad.yaml').read_bytes() == b'schema: [',
            'malformed inputs are not the retained negative fixtures')
    safe = wire.project / 'safe-outside-sentinel.json'
    require(read_json(evidence / safe.name)['run_id'] == f'safe-outside-control-{value}', 'outside witness differs')
    outside_plan = read_json(evidence / 'outside.json')
    require(outside_plan == read_json(evidence / 'outside-relative-plan.json') and
            outside_plan['cases'][0]['transitions'][0]['probes'][0]['path'] == str(safe),
            'the outside source was not an independently executable plan')
    run_ids = set()
    for name, (arguments, source) in inputs.items():
        refusal = smoke.NEGATIVE.get(name)
        label = f'{name}/validate'
        wire.validate(label, arguments, source, refusal)
        if refusal is None:
            row = wire.rows[label]
            require(row.get('sentinelAbsentBefore') is row.get('sentinelAbsentAfter') is True,
                    f'{label}: missing validation-only file witness')
        ident = wire.run(f'{name}/run', arguments, source, marker=marker, value=value, refusal=refusal)
        if ident is not None:
            require(ident not in run_ids, f'{name}: durable run identity was reused')
            run_ids.add(ident)
    return wire.complete()


def replay_extra_files(evidence: Path, platform: str):
    wire = PlanWire(evidence, platform)
    require(wire.rows.keys() == {'relative-yaml/validate', 'relative-yaml/run', 'unreadable/validate',
                                 'unreadable/run', 'unreadable-restored/validate'}, 'incomplete extra-file coverage')
    wire.idle(('before', 'after'))
    yaml_path = wire.project / 'relative.yaml'
    yaml_args = {'plan_path': str(yaml_path.relative_to(wire.cwd))}
    yaml_source = smoke.plan_source(yaml_path, 'yaml')
    marker = wire.project / 'yaml-marker.json'
    value = read_json(evidence / marker.name)['run_id']
    require(isinstance(value, str) and bool(value), 'missing independently archived YAML sentinel')
    yaml_lines = (evidence / yaml_path.name).read_text(encoding='utf-8').splitlines()
    require(len(yaml_lines) == 3 and yaml_lines[:2] == ['schema: netcoredbg.runtime_smoke.v2', 'cases:']
            and yaml_lines[2].startswith('  - '), 'unexpected retained YAML envelope')
    unreadable = wire.project / 'unreadable.json'
    closed_marker = wire.project / 'unreadable-marker.json'
    for case, path in ((json.loads(yaml_lines[2][4:]), marker),
                       (read_json(evidence / unreadable.name)['cases'][0], closed_marker)):
        probes = case['transitions'][0]['probes']
        require(len(probes) == 1 and probes[0]['path'] == str(path), 'unexpected extra-file fixture path')
    require(read_json(evidence / closed_marker.name)['run_id'] not in ('', value), 'missing distinct unreadable sentinel')
    witness = wire.observation['unreadableSetup']
    require(witness.get('path') == str(unreadable) and witness.get('readableBefore') is witness.get('readableAfter') is True,
            'unreadable-file witness did not bracket the same readable bytes')
    if platform == 'windows-x64':
        require(witness.get('method') == 'CreateFileW' and witness.get('shareMode') == 0 and witness.get('winerror') == 32,
                'expected an independently confirmed Windows sharing violation')
    else:
        require(witness.get('method') == 'chmod' and witness.get('mode') == 0 and witness.get('errno') == 13
                and type(witness.get('uid')) is int and witness['uid'] > 0,
                'expected an independently confirmed unprivileged read denial')
    wire.validate('relative-yaml/validate', yaml_args, yaml_source)
    wire.run('relative-yaml/run', yaml_args, yaml_source, marker=marker, value=value)
    args = {'plan_path': str(unreadable)}
    source = smoke.plan_source(unreadable, 'json')
    wire.validate('unreadable/validate', args, source, 'plan_path read failed:')
    wire.run('unreadable/run', args, source, refusal='plan_path read failed:')
    wire.validate('unreadable-restored/validate', args, source)
    require(all(row['opened'] == ([] if label == 'relative-yaml/validate' else ['relative'])
                for label, row in wire.rows.items()), 'extra-file capture did not isolate the YAML run from validations and refusals')
    observed = wire.observation['fileObservations']
    if platform == 'windows-x64':
        require(observed.keys() == {'relative'} and type(observed['relative']) is int and observed['relative'] > 0,
                'unexpected Windows file observations')
    else:
        from .native_smoke_state_matrix import receiver_events

        require(observed.keys() == {'relative', 'unreadable'} and observed['relative']['path'] == str(marker)
                and observed['unreadable']['path'] == str(closed_marker), 'file receivers were not watching the intended paths')
        require(bool(receiver_events(observed['relative'])) and not receiver_events(observed['unreadable']),
                'independent Linux witness did not observe only the permitted file')
    return wire.complete()
