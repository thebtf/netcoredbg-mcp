import pytest

from .native_scoped_keys_consumer import cancel_prefix, pair, suffix, transitions
from .native_window_discovery_consumer import ObservationError
from .native_window_read_pair import candidate_reference_frameworks


def packets(transitions_, hwnd='100'):
    return [dict(vk=vk, scan=scan, extended=extended, down=down, hwnd=hwnd, signature=0x4E434442)
            for vk, scan, extended, down in transitions_]


def test_keypad_and_ordinary_are_distinct_receiver_evidence():
    stored = packets(pair(13, 0x1C, True))
    assert transitions(stored, '100') != pair(13, 0x1C)
    with pytest.raises(ObservationError, match='wrong receiving HWND'):
        transitions(stored, '200')
    with pytest.raises(ObservationError, match='history changed'):
        suffix(stored, packets(pair(13, 0x1C)))


@pytest.mark.parametrize('failure', ['duplicated', 'no release', 'wrong release order', 'all keys'])
def test_cancel_oracle_rejects_non_prefix_or_incomplete_cleanup(failure):
    down = [(17, 0x1D, False, True), (16, 0x2A, False, True)]
    up = [(16, 0x2A, False, False), (17, 0x1D, False, False)]
    first, second = pair(0x77, 0x42), pair(0x78, 0x43)
    assert cancel_prefix(packets(down + first + up), '100', first + second) == 1
    wrong = {'duplicated': down + first + first + up, 'no release': down + first,
             'wrong release order': down + first + up[::-1], 'all keys': down + first + second + up}
    with pytest.raises(ObservationError):
        cancel_prefix(packets(wrong[failure]), '100', first + second)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['settled', 'missing-release', 'wrong-order'])
async def test_same_window_focus_loss_waits_for_the_receiver_to_publish_owed_releases(monkeypatch, tmp_path, outcome):
    from types import SimpleNamespace

    from . import native_scoped_keys_consumer as scoped

    class ReachedNextTool(Exception):
        pass

    hwnd = '100'
    before = {'hwnd': hwnd, 'foreground': hwnd, 'focus': scoped.EDITOR,
              'text': 'original', 'nextText': 'sibling', 'packets': []}
    prefix = [(17, 0x1D, False, True), (16, 0x2A, False, True), *pair(0x71, 0x3C)]
    releases = [(16, 0x2A, False, False), (17, 0x1D, False, False)]
    first_sample = {**before, 'focus': 'ScopedKeysNext', 'packets': [
        {**packet, 'focus': scoped.EDITOR, 'foreground': hwnd} for packet in packets(prefix)
    ]}
    after = {**first_sample, 'packets': first_sample['packets'] + [
        {**packet, 'focus': 'ScopedKeysNext', 'foreground': hwnd} for packet in packets(releases)
    ]}
    enter_sample = {**before, 'text': 'original\n', 'packets': [
        {**packet, 'focus': scoped.EDITOR} for packet in packets(pair(13, 0x1C, True))
    ]}
    for sample in (first_sample, after):
        sample['text'] = enter_sample['text']
        sample['packets'] = enter_sample['packets'] + sample['packets']
    replies = iter([
        {'status': 'PASS', 'sent_keys': ['NUMPADENTER'], 'sent_count': 1},
        {'status': 'FAIL', 'sent_count': 0},
        {'status': 'FAIL', 'sent_count': 0, 'focused': {'target_focus_verified': False}},
        {'status': 'FAIL', 'sent_keys': ['F2'], 'sent_count': 1, 'reason': scoped.FOCUS_CHANGED,
         'release_result': {'released': True, 'modifiers': [], 'failures': []},
         'final_held_modifiers': [], 'unreleased_keys': []},
    ])

    async def send(_wire, tool, _args):
        if tool == 'ui_find_element':
            raise ReachedNextTool()
        body = next(replies)
        return SimpleNamespace(error=None, body=body, envelope=body)

    if outcome == 'wrong-order':
        after['packets'][-2:] = reversed(after['packets'][-2:])
    samples = (first_sample,) if outcome == 'missing-release' else (first_sample, after)

    async def observe(label, complete=lambda _: True, *, fresh=False):
        if label != 'focus-changed':
            return enter_sample
        for sample in samples:
            if complete(sample):
                return sample
        raise TimeoutError('owed receiver packets never appeared')

    async def physical(_label):
        return {'pressed': [], 'foreground': int(hwnd), 'keyboard': after}

    async def foreign(_label):
        return None

    monkeypatch.setenv('PARITY_MODE', 'qualification')
    monkeypatch.setattr(scoped, 'call', send)
    monkeypatch.setattr(scoped.ctypes, 'WinDLL', lambda *_a, **_kw: SimpleNamespace(GetAsyncKeyState=lambda _: 0), raising=False)
    expected = {'settled': ReachedNextTool, 'missing-release': TimeoutError, 'wrong-order': ObservationError}[outcome]
    with pytest.raises(expected):
        await scoped.journey(None, None, tmp_path, tmp_path / 'decoy', 'wpf', 'candidate',
                             editor=(None, observe, foreign, (33, 'birth'), hwnd, before, physical))


def test_keyboard_scope_has_one_native_primary_wpf_cell():
    parameters = ('NCD-032', ('ui_key_sequence',), ('primary',), ('wpf',), 'scoped-keys')
    assert candidate_reference_frameworks(*parameters, None) == ()
    with pytest.raises(ValueError, match='wrong reference fixture set'):
        candidate_reference_frameworks(*parameters, ('wpf',))
    with pytest.raises(ValueError, match='native primary WPF'):
        candidate_reference_frameworks('NCD-032', ('ui_key_sequence',), ('fallback',), ('wpf',), 'scoped-keys', None)
