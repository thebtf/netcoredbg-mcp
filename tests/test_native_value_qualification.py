"""Check installed value evidence without launching any process."""

import pytest

from .native_replacement_verify import save
from .native_value_qualification import load_trial, replay
from .test_native_inspection_wire_replay import opening, request, result


def test_value_replay_rejects_evidence_from_another_attempt(tmp_path):
    origin = {"card": "NCD-007", "scope": "qualification", "platform": "linux-x64", "attempt": 2}
    save(tmp_path / "inputs.json", {"origin": {**origin, "attempt": 1}})
    with pytest.raises(ValueError, match="different installed pair"):
        replay(tmp_path, origin=origin, controlled_adapter={})


@pytest.mark.parametrize("different_adapter", [False, True])
def test_value_trial_requires_the_exact_stock_image(tmp_path, different_adapter):
    peer = "/owned/install/NetCoreDbg.Mcp.Stateless"
    adapter = "/owned/stock/netcoredbg"
    image = "/unrelated/stock/netcoredbg" if different_adapter else adapter
    inputs = {"host": peer, "platform": "linux-x64", "project": "/owned/fixture/NativeValueApp.csproj"}
    save(tmp_path / "observation.json", {
        "side": "candidate", "peer": peer,
        "arguments": ["--legacy-compat", "--project", "/owned/fixture"],
        "calls": {"scopes": 2}, "failure": None, "eof": True, "forced": False, "peerExit": 0,
        "cleanup": {"complete": True, "windowComplete": True, "remaining": [], "unidentifiedPids": [],
                    "observed": [{"image": peer, "target": False}, {"image": image, "target": False}]},
    })
    reply = {"state": "stopped", "data": [{"name": "Locals", "variablesReference": 31}]}
    save(tmp_path / "frames.json", [*opening(), request(2, "get_scopes"), result(2, **reply)])
    if different_adapter:
        with pytest.raises(ValueError, match="designated adapter image"):
            load_trial(tmp_path, inputs, "candidate", "netcoredbg", expected_adapter=adapter)
    else:
        _, calls, worker, _ = load_trial(
            tmp_path, inputs, "candidate", "netcoredbg", expected_adapter=adapter,
        )
        assert worker["image"] == adapter
        assert calls["scopes"].body == reply
