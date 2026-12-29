"""Read-only INET custody on the disposable runner; replay the raw evidence offline.

The OS tables expose listeners and visible bindings, not a complete history of
ports or TCP sockets bound without an OS-visible row. No socket is opened to test them.
"""

from __future__ import annotations

import ipaddress
import json
import math
import socket
from pathlib import Path

import psutil

from .native_debugger_platforms import replay_platform


SCOPES = {
    "full": ("terminalStop", "stop_debug"),
    "attach": ("attach", "stop_debug"),
    "cleanup": ("cleanup", "cleanup_processes"),
    "stop-overlap": ("stopOverlap", "stop_debug"),
}
METHOD = "psutil-process-inet"
READ_ERRORS = (OSError, psutil.Error, ValueError, RuntimeError)
FAMILIES = {socket.AF_INET: "ipv4", socket.AF_INET6: "ipv6"}


def owner(role, ident):
    if isinstance(ident, dict):
        ident = ident["pid"], ident["birth"]
    return {"role": role, "pid": ident[0], "birth": ident[1]}


def _endpoint(connection):
    family = FAMILIES.get(connection.family)
    if family is None or not connection.laddr or not connection.laddr[1]:
        return None
    if connection.type == socket.SOCK_DGRAM:
        protocol, state = "udp", "bound"
    elif connection.type == socket.SOCK_STREAM:
        protocol = "tcp"
        if connection.status == psutil.CONN_LISTEN:
            state = "listen"
        elif not connection.raddr and connection.status in ("BOUND", psutil.CONN_CLOSE):
            state = "bound"
        else:
            return None
    else:
        return None
    address, port = connection.laddr
    return {"family": family, "protocol": protocol, "address": str(ipaddress.ip_address(address)),
            "port": port, "state": state}


def _key(endpoint):
    return tuple(endpoint[field] for field in ("family", "protocol", "address", "port"))


def sample(owners, live):
    """Bracket each table read with fresh checks of the exact process lifetime."""
    rows = []
    for who in owners:
        ident = who["pid"], who["birth"]
        row = dict(who)
        try:
            process = live(*ident)
            if process is None:
                row.update(status="exited", endpoints=[])
            else:
                endpoints = [endpoint for connection in process.net_connections(kind="inet")
                             if (endpoint := _endpoint(connection)) is not None]
                if live(*ident) is None:
                    row.update(status="unavailable", note="lifetime-changed")
                else:
                    row.update(status="live", endpoints=sorted(endpoints, key=_key))
        except READ_ERRORS as error:
            row.update(status="unavailable", note=type(error).__name__)
        rows.append(row)
    return rows


def _tracked(record):
    return {_key(endpoint) for phase in ("beforeStop", "afterFailedStop", "afterStop", "afterEof")
            for row in record.get(phase, []) for endpoint in row.get("endpoints", [])}


def residual(record, read_table):
    """Look only for previously owned endpoint keys, even if a socket outlives its PID."""
    tracked = _tracked(record)
    try:
        if tracked:
            # Linux can omit inaccessible PID attribution. Match the endpoint, not PID;
            # never archive unrelated keys or any row from the system table itself.
            retained = {_key(endpoint) for connection in read_table(kind="inet")
                        if (endpoint := _endpoint(connection)) is not None and _key(endpoint) in tracked}
        else:
            retained = set()
        return {"checked": len(tracked), "retained": [list(key) for key in sorted(retained)]}
    except READ_ERRORS as error:
        return {"note": type(error).__name__}


def begin(stages, request_id, owners, owned, live):
    owned.sample()
    ready = [_ident(row) for row in owned.remaining()]
    named = {_ident(row) for row in owners}
    participants = [*owners, *(owner("helper", ident) for ident in ready if ident not in named)]
    stages["portCustody"] = {"method": METHOD, "stopRequestId": request_id,
                            "ownedAtShutdown": ready, "beforeStop": sample(participants, live)}


def snapshot(record, phase, live):
    record[phase] = sample([owner(row["role"], row) for row in record["beforeStop"]], live)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _ident(row):
    if isinstance(row, dict):
        row = row["pid"], row["birth"]
    pid, birth = row
    _require(type(pid) is int and pid > 0 and type(birth) in (int, float) and
             math.isfinite(birth) and birth > 0, "invalid PID/birth")
    return pid, birth


