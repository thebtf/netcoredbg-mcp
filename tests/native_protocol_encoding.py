"""Raw MCP encoding on two separate stdio connections. No target or GUI is started."""

import json
from pathlib import Path

from .installed_reference_consumer import PROTOCOL, require

MODERN = '2026-07-28'
META = {'io.modelcontextprotocol/protocolVersion': MODERN,
        'io.modelcontextprotocol/clientInfo': {'name': 'encoding-consumer', 'version': '1'},
        'io.modelcontextprotocol/clientCapabilities': {}}
PROBES = (
    ('untyped', 'get_debug_state', {}),
    ('no-session', 'get_threads', {}),
    ('typed', 'get_source_context', {'file': 'Marker.cs', 'line': 1, 'radius': 0}),
    ('missing-file', 'get_source_context', {'file': 'Absent.cs', 'line': 1, 'radius': 0}),
    ('idle-typed', 'read_memory', {'memory_reference': '0', 'count': 0}),
    ('missing-argument', 'get_source_context', {'file': 'Marker.cs'}),
    ('missing-file-argument', 'get_source_context', {'line': 1}),
    ('missing-symbol-name', 'find_code_symbol', {}),
    ('missing-reference-name', 'find_code_references', {}),
    ('missing-search-pattern', 'search_source', {}),
    ('unknown-tool', 'encoding_unknown_tool', {}),
)


async def observe(wire, modern):
    meta = {'_meta': META} if modern else {}
    if modern:
        reply = (await wire.call('server/discover', meta))['response']
        if MODERN not in reply.get('result', {}).get('supportedVersions', []):
            return {'discovery': reply}
    else:
        init = await wire.request('initialize', {'protocolVersion': PROTOCOL, 'clientInfo':
                                  {'name': 'encoding-consumer', 'version': '1'}, 'capabilities': {}})
        require(init.get('protocolVersion') == PROTOCOL, 'release protocol was not negotiated')
        await wire.send(method='notifications/initialized', params={})
    tools, cursors = {}, set()
    params = dict(meta)
    while True:
        page = await wire.request('tools/list', params)
        for entry in page['tools']:
            require(entry['name'] not in tools, 'repeated tool descriptor')
            require('outputSchema' not in entry or isinstance(entry['outputSchema'], dict), 'outputSchema is present but not an object')
            tools[entry['name']] = entry.get('outputSchema')
        cursor = page.get('nextCursor')
        if cursor is None:
            break
        require(isinstance(cursor, str) and cursor and cursor not in cursors and len(cursors) < 100,
                'invalid catalog cursor')
        cursors.add(cursor)
        params = {**meta, 'cursor': cursor}
    calls = {}
    for label, name, arguments in PROBES:
        calls[label] = await wire.call('tools/call', {**meta, 'name': name, 'arguments': arguments})
    calls['unknown-method'] = await wire.call('encoding_unknown_method', meta)
    return {'protocol': MODERN if modern else PROTOCOL, 'tools': tools, 'calls': calls}


def outcome(exchange):
    req, res = exchange['request'], exchange['response']
    require(type(req.get('id')) is int and type(res.get('id')) is int and req['id'] == res['id'] and res.get('jsonrpc') == '2.0'
            and (('error' in res) != ('result' in res)), 'uncorrelated result or error')
    if 'error' in res:
        return {'channel': 'protocol-error', 'error': res['error']}
    result = res['result']
    require(type(result.get('isError')) is bool and isinstance(result.get('content'), list), 'not a tool result')
    blocks = result['content']
    require(len(blocks) == 1 and blocks[0].get('type') == 'text' and isinstance(blocks[0].get('text'), str),
            'expected one text block for an idle probe')
    try:
        decoded = json.loads(blocks[0]['text'])
    except ValueError:
        decoded = blocks[0]['text']
    if 'structuredContent' in result:
        require(isinstance(decoded, dict) and decoded == result['structuredContent'], 'structured result differs from text')
    return {'channel': 'tool-error' if result['isError'] else 'tool-result', 'keys': sorted(result),
            'blockKeys': sorted(blocks[0]), 'resultType': result.get('resultType'), 'decoded': decoded}


