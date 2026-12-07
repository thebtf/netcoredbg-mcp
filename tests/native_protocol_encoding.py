"""Raw MCP encoding on two separate stdio connections. No target or GUI is started."""

import json
from pathlib import Path

from .installed_reference_consumer import PROTOCOL, require

MODERN = '2026-07-28'
META = {'io.modelcontextprotocol/protocolVersion': MODERN,
        'io.modelcontextprotocol/clientInfo': {'name': 'encoding-consumer', 'version': '1'},
        'io.modelcontextprotocol/clientCapabilities': {}}
REQUIRED_FIELD_ERRORS = (
    ('missing-argument', 'get_source_context', {'file': 'caller-input-marker.cs'}, 'line'),
    ('missing-file-argument', 'get_source_context', {'line': 1}, 'file'),
    ('missing-symbol-name', 'find_code_symbol', {}, 'name'),
    ('missing-reference-name', 'find_code_references', {}, 'name'),
    ('missing-search-pattern', 'search_source', {}, 'pattern'),
    ('missing-read-reference', 'read_memory', {}, 'memory_reference'),
    ('missing-write-reference', 'write_memory', {'data': 'caller-input-marker'}, 'memory_reference'),
    ('missing-write-data', 'write_memory', {'memory_reference': 'caller-input-marker'}, 'data'),
    ('missing-edit-file', 'apply_code_change', {'edits': []}, 'file'),
    ('missing-edit-list', 'apply_code_change', {'file': 'caller-input-marker.cs'}, 'edits'),
)
REQUIRED_FIELDS = {label: field for label, _, _, field in REQUIRED_FIELD_ERRORS}
PROBES = (
    ('untyped', 'get_debug_state', {}),
    ('no-session', 'get_threads', {}),
    ('typed', 'get_source_context', {'file': 'Marker.cs', 'line': 1, 'radius': 0}),
    ('missing-file', 'get_source_context', {'file': 'Absent.cs', 'line': 1, 'radius': 0}),
    ('idle-typed', 'read_memory', {'memory_reference': '0', 'count': 0}),
    *((label, name, args) for label, name, args, _ in REQUIRED_FIELD_ERRORS),
    ('unknown-tool', 'encoding_unknown_tool', {}),
)


PROMPT_ARGUMENT_PROBE = {'name': 'investigate', 'arguments': {'symptom': 5}}
PROMPT_CONTAINER_PROBE = {'name': 'investigate', 'arguments': []}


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
    calls['invalid-prompt-argument'] = await wire.call('prompts/get', {**meta, **PROMPT_ARGUMENT_PROBE})
    if not modern:
        calls['invalid-prompt-container'] = await wire.call('prompts/get', PROMPT_CONTAINER_PROBE)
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


def invalid_prompt_error(call, modern, probe=PROMPT_ARGUMENT_PROBE):
    params = {**({'_meta': META} if modern else {}), **probe}
    require(call['request'].get('method') == 'prompts/get' and call['request'].get('params') == params,
            'malformed prompt observation used a different request')
    error = {'code': -32602, 'message': 'Invalid request parameters'}
    if not modern:
        error['data'] = ''
    observed = outcome(call)
    require(observed == {'channel': 'protocol-error', 'error': error},
            f'malformed prompt refusal differs on the wire for {probe}: {observed}')
    return error


RETAINED_READS = frozenset(('get_debug_state', 'get_output_tail', 'get_modules', 'get_progress', 'list_breakpoints',
                            'list_snapshots', 'diff_snapshots', 'get_build_diagnostics', 'search_output', 'output_assert_since',
                            'get_threads', 'get_exception_info', 'get_loaded_sources', 'read_memory',
                            'disassemble', 'get_locations', 'get_call_stack', 'get_scopes', 'get_step_in_targets'))


_ANNOTATION_DEFAULTS = {'readOnlyHint': False, 'openWorldHint': True, 'destructiveHint': True, 'idempotentHint': False}


def effective_annotations(raw):
    """MCP 2025-11-25 ToolAnnotations: effect hints apply only to non-read-only tools."""
    result = _ANNOTATION_DEFAULTS.copy()
    if raw:
        result.update(raw)
    if result['readOnlyHint']:
        del result['destructiveHint'], result['idempotentHint']
    return result


