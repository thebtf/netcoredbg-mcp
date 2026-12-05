import xml.etree.ElementTree as ET

import pytest

from .native_instrumentation_qualification import CONTROLS, recorded_controls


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
    assert recorded_controls(report) == CONTROLS
    cancellation = nodes["LegacyCompat_Continue_CancelledTraceEvaluationNeverResumes"]
    cancellation.set("testName", cancellation.attrib["testName"] + "_ChecksSetupOnly")
    ET.ElementTree(test_run).write(report, encoding="utf-8")
    with pytest.raises(ValueError, match="required exact"):
        recorded_controls(report)
