import pytest

from .native_source_roots_runner import expect_rows, locations, stage, verify_root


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
