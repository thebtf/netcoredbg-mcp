import pytest

from . import native_lifecycle_managed_evidence as managed


@pytest.mark.parametrize("platform", ("windows-x64", "linux-x64"))
def test_old_or_substituted_managed_results_are_not_proof(tmp_path, platform):
    identity = {"sourceSha": "a" * 40, "platform": platform, "runId": 7, "attempt": 1, "jobId": 9}
    names = ("attach.trx", "cleanup.trx") if platform == "windows-x64" else ("attach.trx",)
    assert set(managed.file_names(platform)) == set(names)
    for name in names:
        (tmp_path / name).write_bytes(b"original test run")
    managed.pair.save(tmp_path / managed.STAMP, managed.payload(tmp_path, identity))
    managed.verify(tmp_path, identity)
    for change in ({"sourceSha": "b" * 40}, {"runId": 8}, {"attempt": 2}, {"jobId": 10}):
        with pytest.raises(ValueError, match="current job and original TRX"):
            managed.verify(tmp_path, {**identity, **change})
    (tmp_path / names[-1]).write_bytes(b"another test run")
    with pytest.raises(ValueError, match="current job and original TRX"):
        managed.verify(tmp_path, identity)