def state_change_differences(catalog):
    repeatable = {'remove_breakpoint', 'remove_function_breakpoint', 'output_checkpoint'}
    bounded = repeatable | {'remove_tracepoint', 'pause_execution', 'configure_exceptions', 'clear_breakpoints',
                            'clear_trace_log', 'get_output', 'stop_debug', 'terminate_debug', 'instrumentation_group_create',
                            'continue_execution', 'step_into', 'step_out', 'step_over',
                            'add_breakpoint', 'add_function_breakpoint', 'add_tracepoint'}
    evaluating = {'evaluate_expression', 'quick_evaluate'}
    different = []
    for name in sorted(bounded | evaluating):
        hints = effective_annotations(catalog.get(name))
        if (name not in catalog or hints['readOnlyHint'] is not False or hints['destructiveHint'] is not True
                or hints['openWorldHint'] is not (name in evaluating)
                or hints['idempotentHint'] is not (name in repeatable)):
            different.append(name)
    return different


def listed_annotations(messages, modern):
    meta = {'_meta': META} if modern else {}
    expected = meta
    seen, tools = set(), {}
    for (direction, key), request in messages.items():
        if direction != 'sent' or request.get('method') != 'tools/list':
            continue
        require(expected is not None and request.get('params') == expected, 'catalog cursor or metadata differs')
        reply = messages.get(('received', key), {})
        page = reply.get('result', {})
        require(reply.get('jsonrpc') == '2.0' and 'error' not in reply and isinstance(page.get('tools'), list),
                'catalog page has no correlated list reply')
        for tool in page['tools']:
            name = tool['name']
            require(isinstance(name, str) and name != '' and name not in tools, 'invalid or duplicate tool name')
            raw = tool.get('annotations')
            if 'annotations' in tool:
                require(isinstance(raw, dict), 'invalid tool annotations')
                require(all(type(raw[flag]) is bool for flag in _ANNOTATION_DEFAULTS.keys() & raw.keys()),
                        'invalid annotation flag value')
            tools[name] = raw
        cursor = page.get('nextCursor')
        if cursor is not None:
            require(isinstance(cursor, str) and cursor != '' and cursor not in seen, 'unusable catalog cursor')
            seen.add(cursor)
        expected = None if cursor is None else {**meta, 'cursor': cursor}
    require(expected is None, 'incomplete catalog pagination')
    return tools


# Exact wheel/native effective flag pairs admitted for NCD-043. The hints are advisory;
# the separate state-change rules still apply. None means a flag is inapplicable.
_NO_REPLAY = {'idempotentHint': (True, False)}
_OPEN_WORLD = {'openWorldHint': (False, True)}
_VALUE_FETCH = {**_OPEN_WORLD, 'readOnlyHint': (True, False),
                'destructiveHint': (None, True), 'idempotentHint': (None, False)}
_ANNOTATION_CHANGES = {
    'add_breakpoint': _NO_REPLAY,            # New resource change even before launch.
    'add_function_breakpoint': _NO_REPLAY,   # Replaces the entry with a new incarnation.
    'configure_exceptions': _NO_REPLAY,      # Resends setExceptionBreakpoints; unconfirmed writes are fenced.
    'pause_execution': _NO_REPLAY,           # A later call can send another pause.
    'get_output': {'destructiveHint': (False, True)},  # clear=true consumes retained output.
    'get_stop_context': _VALUE_FETCH,        # Default expands locals via variables.
    'get_variables': _VALUE_FETCH,           # DAP expansion can execute getters.
    'analyze_collection': _VALUE_FETCH,      # Owner admission and value fetch before sampling.
    'summarize_object': _VALUE_FETCH,         # Owner admission and recursive value fetches.
    'get_exception_context': _VALUE_FETCH,   # Inner exception traversal can evaluate expressions.
    'evaluate_expression': _OPEN_WORLD,      # Arbitrary debuggee code.
    'quick_evaluate': {**_OPEN_WORLD, **_NO_REPLAY},  # Another pause/evaluate/resume attempt.
    'attach_debug': _OPEN_WORLD,             # Targets an existing OS process.
    'start_debug': _OPEN_WORLD,              # Must account for launch and optional build.
    'restart_debug': _OPEN_WORLD,            # Can retire, rebuild, and launch a process.
    'create_snapshot': _OPEN_WORLD,          # Capture fetches values, not just retained metadata.
    'set_variable': _OPEN_WORLD,             # Delegates a supplied value to the adapter without a passive-write guarantee.
}


