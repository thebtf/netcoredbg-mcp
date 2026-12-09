"""Data-only controls for the installed keyboard evidence boundary."""

import json
from copy import deepcopy
from zipfile import ZipFile

import pytest

from . import native_keyboard_qualification as qualification
from . import native_keyboard_qualification_editor as editor
from .native_scoped_keys_consumer import SIGNATURE


def scope_observations():
    hwnd, sibling, pid, birth = '510', '511', 42, '638000000000000000'
    packets = [dict(zip(('vk', 'scan', 'extended', 'down'), edge, strict=True), signature=SIGNATURE,
                    hwnd=hwnd, foreground=hwnd, focus='ScopedKeysNext', observedMs=10 + ordinal)
               for ordinal, edge in enumerate(editor.DOWNS + editor.F8 + editor.UPS)]
    transition = {'ordinal': 4, 'packetTick': 13, 'transitionTick': 13, 'before': hwnd, 'after': sibling,
                  'originalRoot': hwnd, 'siblingRoot': sibling, 'originalPid': pid, 'siblingPid': pid,
                  'focus': 'ScopedKeysSiblingOnly'}

    def observation(foreground, count, pressed):
        return {'pid': pid, 'birth': birth, 'foreground': int(foreground), 'owners': [pid, pid],
                'roots': [int(hwnd), int(sibling)], 'pressed': pressed,
                'keyboard': {'hwnd': hwnd, 'foreground': foreground, 'scopeLoss': transition if count else None,
                             'packets': packets[:count], 'text': 'first', 'nextText': 'second',
                             'sibling': {'hwnd': sibling, 'packets': []}}}

    return (observation(hwnd, 0, []), observation(sibling, 4, editor.OWED),
            observation(sibling, 4, editor.OWED), observation(hwnd, 6, []))


@pytest.mark.parametrize('changed', ['early-up', 'forbidden-suffix', 'decoy-root', 'proxy-foreground', 'late-trigger', 'modified-text', 'foreign-packet', 'stuck'])
def test_scope_loss_rejects_wrong_receiver_order_and_physical_cleanup(changed):
    baseline = deepcopy(scope_observations())
    editor.scope_loss(*baseline)
    before, failed, pending, recovered = baseline
    if changed == 'early-up':
        failed['keyboard']['packets'] += recovered['keyboard']['packets'][4:5]
    elif changed == 'forbidden-suffix':
        failed['keyboard']['packets'].append({**failed['keyboard']['packets'][2], 'vk': 0x78})
    elif changed == 'decoy-root':
        pending['roots'][1] = 900
    elif changed == 'proxy-foreground':
        pending['foreground'] = before['foreground']
    elif changed == 'late-trigger':
        failed['keyboard']['scopeLoss']['transitionTick'] = 90
    elif changed == 'modified-text':
        recovered['keyboard']['nextText'] = 'replayed'
    elif changed == 'foreign-packet':
        recovered['keyboard']['sibling']['packets'].append({'vk': 0x11, 'down': False})
    elif changed == 'stuck':
        recovered['pressed'] = [0x11, 0xA2]
    with pytest.raises(ValueError):
        editor.scope_loss(before, failed, pending, recovered)


def test_optional_cancel_reply_is_retained_without_accepting_a_second_dispatch():
    request = {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {'name': 'ui_key_sequence', 'arguments': {}}}
    cancel = {'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': 5}}
    reply = {'jsonrpc': '2.0', 'id': 5, 'result': {}}
    sent = [{'direction': 'sent', 'text': json.dumps(row)} for row in (request, cancel)]
    received = {'direction': 'received', 'text': json.dumps(reply)}
    assert qualification.exchanges(sent) == ({5: request}, {}, {5: cancel})
    assert qualification.exchanges([*sent, received]) == ({5: request}, {5: reply}, {5: cancel})
    with pytest.raises(ValueError, match='reused original'):
        qualification.exchanges([*sent, sent[0]])
    with pytest.raises(ValueError, match='unaccounted'):
        qualification.exchanges(sent[:1])


def test_frozen_slot_inventory_and_exact_unmodified_descriptor_fields():
    fields, frozen = qualification.frozen_profiles()
    assert set(fields) == set(qualification.TOOLS)
    assert fields['ui_send_keys_batch']['delay_ms']['default'] == 50
    assert fields['ui_send_system_event']['mode']['default'] == 'toggle'
    native = {tool: {**item, 'description': qualification.DESCRIPTIONS.get(tool, item['description'])}
              for tool, item in frozen.items()}
    qualification.compare_catalog(native, frozen, candidate=True)
    native = deepcopy(native)
    native['ui_send_keys_batch']['inputSchema']['properties']['delay_ms']['default'] = 0
    with pytest.raises(ValueError, match='ui_send_keys_batch'):
        qualification.compare_catalog(native, frozen, candidate=True)


def test_bridge_less_extract_must_keep_verified_parked_bridge_and_exact_host(tmp_path):
    package = tmp_path / 'candidate.zip'
    with ZipFile(package, 'w') as archive:
        for member in qualification.MEMBERS:
            archive.writestr(member, member.encode())
    host = qualification.unpack(package, tmp_path / 'fallback')
    bridge = host.parent / qualification.MEMBERS[-1]
    parked = tmp_path / 'parked-verified-bridge.exe'
    members = qualification.file_members(package)
    expected = {'hostSha256': members.pop(qualification.MEMBERS[0]), 'packageMembers': members}
    qualification.verify_install(host, bridge, parked, expected)
    bridge.rename(parked)
    qualification.verify_install(host, None, parked, expected)
    bridge.write_bytes(parked.read_bytes())
    with pytest.raises(ValueError, match='exact candidate'):
        qualification.verify_install(host, None, parked, expected)
    bridge.unlink()
    parked.write_bytes(b'different bridge')
    with pytest.raises(ValueError, match='exact candidate'):
        qualification.verify_install(host, None, parked, expected)
