import pytest

from . import native_debugger_qualification_source as source
from .native_replacement_verify import save


def test_code_search_does_not_read_evidence_from_another_installed_pair(tmp_path):
    expected = {"card": "NCD-007", "jobId": 8, "packageSha256": "1" * 64}
    save(tmp_path / "inputs.json", {**expected, "packageSha256": "2" * 64})
    with pytest.raises(ValueError, match="different install"):
        source.replay(tmp_path, expected)


def test_integrated_source_does_not_accept_a_different_cards_enc_result(tmp_path):
    expected = {"card": "NCD-007", "jobId": 8, "packageSha256": "1" * 64}
    save(tmp_path / "inputs.json", expected)
    (tmp_path / "enc").mkdir()
    save(tmp_path / "enc/summary.json", {"card": "NCD-041", "noLiveTarget": True})
    with pytest.raises(ValueError, match="different qualification"):
        source.replay(tmp_path, expected)
