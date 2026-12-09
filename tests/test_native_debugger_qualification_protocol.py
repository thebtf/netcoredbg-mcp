import pytest

from . import native_debugger_qualification_protocol as console
from .native_replacement_verify import save


def test_rejects_a_complete_different_card_before_replay(tmp_path):
    origin = {"card": "NCD-043", "scope": "qualification", "sourceSha": "1" * 40}
    save(tmp_path / "origin.json", origin)
    with pytest.raises(ValueError, match="NCD-007 qualification origin"):
        console.originals(tmp_path, origin)


def test_replay_does_not_promote_a_partial_console_capture(tmp_path):
    origin = {"card": "NCD-007", "scope": "qualification", "sourceSha": "1" * 40}
    save(tmp_path / "origin.json", origin)
    save(tmp_path / "protocol-replay.json", {"status": "PRODUCT_WORKS"})
    with pytest.raises(ValueError, match=r"Incomplete original console replay: .*negotiation"):
        console.replay(console.originals(tmp_path, origin))
