import xml.etree.ElementTree as ET

import pytest

from .native_output_qualification import CONTROL_CASES, controls


@pytest.mark.parametrize(
    ("alteration", "rejection"),
    [
        ("failed", "did not pass"),
        ("absent", "Missing managed evidence"),
        ("lookalike", "Missing managed evidence"),
    ],
)
def test_exact_output_receipt_rejects_failed_or_absent_interruption(
    tmp_path, alteration, rejection
):
    report = tmp_path / "output.trx"
    test_run = ET.Element(
        "TestRun", xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010"
    )
    results = ET.SubElement(test_run, "Results")
    for case in (test for names in CONTROL_CASES.values() for test in names):
        owner = "ModernProtocolContractTests"
        outcome = "Passed"
        if case == "LegacyRuntimeSmoke_OutputSinceUsesOwnedCheckpointAndPreservesAssertionResults":
            owner = "RegistryShutdownContractTests"
            if alteration == "absent":
                continue
            if alteration == "lookalike":
                case += "_OnlyChecksSetup"
            else:
                outcome = "Failed"
        name = f"NetCoreDbg.Mcp.Stateless.Tests.ModernMcp.{owner}.{case}"
        ET.SubElement(results, "UnitTestResult", testName=name, outcome=outcome)
    ET.ElementTree(test_run).write(report, encoding="utf-8")
    with pytest.raises(ValueError, match=rejection):
        controls(report)
