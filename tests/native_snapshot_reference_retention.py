"""Data-only retention boundary, run inside the verified 0.23.17 reference venv on the hosted worker."""

import json
import sys
from importlib.metadata import version
from pathlib import Path


def observe():
    from netcoredbg_mcp.ui import snapshots

    if (version('netcoredbg-mcp') != '0.23.17' or sys.prefix == sys.base_prefix
            or not Path(snapshots.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())):
        raise ValueError('not the installed reference snapshot store')
    store = snapshots.UISnapshotStore()
    payload_bytes = 0
    for number in range(65):
        item = {'element_id': 'x', 'text': '', 'value': number}
        record = {'status': 'PASS', 'fields': ['text', 'value'], 'elements': [item], 'element_count': 1,
                  'returned_count': 1, 'omitted_count': 0, 'snapshot': f's{number:02}'}
        size = len(json.dumps(record, separators=(',', ':')).encode())
        if number < 64:
            item['text'] = 'x' * (256 * 1024 - size)
            size += len(item['text'])
        payload_bytes += size
        store.save(record)
    delta = snapshots.diff_ui_snapshots(store, 's00', 's64', fields=['value'])
    if (len(store.names()) != 65 or payload_bytes <= 16 * 1024 * 1024 or delta['status'] != 'PASS'
            or delta['changed'] != [{'element_id': 'x', 'changes': {'value': {'before': 0, 'after': 64}}}]):
        raise ValueError('installed release did not retain both ends of the boundary')
    large = snapshots.UISnapshotStore()
    for name, letter in [('a', 'a'), ('b', 'b')]:
        large.save({'snapshot': name, 'elements': [{'element_id': 'field', 'text': letter * 140_000}]})
    pair = snapshots.diff_ui_snapshots(large, 'a', 'b', fields=['text'])['changed'][0]['changes']['text']
    if pair != {'before': 'a' * 140_000, 'after': 'b' * 140_000}:
        raise ValueError('reference diff lost a large field value')
    return {'version': version('netcoredbg-mcp'), 'names': len(store.names()), 'logicalUtf8Bytes': payload_bytes,
            'largeDiffTextBytes': {k: len(v.encode()) for k, v in pair.items()},
            'before': delta['before'], 'after': delta['after'], 'changed': delta['changed']}


if __name__ == '__main__':
    print(json.dumps(observe()))
