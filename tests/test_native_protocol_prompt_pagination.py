"""Replay prompt list exchanges without starting either installed peer."""
import copy
import json

import pytest

from tests.installed_python_reference import REFERENCE
from tests.native_protocol_negotiation import MODERN, PROTOCOL, prompt_pagination_summary


CATALOG = json.loads((REFERENCE / "catalog.json").read_text(encoding="utf-8"))["catalog"]
NAMES = CATALOG["order"]["prompts"]
CURSOR = "some-bogus-cursor-value"
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "installed-negotiation", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def frame(direction, **message):
    return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message}) + "\n"}


def recording(modern):
    if modern:
        frames = [
            frame("sent", id=1, method="server/discover", params={"_meta": META}),
            frame("received", id=1, result={"supportedVersions": [MODERN], "capabilities": {"prompts": {}}}),
        ]
    else:
        frames = [
            frame("sent", id=1, method="initialize", params={
                "protocolVersion": PROTOCOL, "clientInfo": {"name": "installed-negotiation", "version": "1"},
                "capabilities": {},
            }),
            frame("received", id=1, result={"protocolVersion": PROTOCOL, "capabilities": {"prompts": {}}}),
            frame("sent", method="notifications/initialized", params={}),
        ]
    for seq, cursor in enumerate(({}, {"cursor": CURSOR}), start=2):
        params = {"_meta": META, **cursor} if modern else cursor
        frames.extend([
            frame("sent", id=seq, method="prompts/list", params=params),
            frame("received", id=seq, result={"prompts": [CATALOG["prompts"][name] for name in NAMES]}),
        ])
    return {"frames": frames, "afterClose": {"stdoutEof": True, "exitCode": 0, "bytes": 0}, "forced": False}


def change(record, index, edit):
    row = record["frames"][index]
    message = json.loads(row["text"])
    edit(message)
    row["text"] = json.dumps(message) + "\n"


@pytest.mark.parametrize("modern", [False, True])
def test_replays_the_frozen_catalog_for_both_requests(modern):
    observation = prompt_pagination_summary(recording(modern), modern=modern)
    assert observation["names"] == NAMES
    assert observation["requestIds"] == [2, 3]
    assert observation["cleanEof"] is True
    assert observation["protocolVersion"] == (MODERN if modern else PROTOCOL)


@pytest.mark.parametrize(("index", "edit", "reason"), [
    (-1, lambda msg: msg["result"]["prompts"].pop(), "frozen prompt names"),
    (-1, lambda msg: msg["result"]["prompts"][0].pop("description"), "frozen prompt descriptor"),
    (-1, lambda msg: msg.update(id=2), "not correlated"),
    (-2, lambda msg: msg["params"].pop("cursor"), "prompt-list request"),
    (-1, lambda msg: msg["result"].update(nextCursor="invented"), "nextCursor"),
    (-1, lambda msg: msg["result"].update(nextCursor=None), "nextCursor"),
])
def test_rejects_a_false_pagination_observation(index, edit, reason):
    row = recording(False)
    change(row, index, edit)
    with pytest.raises(ValueError, match=reason):
        prompt_pagination_summary(row, modern=False)


def test_rejects_a_changed_wire_descriptor_even_when_frozen_fields_match():
    row = recording(False)
    change(row, -1, lambda msg: msg["result"]["prompts"][0].update(title="different"))
    with pytest.raises(ValueError, match="wire descriptors changed"):
        prompt_pagination_summary(row, modern=False)


def test_requires_identical_modern_metadata_and_its_own_clean_eof():
    row = recording(True)
    changed = copy.deepcopy(row)
    change(changed, -2, lambda msg: msg["params"]["_meta"].pop("io.modelcontextprotocol/clientInfo"))
    with pytest.raises(ValueError, match="prompt-list request"):
        prompt_pagination_summary(changed, modern=True)
    row["afterClose"]["exitCode"] = 1
    with pytest.raises(ValueError, match="clean EOF"):
        prompt_pagination_summary(row, modern=True)


def test_reports_a_modern_refusal_without_erasing_legacy_or_raw_evidence():
    from tests.native_protocol_content_runner import prompt_pagination_observation

    modern = {**recording(True), "peerPid": 3}
    modern["frames"][1] = frame("received", id=1, error={"code": -32601, "message": "not found"})
    records = {"reference": {"legacy": {**recording(False), "peerPid": 1}},
               "candidate": {"legacy": {**recording(False), "peerPid": 2}, "modern": modern}}
    original = copy.deepcopy(records)
    observed = prompt_pagination_observation(records)
    assert set(observed["reference"]) == {"legacy"}
    assert observed["reference"]["legacy"]["cleanEof"] is True
    assert observed["candidate"]["legacy"]["cleanEof"] is True
    assert "-32601" in observed["candidate"]["modern"]["error"]
    assert records == original


