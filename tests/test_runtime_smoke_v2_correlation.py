"""Opt-in same-media-instance correlation contract for runtime smoke v2."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from netcoredbg_mcp.session.runtime_smoke import RuntimeSmokeRunner, RuntimeSmokeRunRegistry

_CORRELATION_SCHEMA = "netcoredbg.runtime_smoke.correlation.v1"
_ENGINE_HASH = "7c24d6c4ee89a2fb9d80094dffd2626d2b711f960b5513af89bdf95067584daa"
_MEDIA_HASH = "b5f7caf51f752ccd762e1318592fa6b3c7b10b23fbffd11ba4efe1b1cafa91f0"


def _receipt(sequence: int, engine: str = "engine-01", media: str = "media-01") -> str:
    return json.dumps(
        {
            "schema": _CORRELATION_SCHEMA,
            "sequence": sequence,
            "media_engine_id": engine,
            "media_instance_id": media,
        }
    )


class CorrelatedSession:
    """Session double whose receipt text and debuggee values are independent."""

    def __init__(
        self,
        *,
        receipts: list[str] | None = None,
        engine_value: Any = "engine-01",
        media_value: Any = "media-01",
        trace_value: Any = "engine-01|media-01",
    ) -> None:
        self.session_id = "debug-session-01"
        self.state = SimpleNamespace(
            process_id=404,
            activity_epoch=object(),
            output_sequence=21,
            current_thread_id=17,
            current_frame_id=31,
        )
        self._engine_value = engine_value
        self._media_value = media_value
        self._trace_value = trace_value
        self.invoked: list[dict[str, Any]] = []
        self.evaluated: list[str] = []
        self.text_reads = 0
        # The receipt is a property of the application: the handler rewrites it.
        # An empty string means "no receipt has been written yet".
        self.current_receipt = ""
        self._receipts = list(receipts or [])

    async def invoke(self, **kwargs: Any) -> dict[str, Any]:
        self.invoked.append(dict(kwargs))
        if self._receipts:
            self.current_receipt = self._receipts.pop(0)
        return {"status": "PASS", "invoked": True}

    async def read_text(self, **_: Any) -> dict[str, Any]:
        self.text_reads += 1
        return {"status": "PASS", "text": self.current_receipt}

    async def evaluate(self, expression: str) -> dict[str, Any]:
        self.evaluated.append(expression)
        values = {
            "mediaEngine.EngineId": self._engine_value,
            "mediaEngine.InstanceId": self._media_value,
            "mediaEngine.EngineId + \"|\" + mediaEngine.InstanceId": self._trace_value,
        }
        if expression not in values:
            return {"status": "BLOCKED", "reason": "unknown expression"}
        return {"status": "PASS", "result": values[expression]}

    async def tracepoint(self, **_: Any) -> dict[str, Any]:
        return {
            "status": "PASS",
            "hit_count": 1,
            "logs": [{"value": self._trace_value, "timestamp": time.monotonic()}],
        }


def _plan(
    *,
    required_sources: list[str] | None = None,
    diagnostics_source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    transition: dict[str, Any] = {
        "id": "play",
        "settle": {"idle_ms": 0},
        "action": {
            "id": "play-action",
            "kind": "ui.invoke",
            "selector": {"automation_id": "mediaPlayPause"},
            "correlation_source": "play-action",
            "receipt": {
                "selector": {"automation_id": "mediaReceipt"},
                "timeout_ms": 0,
                "poll_interval_ms": 0,
            },
        },
        "probes": [
            {
                "kind": "debug.evaluate",
                "name": "engine-state",
                "expression": "mediaEngine.EngineId",
                "correlation_source": "engine-state",
                "identity": {
                    "engine_expression": "mediaEngine.EngineId",
                    "instance_expression": "mediaEngine.InstanceId",
                },
            },
            {
                "kind": "debug.tracepoint",
                "name": "play-handler",
                "file": "PlayerViewModel.cs",
                "line": 42,
                "expression": "mediaEngine.EngineId + \"|\" + mediaEngine.InstanceId",
                "expected_hit_count": 1,
                "correlation_source": "play-handler",
                "identity": {
                    "separator": "|",
                    "engine_expression": "mediaEngine.EngineId",
                    "instance_expression": "mediaEngine.InstanceId",
                },
            },
        ],
    }
    if required_sources is not None:
        transition["correlation"] = {
            "scope": "media_instance",
            "required_sources": required_sources,
        }
    if diagnostics_source is not None:
        transition["probes"].append(diagnostics_source)
    return {
        "schema": "netcoredbg.runtime_smoke.v2",
        "cases": [{"id": "media-playback", "transitions": [transition]}],
    }


def _diagnostics_probe(path: Path, **wait_json: Any) -> dict[str, Any]:
    payload = {
        "schema": "netcoredbg.runtime_smoke.diagnostics.v1",
        "app": {"name": "WpfSmokeApp"},
        "status": "PASS",
        "observations": [{"kind": "playback", "status": "PASS"}],
        "redaction": {"omit_fields": []},
        "limits": {
            "max_text_length": 240,
            "max_list_items": 8,
            "max_json_bytes": 32768,
        },
        "correlation": {
            "schema": _CORRELATION_SCHEMA,
            "media_engine_id": "engine-01",
            "media_instance_id": "media-01",
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return {
        "kind": "app_diagnostics",
        "name": "app-state",
        "phase": "after",
        **json.loads(json.dumps(_diagnostics_shape())),
        "correlation_source": "app-state",
        "wait_json": {"path": str(path), **wait_json},
    }


def _diagnostics_shape() -> dict[str, Any]:
    return {
        "schema": "netcoredbg.runtime_smoke.diagnostics.v1",
        "app": {"name": "WpfSmokeApp"},
        "status": "PASS",
        "observations": [{"kind": "playback", "status": "PASS"}],
        "redaction": {"omit_fields": []},
        "limits": {
            "max_text_length": 240,
            "max_list_items": 8,
            "max_json_bytes": 32768,
        },
    }


def _runner(session: CorrelatedSession) -> RuntimeSmokeRunner:
    return RuntimeSmokeRunner(
        session,
        service_adapters={
            "ui.invoke": session.invoke,
            "ui.text.read": session.read_text,
            "debug.evaluate": session.evaluate,
            "debug.tracepoint": session.tracepoint,
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", [None, "different media"])
async def test_debug_probe_reads_composite_identity_once_and_redacts_it(
    expected: str | None,
) -> None:
    expression = 'mediaEngine.EngineId + "|" + mediaEngine.InstanceId'
    plan = _plan(required_sources=["engine-state"])
    probe = plan["cases"][0]["transitions"][0]["probes"][0]
    probe.update(
        phase="after", expression=expression,
        identity={"composite_expression": expression, "separator": "|"},
    )
    if expected is not None:
        probe["expected"] = expected
    session = CorrelatedSession(trace_value='"engine-01|media-01"')
    result = await _runner(session).run(plan)
    transition = result["cases"][0]["transitions"][0]
    assert session.evaluated == [expression]
    assert transition["correlation"]["comparison"] == (
        "SAME_MEDIA_INSTANCE" if expected is None else "NOT_COMPARABLE"
    )
    assert "engine-01" not in str(result)
    assert "media-01" not in str(result)


@pytest.mark.asyncio
async def test_escaped_identity_and_conflicting_source_label_do_not_leak() -> None:
    engine = "private-engine"
    media = r"private\media"
    expression = 'mediaEngine.EngineId + "|" + mediaEngine.InstanceId'
    session = CorrelatedSession(trace_value=json.dumps(f"{engine}|{media}"))
    plan = _plan(required_sources=[engine])
    probe = plan["cases"][0]["transitions"][0]["probes"][0]
    probe.update(
        phase="after", expression=expression, correlation_source=engine,
        identity={"composite_expression": expression, "separator": "|"},
    )
    result = await _runner(session).run(plan)
    transition = result["cases"][0]["transitions"][0]
    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE"
    assert engine not in str(result)
    assert media not in str(result)
    assert json.dumps(media)[1:-1] not in str(result)


@pytest.mark.asyncio
async def test_running_identity_rejects_a_separate_assertion_expression() -> None:
    session = CorrelatedSession()
    session.state.state = "running"
    plan = _plan(required_sources=["engine-state"])
    result = await _runner(session).run(plan)
    transition = result["cases"][0]["transitions"][0]
    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE"
    assert session.evaluated == []


@pytest.mark.asyncio
async def test_partial_stopped_identity_is_redacted_without_certifying() -> None:
    class PartialSession(CorrelatedSession):
        async def evaluate(self, expression: str) -> dict[str, Any]:
            if expression == "mediaEngine.InstanceId":
                return {"error": "instance field unavailable"}
            return await super().evaluate(expression)

    result = await _runner(PartialSession()).run(_plan(required_sources=["engine-state"]))
    transition = result["cases"][0]["transitions"][0]
    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE"
    assert "engine-01" not in str(result)


@pytest.mark.asyncio
async def test_receipt_is_read_only_after_the_action_dispatches() -> None:
    events: list[str] = []

    class OrderingSession(CorrelatedSession):
        async def invoke(self, **kwargs: Any) -> dict[str, Any]:
            events.append("invoke")
            return await super().invoke(**kwargs)

        async def read_text(self, **kwargs: Any) -> dict[str, Any]:
            events.append("read")
            return await super().read_text(**kwargs)

    session = OrderingSession(receipts=[_receipt(1)])
    result = await _runner(session).run(_plan(required_sources=["play-action"]))

    assert result["cases"][0]["transitions"][0]["correlation"]["comparison"] == (
        "SAME_MEDIA_INSTANCE"
    )
    # One baseline read before the action, one observation after it. The accepted
    # sample must come from the post-action read, never from the baseline.
    assert events == ["read", "invoke", "read"], events


@pytest.mark.asyncio
async def test_receipt_read_before_action_would_not_be_accepted() -> None:
    """A receipt already present before the action is not fresh evidence."""

    class PrewrittenReceiptSession(CorrelatedSession):
        async def invoke(self, **kwargs: Any) -> dict[str, Any]:
            # Simulate the app never rewriting its receipt for this action.
            self._receipts = [_receipt(1)]
            return await super().invoke(**kwargs)

    session = PrewrittenReceiptSession(receipts=[_receipt(1)])
    plan = _plan(required_sources=["play-action"])
    plan["cases"][0]["transitions"].append(
        {
            "id": "play-again",
            "settle": {"idle_ms": 0},
            "correlation": {"scope": "media_instance", "required_sources": ["play-action"]},
            "action": {
                "id": "play-action",
                "kind": "ui.invoke",
                "selector": {"automation_id": "mediaPlayPause"},
                "correlation_source": "play-action",
                "receipt": {
                    "selector": {"automation_id": "mediaReceipt"},
                    "timeout_ms": 0,
                    "poll_interval_ms": 0,
                },
            },
        }
    )
    result = await _runner(session).run(plan)

    second = result["cases"][0]["transitions"][1]

    assert second["correlation"]["comparison"] == "NOT_COMPARABLE"
    assert second["actions"][0]["receipt"]["receipt"] == "stale_sequence"


@pytest.mark.asyncio
async def test_media_instance_correlation_reports_same_media_from_independent_sources() -> None:
    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(
        _plan(required_sources=["play-action", "engine-state", "play-handler"])
    )

    transition = result["cases"][0]["transitions"][0]

    assert transition["status"] == "PASS", transition
    assert transition["correlation"] == {
        "schema": _CORRELATION_SCHEMA,
        "scope": "media_instance",
        "status": "PASS",
        "comparison": "SAME_MEDIA_INSTANCE",
        "identity": {
            "media_engine_sha256": _ENGINE_HASH,
            "media_instance_sha256": _MEDIA_HASH,
        },
        "sources": ["play-action", "engine-state", "play-handler"],
    }
    assert result["correlations"] == [
        {
            "case_id": "media-playback",
            "transition_id": "play",
            "transition_index": 0,
            **transition["correlation"],
        }
    ]
    assert "engine-01" not in str(result)
    assert "media-01" not in str(result)


@pytest.mark.asyncio
async def test_plan_cannot_supply_the_claimed_identity() -> None:
    session = CorrelatedSession(receipts=[_receipt(1, engine="real-engine", media="real-media")])
    plan = _plan(required_sources=["play-action"])
    plan["cases"][0]["transitions"][0]["action"]["correlation"] = {
        "schema": _CORRELATION_SCHEMA,
        "media_engine_id": "claimed-engine",
        "media_instance_id": "claimed-media",
    }
    result = await _runner(session).run(plan)

    transition = result["cases"][0]["transitions"][0]

    # The plan's own identity is read nowhere: only the handler's receipt counts.
    assert transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"
    assert transition["correlation"]["identity"] != {
        "media_engine_sha256": hashlib.sha256(b"claimed-engine").hexdigest(),
        "media_instance_sha256": hashlib.sha256(b"claimed-media").hexdigest(),
    }
    assert "claimed-engine" not in str(result)
    assert "claimed-media" not in str(result)
    assert "real-engine" not in str(result)
    assert "real-media" not in str(result)


@pytest.mark.asyncio
async def test_stale_receipt_sequence_is_not_comparable() -> None:
    session = CorrelatedSession(receipts=[_receipt(7), _receipt(7)])
    plan = _plan(required_sources=["play-action"])
    plan["cases"][0]["transitions"].append(
        {
            "id": "play-again",
            "settle": {"idle_ms": 0},
            "action": {
                "id": "play-action",
                "kind": "ui.invoke",
                "selector": {"automation_id": "mediaPlayPause"},
                "correlation_source": "play-action",
                "receipt": {
                    "selector": {"automation_id": "mediaReceipt"},
                    "timeout_ms": 0,
                    "poll_interval_ms": 0,
                },
            },
        }
    )
    plan["cases"][0]["transitions"][1]["correlation"] = {
        "scope": "media_instance",
        "required_sources": ["play-action"],
    }
    result = await _runner(session).run(plan)

    first, second = result["cases"][0]["transitions"]

    assert first["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"
    assert second["correlation"]["comparison"] == "NOT_COMPARABLE"


@pytest.mark.asyncio
async def test_new_debuggee_generation_accepts_a_lower_fresh_receipt_sequence() -> None:
    """A replaced debuggee restarts the application's receipt numbering.

    The first case accepts sequence 9 for the selector and pins the run-wide
    monotonic floor at 9. The manager then replaces the debuggee, and the
    restarted application publishes its own receipt 2 before the action and 3
    after it. That read is fresh against the baseline this transition observed,
    so the new generation must not inherit the previous floor of 9 and be called
    stale.
    """
    session = CorrelatedSession()
    session.current_receipt = _receipt(2)
    session._receipts = [_receipt(9), _receipt(3)]
    plan = _plan(required_sources=["play-action"])
    first_case = json.loads(json.dumps(plan["cases"][0]))
    restarted_case = json.loads(json.dumps(first_case))
    restarted_case["id"] = "media-playback-restarted"
    plan["cases"] = [first_case, restarted_case]

    def replace_debuggee(_: dict[str, Any]) -> None:
        # The manager replaces per-debuggee state, which restarts the output
        # cursor and the application's own receipt numbering.
        session.state.activity_epoch = object()
        session.state.process_id = 405
        session.state.output_sequence = 1
        session.current_receipt = _receipt(2)

    def progress(case_result: dict[str, Any]) -> None:
        if case_result.get("id") == first_case["id"]:
            replace_debuggee(case_result)

    runner = RuntimeSmokeRunner(
        session,
        service_adapters={
            "ui.invoke": session.invoke,
            "ui.text.read": session.read_text,
            "debug.evaluate": session.evaluate,
            "debug.tracepoint": session.tracepoint,
        },
    )
    runner.attach_case_progress_notifier(progress)
    result = await runner.run(plan)

    first, restarted = (case["transitions"][0] for case in result["cases"])

    assert first["actions"][0]["receipt"]["observable"] is True
    assert first["actions"][0]["receipt"]["sequence"] == 9
    restarted_receipt = restarted["actions"][0]["receipt"]
    assert restarted_receipt.get("observable") is True, restarted_receipt
    assert restarted_receipt.get("sequence") == 3, restarted_receipt
    assert restarted["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE", restarted
    assert restarted_receipt.get("baseline_sequence") == 2, restarted_receipt
    assert result["status"] == "PASS", result


@pytest.mark.asyncio
async def test_missing_required_source_is_not_comparable() -> None:
    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(
        _plan(required_sources=["play-action", "engine-state", "absent-source"])
    )

    transition = result["cases"][0]["transitions"][0]

    assert transition["status"] == "BLOCKED"
    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE"
    assert transition["correlation"]["missing_sources"] == ["absent-source"]


@pytest.mark.asyncio
async def test_conflicting_debug_identities_are_not_comparable() -> None:
    session = CorrelatedSession(receipts=[_receipt(1)], media_value="media-02")
    result = await _runner(session).run(
        _plan(required_sources=["play-action", "engine-state"])
    )

    transition = result["cases"][0]["transitions"][0]

    assert transition["status"] == "BLOCKED"
    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE"
    assert transition["correlation"]["reason"] == "correlation tuples are unequal"


@pytest.mark.asyncio
async def test_duplicate_source_is_not_comparable() -> None:
    session = CorrelatedSession(receipts=[_receipt(1)])
    plan = _plan(required_sources=["engine-state"])
    plan["cases"][0]["transitions"][0]["probes"].append(
        {
            "kind": "debug.evaluate",
            "name": "engine-state-again",
            "expression": "mediaEngine.EngineId",
            "correlation_source": "engine-state",
            "identity": {
                "engine_expression": "mediaEngine.EngineId",
                "instance_expression": "mediaEngine.InstanceId",
            },
        }
    )
    result = await _runner(session).run(plan)

    transition = result["cases"][0]["transitions"][0]

    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE"
    assert transition["correlation"]["ambiguous_sources"] == ["engine-state"]


@pytest.mark.asyncio
async def test_diagnostic_file_without_identity_cannot_borrow_plan_identity(
    tmp_path: Path,
) -> None:
    """A plan-declared identity is never evidence that the file reported it."""

    diagnostic_path = tmp_path / "app-diagnostics-no-correlation.json"
    payload = _diagnostics_shape()
    diagnostic_path.write_text(json.dumps(payload), encoding="utf-8")
    probe = {
        "kind": "app_diagnostics",
        "name": "app-state",
        "phase": "after",
        **_diagnostics_shape(),
        "correlation_source": "app-state",
        # The plan tries to supply the identity itself.
        "correlation": {
            "schema": _CORRELATION_SCHEMA,
            "media_engine_id": "engine-01",
            "media_instance_id": "media-01",
        },
        "wait_json": {
            "path": str(diagnostic_path),
            "timeout_ms": 2000,
            "poll_interval_ms": 1,
        },
    }
    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(
        _plan(required_sources=["app-state"], diagnostics_source=probe)
    )

    observed_probe = result["cases"][0]["transitions"][0]["probes"]["after"][-1]

    assert observed_probe["correlation"]["status"] == "NOT_COMPARABLE", observed_probe
    assert result["cases"][0]["transitions"][0]["correlation"]["comparison"] == (
        "NOT_COMPARABLE"
    )
    assert "engine-01" not in str(result)
    assert "media-01" not in str(result)


@pytest.mark.asyncio
async def test_unbounded_diagnostic_file_is_not_comparable(tmp_path: Path) -> None:
    diagnostic_path = tmp_path / "app-diagnostics.json"
    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(
        _plan(
            required_sources=["app-state"],
            diagnostics_source=_diagnostics_probe(diagnostic_path, timeout_ms=0),
        )
    )

    transition = result["cases"][0]["transitions"][0]

    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE"
    assert "engine-01" not in str(result)
    assert "media-01" not in str(result)


@pytest.mark.asyncio
async def test_fresh_diagnostic_file_written_after_boundary_is_comparable(
    tmp_path: Path,
) -> None:
    """A file produced after the action's boundary is genuinely fresh evidence."""

    diagnostic_path = tmp_path / "app-diagnostics.json"
    session = CorrelatedSession(receipts=[_receipt(1)])
    plan = _plan(
        required_sources=["app-state"],
        diagnostics_source=_diagnostics_probe(
            diagnostic_path,
            timeout_ms=5000,
            poll_interval_ms=5,
        ),
    )

    async def write_after_boundary(**kwargs: Any) -> dict[str, Any]:
        # Emulate the real product: the handler writes the diagnostics file, so
        # it appears after the transition boundary and while the probe waits.
        await asyncio.to_thread(
            diagnostic_path.write_text,
            json.dumps(
                {
                    **_diagnostics_shape(),
                    "correlation": {
                        "schema": _CORRELATION_SCHEMA,
                        "media_engine_id": "engine-01",
                        "media_instance_id": "media-01",
                    },
                }
            ),
            "utf-8",
        )
        return await CorrelatedSession.invoke(session, **kwargs)

    async def delayed_invoke(**kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0.15)
        return await write_after_boundary(**kwargs)

    runner = RuntimeSmokeRunner(
        session,
        service_adapters={
            "ui.invoke": delayed_invoke,
            "ui.text.read": session.read_text,
            "debug.evaluate": session.evaluate,
            "debug.tracepoint": session.tracepoint,
        },
    )
    result = await runner.run(plan)

    transition = result["cases"][0]["transitions"][0]
    probe = transition["probes"]["after"][-1]

    assert probe["correlation"]["status"] == "OBSERVED", probe
    assert transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"
    assert "engine-01" not in str(result), "raw identity leaked"
    assert "media-01" not in str(result), "raw identity leaked"