def compare_annotations(released, native, modern, frozen):
    require(released == frozen, 'reference annotations differ')
    require(native == modern, 'native annotation catalogs differ between dialects')
    raw_delta, effective_delta, contract_delta = {}, [], {}
    for name in sorted(released.keys() & native.keys()):
        reference, candidate = released[name], native[name]
        if reference != candidate:
            raw_delta[name] = {'reference': reference, 'candidate': candidate}
        left, right = effective_annotations(reference), effective_annotations(candidate)
        observed = {flag: (left.get(flag), right.get(flag)) for flag in sorted(left.keys() | right.keys())
                    if flag not in left or flag not in right or left[flag] != right[flag]}
        if observed:
            effective_delta.append(name)
        expected = _ANNOTATION_CHANGES.get(name, {})
        if observed != expected:
            contract_delta[name] = {'expected': expected, 'observed': observed}
    return {
        'missingTools': sorted(released.keys() - native.keys()),
        'extraTools': sorted(native.keys() - released.keys()),
        'annotationDifferences': raw_delta,
        'effectiveAnnotationDifferences': effective_delta,
        'annotationContractDifferences': contract_delta,
        'stateChangeDifferences': state_change_differences(native),
        'retainedReadDifferences': sorted((RETAINED_READS - native.keys()) | (RETAINED_READS & raw_delta.keys())),
    }


def compare(peers):
    frozen = json.loads((Path(__file__).parent / 'fixtures/installed_python_0.23.17/catalog.json').read_text())['catalog']['tools']
    expected = {n: t['outputSchema'] for n, t in frozen.items() if 'outputSchema' in t}
    facts, annotations = {}, {}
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
            if dialect == 'legacy' or side == 'candidate':
                annotations[side, dialect] = listed_annotations(message_ids, dialect == 'modern')
            for call in row['observation'].get('calls', {}).values():
                key = call['request']['id']
                require(message_ids.get(('sent', key)) == call['request'] and message_ids.get(('received', key)) == call['response'],
                        f'{side}/{dialect}: observation is not from its own wire')
        facts[side] = records['legacy']['observation']
    require(facts['reference']['tools'] == {n:t.get('outputSchema') for n,t in frozen.items()}, 'reference catalog differs')
    released, native = annotations['reference', 'legacy'], annotations['candidate', 'legacy']
    annotation_comparison = compare_annotations(released, native, annotations['candidate', 'modern'],
                                                {name: tool.get('annotations') for name, tool in frozen.items()})
    candidate = facts['candidate']['tools']
    require(set(native) == set(candidate), 'descriptor and annotation inventories differ')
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
        missing = REQUIRED_FIELDS.get(label)
        if missing:
            for got in (left, right):
                require(got['channel'] == 'tool-error' and missing in got.get('decoded', ''),
                        f'{label}: the released validation failure did not name the missing field')
            require('caller-input-marker' not in right['decoded'], f'{label}: native error echoed supplied values')
        if label == 'unknown-method':
            require(all(x['channel'] == 'protocol-error' for x in (left, right, current)), 'unknown method became a tool result')
        rows[label] = {s: {k:v for k,v in value.items() if k not in ('decoded','error')} for s,value in
                       [('reference',left),('candidate',right),('modern',current)]}
        shape = ('channel', 'keys', 'blockKeys', 'resultType')
        mismatch = [k for k in shape if left.get(k) != right.get(k)]
        if mismatch:
            differences.append({'probe': label, 'encodingKeys': mismatch})
        rows[label]['sameDecodedBody'] = left.get('decoded', left.get('error')) == right.get('decoded', right.get('error'))
    prompt_errors = {side: invalid_prompt_error(facts[side]['calls']['invalid-prompt-argument'], False)
                     for side in ('reference', 'candidate')}
    prompt_errors['modern'] = invalid_prompt_error(modern['calls']['invalid-prompt-argument'], True)
    prompt_containers = {side: record['calls']['invalid-prompt-container']
                         for side, record in facts.items() if 'invalid-prompt-container' in record['calls']}
    if prompt_containers:
        require(prompt_containers.keys() == facts.keys(), 'missing paired malformed prompt container observation')
    container_errors = {side: invalid_prompt_error(call, False, PROMPT_CONTAINER_PROBE)
                        for side, call in prompt_containers.items()}
    return {'schemaDifferences': schema_delta, 'encodingDifferences': differences, 'calls': rows,
            'promptArgumentErrors': prompt_errors,
            **({'promptArgumentContainerErrors': container_errors} if container_errors else {}),
            'typedDescriptors': sorted(expected), **annotation_comparison}
