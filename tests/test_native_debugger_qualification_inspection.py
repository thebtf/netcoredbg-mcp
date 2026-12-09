"""Data-only checks for NCD-007 inspection evidence binding."""

from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from . import native_debugger_qualification_inspection as inspection
from .native_inspection_qualification import ANCHORS, Trial
from .native_inspection_wire_replay import bind_calls
from .native_replacement_verify import save
from .test_native_inspection_wire_replay import frame, opening, request, result

OPTIONS = {
    "pause-a-1": {"thread_id": 11},
    "continue-to-b": {"thread_id": 12},
    "controlled-step-into": {"thread_id": 1, "target_id": 42},
    "step-over-inner": {"thread_id": 11},
    "controlled-step-out-explicit": {"thread_id": 1},
    "expanded-depth-b": {"thread_id": 12, "levels": 40},
    "controlled-target": {"frame_id": 10},
    "stop-context-explicit": {"include_variables": False, "include_output_tail": 0},
    "exception-shallow-1": {
        "max_frames": 1, "include_variables_for_frames": 0, "max_inner_exceptions": 0,
    },
    "exception-info-1": {"thread_id": 12},
    "filters-null": {"filters": None},
    "controlled-location": {"location_reference": 401},
}


def original_trials(*, reference_target=True):
    trials = {}
    for scope in ("stock", "controlled"):
        trials[scope] = {}
        for side in ("candidate", "reference"):
            stream, index = opening(), {}
            for tool, labels in ANCHORS.items():
                for label in labels:
                    if label.startswith("controlled-") != (scope == "controlled"):
                        continue
                    key = len(index) + 2
                    index[label] = key
                    arguments = dict(OPTIONS.get(label, {}))
                    if label == "controlled-step-into" and side == "reference":
                        arguments["target_id"] = 84
                        if not reference_target:
                            del arguments["target_id"]
                    stream.append(request(key, tool, **arguments))
                    if label == "controlled-cancel-step":
                        cancelled = {"code": 0, "message": "Request cancelled"}
                        stream.extend([
                            frame("sent", method="notifications/cancelled",
                                  params={"requestId": key}),
                            frame("received", id=key, error=cancelled),
                        ])
                    else:
                        stream.append(result(key, data={"side": side}))
            calls = bind_calls(stream, index)
            trials[scope][side] = Trial(side, calls, {}, Path(scope, side), PurePosixPath)
    return trials


def test_option_rows_keep_only_the_paired_original_requests_and_replies():
    rows = inspection._profile_records("linux-x64", original_trials())
    target = next(row for row in rows["step_into"] if row["id"] == "tool:step_into/target_id")
    native, released = (target[side]["controlled"] for side in ("actual", "reference"))
    assert (
        list(target["request"]),
        native["wire"],
        released["wire"],
        [(exchange["request"]["params"]["arguments"], exchange["response"]["id"])
         for scope in (native, released) for exchange in scope["exchanges"]],
    ) == (
        ["controlled"],
        "inspection/controlled/candidate/frames.json",
        "inspection/controlled/reference/frames.json",
        [({"thread_id": 1, "target_id": 42}, 2), ({"thread_id": 1, "target_id": 84}, 2)],
    )


def test_base_step_row_keeps_the_protocol_cancellation():
    rows = inspection._profile_records("windows-x64", original_trials())
    base = next(row for row in rows["step_over"] if row["id"] == "tool:step_over")
    assert base["actual"]["controlled"]["exchanges"][0]["response"]["error"] == {
        "code": 0, "message": "Request cancelled",
    }


def test_a_candidate_only_option_cannot_cover_the_reference():
    with pytest.raises(
        ValueError, match="No paired explicit inspection call: tool:step_into/target_id"
    ):
        inspection._profile_records("linux-x64", original_trials(reference_target=False))


def test_replay_refuses_evidence_from_a_different_attempt(tmp_path):
    origin = {"card": "NCD-007", "scope": "qualification", "platform": "windows-x64", "attempt": 2}
    save(tmp_path / "identity.json", {"origin": {**origin, "attempt": 1}})
    with pytest.raises(ValueError, match="Inspection capture used a different installed pair"):
        inspection.replay(tmp_path, origin, controlled_adapter={})


def test_replay_rejects_an_inspection_adapter_not_verified_by_lifecycle(tmp_path):
    origin = {"card": "NCD-007", "scope": "qualification", "platform": "linux-x64"}
    expected = {"path": "/owned/controlled/netcoredbg", "sha256": "a" * 64}
    save(tmp_path / "identity.json", {
        "origin": origin, "controlledAdapter": {**expected, "sha256": "b" * 64},
    })
    with pytest.raises(ValueError, match="different lifecycle-controlled adapter"):
        inspection.replay(tmp_path, origin, controlled_adapter=expected)


@pytest.mark.parametrize(("changes", "images", "program_name", "success", "message"), [
    ({"peer": "C:/owned/other/NetCoreDbg.Mcp.Stateless.exe"}, ["C:/owned/stock/netcoredbg.exe"],
     "NativeInspectApp.dll", True, "did not drain the expected installed peer"),
    ({"forced": True}, ["C:/owned/stock/netcoredbg.exe"], "NativeInspectApp.dll", True,
     "did not drain the expected installed peer"),
    ({}, ["C:/owned/other/netcoredbg.exe"], "NativeInspectApp.dll", True, "designated adapter image"),
    ({}, ["C:/owned/stock/netcoredbg.exe"], "OtherApp.dll", True, "launched a different fixture"),
    ({}, ["C:/owned/stock/netcoredbg.exe"], "NativeInspectApp.dll", False, "did not confirm the fixture launch"),
    ({}, ["C:/owned/stock/netcoredbg.exe"], "NativeInspectApp.dll", True, None),
])
def test_trial_binds_only_the_installed_processes_and_fixture(
    tmp_path, changes, images, program_name, success, message
):
    peer = r"C:\owned\installed\NetCoreDbg.Mcp.Stateless.exe"
    adapter = r"C:\owned\stock\netcoredbg.exe"
    fixture = {
        "project": r"C:\owned\fixture\NativeInspectApp.csproj",
        "program": r"C:\owned\fixture\bin\NativeInspectApp.dll",
    }
    save(tmp_path / "observation.json", {
        "side": "candidate", "peer": peer,
        "arguments": ["--legacy-compat", "--project", r"C:\owned\fixture"],
        "eof": True, "forced": False, "peerExit": 0, "failure": None, "calls": {"entry": 2},
        "cleanup": {"complete": True, "windowComplete": True, "remaining": [],
                    "unidentifiedPids": [], "observed": [{"image": image} for image in images]},
        **changes,
    })
    program_arg = f"C:/owned/fixture/bin/{program_name}"
    reply = {"data": {"success": success}}
    save(tmp_path / "frames.json", [*opening(), request(2, "start_debug", program=program_arg),
                                   result(2, **reply)])
    binding = (tmp_path, "candidate", peer, adapter, fixture, PureWindowsPath)
    if message is None:
        assert inspection._bind_trial(*binding).calls["entry"].body == reply
    else:
        with pytest.raises(ValueError, match=message):
            inspection._bind_trial(*binding)