@pytest.mark.asyncio
async def test_lifecycle_run_id_reaches_correlation_provenance() -> None:
    session = CorrelatedSession(receipts=[_receipt(1)])
    registry = RuntimeSmokeRunRegistry()

    def factory() -> RuntimeSmokeRunner:
        return RuntimeSmokeRunner(
            session,
            service_adapters={
                "ui.invoke": session.invoke,
                "ui.text.read": session.read_text,
                "debug.evaluate": session.evaluate,
                "debug.tracepoint": session.tracepoint,
            },
        )

    started = await registry.start(
        _plan(required_sources=["play-action", "engine-state", "play-handler"]),
        factory,
    )
    run_id = started["run_id"]
    for _ in range(60):
        result = await registry.get_result(run_id)
        if result.get("final"):
            break
        await asyncio.sleep(0)
    else:
        raise AssertionError("runtime smoke lifecycle run did not finish")

    transition = result["cases"][0]["transitions"][0]

    assert transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"
    assert transition["actions"][0]["correlation"]["provenance"]["run"]["id"] == run_id
    for probe in transition["probes"]["after"]:
        assert probe["correlation"]["provenance"]["run"]["id"] == run_id


@pytest.mark.asyncio
async def test_plan_without_the_option_is_unchanged() -> None:
    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(_plan())

    transition = result["cases"][0]["transitions"][0]

    assert result["status"] == "PASS"
    assert "correlation" not in transition
    assert "correlations" not in result
    assert session.invoked


