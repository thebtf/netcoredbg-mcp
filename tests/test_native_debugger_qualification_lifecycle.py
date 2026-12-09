import pytest

from . import native_debugger_qualification_lifecycle as lifecycle
from .native_replacement_verify import load, save


def test_profile_wire_members_can_be_opened_from_the_qualification_archive_root(tmp_path, monkeypatch):
    output = tmp_path / "lifecycle"
    anchors = {"get_debug_state": [
        {key: {"full": {"wire": f"scopes/full/raw/{side}/frames.json"}}
         for key, side in (("reference", "reference"), ("actual", "candidate"))}
    ]}
    for side in ("reference", "candidate"):
        member = output / f"scopes/full/raw/{side}/frames.json"
        member.parent.mkdir(parents=True)
        save(member, {"receiver": side})
    monkeypatch.setattr(lifecycle, "profile_records", lambda *a, **kw: anchors)
    row, = lifecycle._archive_profiles(output, "windows-x64")["get_debug_state"]
    assert [load(tmp_path / row[side]["full"]["wire"])["receiver"]
            for side in ("reference", "actual")] == ["reference", "candidate"]


def test_lifecycle_refuses_success_from_another_attempt(tmp_path):
    identity = {"card": "NCD-007", "platform": "windows-x64", "runId": 7, "attempt": 2}
    save(tmp_path / "summary.json", {"identity": {**identity, "attempt": 1}, "complete": True})
    with pytest.raises(ValueError, match="Incomplete lifecycle capture on this install"):
        lifecycle.replay(tmp_path, identity)


def test_lifecycle_does_not_substitute_an_inventory_for_original_observations(tmp_path):
    identity = {"card": "NCD-007", "platform": "linux-x64", "runId": 7, "attempt": 2}
    save(tmp_path / "summary.json", {"identity": identity, "complete": True})
    with pytest.raises(
        (ValueError, FileNotFoundError), match=r"(?:[Ss]cope|[Mm]issing|No such file)"
    ):
        lifecycle.replay(tmp_path, identity)
