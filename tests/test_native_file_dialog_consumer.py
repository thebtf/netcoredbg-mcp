import pytest

from . import native_file_dialog_consumer as dialog_consumer
from .native_file_dialog_consumer import (
    closed_open_facts, compare_closed_open, require_accepted, require_candidate_methods, require_unaccepted_close, unchanged_dialog,
)
from .native_window_discovery_consumer import Call, Recorder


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


@pytest.mark.parametrize(("reply", "changes", "outcome", "effects"), [
    ({"error": "No owned dialog"}, {}, "refused", {}),
    ({"completed": True}, {}, "claimed-success", {}),
    ({"completed": True, "error": "contradictory"}, {}, "claimed-success", {}),
    ({"error": "Could not finish"}, {"editStateHash": "b" * 64}, "refused",
     {"editStateHash": {"before": "a" * 64, "after": "b" * 64}}),
    ({"completed": True}, {"fileOkCount": 1, "returnedPath": PATH}, "claimed-success",
     {"fileOkCount": {"before": 0, "after": 1}, "returnedPath": {"before": None, "after": PATH}}),
])
def test_closed_open_reply_and_independent_effects_are_separate(reply, changes, outcome, effects):
    before = {"fileOkCount": 0, "editStateHash": "a" * 64, "returnedPath": None}
    answer = Call("ui_file_dialog", {"path": PATH}, {}, {"result": {"structuredContent": reply}})
    assert closed_open_facts(answer, before, {**before, **changes}) == {
        "originalAccepted": False, "reply": outcome, "decoyChanges": effects,
    }


@pytest.mark.parametrize(("native_reply", "native_edit"), [
    ({"error": "No owned dialog"}, "a" * 64),
    ({"error": "No owned dialog"}, "b" * 64),
    ({"completed": True}, "a" * 64),
])
def test_closed_open_comparison_retains_reference_effect_and_requires_clean_native_refusal(native_reply, native_edit):
    reference, candidate = Recorder("wpf", "reference"), Recorder("wpf", "candidate")
    tool = "ui_file_dialog"
    before = {"editStateHash": "a" * 64}
    for recorder, reply, after in ((reference, {"completed": True}, {"editStateHash": "b" * 64}),
                                  (candidate, native_reply, {"editStateHash": native_edit})):
        call = Call(tool, {"path": PATH}, {}, {"result": {"structuredContent": reply}})
        facts = {**closed_open_facts(call, before, after), "decoyOwnerChanges": {}}
        recorder.record(f"tool:{tool}", "Closed Open", facts, [call])
    if native_reply.get("error") and native_edit == "a" * 64:
        row = compare_closed_open(reference, candidate, (tool,))[f"tool:{tool}"]
        assert row["reference"]["originalAccepted"] is False
        assert row["reference"]["decoyChanges"]["editStateHash"]["after"] == "b" * 64
    else:
        with pytest.raises(ValueError, match="decoy untouched"):
            compare_closed_open(reference, candidate, (tool,))


@pytest.mark.parametrize("mismatch", [{"processStartTicks": "901"}, {"dialogHandle": "11"},
                                      {"fileOkCount": 1}, {"dialogResult": True}])
def test_a_close_must_destroy_the_original_incarnation_without_acceptance(mismatch):
    opened = {**INITIAL, "kind": "open", "processStartTicks": "900", "pid": 42, "ownerHandle": "30",
              "title": "Discovery File Dialog", "role": "main", "seq": 7}
    closed = {**opened, "seq": 8, "closeSeq": 8, "phase": "closed", "dialogVisible": False,
              "dialogDestroyed": True, "outcome": "closed", "dialogResult": False, "fileOkCount": 0}
    require_unaccepted_close(opened, closed)
    with pytest.raises(ValueError, match="original Open dialog"):
        require_unaccepted_close(opened, {**closed, **mismatch})