@pytest.mark.asyncio
async def test_plan_without_the_option_emits_no_correlation_key_anywhere() -> None:
    """An unselected plan keeps its exact previous record shape."""

    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(_plan())

    transition = result["cases"][0]["transitions"][0]
    action_keys = set(transition["actions"][0])
    probe_keys = {key for probe in transition["probes"]["after"] for key in probe}

    assert "correlation" not in action_keys
    assert "correlation_source" not in action_keys
    assert "receipt" not in action_keys
    assert "correlation" not in probe_keys
    assert "correlation_source" not in probe_keys
    assert "correlation" not in json.dumps(result, sort_keys=True)
    # The receipt adapter must not even be called without the opt-in.
    assert session.text_reads == 0


@pytest.mark.asyncio
async def test_invalid_correlation_policy_rejects_the_plan() -> None:
    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(_plan(required_sources=["engine-state", "engine-state"]))

    assert result["status"] == "INVALID_SETUP"
    assert any("duplicates earlier source" in error for error in result["validation_errors"])


@pytest.mark.asyncio
async def test_receipt_without_monotonic_sequence_is_not_comparable() -> None:
    session = CorrelatedSession(
        receipts=['{"schema": "x", "media_engine_id": "leak-engine-token"}']
    )
    result = await _runner(session).run(_plan(required_sources=["play-action"]))

    transition = result["cases"][0]["transitions"][0]

    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE"
    assert transition["correlation"]["invalid_sources"] == ["play-action"]
    assert "leak-engine-token" not in str(result)