def catalog_recording(modern):
    row = recording(modern)
    del row["frames"][-4:]
    row["afterClose"].update(text="", truncated=False)
    for seq, (method, family) in enumerate((
        ("tools/list", "tools"), ("resources/list", "resources"),
        ("resources/templates/list", "resourceTemplates"),
    ), start=2):
        entries = list(CATALOG[family].values())
        for offset, cursor in enumerate(({}, {"cursor": CURSOR})):
            key = 2 * seq - 2 + offset
            params = {"_meta": META, **cursor} if modern else cursor
            row["frames"] += [frame("sent", id=key, method=method, params=params),
                              frame("received", id=key, result={family: entries})]
    return row


def with_guidance(row, *, candidate, refuse_crash=False):
    for key, (symptom, heading) in enumerate([
        ("NullReferenceException", "NullReferenceException Investigation"),
        ("InvalidOperationException", "InvalidOperationException Investigation"),
        ("TaskCanceledException", "TaskCanceledException / OperationCanceledException Investigation"),
        ("ObjectDisposedException", "ObjectDisposedException Investigation"),
        ("crash", "App Crash Investigation"),
    ], start=8):
        row["frames"].append(frame("sent", id=key, method="prompts/get", params={
            "name": "investigate", "arguments": {"symptom": symptom, "app_type": "console"},
        }))
        if symptom == "crash" and refuse_crash:
            row["frames"].append(frame("received", id=key, error={"code": -32000, "message": "crash refused"}))
            continue
        line = ("Returns exception info + call stack + local variables in one call. "
                "Use `get_output_tail(lines=30)` for recent output." if candidate else
                "This returns exception info + call stack + variables + recent output.")
        setup = ""
        if symptom == "crash":
            from tests.native_protocol_content import INVESTIGATE_CRASH_NEW, INVESTIGATE_CRASH_OLD

            setup = (INVESTIGATE_CRASH_NEW if candidate else INVESTIGATE_CRASH_OLD) + "\n\n"
            if not candidate:
                line = "This returns exception info + call stack + variables + recent output in ONE call."
        text = f"## {heading}\n\n{setup}```\nget_exception_context()\n```\n{line}\n\nRead the selected frame.\n"
        row["frames"].append(frame("received", id=key, result={
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }))
    return row


@pytest.mark.parametrize(("index", "edit", "method", "reason"), [
    (5, lambda msg: msg["result"]["tools"].pop(), "tools/list", "changed"),
    (9, lambda msg: msg["result"]["resources"].pop(), "resources/list", "changed"),
    (9, lambda msg: msg["result"]["resources"][0].update(name="different"), "resources/list", "changed"),
    (13, lambda msg: msg["result"].update(nextCursor=None), "resources/templates/list", "nextCursor"),
    (13, lambda msg: msg.update(result={"resources": []}), "resources/templates/list", "page"),
    (13, lambda msg: (msg.pop("result"), msg.update(error={"code": -32601})), "resources/templates/list", "-32601"),
])
def test_catalog_cannot_pass_on_truncated_substituted_or_refused_pages(index, edit, method, reason):
    from tests.native_protocol_negotiation import catalog_guidance_summary

    row = catalog_recording(True)
    change(row, index, edit)
    observed, prompts = catalog_guidance_summary(row, modern=True, candidate=True)
    assert reason in observed["catalog"][method]["error"]
    assert prompts == {}


def test_a_stable_native_page_is_not_judged_against_the_wheels_tool_set():
    from tests.native_protocol_negotiation import catalog_guidance_summary

    row = catalog_recording(True)
    for index in (3, 5):
        change(row, index, lambda msg: msg["result"].update(tools=[CATALOG["tools"]["start_debug"]]))
    observed, _ = catalog_guidance_summary(row, modern=True, candidate=True)
    assert observed["catalog"]["tools/list"]["entries"] == 1
    assert observed["catalog"]["tools/list"]["samePage"] is True


@pytest.mark.parametrize("defect", (None, "reference-refusal", "candidate-refusal", "undocumented-edit", "wrong-description"))
def test_formal_pagination_requires_both_guidance_replies_and_retains_their_wire(defect):
    from tests.native_protocol_qualification import replay_pagination

    left = with_guidance({**catalog_recording(False), "peerPid": 1}, candidate=False,
                         refuse_crash=defect == "reference-refusal")
    right = with_guidance({**catalog_recording(False), "peerPid": 2}, candidate=True,
                          refuse_crash=defect == "candidate-refusal")
    modern = {**catalog_recording(True), "peerPid": 3}
    if defect == "undocumented-edit":
        change(right, -7, lambda msg: msg["result"]["messages"][0]["content"].update(
            text=msg["result"]["messages"][0]["content"]["text"].replace("selected frame", "first frame")))
    if defect == "wrong-description":
        change(right, -5, lambda msg: msg["result"].update(description="A different debugging plan"))
    args = ({"legacy": left}, {"legacy": right, "modern": modern},
            {"legacy": recording(False)}, {"legacy": recording(False), "modern": recording(True)})
    if defect:
        with pytest.raises(ValueError, match="guidance"):
            replay_pagination(*args)
        return
    request, reference, candidate = replay_pagination(*args)
    for side, capture, evidence in (("reference", left, reference), ("candidate", right, candidate)):
        sent = [json.loads(row["text"]) for row in capture["frames"][-10::2]]
        received = [json.loads(row["text"]) for row in capture["frames"][-9::2]]
        assert [row for row in request[side]["legacy"] if row["method"] == "prompts/get"] == sent
        assert evidence["legacy"]["replies"][-5:] == received


