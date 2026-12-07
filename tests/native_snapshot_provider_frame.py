"""Compare valid field observations in memory; neither side acquires a window or starts any provider."""

import asyncio
import json
import sys
from importlib.metadata import version
from pathlib import Path


async def reference(field_bytes):
    from netcoredbg_mcp.ui import flaui_client, snapshots

    if (version('netcoredbg-mcp') != '0.23.17' or sys.prefix == sys.base_prefix
            or not Path(snapshots.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())):
        raise ValueError('not the installed reference wheel')
    text = 'x' * field_bytes
    selector = {'automation_id': 'field'}
    reader = asyncio.StreamReader(limit=flaui_client.BRIDGE_RESPONSE_LINE_LIMIT)

    class MemoryEndpoint:
        returncode = None
        stdout = reader

        @property
        def stdin(self):
            return self

        def write(self, request):
            message = json.loads(request)
            if message['method'] != 'ui_query' or message['params'] != {
                    'selector': {'automationId': 'field'}, 'fields': ['text'], 'maxResults': 20}:
                raise ValueError('unexpected provider query')
            result = {'status': 'PASS', 'fields': ['text'], 'elements': [{'element_id': 'field', 'text': text}],
                      'returned_count': 1, 'element_count': 1, 'omitted_count': 0}
            reader.feed_data((json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result},
                                         separators=(',', ':')) + '\n').encode())
            reader.feed_eof()

        async def drain(self):
            return None

    class MemoryClient(flaui_client.FlaUIBridgeClient):
        async def start(self):
            raise AssertionError('the data experiment cannot launch a process')

    backend = flaui_client.FlaUIBackend('no-executable')
    backend._client = MemoryClient('no-executable')
    backend._client._process = MemoryEndpoint()
    store = snapshots.UISnapshotStore()
    snap = await snapshots.capture_ui_snapshot(backend, store, name='s', selector=selector, fields=['text'])
    saved = store.has('s')
    returned = snap['elements'][0]['text'] if snap.get('status') == 'PASS' else None
    if saved != (returned is not None) or saved and (returned != text or store.get('s')['elements'][0]['text'] != text):
        raise ValueError('released capture published partial or unstored data')
    return {'returnedBytes': None if returned is None else len(returned.encode()), 'saved': saved,
            'error': None if returned is not None else snap.get('reason')}


def compare(rows):
    if [r['inputFrameBytes'] for r in rows] != [262143, 262144, 262145]:
        raise ValueError('missing native boundary measurements')
    for r in rows:
        if r['reference'] != r['candidate']:
            return False
        if r['reference']['saved'] and r['reference']['returnedBytes'] != r['fieldBytes']:
            return False
    return True


async def main(samples, output):
    rows = []
    for sample in json.loads(samples.read_text(encoding='utf-8')):
        size = sample['fieldBytes']
        if type(size) is not int or not 0 < size <= 262145:
            raise ValueError('unexpected provider test field size')
        rows.append({'inputFrameBytes': sample['inputFrameBytes'], 'fieldBytes': size,
                     'reference': await reference(size),
                     'candidate': {k: sample[k] for k in ('returnedBytes', 'saved', 'error')}})
    compatible = compare(rows)
    result = {'source': 'in-memory single provider observation before snapshot publication',
              'sameFieldAndNameAtAllThreeBoundaries': compatible, 'rows': rows}
    with output.open('x', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=True, indent=2)
    print(json.dumps(result, separators=(',', ':')))
    if not compatible:
        raise SystemExit('PROVIDER_FRAME_PARITY_DIFFERENCE: see the paired data artifact')


if __name__ == '__main__':
    asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))