# --- Codex review findings: focused regressions -------------------------------


@pytest.mark.asyncio
async def test_positive_timeout_does_not_turn_a_stale_file_into_evidence(
    tmp_path: Path,
) -> None:
    """Finding 1: a polling timeout is not a freshness boundary.

    The file is written before the run. Raising ``timeout_ms`` from 0 to 5000
    must not upgrade it to SAME_MEDIA_INSTANCE.
    """
    diagnostic_path = tmp_path / "app-diagnostics.json"
    diagnostic_path.write_text(
        json.dumps(
            {
                **_diagnostics_shape(),
                "correlation": {
                    "schema": _CORRELATION_SCHEMA,
                    "media_engine_id": "engine-01",
                    "media_instance_id": "media-01",
                },
            }
        ),
        encoding="utf-8",
    )
    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(
        _plan(
            required_sources=["app-state"],
            diagnostics_source=_diagnostics_probe(
                diagnostic_path,
                timeout_ms=5000,
                poll_interval_ms=1,
            ),
        )
    )

    probe = result["cases"][0]["transitions"][0]["probes"]["after"][-1]

    assert probe["correlation"]["status"] == "NOT_COMPARABLE", probe
    assert result["cases"][0]["transitions"][0]["correlation"]["comparison"] == (
        "NOT_COMPARABLE"
    )
    # The rejection must be about freshness, not about a missing read.
    assert probe["value"]["wait_json"]["observed"] is True


