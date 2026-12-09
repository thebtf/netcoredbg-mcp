import pytest

from . import native_debugger_qualification_output as proof
from .native_installed_pair import sha256
from .native_replacement_verify import save


@pytest.fixture
def partial_output(tmp_path):
    source = tmp_path / "Program.cs"
    source.write_text("// captured source", encoding="utf-8")
    origin = {
        "card": "NCD-007",
        "platform": "linux-x64",
        "candidateEntry": "/candidate/host",
        "referenceEntry": "/reference/bin/netcoredbg-mcp",
        "stockAdapter": {"sha256": "2" * 64},
    }
    identity = {
        "origin": origin,
        "platform": origin["platform"],
        "host": origin["candidateEntry"],
        "reference": origin["referenceEntry"],
        "stockSha256": "2" * 64,
        "sourceSha256": sha256(source),
    }
    return tmp_path, origin, identity


@pytest.mark.parametrize("key", ["host", "reference", "stockSha256", "platform"])
def test_output_replay_refuses_a_sidecar_that_changes_the_observed_install(partial_output, key):
    output, origin, identity = partial_output
    save(output / "identity.json", {**identity, key: "substituted"})
    with pytest.raises(ValueError, match="different install"):
        proof.replay(output, origin=origin, observer_root=output)


def test_output_replay_refuses_source_bytes_from_a_different_fixture(partial_output):
    output, origin, identity = partial_output
    save(output / "identity.json", identity)
    (output / "Program.cs").write_text("// different fixture", encoding="utf-8")
    with pytest.raises(ValueError, match="fixture source changed"):
        proof.replay(output, origin=origin, observer_root=output)
