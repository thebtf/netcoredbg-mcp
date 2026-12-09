import pytest

from . import native_debugger_qualification_lifecycle as lifecycle
from .native_replacement_verify import save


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
