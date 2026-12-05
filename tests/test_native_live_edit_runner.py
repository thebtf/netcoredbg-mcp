import pytest

from .native_live_edit_runner import require_progress

NATIVE_EDITS = "edit 123 1000000000 0 17\nedit 123 1000000000 1 31\nedit 123 1000000000 2 47\n"


def test_live_edit_accepts_both_deltas_from_original_fixture():
    require_progress(NATIVE_EDITS, "edit", (123, 100.0), (17, 31, 47))


@pytest.mark.parametrize(
    ("witness", "rejection"),
    [
        (NATIVE_EDITS.replace("1000000000 2", "1000000001 2"), "different fixture"),
        (NATIVE_EDITS.replace("2 47", "2 31"), "expected delta"),
        (NATIVE_EDITS.replace("123 1000000000 2", "231 1000000000 2"), "different fixture"),
        (NATIVE_EDITS.replace("edit 123 1000000000 2 47\n", ""), "Missing or repeated"),
    ],
)
def test_live_edit_rejects_restarted_or_unchanged_fixture(witness, rejection):
    with pytest.raises(ValueError, match=rejection):
        require_progress(witness, "edit", (123, 100.0), (17, 31, 47))
