import json
from zipfile import ZipFile, ZipInfo

import pytest

from . import native_smoke_windows_receipt as receipt


MARK = "runtime_smoke_mark_event_cursor"
ID = f"tool:{MARK}/include_trace_source"


def frames(request_id, tool, arguments, reply_id):
    messages = (
        ("sent", {"id": request_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}),
        ("received", {"id": reply_id, "result": {"content": [{"type": "text", "text": '{"data":{"status":"PASS"}}'}]}}),
    )
    return [{"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})} for direction, message in messages]


@pytest.mark.parametrize("mutation", [None, "missing-operand", "wrong-tool", "wrong-reply", "missing-file", "foreign-label", "foreign-side"])
def test_profile_claim_requires_original_paired_wire(tmp_path, mutation):
    arguments = {"run_id": "original", "include_trace_source": False}
    sides = {}
    for side in ("actual", "reference"):
        arm = "candidate" if side == "actual" else "reference"
        name = f"sources/{arm}/frames.json"
        raw = frames(21, MARK, arguments, 21)
        if side == "actual" and mutation == "missing-operand":
            raw = frames(21, MARK, {"run_id": "original"}, 21)
        elif side == "actual" and mutation == "wrong-tool":
            raw = frames(21, "runtime_smoke_get_result", arguments, 21)
        elif side == "actual" and mutation == "wrong-reply":
            raw = frames(21, MARK, arguments, 22)
        receipt.pair.save(tmp_path / name, raw)
        sides[side] = {"wire": name, "wireSha256": receipt.pair.sha256(tmp_path / name), "requestId": 21}
    row = {"id": ID, "request": {"tool": MARK, "operand": "include_trace_source"}, **sides}
    if mutation == "missing-file":
        (tmp_path / "sources/candidate/frames.json").unlink()
    elif mutation == "foreign-label":
        row["id"] = f"tool:{MARK}/include_debug_output"
    elif mutation == "foreign-side":
        row["actual"] = row["reference"]

    if mutation is None:
        assert receipt.verify_profile_records(tmp_path, [row], receipt.profile_ids()) == {ID}
    else:
        with pytest.raises(ValueError):
            receipt.verify_profile_records(tmp_path, [row], receipt.profile_ids())


def test_held_plan_remains_private_and_is_bound_by_its_original_bytes(tmp_path):
    original = tmp_path / "held.plan.json"
    retained = tmp_path / "held.json"
    raw = b'{"cleanup":{"steps":[{"id":"fixture-identifier-from-private-receipt"}]}}'
    original.write_bytes(raw)
    retained.write_bytes(raw)
    proof = receipt.private_plan_reference(original, retained)
    assert proof == {"privateMember": "held.plan.json", "sha256": receipt.pair.sha256(retained)}
    assert "fixture-identifier" not in json.dumps(proof)
    retained.write_bytes(raw.replace(b"fixture-identifier", b"replaced-identifier"))
    with pytest.raises(ValueError, match="private plan changed"):
        receipt.private_plan_reference(original, retained)


@pytest.mark.parametrize("bridge_member", ["bridge/FlaUIBridge.exe", None, "other/FlaUIBridge.exe"])
def test_media_requires_the_provider_from_ordinary_installed_setup(tmp_path, bridge_member):
    candidate, stock = tmp_path / receipt.HOST, tmp_path / "netcoredbg.exe"
    candidate.touch()
    expected = tmp_path / "bridge" / "FlaUIBridge.exe"
    args = ["--legacy-compat", "--project-from-cwd"]
    env = {"NETCOREDBG_PATH": str(stock)}
    if bridge_member is not None:
        env["FLAUI_BRIDGE_PATH"] = str(tmp_path / bridge_member)
    config = {"mcpServers": {"netcoredbg": {"command": str(candidate), "args": args, "env": env}}}
    if bridge_member == "bridge/FlaUIBridge.exe":
        assert receipt.read_installed_entry(config, candidate, stock, expected) == ([str(candidate), *args], env)
    else:
        with pytest.raises(ValueError, match="selected the wrong bridge"):
            receipt.read_installed_entry(config, candidate, stock, expected)


def test_reservation_rejects_a_foreign_installed_host(tmp_path):
    installed = tmp_path / "install"
    installed.mkdir()
    candidate = installed / receipt.HOST
    package = tmp_path / receipt.PACKAGE
    expected_members = ("NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll", "coreclr.dll", "bridge/FlaUIBridge.exe")
    with ZipFile(package, "w") as archive:
        for name in (receipt.HOST, *expected_members):
            target = installed / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(f"original {name}".encode())
            member = ZipInfo(name)
            member.create_system, member.external_attr = 3, 0o100644 << 16
            archive.writestr(member, target.read_bytes())
    reservation = {"card": "NCD-009", "platform": "windows-x64", "sourceSha": "a" * 40,
                   "runId": 1234, "attempt": 1, "jobId": 9876, "hostSha256": receipt.pair.sha256(candidate),
                   "packageSha256": receipt.pair.sha256(package)}

    _, members = receipt.reservation_identity(reservation, package, candidate)
    assert members["bridge/FlaUIBridge.exe"] == receipt.pair.sha256(installed / "bridge/FlaUIBridge.exe")
    candidate.write_bytes(b"a different installed host")
    with pytest.raises(ValueError):
        receipt.reservation_identity(reservation, package, candidate)