def _authorities(scope, stages, anchor, processes, at_shutdown):
    stage = stages[SCOPES[scope][0]]
    expected = {"peer": {_ident(anchor)}}
    if scope == "stop-overlap":
        expected.update(adapter={_ident(stage["adapter"])}, fixture={_ident(stage["child"])})
        external = stage["decoyIdentity"]
        _require(stage["ownedTerminated"] is True and stage["decoyExit"] == {"exitCode": 0, "forced": False},
                 "controlled children or the independent decoy did not exit naturally")
        for name in ("decoyBefore", "decoyAfter"):
            proof = stage[name]
            _require(proof["pid"] == external["pid"] and
                     abs(proof["startedUnixMs"] - external["birth"] * 1000) <= 1000,
                     "decoy witness names a different lifetime")
    elif scope == "attach":
        expected["adapter"] = {_ident(stage["adapter"])}
        external = stage["target"]
        _require(stage["route"] == "attached" and stage["adapterExitedBeforeTarget"] is True and
                 stage["managedTransition"] == "observed-detached" and
                 stage["targetExit"] == {"code": 0, "forcedByObserver": False},
                 "the passive attach did not retire the adapter before the external target exited")
    else:
        adapters = "adaptersBefore" if scope == "full" else "adapters"
        expected.update(adapter={_ident(row) for row in stage[adapters]}, fixture={_ident(stage["target"])})
        external = None
        if scope == "full":
            _require(not any(row["role"] in ("adapter", "fixture") for row in stage["remainingBeforeEof"]),
                     "a stopped fixture or adapter remained live")
        else:
            _require(stage["attempts"][0]["remainingCleanupScope"] == [], "the cleanup scope remained live")
    known = {}
    for row in processes:
        ident = _ident(row)
        _require(ident not in known, "duplicate owned process identity")
        known[ident] = row
    if scope == "attach" and stage.get("retainedRetry") is not None:
        _require(not any((row["role"] == "adapter" or row.get("image", "").rsplit("/", 1)[-1] == "netcoredbg") and
                         ident not in expected["adapter"] for ident, row in known.items()),
                 "an additional adapter lifetime was observed during retry or peer EOF")
    attached = set().union(*expected.values())
    ready = {_ident(row) for row in at_shutdown}
    _require(anchor["role"] == "peer" and known.get(_ident(anchor)) == anchor and expected["adapter"] and
             len(attached) == sum(map(len, expected.values())) and len(ready) == len(at_shutdown) and
             attached <= ready, "missing or overlapping owned lifetimes")
    root = _ident(anchor)
    for ident in ready:
        current = ident
        visited = set()
        while current != root:
            _require(current not in visited, "cyclic owned process ancestry")
            visited.add(current)
            row = known.get(current)
            _require(row is not None, "unobserved owned process identity")
            current = _ident(row["parent"])
            _require(current in ready, "missing an admitted parent in the pre-stop socket census")
    expected["helper"] = ready - attached
    if external is not None:
        _require(external["parent"] == _ident(anchor["parent"])[0] and _ident(external) not in known,
                 "the external fixture was not independent")
        expected["external"] = {_ident(external)}
    return {(role, ident) for role, identities in expected.items() for ident in identities}


def _validate_phase(rows, phase, scope, expected):
    _require(isinstance(rows, list), f"missing {phase} census")
    seen = set()
    for row in rows:
        role = row["role"]
        ident = role, _ident(row)
        _require(ident in expected and ident not in seen, f"wrong or repeated lifetime in {phase}")
        seen.add(ident)
        if row["status"] == "unavailable":
            raise ValueError(f"unavailable {phase} census of {role}: {row['note']}")
        should_live = phase == "beforeStop" or (phase in ("afterFailedStop", "afterStop") and
                      (role == "external" or (role == "peer" and scope != "stop-overlap")))
        if phase in ("afterFailedStop", "afterStop") and role == "helper":
            permitted = ("live", "exited")
        else:
            permitted = ("live",) if should_live else ("exited",)
        _require(row["status"] in permitted, f"wrong {role} state in {phase}")
        _require(set(row) == {"role", "pid", "birth", "status", "endpoints"}, f"unexpected socket row in {phase}")
        endpoints = row["endpoints"]
        _require(isinstance(endpoints, list) and (row["status"] == "live" or not endpoints),
                 f"retained endpoint or missing endpoint list in {phase}")
        for endpoint in endpoints:
            _require(set(endpoint) == {"family", "protocol", "state", "address", "port"}, "invalid endpoint metadata")
            address = ipaddress.ip_address(endpoint["address"])
            _require(endpoint["address"] == str(address) and endpoint["family"] == f"ipv{address.version}" and
                     (endpoint["protocol"], endpoint["state"]) in
                     {("tcp", "listen"), ("tcp", "bound"), ("udp", "bound")} and
                     type(endpoint["port"]) is int and 0 < endpoint["port"] <= 65535, "invalid bind/listener row")
    _require(seen == expected, f"truncated {phase} census")