@pytest.mark.asyncio
async def test_diagnostic_poll_waits_for_replacement_and_does_not_reuse_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "app.json"
    plan = _plan(
        required_sources=["app_diagnostics.app-state"],
        diagnostics_source=_diagnostics_probe(path, timeout_ms=200, poll_interval_ms=5),
    )
    plan["cases"][0].pop("id")
    transitions = plan["cases"][0]["transitions"]
    transitions[0].pop("id")
    diagnostics = transitions[0]["probes"][-1]
    diagnostics.pop("correlation_source")
    transitions.append({**transitions[0], "id": "play-again"})
    unselected = {**transitions[0], "id": "unselected"}
    unselected.pop("correlation")
    unselected["probes"] = []
    transitions.insert(1, unselected)
    replacement_tasks: list[asyncio.Task[None]] = []

    async def replace_report() -> None:
        await asyncio.sleep(0.03)
        replacement = path.with_suffix(".tmp")
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)

    class DiagnosticSession(CorrelatedSession):
        async def invoke(self, **kwargs: Any) -> dict[str, Any]:
            if not self.invoked:
                replacement_tasks.append(asyncio.create_task(replace_report()))
            return await super().invoke(**kwargs)

    session = DiagnosticSession(receipts=[_receipt(1), _receipt(2)])
    try:
        result = await _runner(session).run(plan)
    finally:
        await asyncio.gather(*replacement_tasks)

    first, unselected_result, second = result["cases"][0]["transitions"]
    assert first["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE", first
    assert second["correlation"]["comparison"] == "NOT_COMPARABLE", second
    assert "correlation" not in unselected_result["actions"][0]
    assert session.text_reads == 4
    assert "engine-01" not in str(result)
    assert "media-01" not in str(result)


@pytest.mark.asyncio
async def test_unnamed_case_provenance_cannot_alias_an_explicit_case_id() -> None:
    plan = _plan(required_sources=["engine-state"])
    case = plan["cases"][0]
    case["id"] = "case-0"
    plan["cases"].insert(0, {"transitions": case["transitions"]})
    result = await _runner(CorrelatedSession(receipts=[_receipt(1), _receipt(2)])).run(plan)
    assert result["status"] == "PASS", result
    case_ids = [
        record["transitions"][0]["probes"]["after"][0]["correlation"]["provenance"]["run"][
            "case_id"
        ]
        for record in result["cases"]
    ]
    assert case_ids[1] == "case-0"
    assert case_ids[0] != case_ids[1]
    assert result["cases"][0]["id"] is None


@pytest.mark.asyncio
async def test_case_paths_use_identities_observed_after_the_first_transition() -> None:
    plan = _plan(required_sources=["play-action"])
    transitions = plan["cases"][0]["transitions"]
    transitions[0]["probes"][0]["name"] = "sample-media-02"
    transitions.append({**transitions[0], "id": "again"})
    session = CorrelatedSession(receipts=[_receipt(1), _receipt(2, media="media-02")])
    result = await _runner(session).run(plan)
    assert result["status"] == "PASS", result
    assert "media-02" not in str(result)
    case = result["cases"][0]
    paths = [transition["probes"]["after"][0]["path"] for transition in case["transitions"]]
    assert paths[0] == paths[1] and paths[0] in case["after"]


@pytest.mark.asyncio
async def test_redacted_case_ids_do_not_alias_in_public_provenance() -> None:
    plan = _plan(required_sources=["play-action"])
    case = plan["cases"][0]
    case["id"] = "case-engine-01"
    plan["cases"].append({**case, "id": "case-media-01"})
    result = await _runner(CorrelatedSession(receipts=[_receipt(1), _receipt(2)])).run(plan)
    assert result["status"] == "PASS", result
    ids = [record["id"] for record in result["cases"]]
    assert ids[0] != ids[1]
    assert ids == [record["case_id"] for record in result["correlations"]]
    for record, safe_id in zip(result["cases"], ids, strict=True):
        assert record["cleanup"]["case_id"] == safe_id
        assert record["actions"][0]["correlation"]["provenance"]["run"]["case_id"] == safe_id
    assert "engine-01" not in str(result) and "media-01" not in str(result)


@pytest.mark.asyncio
async def test_public_case_id_does_not_emit_observed_raw_identity() -> None:
    plan = _plan(required_sources=["play-action", "engine-state"])
    plan["cases"][0]["id"] = "case-media-01"

    result = await _runner(CorrelatedSession(receipts=[_receipt(1)])).run(plan)

    case = result["cases"][0]
    assert result["correlations"][0]["case_id"] == case["id"]
    assert case["cleanup"]["case_id"] == case["id"]
    assert "media-01" not in str(result)


@pytest.mark.asyncio
async def test_public_transition_id_does_not_emit_observed_raw_identity() -> None:
    plan = _plan(required_sources=["play-action", "engine-state"])
    plan["cases"][0]["transitions"][0]["id"] = "step-media-01"

    result = await _runner(CorrelatedSession(receipts=[_receipt(1)])).run(plan)

    transition = result["cases"][0]["transitions"][0]
    assert result["correlations"][0]["transition_id"] == transition["id"]
    assert "media-01" not in str(result)


@pytest.mark.asyncio
async def test_shared_source_cannot_reintroduce_a_redacted_probe_label() -> None:
    plan = _plan(required_sources=["media-01"])
    probes = plan["cases"][0]["transitions"][0]["probes"]
    probes[0]["correlation_source"] = probes[1]["correlation_source"] = "media-01"
    probes[1].pop("identity")
    probes[1]["expression"] = "1"

    result = await _runner(CorrelatedSession(receipts=[_receipt(1)])).run(plan)

    assert result["status"] == "BLOCKED"
    assert "media-01" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_transitions", [False, True])
async def test_redacted_probe_paths_remain_unique_and_consistent(
    separate_transitions: bool,
) -> None:
    plan = _plan(required_sources=["play-action", "engine-state"])
    transitions = plan["cases"][0]["transitions"]
    probes = transitions[0]["probes"]
    probes[0]["name"] = "sample-engine-01"
    second = {**probes[0], "name": "sample-media-01"}
    if separate_transitions:
        transitions.append({**transitions[0], "id": "again", "probes": [second, probes[1]]})
    else:
        probes.append({**second, "correlation_source": "second"})
    result = await _runner(CorrelatedSession(receipts=[_receipt(1), _receipt(2)])).run(plan)
    assert result["status"] == "PASS", result
    case = result["cases"][0]
    for phase in ("before", "after"):
        for transition in case["transitions"]:
            paths = [probe["path"] for probe in transition["probes"][phase]]
            assert len(set(paths)) == len(paths)
            assert set(paths) == set(transition[phase])
        assert len(case[phase]) == 3
    assert "engine-01" not in str(result)
    assert "media-01" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_name", ["sample-media-01", 123])
async def test_correlated_probe_name_is_safe_in_records_and_aggregate_paths(
    probe_name: str | int,
) -> None:
    plan = _plan(required_sources=["play-action", "engine-state"])
    plan["cases"][0]["transitions"][0]["probes"][0]["name"] = probe_name

    result = await _runner(CorrelatedSession(receipts=[_receipt(1)])).run(plan)

    case = result["cases"][0]
    transition = case["transitions"][0]
    assert transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"
    assert "media-01" not in str(result)
    for phase in ("before", "after"):
        probe = transition["probes"][phase][0]
        assert probe["path"] in case[phase]
    assert transition["probes"]["before"][0]["path"] == transition["probes"]["after"][0]["path"]


@pytest.mark.asyncio
async def test_replaced_debuggee_epoch_cannot_inherit_bound_provenance() -> None:
    class ReplacedSession(CorrelatedSession):
        async def invoke(self, **kwargs: Any) -> dict[str, Any]:
            result = await super().invoke(**kwargs)
            self.state.activity_epoch = object()
            return result

    result = await _runner(ReplacedSession(receipts=[_receipt(1)])).run(
        _plan(required_sources=["play-action", "engine-state"])
    )
    transition = result["cases"][0]["transitions"][0]
    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE", transition


@pytest.mark.asyncio
async def test_trace_expected_count_applies_to_each_correlated_action() -> None:
    class CumulativeTraceSession(CorrelatedSession):
        def __init__(self) -> None:
            super().__init__()
            self.hits: list[dict[str, Any]] = []

        async def invoke(self, **kwargs: Any) -> dict[str, Any]:
            self.hits.append({"value": '"engine-01|media-01"', "timestamp": time.monotonic()})
            return await super().invoke(**kwargs)

        async def tracepoint(self, **_: Any) -> dict[str, Any]:
            return {"status": "PASS", "hit_count": len(self.hits), "logs": list(self.hits)}

    plan = _plan(required_sources=["play-handler"])
    transitions = plan["cases"][0]["transitions"]
    transitions.append({**transitions[0], "id": "play-again"})
    result = await _runner(CumulativeTraceSession()).run(plan)

    for transition in result["cases"][0]["transitions"]:
        assert transition["status"] == "PASS", transition
        assert transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"
        assert transition["probes"]["after"][1]["value"]["hit_count"] == 1


@pytest.mark.asyncio
async def test_trace_before_action_cannot_certify_after_action_or_leak_identity() -> None:
    class OldTraceSession(CorrelatedSession):
        hit: dict[str, Any] | None = None

        async def tracepoint(self, **_: Any) -> dict[str, Any]:
            if self.hit is None:
                self.hit = {"value": '"engine-01|media-01"', "timestamp": time.monotonic()}
            return {"status": "PASS", "hit_count": 1, "logs": [self.hit]}

    plan = _plan(required_sources=["play-handler"])
    trace = plan["cases"][0]["transitions"][0]["probes"][1]
    trace["phase"] = "both"
    result = await _runner(OldTraceSession(receipts=[_receipt(1)])).run(plan)
    transition = result["cases"][0]["transitions"][0]
    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE", transition
    assert "engine-01" not in str(result)
    assert "media-01" not in str(result)


@pytest.mark.asyncio
async def test_output_logging_between_action_and_probe_keeps_same_media() -> None:
    """Finding 2: ordinary DAP output must not invalidate one transition.

    Every sample of a transition shares the boundary captured before the action,
    so a moving ``output_sequence`` cannot split identical media into
    NOT_COMPARABLE.
    """

    session = CorrelatedSession(receipts=[_receipt(1)])

    original_invoke = session.invoke

    async def invoke_with_logging(**kwargs: Any) -> dict[str, Any]:
        result = await original_invoke(**kwargs)
        # The application logs something, advancing the output cursor.
        session.state.output_sequence += 7
        return result

    original_evaluate = session.evaluate

    async def evaluate_with_logging(expression: str) -> dict[str, Any]:
        result = await original_evaluate(expression)
        session.state.output_sequence += 3
        return result

    runner = RuntimeSmokeRunner(
        session,
        service_adapters={
            "ui.invoke": invoke_with_logging,
            "ui.text.read": session.read_text,
            "debug.evaluate": evaluate_with_logging,
            "debug.tracepoint": session.tracepoint,
        },
    )
    result = await runner.run(
        _plan(required_sources=["play-action", "engine-state", "play-handler"])
    )

    transition = result["cases"][0]["transitions"][0]

    assert transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"
    sequences = {
        sample["correlation"]["provenance"]["debuggee"]["sequence"]
        for sample in [
            transition["actions"][0],
            *transition["probes"]["after"],
        ]
    }
    # One bound sequence even though the live cursor advanced between samples.
    assert len(sequences) == 1, sequences


@pytest.mark.asyncio
async def test_first_run_preexisting_receipt_cannot_certify_the_action() -> None:
    """Finding 3: the first action of a run needs a real pre-action baseline."""

    session = CorrelatedSession()
    # The application already holds a receipt from an earlier run.
    session.current_receipt = _receipt(5)
    plan = _plan(required_sources=["play-action"])
    # The handler never rewrites the receipt for this request.
    session._receipts = []

    result = await _runner(session).run(plan)

    transition = result["cases"][0]["transitions"][0]
    evidence = transition["actions"][0]["receipt"]

    assert transition["correlation"]["comparison"] == "NOT_COMPARABLE", transition
    assert evidence["receipt"] == "stale_sequence", evidence


@pytest.mark.asyncio
async def test_empty_first_run_receipt_is_a_valid_baseline() -> None:
    """Finding 3 companion: an empty pre-action read is a real observation."""

    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(_plan(required_sources=["play-action"]))

    transition = result["cases"][0]["transitions"][0]

    assert transition["actions"][0]["receipt"]["baseline_sequence"] is None
    assert transition["actions"][0]["correlation"]["status"] == "OBSERVED"
    assert transition["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"


@pytest.mark.asyncio
async def test_stale_receipt_keeps_polling_until_the_fresh_one_arrives() -> None:
    """Finding 4: a stale first read must not end the configured wait."""

    session = CorrelatedSession()
    session.current_receipt = _receipt(2)
    plan = _plan(required_sources=["play-action"])
    transition = plan["cases"][0]["transitions"][0]
    transition["action"]["receipt"]["timeout_ms"] = 3000
    transition["action"]["receipt"]["poll_interval_ms"] = 10

    original_invoke = session.invoke

    async def invoke_then_publish_late(**kwargs: Any) -> dict[str, Any]:
        result = await original_invoke(**kwargs)
        # The receipt is still the old one when the first post-action read lands.
        session._receipts = []
        session.current_receipt = _receipt(2)

        async def publish() -> None:
            await asyncio.sleep(0.2)
            session.current_receipt = _receipt(3)

        session._late_publish = asyncio.get_running_loop().create_task(publish())
        return result

    runner = RuntimeSmokeRunner(
        session,
        service_adapters={
            "ui.invoke": invoke_then_publish_late,
            "ui.text.read": session.read_text,
            "debug.evaluate": session.evaluate,
            "debug.tracepoint": session.tracepoint,
        },
    )
    result = await runner.run(plan)
    await session._late_publish

    observed = result["cases"][0]["transitions"][0]

    assert observed["actions"][0]["receipt"]["observable"] is True
    assert observed["actions"][0]["receipt"]["sequence"] == 3
    assert observed["correlation"]["comparison"] == "SAME_MEDIA_INSTANCE"


@pytest.mark.asyncio
async def test_stale_receipt_stops_at_the_configured_deadline() -> None:
    """Finding 4 companion: polling is bounded, not infinite."""

    session = CorrelatedSession()
    session.current_receipt = _receipt(2)
    plan = _plan(required_sources=["play-action"])
    transition = plan["cases"][0]["transitions"][0]
    transition["action"]["receipt"]["timeout_ms"] = 200
    transition["action"]["receipt"]["poll_interval_ms"] = 10
    session._receipts = []

    result = await _runner(session).run(plan)

    evidence = result["cases"][0]["transitions"][0]["actions"][0]["receipt"]

    assert evidence["receipt"] == "stale_sequence"
    assert result["cases"][0]["transitions"][0]["correlation"]["comparison"] == (
        "NOT_COMPARABLE"
    )
