from __future__ import annotations

from collections import deque
from typing import Any

import pytest

from .helpers import ProbeSmokeSession, after_probe, one_probe_plan, runner


class DebugEvaluateProbeSession(ProbeSmokeSession):
    def __init__(self) -> None:
        super().__init__()
        self.evaluate_results: deque[Any] = deque()

    async def evaluate_expression(self, expression: str) -> Any:
        self.calls.append(("debug.evaluate", expression))
        return self.evaluate_results.popleft()


@pytest.mark.asyncio
async def test_debug_evaluate_session_fallback_blocks_error_payload() -> None:
    session = DebugEvaluateProbeSession()
    session.evaluate_results.extend(
        [
            {"error": "frame not stopped"},
            {"error": "frame not stopped"},
        ]
    )

    result = await runner(session).run(
        one_probe_plan(
            {
                "kind": "debug.evaluate",
                "name": "selected_value",
                "expression": "ViewModel.Mode",
            }
        )
    )

    probe = after_probe(result)
    assert result["status"] == "BLOCKED"
    assert probe["status"] == "BLOCKED"
    assert probe["reason"] == "frame not stopped"


class ThreadRecordingProbeSession(ProbeSmokeSession):
    """Session double whose evaluate adapter records the requested thread."""

    def __init__(self, *, thread_id: int | None = None, frame_id: int | None = None) -> None:
        super().__init__()
        self.thread_calls: list[tuple[str, int | None]] = []
        self.evaluate_kwargs: list[dict[str, Any]] = []
        self._thread_id = thread_id
        self._frame_id = frame_id

    async def evaluate(self, expression: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("debug.evaluate", expression))
        self.thread_calls.append((expression, kwargs.get("thread_id")))
        self.evaluate_kwargs.append(dict(kwargs))
        result: dict[str, Any] = {"status": "PASS", "result": "On"}
        if self._thread_id is not None:
            result["thread_id"] = self._thread_id
        if self._frame_id is not None:
            result["frame_id"] = self._frame_id
        return result


@pytest.mark.asyncio
async def test_debug_evaluate_probe_forwards_an_explicit_thread_id() -> None:
    """A probe-level thread_id reaches the evaluate adapter unchanged."""

    session = ThreadRecordingProbeSession(thread_id=9001, frame_id=77)

    result = await runner(session, {"debug.evaluate": session.evaluate}).run(
        one_probe_plan(
            {
                "kind": "debug.evaluate",
                "name": "worker_state",
                "phase": "after",
                "expression": "WpfSmokeApp.MainViewModel.MediaState",
                "thread_id": 9001,
                "frame_name": "Worker",
            }
        )
    )

    assert result["status"] == "PASS"
    assert session.thread_calls == [
        ("WpfSmokeApp.MainViewModel.MediaState", 9001),
    ]
    assert session.evaluate_kwargs == [{"thread_id": 9001, "frame_name": "Worker"}]


@pytest.mark.asyncio
async def test_debug_evaluate_probe_without_thread_id_keeps_the_default_call() -> None:
    """Omitting the field must not pass thread_id=None to the adapter."""

    session = ThreadRecordingProbeSession()

    await runner(session, {"debug.evaluate": session.evaluate}).run(
        one_probe_plan(
            {
                "kind": "debug.evaluate",
                "name": "selected_value",
                "phase": "after",
                "expression": "ViewModel.Mode",
            }
        )
    )

    assert session.thread_calls == [("ViewModel.Mode", None)]
    # The keyword must be absent, not present with a None value.
    assert session.evaluate_kwargs == [{}]


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_value", [0, -1, True, "9001", 1.5])
async def test_debug_evaluate_plan_rejects_a_non_positive_thread_id(
    thread_value: Any,
) -> None:
    """A malformed thread id is rejected by plan validation, before any run."""

    session = ThreadRecordingProbeSession()

    result = await runner(session, {"debug.evaluate": session.evaluate}).run(
        one_probe_plan(
            {
                "kind": "debug.evaluate",
                "name": "worker_state",
                "expression": "ViewModel.Mode",
                "thread_id": thread_value,
            }
        )
    )

    assert result["status"] == "INVALID_SETUP"
    assert any(
        "thread_id must be a positive integer" in error
        for error in result["validation_errors"]
    ), result["validation_errors"]
    assert session.thread_calls == []
