import pytest

from .native_source_roots_runner import (
    expect_rows,
    locations,
    require_source_refusal,
    stage,
    verify_diagnostics,
    verify_root,
)


@pytest.mark.parametrize(
    "reply",
    [
        {"error": "ordinary refusal", "data": {"lines": ["private marker"]}},
        {"error": "ordinary refusal: private marker"},
        {"data": {"lines": []}},
    ],
)
def test_source_refusal_cannot_hide_unauthorized_fixture_contents(reply):
    with pytest.raises(ValueError, match="expected refusal"):
        require_source_refusal(reply, "private marker", "fixture boundary")


def test_lookalike_source_root_cannot_satisfy_received_call(tmp_path):
    alpha, beta = tmp_path / "alpha", tmp_path / "beta"
    expected, lookalike = locations(stage(alpha, "alpha")), locations(stage(beta, "beta"))
    assert [(row["file"], row["line"]) for row in expected] == [
        (row["file"], row["line"]) for row in lookalike
    ]
    with pytest.raises(ValueError, match="changed"):
        expect_rows({"count": len(lookalike), "results": lookalike}, expected)
    with pytest.raises(ValueError, match="honor its own MCP root"):
        verify_root({"state": "idle"}, {"project_root": str(beta)}, alpha)


def test_out_of_order_or_truncated_locations_cannot_pass(tmp_path):
    rows = locations(stage(tmp_path / "alpha", "alpha"))
    assert rows[0]["file"] == "Alpha.cs"
    expect_rows({"count": 2, "results": rows}, rows)
    with pytest.raises(ValueError, match="reordered"):
        expect_rows({"count": 2, "results": rows[::-1]}, rows)
    with pytest.raises(ValueError, match="Missing"):
        expect_rows({"count": 2, "results": rows[:1]}, rows)


@pytest.mark.parametrize("substitution", ["another-file", "wrong-line", "warning-unfiltered"])
def test_diagnostics_reject_wrong_location_and_ignored_warning_filter(tmp_path, substitution):
    source = tmp_path / "Probe.cs"
    project = source.with_suffix(".csproj")
    expected = {("error", "CS1029", 3, "probe failed"), ("warning", "CS1030", 1, "probe warning")}
    common = {"file": str(source), "project": str(project), "column": 5}
    error = dict(common, severity="error", code="CS1029", line=3, message="probe failed")
    warning = dict(common, severity="warning", code="CS1030", line=1, message="probe warning")
    result = {
        "success": False,
        "state": "failed",
        "command": "build",
        "configuration": "Debug",
        "exitCode": 1,
        "projectPath": str(project),
        "workingDirectory": str(tmp_path),
        "commandLine": ["dotnet", "build", str(project)],
        "errorCount": 1,
        "warningCount": 1,
        "diagnostics": [error],
    }
    verify_diagnostics(result, source, expected, filtered=True)
    if substitution == "another-file":
        error["file"] = str(tmp_path / "Other.cs")
    elif substitution == "wrong-line":
        error["line"] = 2
    else:
        result["diagnostics"] = [error, warning]
    with pytest.raises(ValueError, match="diagnostic|Diagnostic"):
        verify_diagnostics(result, source, expected, filtered=True)
