import json

import pytest

from .native_window_discovery_consumer import MARKERS, TITLES
from .native_window_discovery_receipt import (
    CASES,
    FRAMEWORKS,
    _ground_candidate,
    profiles,
    verify_evidence,
    write_evidence,
)


@pytest.fixture
def captured(tmp_path):
    stamp = {
        "card": "NCD-028",
        "platform": "windows-x64",
        "sourceSha": "1" * 40,
        "packageSha256": "2" * 64,
        "runId": 9,
        "attempt": 1,
        "jobId": 10,
    }
    samples = {}
    frames = []
    for index, key in enumerate((*CASES, *profiles()), 1):
        tool, _, arg = key.removeprefix("tool:").partition("/")
        request = {
            "jsonrpc": "2.0",
            "id": index,
            "method": "tools/call",
            "params": {
                "name": tool if key not in CASES else "ui_find_element",
                "arguments": {arg: "sample"} if arg else {},
            },
        }
        response = {
            "jsonrpc": "2.0",
            "id": index,
            "result": {"structuredContent": {"name": "Modal marker"}},
        }
        frames.extend(
            [
                {"direction": "sent", "text": json.dumps(request)},
                {"direction": "received", "text": json.dumps(response)},
            ]
        )
        side = {"calls": [{"request": request, "response": response}], "facts": {"marker": "modal"}}
        samples[key] = []
        for framework in FRAMEWORKS:
            for cell in ("primary", "fallback", "restored"):
                if cell == "restored" and framework != "wpf":
                    continue
                samples[key].append(
                    dict(
                        framework=framework,
                        observed=f"Observed modal marker for {key}",
                        request={"calls": [request]},
                        reference={**side, "cell": "primary" if cell == "restored" else cell},
                        actual={**side, "cell": cell},
                    )
                )
    raw = tmp_path / "raw"
    raw.mkdir()
    cleanup = {f: {} for f in FRAMEWORKS}
    for framework in FRAMEWORKS:
        for cell in (
            ["primary", "fallback", "restored"] if framework == "wpf" else ["primary", "fallback"]
        ):
            cleanup[framework][cell] = {}
            prefix = "" if cell == "primary" else cell + "-"
            for role in ["candidate"] if cell == "restored" else ["reference", "candidate"]:
                (raw / f"{prefix}{framework}-{role}-wire.json").write_text(
                    json.dumps(frames), encoding="utf-8"
                )
                for peer in (role, role + "Decoy"):
                    cleanup[framework][cell][peer] = {
                        "exit_code": 0,
                        "forced": False,
                        "remaining_observed_processes": 0,
                    }
    return stamp, samples, cleanup


def test_modal_observation_survives_replay_but_not_a_substituted_index(tmp_path, captured):
    stamp, samples, cleanup = captured
    write_evidence(tmp_path, stamp, samples, cleanup)
    summary = verify_evidence(tmp_path, stamp)
    assert summary["ownedCleanup"] is True and summary["cases"][0]["id"] == "AC-028-1"
    index = tmp_path / "profiles.json"
    stored = json.loads(index.read_text(encoding="utf-8"))
    stored["rows"].pop()
    index.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(ValueError, match="discovery profile index"):
        verify_evidence(tmp_path, stamp)


def test_replaced_candidate_response_cannot_be_submitted_as_observed(tmp_path, captured):
    stamp, samples, cleanup = captured
    wire = tmp_path / "raw" / "wpf-candidate-wire.json"
    frames = json.loads(wire.read_text(encoding="utf-8"))
    response = json.loads(frames[1]["text"])
    response["result"] = {"structuredContent": {"name": "Unexpected window"}}
    frames[1]["text"] = json.dumps(response)
    wire.write_text(json.dumps(frames), encoding="utf-8")
    with pytest.raises(ValueError, match="wire response"):
        write_evidence(tmp_path, stamp, samples, cleanup)


def test_disagreeing_observed_facts_block_receipt(tmp_path, captured):
    stamp, samples, cleanup = captured
    row = samples["AC-028-2"][0]
    row["actual"] = {**row["actual"], "facts": {"marker": "other"}}
    with pytest.raises(ValueError, match="observed facts"):
        write_evidence(tmp_path, stamp, samples, cleanup)


def test_empty_foreign_decoy_cleanup_cannot_pass(tmp_path, captured):
    stamp, samples, cleanup = captured
    cleanup["wpf"]["fallback"]["candidateDecoy"]["remaining_observed_processes"] = 1
    with pytest.raises(ValueError, match="unclean exit for wpf/fallback/candidateDecoy"):
        write_evidence(tmp_path, stamp, samples, cleanup)


