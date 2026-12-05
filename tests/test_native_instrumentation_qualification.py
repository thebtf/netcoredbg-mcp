import asyncio
import xml.etree.ElementTree as ET

import pytest

from .native_instrumentation_qualification import CONTROLS, recorded_controls
from .native_instrumentation_runner import Journey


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
    cancellation = nodes["LegacyCompat_Continue_CancelledTraceEvaluationNeverResumes"]
    cancellation.set("testName", cancellation.attrib["testName"] + "_ChecksSetupOnly")
    ET.ElementTree(test_run).write(report, encoding="utf-8")
    with pytest.raises(ValueError, match="required exact"):
        recorded_controls(report)
