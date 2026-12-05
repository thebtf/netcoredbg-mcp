import pytest

from .native_output_parity import BEFORE, require_bound_status, require_limited_search


def test_limited_search_rejects_matches_shifted_across_the_retained_boundary():
    expected = [BEFORE, *(f"NCD042 sample-{i:02} Σ" for i in range(1, 53))]
    valid = [
        {"line_number": i + 2, "match": row, "context": [row]}
        for i, row in enumerate(expected[1:51])
    ]
    require_limited_search({"match_count": 52, "matches": valid}, expected)
    valid[0]["line_number"] = 1
    with pytest.raises(ValueError, match="line coordinates"):
        require_limited_search({"match_count": 52, "matches": valid}, expected)


def test_checkpoint_failure_needs_the_actual_forbidden_marker():
    with pytest.raises(ValueError, match="not the actual marker"):
        require_bound_status(
            {
                "data": {
                    "status": "FAIL",
                    "forbidden_matches": [
                        {"pattern": BEFORE, "text": "irrelevant from earlier output"},
                    ],
                }
            },
            "FAIL",
            BEFORE,
        )
