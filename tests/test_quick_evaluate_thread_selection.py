"""quick_evaluate must pause a real thread and honour the adapter's answer.

netcoredbg emits ``Stopped`` only for a selected existing thread (or all
threads). A fabricated id makes the pause request silently ineffective, so the
stop wait burns its whole window and the caller sees a misleading timeout.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from netcoredbg_mcp.dap.protocol import DAPEvent, DAPResponse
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
    manager.get_threads = AsyncMock(return_value=[ThreadInfo(id=4711, name="Main Thread")])
    manager.get_stack_trace = AsyncMock(
        return_value=[StackFrame(id=1, name="Main", source="t.cs", line=1, column=1)]
    )
    async def pause_thread(thread_id: int) -> DAPResponse:
        manager._on_stopped(
            DAPEvent(seq=1, event="stopped", body={"reason": "pause", "threadId": thread_id})
        )
        return _ok(1, "pause")

    manager._client.pause.side_effect = pause_thread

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
    async def pause_thread(thread_id: int) -> DAPResponse:
        manager._on_stopped(
            DAPEvent(seq=1, event="stopped", body={"reason": "pause", "threadId": thread_id})
        )
        return _ok(1, "pause")

    manager._client.pause.side_effect = pause_thread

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
    async def pause_thread(thread_id: int) -> DAPResponse:
        manager._on_stopped(
            DAPEvent(seq=1, event="stopped", body={"reason": "pause", "threadId": thread_id})
        )
        return _ok(1, "pause")

    manager._client.pause.side_effect = pause_thread

    await manager.quick_evaluate("x")

    assert manager._client.pause.await_args.args[0] == 1234
    manager.get_threads.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("frame_name", ["Worker", "Missing"])
async def test_quick_evaluate_uses_only_a_confirmed_named_frame(frame_name: str) -> None:

    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._state.current_thread_id = None
    manager._client.pause = AsyncMock(return_value=_ok(1, "pause"))
    manager._client.evaluate = AsyncMock(
        return_value=_ok(2, "evaluate", {"result": "ok", "type": "string"})
    )
    manager._client.continue_execution = AsyncMock(return_value=_ok(3, "continue"))
    manager.get_threads = AsyncMock(
        return_value=[
            ThreadInfo(id=4711, name="Main Thread"),
            ThreadInfo(id=9001, name="Fixture Worker"),
        ]
    )
    manager.get_stack_trace = AsyncMock(
        return_value=[
            StackFrame(id=7, name="Thread.Sleep", source="runtime.cs", line=1, column=1),
            StackFrame(id=77, name="Worker", source="t.cs", line=9, column=1),
        ]
    )

    async def pause_worker(thread_id: int) -> DAPResponse:
        manager._on_stopped(
            DAPEvent(seq=1, event="stopped", body={"reason": "pause", "threadId": thread_id})
        )
        return _ok(1, "pause")

    manager._client.pause.side_effect = pause_worker
    result = await manager.quick_evaluate(
        "WpfSmokeApp.MainViewModel.MediaState", thread_id=9001, frame_name=frame_name
    )

    assert manager._client.pause.await_args.args[0] == 9001
    # The frame comes from the requested thread, not from the first one.
    manager.get_stack_trace.assert_awaited_once_with(thread_id=9001, levels=32)
    if frame_name == "Missing":
        assert "found 0" in result["error"]
        manager._client.evaluate.assert_not_called()
        manager._client.continue_execution.assert_awaited_once_with(9001)
        return
    manager._client.evaluate.assert_awaited_once_with("WpfSmokeApp.MainViewModel.MediaState", 77)
    manager._client.continue_execution.assert_awaited_once_with(9001)
    assert result["thread_id"] == 9001
    assert result["frame_id"] == 77


@pytest.mark.asyncio
async def test_quick_evaluate_rejects_an_unobserved_thread_before_pausing() -> None:
    """A thread the adapter never reported must fail without pausing anything."""

    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._state.current_thread_id = None
    manager._client.pause = AsyncMock(return_value=_ok(1, "pause"))
    manager._client.evaluate = AsyncMock()
    manager.get_threads = AsyncMock(return_value=[ThreadInfo(id=4711, name="Main Thread")])

    with pytest.raises(RuntimeError, match="Thread 9001 was not observed"):
        await manager.quick_evaluate("x", thread_id=9001)

    manager._client.pause.assert_not_called()
    manager._client.evaluate.assert_not_called()


@pytest.mark.asyncio
async def test_quick_evaluate_preserves_an_unrelated_breakpoint_stop() -> None:
    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._client.evaluate = AsyncMock()
    manager._client.continue_execution = AsyncMock()
    manager.get_threads = AsyncMock(return_value=[ThreadInfo(id=321, name="Worker")])

    async def pause_with_unrelated_stop(_: int) -> DAPResponse:
        manager._on_stopped(
            DAPEvent(seq=1, event="stopped", body={"reason": "breakpoint", "threadId": 4711})
        )
        return _ok(1, "pause")

    manager._client.pause = AsyncMock(side_effect=pause_with_unrelated_stop)
    with pytest.raises(RuntimeError, match="No confirmed pause on thread 321"):
        await manager.quick_evaluate("x", thread_id=321)
    manager._client.evaluate.assert_not_called()
    manager._client.continue_execution.assert_not_called()
    assert manager._state.current_thread_id == 4711


@pytest.mark.asyncio
async def test_quick_evaluate_does_not_pause_a_new_debuggee_after_thread_discovery() -> None:
    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._client.pause = AsyncMock()

    async def threads_from_replaced_session() -> list[ThreadInfo]:
        manager._state.activity_epoch = object()
        return [ThreadInfo(id=321, name="old worker")]

    manager.get_threads = threads_from_replaced_session
    with pytest.raises(RuntimeError, match="debuggee changed"):
        await manager.quick_evaluate("x")
    manager._client.pause.assert_not_called()


@pytest.mark.asyncio
async def test_quick_evaluate_does_not_resume_a_stop_that_replaced_its_pause() -> None:
    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._state.current_thread_id = 321
    manager._client.continue_execution = AsyncMock()

    async def pause(_: int) -> DAPResponse:
        manager._on_stopped(
            DAPEvent(seq=1, event="stopped", body={"reason": "pause", "threadId": 321})
        )
        return _ok(1, "pause")

    async def evaluate(_: str, _frame: int) -> DAPResponse:
        manager._on_stopped(
            DAPEvent(seq=2, event="stopped", body={"reason": "breakpoint", "threadId": 4711})
        )
        return _ok(2, "evaluate", {"result": "stale evaluation"})

    manager._client.pause = AsyncMock(side_effect=pause)
    manager._client.evaluate = AsyncMock(side_effect=evaluate)
    result = await manager.quick_evaluate("x", frame_id=1)
    assert "no longer belongs" in result["error"]
    assert manager._state.current_thread_id == 4711
    manager._client.continue_execution.assert_not_called()


@pytest.mark.asyncio
async def test_quick_evaluate_reports_a_pause_that_never_stopped() -> None:
    """An accepted pause with no stop must name the thread instead of a bare timeout."""

    manager = _manager()
    manager._state.state = DebugState.RUNNING
    manager._state.current_thread_id = 9001
    manager._client.pause = AsyncMock(return_value=_ok(1, "pause"))
    manager._client.evaluate = AsyncMock()
    manager._client.continue_execution = AsyncMock(return_value=_ok(3, "continue"))

    with pytest.raises(RuntimeError, match="Thread 9001 did not pause within 5 seconds"):
        await manager.quick_evaluate("x")

    manager._client.evaluate.assert_not_called()
