import pytest

from .native_file_dialog_consumer import require_accepted, require_candidate_methods, unchanged_dialog


PATH = r"C:\scratch\dialog-save-output.txt"
INITIAL = {"kind": "save", "expectedPath": PATH, "generation": 1, "openSeq": 7, "dialogHandle": "10"}
ACCEPTED = {**INITIAL, "phase": "closed", "dialogDestroyed": True, "dialogResult": True,
            "outcome": "accepted", "fileOkCount": 1, "acceptedPath": PATH, "markerWritten": "ncd-034-save-output"}
RESULT = {"completed": True, "path": PATH, "editMethod": "set_value(id=1148)", "buttonMethod": "invoke(id=1)"}


@pytest.mark.parametrize("method", ["set_value(id=1148)", "set_value(edit within id=FileNameControlHost)"])
def test_save_probe_rejects_success_without_the_addressed_native_edit(method):
    with pytest.raises(ValueError, match="bounded filename edit"):
        require_candidate_methods("save", {**RESULT, "editMethod": method}, probe=True)


def test_addressed_edit_does_not_allow_a_different_accept_button():
    with pytest.raises(ValueError, match="bound accept button"):
        require_candidate_methods("save", {**RESULT,
            "editMethod": "replace_selection(edit id=1001 within id=FileNameControlHost)",
            "buttonMethod": "invoke(name=Open)"}, probe=True)


@pytest.mark.parametrize(("observation", "reason"), [
    ({"generation": 2}, "another dialog"),
    ({"outcome": "closed", "dialogResult": False}, "exactly one acceptance"),
    ({"fileOkCount": 2}, "exactly one acceptance"),
    ({"acceptedPath": r"C:\scratch\other.txt"}, "exact path"),
    ({"markerWritten": None}, "exact path"),
])
def test_a_completed_reply_does_not_replace_exact_receiver_evidence(observation, reason):
    with pytest.raises(ValueError, match=reason):
        require_accepted("save", PATH, INITIAL, {**ACCEPTED, **observation}, RESULT)


def test_refusal_does_not_hide_a_foreign_filename_edit():
    before = {**INITIAL, "dialogVisible": True, "fileOkCount": 0, "editStateHash": "a" * 64}
    with pytest.raises(ValueError, match="changed or accepted"):
        unchanged_dialog(before, {**before, "editStateHash": "b" * 64})