def compare(peers):
    frozen = json.loads((Path(__file__).parent / 'fixtures/installed_python_0.23.17/catalog.json').read_text())['catalog']['tools']
    expected = {n: t['outputSchema'] for n, t in frozen.items() if 'outputSchema' in t}
    facts = {}
    for side, records in peers.items():
        for dialect, row in records.items():
            require('observationError' not in row and row.get('forced') is False
                    and row.get('afterClose', {}).get('exitCode') == 0 and row['afterClose']['bytes'] == 0,
                    f'{side}/{dialect}: incomplete capture or unclean EOF')
            message_ids = {}
            for frame in row['frames']:
                msg = json.loads(frame['text'])
                if 'id' in msg:
                    key = (frame['direction'], msg['id'])
                    require(key not in message_ids, 'repeated frame identifier')
                    message_ids[key] = msg
            for call in row['observation'].get('calls', {}).values():
                key = call['request']['id']
                require(message_ids.get(('sent', key)) == call['request'] and message_ids.get(('received', key)) == call['response'],
                        f'{side}/{dialect}: observation is not from its own wire')
        facts[side] = records['legacy']['observation']
    require(facts['reference']['tools'] == {n:t.get('outputSchema') for n,t in frozen.items()}, 'reference catalog differs')
    candidate = facts['candidate']['tools']
    schema_delta = sorted(n for n in set(candidate) | set(expected) if candidate.get(n) != expected.get(n))
    require('error' in peers['reference']['modern']['observation'].get('discovery', {}), 'unexpected wheel modern negotiation')
    modern = peers['candidate']['modern']['observation']
    require(modern.get('protocol') == MODERN and modern['tools'] == candidate, 'native modern negotiation or descriptors differ')
    differences, rows = [], {}
    for label, _, _ in (*PROBES, ('unknown-method', None, None)):
        calls = [facts[s]['calls'][label] for s in ('reference', 'candidate')]
        require(calls[0]['request']['params'] == calls[1]['request']['params'], 'peer inputs differ')
        left, right = map(outcome, calls)
        current = outcome(modern['calls'][label])
        if current['channel'] != 'protocol-error':
            require(current['resultType'] == 'complete', f'{label}: modern result lost its completion kind')
        if label == 'typed':
            for got in (left, right, current):
                lines = got['decoded'].get('data', {}).get('lines') if isinstance(got.get('decoded'), dict) else None
                require(lines and lines[0]['text'] == 'public class ContentMarker {}', 'typed success did not read the marker')
        missing = {'missing-argument':'line', 'missing-file-argument':'file', 'missing-symbol-name':'name',
                   'missing-reference-name':'name', 'missing-search-pattern':'pattern'}.get(label)
        if missing:
            for got in (left, right):
                require(got['channel'] == 'tool-error' and missing in got.get('decoded', ''),
                        f'{label}: the released validation failure did not name the missing field')
        if label == 'unknown-method':
            require(all(x['channel'] == 'protocol-error' for x in (left, right, current)), 'unknown method became a tool result')
        rows[label] = {s: {k:v for k,v in value.items() if k not in ('decoded','error')} for s,value in
                       [('reference',left),('candidate',right),('modern',current)]}
        shape = ('channel', 'keys', 'blockKeys', 'resultType')
        mismatch = [k for k in shape if left.get(k) != right.get(k)]
        if mismatch:
            differences.append({'probe': label, 'encodingKeys': mismatch})
        rows[label]['sameDecodedBody'] = left.get('decoded', left.get('error')) == right.get('decoded', right.get('error'))
    return {'schemaDifferences': schema_delta, 'encodingDifferences': differences, 'calls': rows,
            'missingTools': sorted(set(frozen) - set(candidate)), 'typedDescriptors': sorted(expected)}
