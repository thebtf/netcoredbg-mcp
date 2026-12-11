import asyncio
import json

import pytest

from .native_window_discovery_consumer import ObservationError


@pytest.mark.parametrize(
    'fallback,reply_received,drain_proven',
    [(False, False, True), (True, False, True), (False, False, False), (True, True, True), (False, True, True)],
    ids=['primary-late-write', 'fallback-late-write', 'unproven-drain', 'fallback-reply', 'primary-replies'],
)
def test_theme_restores_only_after_completion_or_proven_drain(
    tmp_path, monkeypatch, fallback, reply_received, drain_proven,
):
    winreg = pytest.importorskip('winreg')
    from . import native_theme_consumer as theme

    original = dict.fromkeys(theme.VALUES, (1, winreg.REG_DWORD))
    late_write = dict.fromkeys(theme.VALUES, (0, winreg.REG_DWORD))
    state = original
    notifications = 0
    events = []
    cleanup = tmp_path / 'wpf-reference-processes.json'

    def restore(saved):
        nonlocal state
        events.append('restore')
        state = saved

    def broadcast():
        nonlocal notifications
        notifications += 1
        events.append('broadcast')

    def observe(_):
        apps, system = (state[name][0] for name in theme.VALUES)
        marker = 'Light' if apps else 'Dark'
        white, black = '#FFFFFFFF', '#FF000000'
        background, foreground = (white, black) if apps else (black, white)
        return {'pid': 11, 'processStartTicks': 12, 'theme': {
            'marker': marker, 'notifications': notifications, 'background': background, 'foreground': foreground,
            'appsUseLightTheme': apps, 'systemUsesLightTheme': system,
        }}

    monkeypatch.setattr(theme, 'theme_settings', lambda: state)
    monkeypatch.setattr(theme, 'restore_settings', restore)
    monkeypatch.setattr(theme, 'broadcast_restoration', broadcast)
    monkeypatch.setattr(theme, 'read_observation', observe)
    monkeypatch.setattr(theme, 'witness_log', lambda *_args, **_kwargs: None)

    class Wire:
        next_id = 1

        async def begin(self, method, params):
            assert method == 'tools/call'
            request_id = self.next_id
            self.next_id += 1
            if params['name'] == 'start_debug':
                assert params['arguments'].get('stealth_mode') is False
            elif params['name'] == theme.TOOL:
                events.append('send')
            return request_id

        async def response(self, request_id):
            nonlocal state, notifications
            if request_id >= 3 and not reply_received:
                asyncio.current_task().cancel()
                await asyncio.sleep(0)
            if request_id == 1:
                body = {'success': True}
            elif request_id == 2:
                body = {'debuggeePid': 11}
            elif fallback:
                body = {'error': theme.NO_BRIDGE}
            else:
                before = 'light' if state == original else 'dark'
                target = {3: 'dark', 4: 'light', 5: 'light'}[request_id]
                state = original if target == 'light' else late_write
                notifications += 1
                body = {'event': 'theme_change', 'from': before, 'to': target}
            return {'id': request_id, 'result': {'structuredContent': body}}

        async def abandon(self, request_id, _reason):
            assert request_id == 3
            events.append('cancel')

    async def capture(journey):
        nonlocal state
        try:
            return await journey(Wire(), tmp_path / 'fixture.dll', tmp_path / 'fixture', tmp_path / 'decoy',
                                 'wpf', 'reference', fallback=fallback)
        finally:
            if not reply_received:
                state = late_write
                events.append('late write')
            row = {'pid': 21, 'exit_code': 0, 'forced': False,
                   'remaining_observed_processes': 0 if drain_proven else 1}
            cleanup.write_text(json.dumps({'peer': row, 'decoy': {**row, 'pid': 22}}), encoding='utf-8')
            events.append('drained' if drain_proven else 'drain unproven')

    def run_cell():
        with theme.theme_capture(theme.journey, cleanup) as journey:
            return asyncio.run(capture(journey))

    if reply_received:
        facts = run_cell().rows[f'tool:{theme.TOOL}']['facts']
        if fallback:
            assert facts == {'refusal': theme.NO_BRIDGE}
            assert events == ['send', 'drained']
        else:
            assert facts == {'modesObserved': ['dark', 'light'], 'originalSettingsRestored': True}
            assert events == ['send', 'send', 'send', 'restore', 'broadcast', 'drained']
        assert state == original
    elif drain_proven:
        with pytest.raises(asyncio.CancelledError):
            run_cell()
        assert events == ['send', 'cancel', 'late write', 'drained', 'restore', 'broadcast']
        assert state == original
    else:
        with pytest.raises(ObservationError, match='no further fixture may start'):
            run_cell()
        assert events == ['send', 'cancel', 'late write', 'drain unproven']
        assert state == late_write
