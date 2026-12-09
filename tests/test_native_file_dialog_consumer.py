import pytest

from .native_file_dialog_consumer import require_accepted, require_acknowledged, require_refused, require_unknown
from .native_window_discovery_consumer import Call


PATH = r"C:\scratch\dialog-save-output.txt"
BEFORE = {"pid": 42, "processStartTicks": "100", "ownerHandle": "31", "dialogHandle": "32", "generation": 3,
          "openSeq": 7, "seq": 7, "title": "Discovery File Dialog", "role": "main", "kind": "save", "expectedPath": PATH}
AFTER = {**BEFORE, "phase": "closed", "seq": 8, "dialogDestroyed": True, "dialogResult": True,
         "outcome": "accepted", "fileOkCount": 1, "acceptedPath": PATH, "returnedPath": PATH, "markerWritten": "ncd-034-save-output"}
ACK = {"input_status": "acknowledged", "application_outcome": "unconfirmed", "completed": True, "path": PATH,
       "readback_confirmed": True, "submit_invocation_returned": True, "buttonMethod": "invoke(id=1)",
       "editMethod": "replace_selection(edit id=1001 within id=FileNameControlHost)"}
UNKNOWN = {"input_status": "unknown", "application_outcome": "unconfirmed"}


WARNING = "Result not confirmed; do not automatically retry."


def action(body, error=WARNING):
    return Call("ui_file_dialog", {"path": PATH, "accept_button": "Save"}, {}, {
        "result": {"structuredContent": {"data": body, "error": error}},
    })


@pytest.mark.parametrize("change", [
    {"processStartTicks": "101"}, {"dialogHandle": "33"}, {"generation": 4}, {"fileOkCount": 2},
    {"returnedPath": "wrong.txt"}, {"acceptedPath": "wrong.txt"}, {"markerWritten": None}, {"dialogResult": False},
])
def test_dialog_acknowledgment_cannot_replace_the_original_save_effect(change):
    require_acknowledged("save", PATH, ACK)
    require_accepted("save", PATH, BEFORE, AFTER)
    with pytest.raises(ValueError):
        require_accepted("save", PATH, BEFORE, {**AFTER, **change})


@pytest.mark.parametrize("claim", [
    {"completed": True}, {"path": PATH}, {"input_status": "not_dispatched"}, {"application_outcome": "not_attempted"},
])
def test_lost_reply_cannot_claim_completion_or_nondelivery(claim):
    require_unknown(action(UNKNOWN))
    with pytest.raises(ValueError, match="possible dispatch"):
        require_unknown(action({**UNKNOWN, **claim}))


def test_pre_dispatch_refusal_and_unknown_effect_remain_distinct():
    refused = {"input_status": "not_dispatched", "application_outcome": "not_attempted"}
    require_refused(action(refused, "No owned file dialog was found."))
    with pytest.raises(ValueError, match="before dispatch"):
        require_refused(action(refused))
    with pytest.raises(ValueError, match="before dispatch"):
        require_refused(action(UNKNOWN))


@pytest.mark.parametrize("field", ["readback_confirmed", "submit_invocation_returned"])
def test_current_acknowledgment_requires_both_input_receipts(field):
    require_acknowledged("save", PATH, ACK)
    missing = {key: value for key, value in ACK.items() if key != field}
    for invalid in (missing, {**ACK, field: False}, {**ACK, field: 1}):
        with pytest.raises(ValueError, match="acknowledge only"):
            require_acknowledged("save", PATH, invalid)


def test_acknowledgment_cannot_claim_application_acceptance():
    with pytest.raises(ValueError, match="acknowledge only"):
        require_acknowledged("save", PATH, {**ACK, "application_outcome": "accepted"})


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["closed-decoy", "validation-and-cleanup", "cleanup-only"])
async def test_released_dialog_preserves_the_primary_failure_and_does_not_reclose_decoy(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace

    from . import native_file_dialog_consumer as dialog

    own_path = tmp_path / "own"
    cleanup = []

    class Oracle:
        def __init__(self, directory, role=None, *_):
            self.directory = directory

        async def command(self, _wire, action, _phase, label, *, retain_receiver_error=False):
            if label == "decoy:cleanup":
                cleanup.append(action)
                raise ValueError("cleanup refused")
            if label == "closed:decoy-after" and failure == "closed-decoy":
                if not retain_receiver_error:
                    raise ValueError("unexpected_returned_path")
                return {"phase": "closed", "error": "unexpected_returned_path"}
            return {"phase": "open", "expectedPath": str(own_path / "file-dialog-data" / dialog.FILES["open"][0])}

    async def decoy(_):
        return {"pid": 31, "handle": "32", "processStartTicks": "33"}

    async def phase(*_, **_kwargs):
        return {"pid": 42, "started": "43", "windows": {"main": {"hwnd": "44"}}}

    async def call(*_, **_kwargs):
        return SimpleNamespace(error=None, body={"success": True, "debuggeePid": 42})

    def verdict(*_):
        if failure == "validation-and-cleanup":
            raise ValueError("primary receiver refused")

    monkeypatch.setattr(dialog, "DialogOracle", Oracle)
    monkeypatch.setattr(dialog, "decoy_observation", decoy)
    monkeypatch.setattr(dialog, "wait_for_phase", phase)
    monkeypatch.setattr(dialog, "call", call)
    monkeypatch.setattr(dialog, "require_unaccepted_close", lambda *_: None)
    monkeypatch.setattr(dialog, "released_closed", verdict)
    expected = {"closed-decoy": "unexpected_returned_path", "validation-and-cleanup": "primary receiver refused",
                "cleanup-only": "cleanup refused"}[failure]
    with pytest.raises(ValueError, match=expected) as result:
        await dialog.released_journey(None, tmp_path / "fixture.dll", own_path, tmp_path / "decoy", "wpf", "reference", closed=True)
    assert cleanup == ([] if failure == "closed-decoy" else ["close-file-dialog"])
    if failure == "validation-and-cleanup":
        assert any("cleanup refused" in note for note in result.value.__notes__)