@pytest.mark.parametrize("key", ["tool:ui_find_element", "tool:ui_find_element/xpath"])
def test_primary_pass_does_not_cover_absent_fallback(tmp_path, captured, key):
    stamp, samples, cleanup = captured
    samples[key] = [
        s for s in samples[key] if s["framework"] != "winforms" or s["actual"]["cell"] != "fallback"
    ]
    with pytest.raises(
        ValueError, match="missing backend observations for winforms/tool:ui_find_element"
    ):
        write_evidence(tmp_path, stamp, samples, cleanup)


def test_one_frameworks_pass_cannot_cover_another(tmp_path, captured):
    stamp, samples, cleanup = captured
    key = "tool:ui_switch_window/name"
    samples[key] = [s for s in samples[key] if s["framework"] != "avalonia"]
    with pytest.raises(ValueError, match="incomplete framework coverage"):
        write_evidence(tmp_path, stamp, samples, cleanup)


def test_default_only_call_cannot_cover_supplied_selector(tmp_path, captured):
    stamp, samples, cleanup = captured
    for sample in samples["tool:ui_find_element/xpath"]:
        sample["request"] = {
            "method": "tools/call",
            "params": {"name": "ui_find_element", "arguments": {"name": "wrong"}},
        }
    with pytest.raises(ValueError, match="no matching public call for tool:ui_find_element/xpath"):
        write_evidence(tmp_path, stamp, samples, cleanup)


@pytest.mark.parametrize("fault", [None, "wrong-stale-window", "missing-reopen", "late-stale", "wrong-marker"])
def test_reopen_requires_ordered_refusal_and_fresh_read_from_wire(fault):
    popup = {"switched": True, "title": "Discovery Popup"}
    selector = {"automation_id": "ScopedMarker"}
    steps = [(11, "ui_switch_window", {"name": "Discovery Popup"}, popup),
             (12, "ui_find_element", selector, {"found": False}),
             (13, "ui_switch_window", {"name": "Discovery Popup"}, popup),
             (14, "ui_find_element", selector, {"found": True, "name": "Popup marker"})]
    if fault == "wrong-stale-window":
        steps[1][3].update(found=True, name="Main marker")
    if fault == "missing-reopen":
        del steps[2]
    if fault == "late-stale":
        steps[1] = (15, *steps[1][1:])
    if fault == "wrong-marker":
        steps[-1][3]["name"] = "Modal marker"
    calls = [{"request": {"id": i, "params": {"name": name, "arguments": args}},
              "response": {"id": i, "result": {"structuredContent": {"data": data}}}}
             for i, name, args, data in steps]
    if fault is None:
        _ground_candidate("AC-028-2", {"calls": calls})
    else:
        with pytest.raises(ValueError):
            _ground_candidate("AC-028-2", {"calls": calls})


def _retention(samples, facts):
    for sample in samples:
        sample["reference"] = {**sample["reference"], "facts": facts}
        sample["actual"] = {**sample["actual"], "facts": facts}


def _only(samples, framework, cell):
    return [
        sample
        for sample in samples
        if sample["framework"] == framework
        and sample["actual"]["cell"] == cell
        and sample["reference"]["cell"] == cell
    ]


def test_the_retained_refusal_cannot_be_paired_with_a_fallback_candidate(tmp_path, captured):
    stamp, samples, cleanup = captured
    retained = _only(samples["AC-028-1"], "wpf", "fallback")
    assert len(retained) == 1, "the fixture must carry one wpf fallback pair"
    _retention(retained, {"refusal": {"roots": ["Discovery Main"]}})
    with pytest.raises(
        ValueError,
        match="may only be paired with the primary or restored candidate, not fallback/fallback",
    ):
        write_evidence(tmp_path, stamp, samples, cleanup)


def test_a_retained_refusal_still_requires_the_candidate_to_succeed(tmp_path, captured):
    stamp, samples, cleanup = captured
    nested = {
        "liveWindows": {
            "count": 3,
            "distinctWindows": True,
            "titles": sorted(TITLES.values()),
            "markers": sorted(MARKERS.values()),
        },
        "roots": ["Discovery Main"],
        "markers": {},
        "reads": [],
        "switches": {"main": "Discovery Main"},
        "escalation": [1, 1, 1],
        "nestedDialogs": {"modal": "DiscoveryModalWindow", "popup": "DiscoveryPopupWindow"},
        "refusal": {"roots": ["Discovery Main"]},
    }
    _retention(_only(samples["AC-028-1"], "wpf", "primary"), nested)
    with pytest.raises(ValueError, match="working peer reported a refusal"):
        write_evidence(tmp_path, stamp, samples, cleanup)