PENDING_PATH = r"C:\scratch\dialog-open-input.txt"
ARMED = {"rejectedPath": None, "closePosted": False}
PENDING = {"kind": "open", "title": "Discovery File Dialog", "expectedPath": PENDING_PATH, "role": "main",
           "pid": 42, "processStartTicks": "900", "ownerHandle": "30", "dialogHandle": "10", "generation": 1,
           "seq": 1, "openSeq": 1, "phase": "open", "dialogVisible": True, "fileOkCount": 0,
           "pendingCancel": ARMED, "closeSeq": None, "dialogResult": None, "acceptedPath": None,
           "returnedPath": None, "markerRead": None, "markerWritten": None}
CANCELED = {**PENDING, "seq": 2, "phase": "closed", "dialogDestroyed": True, "dialogVisible": False,
            "dialogResult": False, "outcome": "closed", "fileOkCount": 1,
            "pendingCancel": {"rejectedPath": PENDING_PATH, "closePosted": True}}
DECOY = {**PENDING, "role": "decoy", "pid": 43, "ownerHandle": "31", "dialogHandle": "11", "seq": 2,
         "pendingCancel": None, "editStateHash": "a" * 64}


def pending_answer(reply):
    return Call("ui_file_dialog", {"path": PENDING_PATH}, {}, {"result": {"structuredContent": reply}})


def test_pending_open_preserves_actual_reply_before_failing_on_false_success():
    success = pending_answer({"completed": True, "path": PENDING_PATH})
    observed = dialog_consumer.pending_open_facts(success, PENDING, CANCELED, DECOY, {**DECOY, "seq": 3})
    assert observed == {"originalAccepted": False, "reply": "claimed-success", "decoyUntouched": True}
    with pytest.raises(ValueError, match="claimed success after FileOk rejected"):
        dialog_consumer.require_pending_open_uncertainty(observed)

    uncertain = pending_answer({"error": "The result was not confirmed; do not automatically retry."})
    observed = dialog_consumer.pending_open_facts(uncertain, PENDING, CANCELED, DECOY, {**DECOY, "seq": 3})
    assert observed["reply"] == "unconfirmed"
    dialog_consumer.require_pending_open_uncertainty(observed)

    denied = pending_answer({"error": "Cannot find the requested dialog."})
    observed = dialog_consumer.pending_open_facts(denied, PENDING, CANCELED, DECOY, {**DECOY, "seq": 3})
    with pytest.raises(ValueError, match="did not preserve uncertainty after dispatch"):
        dialog_consumer.require_pending_open_uncertainty(observed)


@pytest.mark.parametrize("changes", [
    {"dialogHandle": "99"}, {"dialogResult": True}, {"fileOkCount": 0}, {"fileOkCount": 2}, {"closeSeq": 2},
    {"pendingCancel": ARMED}, {"pendingCancel": {"rejectedPath": PATH, "closePosted": True}},
    {"acceptedPath": PENDING_PATH}, {"returnedPath": PENDING_PATH}, {"markerRead": "ncd-034-open-input"},
    {"markerWritten": "ncd-034-save-output"},
])
def test_pending_open_cannot_classify_success_without_causal_cancel_and_no_file_effect(changes):
    answer = pending_answer({"completed": True})
    with pytest.raises(ValueError, match="original Open dialog did not prove FileOk cancellation"):
        dialog_consumer.pending_open_facts(answer, PENDING, {**CANCELED, **changes}, DECOY, {**DECOY, "seq": 3})


@pytest.mark.parametrize("reply", [{}, {"completed": True, "error": "contradictory"}])
def test_pending_open_does_not_classify_ambiguous_client_reply(reply):
    with pytest.raises(ValueError, match="did not report an unambiguous outcome"):
        dialog_consumer.pending_open_facts(pending_answer(reply), PENDING, CANCELED, DECOY, {**DECOY, "seq": 3})


@pytest.mark.parametrize("changes", [{"fileOkCount": 1}, {"editStateHash": "b" * 64}, {"dialogVisible": False}, {"seq": 2}])
def test_pending_open_cannot_classify_success_if_the_live_decoy_changed(changes):
    answer = pending_answer({"completed": True})
    with pytest.raises(ValueError, match="same-title decoy"):
        dialog_consumer.pending_open_facts(answer, PENDING, CANCELED, DECOY, {**DECOY, "seq": 3, **changes})