def verify_record(record, scope, stages, anchor, processes, eof, remaining, frames):
    """Check the same lifetimes at readiness, shutdown and clean stream EOF."""
    _require(isinstance(record, dict) and record.get("method") == METHOD, "no owned socket census")
    _require(eof["exit_code"] == 0 and eof["escalated"] is False and eof["stdout_eof"] is True and
             not eof["residual_stdout"].strip() and remaining == [], "no clean peer EOF")
    stop_id = record["stopRequestId"]
    stops = [frame for frame in frames if frame.get("direction") == "sent" and
             frame.get("method") == "tools/call" and frame["params"]["name"] == SCOPES[scope][1]]
    _require(type(stop_id) is int and stops, "no owner shutdown request")
    retry = stages["attach"].get("retainedRetry") if scope == "attach" else None
    shutdown = stops[0] if scope == "cleanup" or retry is not None else stops[-1]
    _require(shutdown["id"] == stop_id and
             shutdown["params"]["arguments"] == ({"force": True} if scope == "cleanup" else {}),
             "pre-stop census does not name the owner shutdown request")

    def reply_index(request):
        indexes = [index for index, frame in enumerate(frames)
                   if frame.get("direction") == "received" and type(frame.get("id")) is int and
                   frame["id"] == request["id"] and "method" not in frame and "result" in frame and "error" not in frame]
        _require(len(indexes) == 1 and indexes[0] > frames.index(request), "missing ordered owner shutdown reply")
        return indexes[0]

    phases = ("beforeStop", "afterStop", "afterEof")
    if retry is not None:
        first, foreign, last = (retry[key] for key in ("failedStopRequestId", "foreignStopRequestId", "retryRequestId"))
        _require(all(type(request) is int and request > 0 for request in (first, foreign, last)) and
                 len({first, foreign, last}) == 3 and [frame["id"] for frame in stops] == [first, foreign, last] and
                 first == stop_id and last == record["retryRequestId"],
                 "the first shutdown, foreign refusal and final retry are not distinct ordered requests")
        attach = [frame for frame in frames if frame.get("direction") == "sent" and
                  frame.get("method") == "tools/call" and frame["params"]["name"] == "attach_debug"]
        _require(len(attach) == 1 and reply_index(attach[0]) < frames.index(shutdown), "attach did not precede shutdown")
        meta = attach[0]["params"].get("_meta")
        denial_meta = stops[1]["params"].get("_meta")
        _require(isinstance(meta, dict) and isinstance(meta.get("muxSessionId"), str) and meta["muxSessionId"] and
                 isinstance(denial_meta, dict) and isinstance(denial_meta.get("muxSessionId"), str) and
                 denial_meta["muxSessionId"] and denial_meta["muxSessionId"] != meta["muxSessionId"] and
                 stops[0]["params"].get("_meta") == stops[-1]["params"].get("_meta") == meta and
                 all(frame["params"]["arguments"] == {} for frame in stops), "shutdown retry mux owner or operands differ")
        for request, next_request in zip(stops, stops[1:]):
            _require(reply_index(request) < frames.index(next_request), "shutdown reply crossed the next retry request")
        reply_index(stops[-1])
        phases = ("beforeStop", "afterFailedStop", "afterStop", "afterEof")
    else:
        _require("retryRequestId" not in record and "afterFailedStop" not in record and
                 (scope != "attach" or len(stops) == 1), "retry census is missing its retained attach proof")
        if scope != "stop-overlap":
            reply_index(shutdown)
    expected = _authorities(scope, stages, anchor, processes, record["ownedAtShutdown"])
    for phase in phases:
        _validate_phase(record[phase], phase, scope, expected)
    _require(record["residual"] == {"checked": len(_tracked(record)), "retained": []},
             f"tracked endpoint remained after EOF or could not be checked: {record['residual']}")


def verify_port_custody(output: Path, identity: dict) -> dict:
    """Verify both sides' four scopes without querying the machine that replays them."""
    platform = replay_platform(identity)
    result = {}
    for side, peer in (("candidate", "native"), ("reference", "python")):
        result[side] = {}
        for scope in SCOPES:
            path = output / "scopes" / scope / "raw" / side
            try:
                obs, cleanup, frames = (json.loads((path / name).read_bytes()) for name in
                                        ("observation.json", "cleanup.json", "frames.json"))
                stages = cleanup["stages"]
                record = stages["portCustody"]
                _require(obs["journey"] == scope and obs["peer"] == peer and
                         obs["platform"] == platform and
                         obs["portCustody"] == record and obs["eof"] == {"exit_code": 0, "remaining": 0} and
                         obs.get("complete", True) is True and cleanup["failure"] is None,
                         "socket evidence does not match the completed raw observation")
                verify_record(record, scope, stages, cleanup["peerIdentity"], cleanup["observedProcesses"],
                              cleanup["eof"], cleanup["remaining"], frames)
            except (OSError, KeyError, TypeError, AttributeError, IndexError, ValueError) as error:
                raise ValueError(f"{scope}/{side} port custody: {error}") from error
            result[side][scope] = record
    return result