def test_guidance_uses_the_prompt_reply_for_its_own_request_and_keeps_other_observations():
    from tests.native_protocol_content_runner import prompt_pagination_observation

    left = with_guidance({**catalog_recording(False), "peerPid": 1}, candidate=False, refuse_crash=True)
    right = with_guidance({**catalog_recording(False), "peerPid": 2}, candidate=True, refuse_crash=True)
    modern = {**catalog_recording(True), "peerPid": 3}
    right["frames"][-5]["text"] = right["frames"][-7]["text"]
    change(right, -5, lambda msg: msg.update(id=10))
    right["observation"] = {"TaskCanceledException": {"requestId": 10, "documentedChanges": ["invented"]}}
    observed = prompt_pagination_observation({"reference": {"legacy": left},
                                              "candidate": {"legacy": right, "modern": modern}},
                                             catalog_guidance=True)
    for side in ("reference", "candidate"):
        assert observed[side]["legacy"]["catalog"]["tools/list"]["requestIds"] == [2, 3]
        assert observed[side]["legacy"]["guidance"]["NullReferenceException"]["requestId"] == 8
        assert "crash refused" in observed[side]["legacy"]["guidance"]["crash"]["error"]
    assert "wrong playbook" in observed["candidate"]["legacy"]["guidance"]["TaskCanceledException"]["error"]
    assert observed["candidate"]["legacy"]["guidance"]["NullReferenceException"]["documentedChanges"] == [
        "investigate-output-tail"]
    assert "guidance" not in observed["candidate"]["modern"]


@pytest.mark.parametrize("truncate", [False, True])
def test_requires_both_crash_corrections_without_losing_the_rest_of_the_body(truncate):
    from tests.native_protocol_content_runner import prompt_pagination_observation

    left = with_guidance({**catalog_recording(False), "peerPid": 1}, candidate=False)
    right = with_guidance({**catalog_recording(False), "peerPid": 2}, candidate=True)
    if truncate:
        def trim(msg):
            block = msg["result"]["messages"][0]["content"]
            block["text"] = block["text"].removesuffix("\nRead the selected frame.\n")

        change(right, -1, trim)
    modern = {**catalog_recording(True), "peerPid": 3}
    observed = prompt_pagination_observation({"reference": {"legacy": left},
                                              "candidate": {"legacy": right, "modern": modern}},
                                             catalog_guidance=True)
    crash = observed["candidate"]["legacy"]["guidance"]["crash"]
    assert crash["requestId"] == 12
    if truncate:
        assert "beyond the documented" in crash["error"]
    else:
        assert crash["documentedChanges"] == ["investigate-crash-launch-first", "investigate-output-tail"]


def test_guidance_keeps_existing_argument_corrections_without_waiving_other_text_changes():
    from tests.native_protocol_content_runner import prompt_pagination_observation

    left = with_guidance({**catalog_recording(False), "peerPid": 1}, candidate=False)
    right = with_guidance({**catalog_recording(False), "peerPid": 2}, candidate=True)
    modern = {**catalog_recording(True), "peerPid": 3}
    for trace, argument in ((left, "ref"), (right, "variables_reference")):
        change(trace, -1, lambda msg: msg["result"]["messages"][0]["content"].update(
            text=msg["result"]["messages"][0]["content"]["text"] + f"Inspect `get_variables({argument}=42)`.\n",
        ))
    records = {"reference": {"legacy": left}, "candidate": {"legacy": right, "modern": modern}}
    report = prompt_pagination_observation(records, catalog_guidance=True)
    assert report["candidate"]["legacy"]["guidance"]["crash"]["documentedChanges"] == [
        "investigate-crash-launch-first", "investigate-output-tail", "get-variables-argument",
    ]
    change(right, -1, lambda msg: msg["result"]["messages"][0]["content"].update(
        text=msg["result"]["messages"][0]["content"]["text"].replace("Inspect", "Change"),
    ))
    report = prompt_pagination_observation(records, catalog_guidance=True)
    assert "beyond the documented" in report["candidate"]["legacy"]["guidance"]["crash"]["error"]


@pytest.mark.parametrize(("mutate", "reason"), [
    (lambda row: row["frames"].pop(), "unanswered"),
    (lambda row: row["afterClose"].update(text="unexpected"), "clean EOF"),
    (lambda row: change(row, -1, lambda msg: msg.update(id=6)), "not correlated"),
    (lambda row: row["frames"][-1].update(text=row["frames"][-1]["text"].rstrip()), "truncated"),
])
def test_catalog_rejects_unrelated_or_incomplete_wire_frames(mutate, reason):
    from tests.native_protocol_negotiation import catalog_guidance_summary

    row = catalog_recording(True)
    mutate(row)
    with pytest.raises(ValueError, match=reason):
        catalog_guidance_summary(row, modern=True, candidate=True)
