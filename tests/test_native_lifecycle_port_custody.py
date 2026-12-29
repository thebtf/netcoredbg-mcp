"""Offline socket custody and archive replay. No sockets or debug sessions are started."""

import json
import socket
from dataclasses import dataclass

import psutil
import pytest

from tests.native_lifecycle_port_custody import residual, sample, verify_port_custody, verify_record


@dataclass
class Connection:
    family: int
    type: int
    laddr: tuple
    raddr: tuple
    status: str


PEER, ADAPTER, FIXTURE, EXTERNAL, SERVER = (10, 1.0), (11, 2.0), (12, 3.0), (13, 4.0), (14, 1.5)
LISTENER = {"family": "ipv4", "protocol": "tcp", "state": "listen", "address": "127.0.0.1", "port": 8080}


def row(role, incarnation):
    return {"role": role, "pid": incarnation[0], "birth": incarnation[1]}


def test_process_census_keeps_only_owned_local_bind_metadata():
    class OwnedProcess:
        def net_connections(self, *, kind):
            assert kind == "inet"
            return [
                Connection(socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", 8080), (), "LISTEN"),
                Connection(socket.AF_INET6, socket.SOCK_STREAM, ("::1", 9), (), "BOUND"),
                Connection(socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", 8081), ("1.2.3.4", 443), "ESTABLISHED"),
                Connection(socket.AF_INET6, socket.SOCK_DGRAM, ("::1", 5050), ("::2", 42), "NONE"),
                Connection(socket.AF_INET, socket.SOCK_DGRAM, (), (), "NONE"),
            ]

    observations = sample([row("adapter", ADAPTER)], lambda *_: OwnedProcess())
    assert observations == [{**row("adapter", ADAPTER), "status": "live", "endpoints": [
        LISTENER,
        {"family": "ipv6", "protocol": "tcp", "state": "bound", "address": "::1", "port": 9},
        {"family": "ipv6", "protocol": "udp", "state": "bound", "address": "::1", "port": 5050},
    ]}]


@pytest.mark.parametrize("failure", ["permission", "changed"])
def test_unreadable_census_preserves_partial_evidence_without_claiming_absence(failure):
    reads = iter([True, False])

    class OwnedProcess:
        def __init__(self, pid):
            self.pid = pid

        def net_connections(self, *, kind):
            if self.pid == ADAPTER[0] and failure == "permission":
                raise psutil.AccessDenied(ADAPTER[0])
            return []

    def live(pid, birth):
        if (pid, birth) == ADAPTER and failure == "changed" and not next(reads):
            return None
        return OwnedProcess(pid)

    first, second = sample([row("peer", PEER), row("adapter", ADAPTER)], live)
    assert first == {**row("peer", PEER), "status": "live", "endpoints": []}
    assert second == {**row("adapter", ADAPTER), "status": "unavailable",
                      "note": "AccessDenied" if failure == "permission" else "lifetime-changed"}


def test_eof_census_rechecks_only_original_keys_without_recording_other_sockets():
    record = {"beforeStop": [{"endpoints": [LISTENER]}]}

    def read_table(*, kind):
        assert kind == "inet"
        return [Connection(socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", port), (), "LISTEN")
                for port in (8080, 9090)]

    assert residual(record, read_table) == {"checked": 1, "retained": [["ipv4", "tcp", "127.0.0.1", 8080]]}


def test_empty_readiness_census_has_no_endpoint_to_recheck():
    def unexpected_read(*, kind):
        pytest.fail("No owned endpoint key exists")

    record = {"beforeStop": [{"endpoints": []}], "afterStop": [{"endpoints": []}]}
    assert residual(record, unexpected_read) == {"checked": 0, "retained": []}


def test_eof_permission_failure_is_not_an_empty_residual_census():
    def denied(*, kind):
        raise PermissionError

    assert residual({"beforeStop": [{"endpoints": [LISTENER]}]}, denied) == {"note": "PermissionError"}


def _archive(output, identity, defect=None):
    for side, peer in (("candidate", "native"), ("reference", "python")):
        for scope, ready_stage, tool in (("full", "terminalStop", "stop_debug"),
                                         ("attach", "attach", "stop_debug"),
                                         ("cleanup", "cleanup", "cleanup_processes"),
                                         ("stop-overlap", "stopOverlap", "stop_debug")):
            path = output / "scopes" / scope / "raw" / side
            path.mkdir(parents=True)
            if defect == "missing-scope" and side == "reference" and scope == "cleanup":
                continue
            anchor, adapter, fixture, external = [row(role, who) for role, who in zip(
                ("peer", "adapter", "fixture", "external"), (PEER, ADAPTER, FIXTURE, EXTERNAL), strict=True)]
            anchor["parent"] = [80, 0.5]
            server = {**row("descendant", SERVER), "parent": list(PEER)}
            adapter["parent"] = list(SERVER)
            fixture["parent"] = list(ADAPTER)
            owned = [anchor, server, adapter, fixture]
            target = {"pid": EXTERNAL[0], "birth": EXTERNAL[1], "parent": 80}
            independent = {"pid": EXTERNAL[0], "startedUnixMs": EXTERNAL[1] * 1000}
            stages = {
                "terminalStop": {"target": fixture, "adaptersBefore": [adapter], "remainingBeforeEof": [anchor]},
                "cleanup": {"target": fixture, "adapters": [adapter],
                            "attempts": [{"remainingCleanupScope": []}]},
                "attach": {"target": target, "adapter": adapter, "route": "attached",
                           "adapterExitedBeforeTarget": True, "managedTransition": "observed-detached",
                           "targetExit": {"code": 0, "forcedByObserver": False}},
                "stopOverlap": {"adapter": ADAPTER, "child": FIXTURE, "decoyIdentity": target,
                                "ownedTerminated": True, "decoyBefore": independent, "decoyAfter": independent,
                                "decoyExit": {"exitCode": 0, "forced": False}},
            }
            owners = [row("peer", PEER), row("adapter", ADAPTER),
                      external if scope == "attach" else row("fixture", FIXTURE)]
            if scope == "stop-overlap":
                owners.append(external)
            include_server = not (defect == "missing-real-server" and side == "reference" and scope == "full")
            shutdown_owned = [owner for owner in owners if owner["role"] != "external"]
            if include_server:
                owners.append(row("helper", SERVER))
                shutdown_owned.append(server)
            before = [{**owner, "status": "live", "endpoints": [LISTENER] if owner["role"] == "adapter" else []}
                      for owner in owners]
            stopped = [{**owner, "status": "live", "endpoints": [LISTENER] if owner == external else []}
                       if owner["role"] in ("external", "helper") or (owner["role"] == "peer" and scope != "stop-overlap")
                       else {**owner, "status": "exited", "endpoints": []} for owner in owners]
            after_eof = [{**owner, "status": "exited", "endpoints": []} for owner in owners]
            record = {"method": "psutil-process-inet", "stopRequestId": 5, "beforeStop": before,
                      "ownedAtShutdown": [[owner["pid"], owner["birth"]] for owner in shutdown_owned],
                      "afterStop": stopped, "afterEof": after_eof, "residual": {"checked": 1, "retained": []}}
            if side == "candidate" and scope == "attach":
                if defect == "altered-lifetime":
                    for snapshot in (before, stopped, after_eof):
                        next(row for row in snapshot if row["role"] == "external")["birth"] += 1
                elif defect == "retained-endpoint":
                    after_eof[1]["endpoints"].append(LISTENER)
                elif defect == "residual-binding":
                    record["residual"]["retained"] = [["ipv4", "tcp", "127.0.0.1", 8080]]
                elif defect == "unchecked-residual":
                    record["residual"] = {"checked": 0, "retained": []}
                elif defect == "truncated":
                    before.pop(1)
                elif defect == "missing-field":
                    record = None
                elif defect == "unavailable":
                    blocked = next(row for row in stopped if row["role"] == "external")
                    blocked.update(status="unavailable", note="AccessDenied")
                    del blocked["endpoints"]
                elif defect == "not-eof":
                    after_eof[-1]["status"] = "live"
                elif defect == "wrong-boundary":
                    record["stopRequestId"] = 4
            frames = [{"direction": "sent", "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                       "params": {"name": tool, "arguments": {"force": True} if scope == "cleanup" else {}}},
                      {"direction": "received", "jsonrpc": "2.0", "id": 5, "result": {}}]
            if defect == "truncated-wire" and side == "candidate" and scope == "attach":
                frames.pop()
            if defect == "early-reply" and side == "candidate" and scope == "attach":
                frames.reverse()
            for name, value in {
                "cleanup": {"eof": {"exit_code": 0, "escalated": False, "stdout_eof": True, "residual_stdout": ""},
                            "remaining": [], "failure": None, "peerIdentity": anchor,
                            "observedProcesses": owned, "stages": {ready_stage: stages[ready_stage], "portCustody": record}},
                "observation": {"journey": scope, "peer": peer, "platform": identity["platform"],
                                "eof": {"exit_code": 0, "remaining": 0}, "portCustody": record},
                "frames": frames,
            }.items():
                (path / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")


@pytest.mark.parametrize("platform", ["linux-x64", "linux-arm64", "macos-arm64", "macos-x64"])
def test_replay_requires_and_retains_both_peers_in_each_scope(tmp_path, platform):
    identity = {"platform": platform}
    if platform != "linux-x64":
        observer = {"card": "NCD-047", "platform": platform, "sourceSha": "a" * 40,
                    "runId": 30, "attempt": 1}
        installed = {"jobId": 20, "hostSha256": "1" * 64, "packageSha256": "2" * 64,
                     "packageMembers": {"NetCoreDbg.Mcp.Stateless": "1" * 64}}
        image = "/owned/installed/NetCoreDbg.Mcp.Stateless"
        assembly = {**observer, **installed, "host": image, "observer": observer}
        identity = {**observer, **installed, "card": "NCD-007",
                    "assembly": assembly, "candidateEntry": image}
    _archive(tmp_path, identity)
    result = verify_port_custody(tmp_path, identity)
    assert {side: set(rows) for side, rows in result.items()} == {
        side: {"full", "attach", "cleanup", "stop-overlap"} for side in ("candidate", "reference")}
    if platform != "linux-x64":
        with pytest.raises(ValueError, match="assembled debugger origin"):
            verify_port_custody(tmp_path, {**identity, "attempt": identity["attempt"] + 1})


def test_socket_census_binds_active_lifetimes_after_pid_reuse(tmp_path):
    _archive(tmp_path, {"platform": "linux-x64"})
    raw = tmp_path / "scopes" / "attach" / "raw" / "candidate"
    cleanup = json.loads((raw / "cleanup.json").read_bytes())
    owned = cleanup["observedProcesses"]
    helper = next(row for row in owned if row["pid"] == SERVER[0])
    # A past helper epoch and an earlier holder of the external target's PID
    # belong to history, not to the before/after census of active processes.
    owned += [{**helper, "birth": 1.2}, {**helper, "pid": EXTERNAL[0], "birth": 1.3}]
    stages = cleanup["stages"]
    verify_record(stages["portCustody"], "attach", stages, cleanup["peerIdentity"],
                  owned, cleanup["eof"], cleanup["remaining"],
                  json.loads((raw / "frames.json").read_bytes()))


@pytest.mark.parametrize("mutation", [None, "census-at-retry", "retry-by-foreign", "reply-after-retry", "lost-failure-census"])
def test_attach_custody_brackets_first_owner_stop_and_distinct_retry(tmp_path, mutation):
    _archive(tmp_path, {"platform": "linux-x64"})
    raw = tmp_path / "scopes" / "attach" / "raw" / "candidate"
    cleanup = json.loads((raw / "cleanup.json").read_bytes())
    stages = cleanup["stages"]
    record = stages["portCustody"]
    record.update(retryRequestId=7, afterFailedStop=record["afterStop"])
    stages["attach"]["retainedRetry"] = {"failedStopRequestId": 5, "foreignStopRequestId": 6, "retryRequestId": 7}
    frames = []
    for request, name, owner in ((4, "attach_debug", "agent-A"), (5, "stop_debug", "agent-A"),
                                 (6, "stop_debug", "agent-B"), (7, "stop_debug", "agent-A")):
        frames.extend([{"direction": "sent", "jsonrpc": "2.0", "id": request, "method": "tools/call",
                        "params": {"name": name, "arguments": {}, "_meta": {"muxSessionId": owner}}},
                       {"direction": "received", "jsonrpc": "2.0", "id": request, "result": {}}])
    if mutation == "census-at-retry":
        record["stopRequestId"] = 7
    elif mutation == "retry-by-foreign":
        frames[6]["params"]["_meta"]["muxSessionId"] = "agent-B"
    elif mutation == "reply-after-retry":
        frames[3], frames[7] = frames[7], frames[3]
    elif mutation == "lost-failure-census":
        record["afterFailedStop"] = []

    def verify():
        verify_record(record, "attach", stages, cleanup["peerIdentity"], cleanup["observedProcesses"],
                      cleanup["eof"], cleanup["remaining"], frames)

    if mutation is None:
        verify()
    else:
        with pytest.raises(ValueError, match="shutdown|retry|afterFailedStop"):
            verify()


def test_socket_claim_cannot_omit_the_actual_mcp_interpreter(tmp_path):
    identity = {"platform": "windows-x64"}
    _archive(tmp_path, identity, "missing-real-server")
    raw = tmp_path / "scopes" / "full" / "raw" / "reference"
    cleanup = json.loads((raw / "cleanup.json").read_bytes())
    stages = cleanup["stages"]
    with pytest.raises(ValueError, match="missing an admitted parent"):
        verify_record(stages["portCustody"], "full", stages, cleanup["peerIdentity"],
                      cleanup["observedProcesses"], cleanup["eof"], cleanup["remaining"],
                      json.loads((raw / "frames.json").read_bytes()))


@pytest.mark.parametrize("defect", ["altered-lifetime", "retained-endpoint", "truncated", "missing-field",
                                     "missing-scope", "unavailable", "not-eof", "wrong-boundary",
                                     "residual-binding", "unchecked-residual", "truncated-wire", "early-reply"])
def test_replay_rejects_incomplete_or_inconsistent_socket_proof(tmp_path, defect):
    identity = {"platform": "windows-x64"}
    _archive(tmp_path, identity, defect)
    with pytest.raises(ValueError, match="port custody"):
        verify_port_custody(tmp_path, identity)
