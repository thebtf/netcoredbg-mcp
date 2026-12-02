"""Opt-in same-media-instance correlation contract for runtime smoke v2."""

from __future__ import annotations

import asyncio
import hashlib
import json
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
            output_sequence=21,
            current_thread_id=17,
            current_frame_id=31,
        )
        self._receipts = list(receipts or [])
        self._engine_value = engine_value
        self._media_value = media_value
        self._trace_value = trace_value
        self.invoked: list[dict[str, Any]] = []
        self.evaluated: list[str] = []
        self.text_reads = 0

    async def invoke(self, **kwargs: Any) -> dict[str, Any]:
        self.invoked.append(dict(kwargs))
        return {"status": "PASS", "invoked": True}

    async def read_text(self, **_: Any) -> dict[str, Any]:
        self.text_reads += 1
        if not self._receipts:
            return {"status": "PASS", "text": ""}
        return {"status": "PASS", "text": self._receipts.pop(0)}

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
            "logs": [{"value": self._trace_value}],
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
    # The receipt must be observed after the handler ran, never before.
    assert events.index("invoke") < events.index("read"), events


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
async def test_bounded_diagnostic_file_supplies_a_comparable_source(tmp_path: Path) -> None:
    diagnostic_path = tmp_path / "app-diagnostics.json"
    session = CorrelatedSession(receipts=[_receipt(1)])
    result = await _runner(session).run(
        _plan(
            required_sources=["app-state"],
            diagnostics_source=_diagnostics_probe(
                diagnostic_path,
                timeout_ms=2000,
                poll_interval_ms=1,
            ),
        )
    )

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
