"""quick_evaluate must pause a real thread and honour the adapter's answer.

netcoredbg emits ``Stopped`` only for a selected existing thread (or all
threads). A fabricated id makes the pause request silently ineffective, so the
stop wait burns its whole window and the caller sees a misleading timeout.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from netcoredbg_mcp.dap.protocol import DAPResponse
from netcoredbg_mcp.session.state import DebugState, StackFrame, ThreadInfo


def _ok(seq: int, command: str, body: dict | None = None) -> DAPResponse:
    return DAPResponse(
        seq=seq,
        request_seq=seq,
        success=True,
        command=command,
        body=body or {},
    )


def _manager():
    with patch("netcoredbg_mcp.session.manager.DAPClient"):
        from netcoredbg_mcp.session import SessionManager

        return SessionManager()


@pytest.mark.asyncio
async def test_quick_evaluate_uses_a_real_thread_when_none_is_selected() -> None:
    """With no observed current thread, the pause must use an actual thread id."""

    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._state.current_thread_id = None
    manager._client.pause = AsyncMock(return_value=_ok(1, "pause"))
    manager._client.evaluate = AsyncMock(
        return_value=_ok(2, "evaluate", {"result": "ok", "type": "string"})
    )
    manager._client.continue_execution = AsyncMock(return_value=_ok(3, "continue"))
    manager.get_threads = AsyncMock(
        return_value=[ThreadInfo(id=4711, name="Main Thread")]
    )
    manager.get_stack_trace = AsyncMock(
        return_value=[StackFrame(id=1, name="Main", source="t.cs", line=1, column=1)]
    )
    original_prepare = manager.prepare_for_execution

    def mock_prepare() -> None:
        original_prepare()
        manager._execution_event.set()

    manager.prepare_for_execution = mock_prepare

    result = await manager.quick_evaluate("MediaState")

    assert result["result"] == "ok"
    # A real thread id, never the literal fallback 1.
    assert manager._client.pause.await_args.args[0] == 4711


@pytest.mark.asyncio
async def test_quick_evaluate_never_invents_thread_id_one() -> None:
    """The fabricated ``or 1`` fallback must not come back."""

    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._state.current_thread_id = None
    manager._client.pause = AsyncMock(return_value=_ok(1, "pause"))
    manager.get_threads = AsyncMock(return_value=[ThreadInfo(id=99, name="Worker")])
    manager._client.evaluate = AsyncMock(
        return_value=_ok(2, "evaluate", {"result": "ok", "type": "string"})
    )
    manager._client.continue_execution = AsyncMock(return_value=_ok(3, "continue"))
    manager.get_stack_trace = AsyncMock(return_value=[])
    original_prepare = manager.prepare_for_execution

    def mock_prepare() -> None:
        original_prepare()
        manager._execution_event.set()

    manager.prepare_for_execution = mock_prepare

    await manager.quick_evaluate("x")

    paused_threads = [call.args[0] for call in manager._client.pause.await_args_list]
    assert paused_threads == [99]


@pytest.mark.asyncio
async def test_quick_evaluate_raises_when_no_threads_exist() -> None:
    """Without a real thread the call must fail fast, not time out."""

    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._state.current_thread_id = None
    manager._client.pause = AsyncMock(return_value=_ok(1, "pause"))
    manager.get_threads = AsyncMock(return_value=[])

    with pytest.raises(RuntimeError, match="No threads available to pause"):
        await manager.quick_evaluate("x")

    manager._client.pause.assert_not_called()


@pytest.mark.asyncio
async def test_quick_evaluate_reports_adapter_pause_failure_immediately() -> None:
    """A rejected pause must surface its reason instead of waiting 5 seconds."""

    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._state.current_thread_id = 7
    manager._client.pause = AsyncMock(
        return_value=DAPResponse(
            seq=1,
            request_seq=1,
            success=False,
            command="pause",
            message="invalid thread id",
        )
    )
    manager._client.evaluate = AsyncMock()

    with pytest.raises(RuntimeError, match="Pause request failed.*invalid thread id"):
        await manager.quick_evaluate("x")

    manager._client.evaluate.assert_not_called()


@pytest.mark.asyncio
async def test_quick_evaluate_still_uses_observed_current_thread() -> None:
    """The observed current thread is preferred, and thread discovery is skipped."""

    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._state.current_thread_id = 1234
    manager._client.pause = AsyncMock(return_value=_ok(1, "pause"))
    manager._client.evaluate = AsyncMock(
        return_value=_ok(2, "evaluate", {"result": "ok", "type": "string"})
    )
    manager._client.continue_execution = AsyncMock(return_value=_ok(3, "continue"))
    manager.get_threads = AsyncMock(return_value=[ThreadInfo(id=1, name="Other")])
    manager.get_stack_trace = AsyncMock(
        return_value=[StackFrame(id=1, name="Main", source="t.cs", line=1, column=1)]
    )
    original_prepare = manager.prepare_for_execution

    def mock_prepare() -> None:
        original_prepare()
        manager._execution_event.set()

    manager.prepare_for_execution = mock_prepare

    await manager.quick_evaluate("x")

    assert manager._client.pause.await_args.args[0] == 1234
    manager.get_threads.assert_not_called()
