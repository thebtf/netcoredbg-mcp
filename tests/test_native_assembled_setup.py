import json
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from . import native_assembled_setup as setup


def test_previous_observer_cannot_supply_current_installation(tmp_path):
    registration = dict(
        card="NCD-047",
        platform="windows-x64",
        sourceSha="a" * 40,
        runId=49013923248,
        attempt=1,
        packageFile="candidate.zip",
        packageArtifact="package-NCD-047-windows-x64-49013923248-1",
    )
    candidate = {**registration, "observer": {**registration, "runId": 49015093100}}
    for name in ("candidate.json", "inputs.json"):
        (tmp_path / name).write_text(json.dumps(candidate), encoding="utf-8")
    with pytest.raises(ValueError, match="observer reservation"):
        setup.verify(registration, tmp_path)


@pytest.mark.parametrize("change", ["missing", "changed_unrelated", "changed_restored_bytes"])
def test_rollback_requires_complete_byte_preserving_swap(tmp_path, change):
    before = {
        "mcpServers": {
            "unrelated": {"command": "keep-other-server"},
            "netcoredbg": {"command": "netcoredbg-mcp"},
        },
        "preferences": {"keep": True},
    }
    after = {
        **before,
        "mcpServers": {**before["mcpServers"], "netcoredbg": {"command": "/installed/native"}},
    }
    rollback = tmp_path / "rollback"
    rollback.mkdir()
    saved = json.dumps(before).encode()
    (rollback / "client-saved.json").write_bytes(saved)
    (rollback / "client-restored.json").write_bytes(saved)
    (rollback / "client-candidate.json").write_text(json.dumps(after), encoding="utf-8")
    candidate, restored = setup._client_swap(
        tmp_path, after["mcpServers"]["netcoredbg"], before["mcpServers"]["netcoredbg"]
    )
    assert candidate != restored
    if change == "missing":
        (rollback / "client-restored.json").unlink()
    elif change == "changed_unrelated":
        after["preferences"] = {}
        (rollback / "client-candidate.json").write_text(json.dumps(after), encoding="utf-8")
    else:
        (rollback / "client-restored.json").write_bytes(saved + b"\n")
    with pytest.raises(ValueError):
        setup._client_swap(
            tmp_path, after["mcpServers"]["netcoredbg"], before["mcpServers"]["netcoredbg"]
        )


def test_frozen_cold_routes_cannot_use_another_platform_no_asset_claim(tmp_path):
    work = PurePosixPath(
        "/home/runner/work/_temp/install-49005687348-1/scratch/provision/frozen-cold"
    )
    latest = {
        "id": 344761429,
        "tag_name": "3.2.0-1092",
        "assets": [{"name": "netcoredbg-linux-arm64.tar.gz"}],
    }
    route = {
        "code": 1,
        "managedDirectoryPresent": False,
        "adapter": None,
        "asset": None,
        "beforePathAdapter": None,
        "path": str(work / "empty-path"),
    }
    raw = "WARNING - No matching asset for platform 'osx-amd64' in release 3.2.0-1092"
    assert (
        setup._cold(tmp_path, "macos-x64", work, route, None, raw, latest)[0]
        == "no-matching-latest-asset"
    )
    with pytest.raises(ValueError):
        setup._cold(tmp_path, "linux-arm64", work, route, None, raw, latest)


def test_unanswered_frozen_roots_query_does_not_count_as_recovered():
    project = PureWindowsPath("D:/a/_temp/install-49003661028-1/rollback/project")
    marker = "RollbackMarker675d4e7f05734eb2b5c0aa1412b423f9"
    server = {"name": "netcoredbg-mcp", "version": "1.25.0"}
    rows = [
        ("sent", {"id": 1, "method": "initialize", "params": setup.INIT_PARAMS}),
        (
            "received",
            {"id": 1, "result": {"protocolVersion": setup.PROTOCOL, "serverInfo": server}},
        ),
        ("sent", {"method": "notifications/initialized", "params": {}}),
        (
            "sent",
            {
                "id": 2,
                "method": "tools/call",
                "params": {"name": "find_code_symbol", "arguments": {"name": marker}},
            },
        ),
        ("received", {"id": 0, "method": "roots/list"}),
    ]

    def recorded(frames):
        return [
            {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **msg}) + "\n"}
            for direction, msg in frames
        ]

    with pytest.raises(ValueError, match="incomplete"):
        setup._recovery_wire(recorded(rows), project, marker, server)
    match = {
        "name": marker,
        "file": "Marker.cs",
        "kind": "class",
        "line": 1,
        "context": f"public class {marker} {{ }}",
    }
    rows += [
        (
            "sent",
            {
                "id": 0,
                "result": {"roots": [{"uri": project.as_uri(), "name": "expression fixture"}]},
            },
        ),
        (
            "received",
            {
                "id": 2,
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "data": {"project_root": str(project), "count": 1, "results": [match]}
                    },
                },
            },
        ),
    ]
    assert setup._recovery_wire(recorded(rows), project, marker, server) == match
