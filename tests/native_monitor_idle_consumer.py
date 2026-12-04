"""Hosted data-only comparison of the seven UI evidence tools; never launches a target."""

import asyncio
import hashlib
import json
import os
import sys
from importlib.metadata import version
from pathlib import Path


def idle_cases():
    for key in ('', ' ', 'absent'):
        missing = {'status': 'FAIL', 'reason': 'event buffer not found', 'buffer_id': key, 'available_buffers': []}
        for action in ('read', 'stop'):
            yield 'ui_events', {'action': action, 'buffer_id': key}, missing
        for tool in ('ui_monitor_events', 'ui_monitor_poll', 'ui_monitor_wait'):
            yield tool, {'monitor_id': key}, {**missing, 'monitor_id': key}
    for action in ('', ' ', 'START'):
        yield 'ui_events', {'buffer_id': 'b', 'action': action, 'fields': ['bogus']}, {
            'status': 'FAIL', 'reason': 'unknown UI events action', 'action': action}
    fields = ['\U00010000', 'focus', '\ue000', '\U00010000']
    invalid = {'status': 'FAIL', 'reason': 'unknown UI fields', 'invalid_fields': ['\ue000', '\U00010000', '\U00010000'],
               'allowed_fields': ['focus', 'selection', 'value', 'text', 'enabled', 'visible', 'window']}
    for name, args in (('ui_snapshot', {'snapshot': ''}), ('ui_diff', {'before': '', 'after': ' '}),
                       ('ui_events', {'buffer_id': '', 'action': 'start'}), ('ui_monitor_start', {'monitor_id': ''})):
        yield name, {**args, 'fields': fields}, invalid
    yield 'ui_diff', {'before': '', 'after': ' ', 'fields': []}, {
        'status': 'FAIL', 'reason': 'snapshot not found', 'before': '', 'after': ' ', 'available_snapshots': []}


async def collect(command, args, project):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    answers = []
    env = {k: os.environ[k] for k in ('NETCOREDBG_PATH', 'DOTNET_ROOT') if k in os.environ}
    params = StdioServerParameters(command=str(command), args=[*args, '--project', str(project)], cwd=str(project), env=env)
    async with asyncio.timeout(60), stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        for name, arguments, _ in idle_cases():
            reply = await client.call_tool(name, arguments)
            answers.append({'name': name, 'arguments': arguments, 'error': reply.isError,
                            'blocks': [b.model_dump(mode='json', exclude_none=True) for b in reply.content],
                            'structured': reply.structuredContent})
    return answers


def check(answers):
    decoded = []
    for (tool, args, expected), row in zip(idle_cases(), answers, strict=True):
        blocks = row['blocks']
        if (row['name'] != tool or row['arguments'] != args or row['error'] is not False or row['structured'] is not None
                or len(blocks) != 1 or set(blocks[0]) != {'type', 'text'} or blocks[0]['type'] != 'text'):
            raise ValueError(f'{tool} {args}: unexpected public MCP reply')
        envelope = json.loads(blocks[0]['text'])
        if envelope.get('state') != 'idle' or envelope.get('data') != expected:
            raise ValueError(f'{tool} {args}: {envelope} differs from {expected}')
        decoded.append(envelope)
    return decoded


async def main(host, output):
    if (os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or os.environ.get('RUNNER_OS') != 'Windows'
            or version('netcoredbg-mcp') != '0.23.17' or sys.prefix == sys.base_prefix):
        raise ValueError('requires the installed reference venv on disposable hosted Windows')
    project = Path.cwd().resolve()
    if not project.is_relative_to(Path(os.environ['RUNNER_TEMP']).resolve()):
        raise ValueError('not the private disposable work directory')
    output.mkdir()
    answers = {}
    for side, command, args in [('reference', sys.executable, ['-I', '-m', 'netcoredbg_mcp']),
                                ('candidate', host, ['--legacy-compat'])]:
        answers[side] = await collect(command, args, project)
        (output / f'{side}.json').write_text(json.dumps(answers[side], ensure_ascii=True), encoding='utf-8')
    if check(answers['reference']) != check(answers['candidate']):
        raise ValueError('decoded idle envelopes differ; original replies retained')
    with host.with_suffix('.dll').open('rb') as assembly:
        digest = hashlib.file_digest(assembly, 'sha256').hexdigest()
    print(json.dumps({'sourceSha': os.environ['GITHUB_SHA'], 'assemblySha256': digest,
                      'reference': version('netcoredbg-mcp'), 'pairedIdleCalls': len(answers['reference'])}))


if __name__ == '__main__':
    asyncio.run(main(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2])))
