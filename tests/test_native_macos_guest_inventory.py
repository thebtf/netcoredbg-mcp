from __future__ import annotations

import json

import pytest

from . import native_macos_guest_inventory as mac

PID = 927
UID = 501
HOST = "/private/tmp/ncd-install/app/NetCoreDbg.Mcp.Stateless"
SHA = "5f83" * 16
BIRTH = b"  927   501 Sat Dec 12 16:24:31 2026"
HOST_VNODE = b"16777233 18723 88416 1797092671 1797092672"
ENOENT = b"env: /private/tmp/ncd-mac.g4w2MYdnDV/python3: No such file or directory"


def inventory_fixture(**changes):
    fields = {
        "begin": b"ncd-mac-inventory-v1",
        "uid": b"501",
        "arch": b"arm64",
        "arm": b"1",
        "translated": b"0",
        "version": b"15.7.2",
        "developer": b"absent",
        "clt": b"absent",
        "receipts": b"absent",
        "shim": b"apple-signed-unexecuted",
        "bin": b"scanned",
        "sbin": b"scanned",
        "usrbin": b"scanned",
        "usrsbin": b"scanned",
        "applications": b"scanned",
        "frameworks": b"scanned",
        "library_python": b"scanned",
        "opt": b"absent",
        "usrlocal": b"scanned",
        "home": b"scanned",
        "user_python": b"absent",
        "user_frameworks": b"absent",
        "stock": b"stock-exit-0",
        "status": b"127",
        "reason": ENOENT,
        "end": b"ncd-mac-inventory-end-v1",
    }
    fields.update(changes)
    return b"\0".join(fields.values()) + b"\0"


def test_redacts_attempt_and_distinguishes_unexecuted_system_command():
    summary = mac.check_inventory(inventory_fixture(), platform="macos-arm64")
    assert summary["systemPython3"] == "apple-signed-unexecuted"
    assert summary["controls"] == {"stockInvocation": "exit-0", "missingInterpreter": "exec-enoent"}
    assert summary["continuousAttemptCoverage"] == "not-observed"
    assert "g4w2MYdnDV" not in json.dumps(summary)


def test_intel_without_arm_only_sysctls_is_accepted_as_inventory():
    raw = inventory_fixture(arch=b"x86_64", arm=b"", translated=b"", shim=b"absent")
    assert mac.check_inventory(raw, platform="macos-x64")["systemPython3"] == "absent"


@pytest.mark.parametrize(("change", "message"), [
    ({"translated": b"1"}, "architecture"),
    ({"arch": b"x86_64"}, "architecture"),
    ({"version": b"15.4.1"}, "Unsupported"),
    ({"uid": b"0"}, "unprivileged"),
    ({"developer": b"present"}, "Developer tools"),
    ({"receipts": b"present"}, "Developer tools"),
    ({"opt": b"found"}, "runtime or developer"),
    ({"home": b"absent"}, "not inspected"),
    ({"usrlocal": b"link"}, "not inspected"),
    ({"status": b"126"}, "ENOENT"),
    ({"reason": b"env: /usr/bin/python3: Operation not permitted"}, "ENOENT"),
    ({"reason": b"env: /usr/bin/python3: No such file or directory"}, "ENOENT"),
    ({"end": b""}, "Incomplete"),
])
def test_inventory_rejects_ambiguous_or_dirty_controls(change, message):
    with pytest.raises(ValueError, match=message):
        mac.check_inventory(inventory_fixture(**change), platform="macos-arm64")


def process_fixture(*, birth=BIRTH, final_birth=BIRTH, digest=SHA.encode(),
                    final_identity=HOST_VNODE, lsof=None):
    if lsof is None:
        lsof = (
            b"p927\0\n"
            b"ftxt\0tREG\0D0x1000011\0i18723\0n" + HOST.encode() + b"\0\n"
            b"ftxt\0tREG\0D0x1000011\0i18767\0n/private/tmp/ncd-install/app/libcoreclr.dylib\0\n"
            b"ftxt\0tREG\0D0x1000011\0i18863\0n/private/tmp/ncd-install/app/libhostpolicy.dylib\0\n"
        )
    return b"\0".join((b"ncd-mac-process-v1", birth, HOST_VNODE, digest, b"")) + lsof + b"\0".join(
        (b"ncd-mac-process-end-v1", final_birth, final_identity, b"")
    )


def check_process(raw):
    return mac.check_process(raw, pid=PID, uid=UID, expected_executable=HOST, expected_sha256=SHA)


def test_live_text_mappings_are_bound_to_nominated_file_identity_and_redacted():
    assert check_process(process_fixture()) == {
        "executableSha256": SHA,
        "fileBackedTextMappings": 3,
        "continuousAttemptCoverage": "not-observed",
    }


@pytest.mark.parametrize(("old", "new", "message"), [
    (b"p927\0", b"p928\0", "nominated PID"),
    (b"i18723\0", b"i18722\0", "path and vnode"),
    (b"D0x1000011\0i18723\0", b"D0x1000012\0i18723\0", "path and vnode"),
    (b"n" + HOST.encode(), b"n" + HOST.encode() + b"-swapped", "path and vnode"),
    (b"ftxt\0tREG\0D0x1000011\0i18723\0", b"ftxt\0tREG\0i18723\0", "incomplete"),
    (b"libcoreclr.dylib", b"libpython3.11.dylib", "interpreter or runtime"),
    (b"/app/libcoreclr.dylib", b"/Python.framework/Versions/3.13/core", "interpreter or runtime"),
    (b"libcoreclr.dylib", b"NetCoreDbg.Mcp.Stateless", "multiple identities"),
])
def test_lsof_requires_one_owned_unambiguous_non_python_text_snapshot(old, new, message):
    with pytest.raises(ValueError, match=message):
        check_process(process_fixture().replace(old, new))


def test_process_file_and_birth_must_survive_the_capture():
    with pytest.raises(ValueError, match="identity changed"):
        check_process(process_fixture(final_birth=BIRTH.replace(b"24:31", b"24:45")))
    with pytest.raises(ValueError, match="identity changed"):
        check_process(process_fixture(final_identity=HOST_VNODE.replace(b"18723", b"18800")))
    with pytest.raises(ValueError, match="identity changed"):
        check_process(process_fixture()[:-1])


def test_digest_and_uid_are_independently_bound():
    with pytest.raises(ValueError, match="digest"):
        check_process(process_fixture(digest=b"a" * 64))
    wrong_uid = BIRTH.replace(b"501", b"502")
    with pytest.raises(ValueError, match="owned PID and UID"):
        check_process(process_fixture(birth=wrong_uid, final_birth=wrong_uid))


def test_only_absolute_normalized_paths_and_numeric_pids_enter_the_collectors():
    with pytest.raises(ValueError, match="process ID"):
        mac.process_command(True, HOST)
    with pytest.raises(ValueError, match="absolute guest executable"):
        mac.process_command(PID, "/private/tmp/../bin/true")
