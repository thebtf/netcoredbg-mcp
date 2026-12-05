import asyncio
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import PureWindowsPath

import pytest

from .native_inspection_wire_replay import Call
from .native_instrumentation_qualification import (
    ATTACHED_CONTROL,
    CONTROLS,
    bound_stop,
    confirmed_wheel_file_clear,
    recorded_controls,
)
from .native_instrumentation_runner import Journey, expired_cursor, terminal_continue_reply


def test_recognized_wheel_stop_needs_exact_location_and_positive_witness(tmp_path):
    other = tmp_path / "ControlSites.cs"
    expected = ("second", "before-checkpoint", tmp_path / "Program.cs", 58, "RunPass")
    historical = ("second", "after-function", other, 10, "OtherFile")

    class Wire:
        async def tool(self, *_):
            return {"state": "stopped", "location": {"file": str(other), "line": 10}}

    class Observer(Journey):
        async def stop_at(self, phase, site, file, line, method):
            assert (phase, site, file, line, method) == historical
            self.stops.append({"phase": phase, "site": site})
            return []

    observer = Observer(Wire(), tmp_path, None, expected[2], None, "reference")
    result = asyncio.run(observer.continue_to(*expected, known_wheel_stop=historical))
    assert result is None and observer.reference_difference == {
        "kind": "stopped-after-acknowledged-file-clear",
        "location": {"phase": "second", "site": "after-function"},
    }
    with pytest.raises(ValueError, match="Unexpected stop"):
        asyncio.run(observer.continue_to(*expected))


def bound_call(tool, sent, arguments, body):
    return Call({"params": {"name": tool, "arguments": arguments}}, {}, sent, sent + 1, None, body)


def test_wheel_file_clear_requires_the_exact_request_reply_and_later_bound_stop():
    source = PureWindowsPath("D:/owned/ControlSites.cs")
    frame = {"source": str(source), "line": 10}
    target = {"frame": frame}
    clear = bound_call("clear_breakpoints", 1, {"file": str(source)},
                       {"state": "stopped", "data": {"removed": 1}})
    continued = bound_call("continue_execution", 4, {},
                           {"state": "stopped", "location": {"file": str(source), "line": 10}})
    stack = bound_call("get_call_stack", 6, {}, {"state": "stopped", "data": {"frames": [frame]}})
    confirmed_wheel_file_clear(clear, continued, stack, target, source, 10)
    for wrong_clear in (
        replace(clear, body={"state": "stopped", "data": {"removed": 0}}),
        replace(clear, body={"state": "stopped", "data": {"removed": True}}),
        replace(clear, request={"params": {"name": "clear_breakpoints", "arguments": {}}}),
        replace(clear, received=5),
    ):
        with pytest.raises(ValueError, match="acknowledged clear"):
            confirmed_wheel_file_clear(wrong_clear, continued, stack, target, source, 10)
    no_location = replace(continued, body={"state": "stopped"})
    bound_stop(no_location, stack, target, source, 10)
    with pytest.raises(ValueError, match="witnessed stop"):
        confirmed_wheel_file_clear(clear, no_location, stack, target, source, 10)
    with pytest.raises(ValueError, match="witnessed stop"):
        bound_stop(continued, stack, {"frame": {**frame, "id": 99}}, source, 10)


def test_terminal_exit_and_expired_cursor_are_not_inferred_from_empty_payloads():
    assert terminal_continue_reply({"state": "terminated"}, released=False)
    old = {"state": "running", "exit_code": 0}
    assert terminal_continue_reply(old, released=True)
    assert not terminal_continue_reply(old, released=False)
    for body in ({"state": "stopped"}, {**old, "error": None}, {**old, "protocolError": {}},
                 {**old, "timed_out": True}, {**old, "exit_code": False}):
        assert not terminal_continue_reply(body, released=True)
    assert expired_cursor({"entries": [], "stale": True})
    assert not expired_cursor({"entries": [], "stale": False})
    assert not expired_cursor({"entries": [{"value": "retired"}], "stale": True})


def test_control_replay_requires_actual_cancellation_case(tmp_path):
    report = tmp_path / "instrumentation.trx"
    test_run = ET.Element(
        "TestRun", xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010"
    )
    results = ET.SubElement(test_run, "Results")
    nodes = {}
    for case in (test for names in CONTROLS.values() for test in names):
        name = f"NetCoreDbg.Mcp.Stateless.Tests.ModernMcp.ModernProtocolContractTests.{case}"
        nodes[case] = ET.SubElement(results, "UnitTestResult", testName=name, outcome="Passed")
    ET.ElementTree(test_run).write(report, encoding="utf-8")
    assert recorded_controls(report) == {case: list(names) for case, names in CONTROLS.items()}
    with pytest.raises(ValueError, match="required exact"):
        recorded_controls(report, windows=True)
    ET.SubElement(results, "UnitTestResult", testName=ATTACHED_CONTROL, outcome="Passed")
    ET.ElementTree(test_run).write(report, encoding="utf-8")
    assert ATTACHED_CONTROL in recorded_controls(report, windows=True)["AC-039-2"]
    cancellation = nodes["LegacyCompat_Continue_CancelledTraceEvaluationNeverResumes"]
    cancellation.set("testName", cancellation.attrib["testName"] + "_ChecksSetupOnly")
    ET.ElementTree(test_run).write(report, encoding="utf-8")
    with pytest.raises(ValueError, match="required exact"):
        recorded_controls(report)
