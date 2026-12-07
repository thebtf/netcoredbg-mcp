import json

import pytest

from .native_darwin_clr_custody import classify_arm, compare_admissions, endpoint_evidence
from .test_native_posix_reference_attach import exchange, exchange_mcp, sample


def admission(*, linked):
    failure = None if linked else "Failed command 'configurationDone' : 0x80004005"
    stock = exchange("initialize", 1) + exchange("attach", 2, arguments={"processId": 42})
    stock += exchange("configurationDone", 3, error=failure)
    disconnect = exchange("disconnect", 4, arguments={"terminateDebuggee": False})
    if linked:
        disconnect.insert(1, ("<- (E) ", {"type": "event", "event": "terminated"}))
    stock += disconnect
    return {
        "adapter": {"pid": 65 if linked else 64, "birth": 126.0},
        "adapterGoneBeforeFinalization": True,
        "mcpFrames": exchange_mcp("attach_debug", 3, {"process_id": 42},
                                  data={"success": True, "processId": 42},
                                  error=f"Configuration failed: {failure}" if failure else None)
        + exchange_mcp("stop_debug", 4, {}, data={"success": True}),
        "peerExit": {"forced": False, "code": 0},
        "samples": {"before": sample(8, False), "pending": [sample(9, False)],
                    "afterAttachReply": [sample(10, linked)], "afterStop": [sample(11, False)]},
    }, "".join(prefix + json.dumps(frame) + "\n" for prefix, frame in stock)


def test_same_live_target_distinguishes_empty_refusal_from_linked_attach():
    for linked in (False, True):
        arm, raw = admission(linked=linked)
        result = classify_arm(arm, raw, "", (42, 123.0), linked=linked)
        assert result["outcome"] == ("attached-detached" if linked else "refused-unattached")
        assert result["stockResult"]["request_seq"] == 3


@pytest.mark.parametrize("damage", ["stale-stock", "reused-stock-seq", "stale-mcp", "wrong-target", "projection-only", "terminating",
                                    "native-detach-error", "reused-lifetime", "sample-gap", "forced-peer"])
def test_linked_behavior_cannot_be_proved_by_successful_replies_alone(damage):
    arm, raw = admission(linked=True)
    diagnostics = ""
    if damage == "stale-stock":
        raw = raw.replace('"request_seq": 3', '"request_seq": 99')
    elif damage == "reused-stock-seq":
        raw = raw.replace('"seq": 3', '"seq": 2').replace('"request_seq": 3', '"request_seq": 2')
    elif damage == "stale-mcp":
        arm["mcpFrames"][1]["id"] = 99
    elif damage == "wrong-target":
        raw = raw.replace('"processId": 42', '"processId": 43')
    elif damage == "projection-only":
        arm["samples"]["afterAttachReply"][0]["debuggerAttached"] = False
    elif damage == "terminating":
        raw = raw.replace('"terminateDebuggee": false', '"terminateDebuggee": true')
    elif damage == "native-detach-error":
        diagnostics = "Process detach failed"
    elif damage == "reused-lifetime":
        arm["samples"]["afterStop"][0]["startedUnixMs"] += 1
    elif damage == "sample-gap":
        arm["samples"]["afterStop"][0]["sequence"] += 1
    else:
        arm["peerExit"]["forced"] = True
    with pytest.raises(ValueError):
        classify_arm(arm, raw, diagnostics, (42, 123.0), linked=True)


def test_empty_control_reports_unexpected_route_even_for_transient_attach():
    arm, raw = admission(linked=False)
    arm["samples"]["pending"][0]["debuggerAttached"] = True
    with pytest.raises(ValueError, match="unexpected native task/transport route"):
        classify_arm(arm, raw, "", (42, 123.0), linked=False)


def test_permission_refusal_does_not_prove_the_empty_control():
    arm, raw = admission(linked=False)
    with pytest.raises(ValueError, match="permission"):
        classify_arm(arm, raw, "task_for_pid: Operation not permitted", (42, 123.0), linked=False)


@pytest.mark.parametrize("damage", [None, "reused-adapter", "reused-tmpdir", "different-target", "forced-target"])
def test_contrast_preserves_fixture_continuity_without_claiming_unreadable_fds(damage):
    arms = {}
    for linked, kind in ((False, "empty"), (True, "linked")):
        arm, raw = admission(linked=linked)
        if linked:
            for row in [arm["samples"]["before"], *arm["samples"]["pending"], *arm["samples"]["afterAttachReply"],
                        *arm["samples"]["afterStop"]]:
                row["sequence"] += 4
        arm["classification"] = classify_arm(arm, raw, "", (42, 123.0), linked=linked)
        arm.update(tmpdir=f"/private/tmp/{kind}", observer={"status": "unproven"})
        arms[kind] = arm
    pair = {"arms": arms, "targetExit": {"forced": False, "code": 0}}
    if damage == "reused-adapter":
        arms["linked"]["adapter"] = arms["empty"]["adapter"]
    elif damage == "reused-tmpdir":
        arms["linked"]["tmpdir"] = arms["empty"]["tmpdir"]
    elif damage == "different-target":
        arms["linked"]["samples"]["before"]["startedUnixMs"] += 1
    elif damage == "forced-target":
        pair["targetExit"]["forced"] = True
    if damage:
        with pytest.raises(ValueError):
            compare_admissions(pair)
    else:
        assert compare_admissions(pair) == "unproven"


ORIGINAL = {"in": {"device": 0x100000F, "inode": 123}, "out": {"device": 0x100000F, "inode": 456}}


def lsof_row(fd, access, inode, kind=b"FIFO", device=b"0x100000f"):
    return (f"f{fd}\0a{access}\0".encode() + b"t" + kind + b"\0D" + device
            + f"\0i{inode}\0k2\0n/private/tmp/source/fifo\0\n".encode())


def lsof_pair():
    return (b"p42\0u501\0\n" + lsof_row(6, "r", 123) + lsof_row(7, "w", 456)
            + b"p65\0u501\0\n" + lsof_row(4, "w", 123) + lsof_row(5, "r", 456))


def test_lsof_proves_two_opposite_fds_per_process_by_identity_even_with_source_path():
    result = endpoint_evidence(lsof_pair(), (42, 65), ORIGINAL)
    assert result["status"] == "observed-matching-open-pair"
    assert result["matches"]["adapter"]["in"]["fd"] == 4
    assert result["matches"]["target"]["out"]["fd"] == 7


@pytest.mark.parametrize("raw", [b"", lsof_pair()[:-1], lsof_pair().replace(b"i456", b"i457"),
                                 lsof_pair().replace(b"D0x100000f", b"D0x100001f"),
                                 lsof_pair().replace(b"tFIFO", b"tPIPE"),
                                 lsof_pair().replace(b"p65", b"p66"),
                                 lsof_pair().replace(b"f4\0aw", b"f4\0ar"),
                                 lsof_pair() + lsof_row(9, "w", 123)])
def test_unreadable_or_ambiguous_fds_do_not_prove_fifo_authority(raw):
    assert endpoint_evidence(raw, (42, 65), ORIGINAL)["status"] == "unproven"
