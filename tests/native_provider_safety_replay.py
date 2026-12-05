from . import native_pattern_actions_consumer as patterns
from .native_provider_evidence import exact_json, released_provider_call, require_serial_provider_calls
from .native_provider_reads_consumer import require_envelope
from .native_window_discovery_consumer import require, state

PREFIX = "candidate-safety/"
DUPLICATE_ACTIONS = (
    ("ui_toggle", {"automation_id": patterns.TOGGLE}),
    ("ui_expand", {"automation_id": patterns.BRANCH}),
    ("ui_collapse", {"automation_id": patterns.BRANCH}),
    ("ui_set_value", {"automation_id": patterns.RANGE, "value": 3}),
    ("ui_select_items", {"automation_id": patterns.LIST, "indices": [0]}),
)


def calls_for(saved, keys, requests, origins, wire, originals, *, whole_stage=False):
    require(all(key in saved and key in origins for key in keys), "missing original provider safety stage")
    calls = [call for key in keys for call in saved[key]["calls"]]
    raw = [call["request"] for call in calls]
    ids = [msg["id"] for msg in raw]
    require(exact_json([msg["params"] for msg in raw], [{"name": tool, "arguments": args} for tool, args in requests])
            and ids == list(range(ids[0], ids[0] + len(raw))), "unexpected provider safety request or repetition")
    if whole_stage:
        require(all(origins[key]["firstRequest"] == ids[0] and origins[key]["nextStageRequest"] == ids[-1] + 1 for key in keys),
                "provider safety requests do not fill their exact stage")
    require_serial_provider_calls(wire, originals, ids, "provider safety calls were not serially acknowledged")
    replies = [released_provider_call(pair) for pair in calls]
    for reply in replies:
        require_envelope(reply, "running", error=reply.error)
        if reply.error is not None:
            require("data" not in reply.envelope, "provider safety refusal included action data")
    return ids[0], replies


class Receivers:
    def __init__(self, journal):
        self.samples, self.owner = journal
        self.last_sequence = None

    def sample(self, next_request, label="pattern-sample", *, last=False, hidden=False):
        matching = [mark["observation"] for mark in self.samples
                    if mark["label"] == label and mark["nextRequest"] == next_request]
        require(bool(matching), f"missing provider safety receiver sample: {label}/{next_request}")
        raw = matching[-1 if last else 0]
        fields = ("patternControls", "otherPatternControls", "namedButton", "patternSibling")
        for index, sample in enumerate(matching):
            observed = sample
            if hidden:
                windows = sample["windows"]
                require(len(windows) == 1 and windows[0]["role"] == "main" and windows[0]["visible"] is False,
                        "the original provider window was not hidden")
                observed = {**sample, "windows": [{**windows[0], "visible": True}]}
            actual = state(observed, required=("main",))
            require(all(actual[key] == self.owner[key] for key in ("pid", "started", "windows", "input")) and not sample["rejections"],
                    "provider safety sample changed its owned receiver, input, or acknowledged command")
            require(all(exact_json(sample.get(key), raw.get(key)) for key in fields) and
                    (index == 0 or matching[index - 1]["seq"] + 1 == sample["seq"]),
                    "provider safety receiver changed between samples without an MCP request")
        seq = raw["seq"]
        require(self.last_sequence is None or seq == self.last_sequence + 1, "provider safety samples were reused or not consecutive")
        self.last_sequence = seq
        return raw


def replay_duplicate_actions(saved, origins, journal, wire, originals):
    keys = [PREFIX + "tool:" + tool for tool, _ in DUPLICATE_ACTIONS]
    plans = [("PatternGroup", "patternControls", "otherPatternControls"),
             ("SecondPatternGroup", "otherPatternControls", "patternControls")]
    requests = [("ui_toggle", {"automation_id": patterns.TOGGLE, "root_id": root}) for root, *_ in plans]
    start, replies = calls_for(saved, keys, [*requests, *DUPLICATE_ACTIONS], origins, wire, originals, whole_stage=True)
    witness = Receivers(journal)
    before = witness.sample(start, last=True)
    current = witness.sample(start, "add-pattern-duplicate")
    patterns.require_late_duplicate(before, current)
    for ident, ((_, own, other), reply) in enumerate(zip(plans, replies[:2], strict=True), start + 1):
        after = witness.sample(ident)
        require(not reply.error and after[other] == current[other], "scoped duplicate setup changed the sibling")
        patterns.require_effect(current[own], after[own], "ui_toggle")
        patterns.toggle_result(reply.body, after[own])
        current = after
    for ident, (key, (tool, args), reply) in enumerate(zip(keys, DUPLICATE_ACTIONS, replies[2:], strict=True), start + 2):
        if tool == "ui_collapse":
            armed = witness.sample(ident, "expand-duplicate-branches")
            for name in ("patternControls", "otherPatternControls"):
                patterns.require_effect(current[name], armed[name], "ui_expand")
            current = armed
        patterns.require_observable_duplicate_attempt(current, tool, args)
        after = witness.sample(ident + 1)
        patterns.require_duplicate_refusal(current, after, reply.error)
        require(exact_json(saved[key]["facts"], {"refusal": reply.error, "first": after["patternControls"],
                                                "second": after["otherPatternControls"]}),
                f"{tool} duplicate safety facts differ from the original receiver")
        current = after
    return keys


def replay_primary_idless(saved, origins, journal, wire, originals):
    key = PREFIX + "idless-invoke"
    selector = patterns.FALLBACK_IDLESS_SELECTOR
    find, invoke = ("ui_find_element", selector), ("ui_invoke", selector)
    refusals = [{**selector, "automation_id": "missing-id"}, {**selector, "name": "Ambiguous named receiver"},
                {**selector, "root_id": "Discovery Main"}]
    requests = [find, ("ui_switch_window", {"name": "Discovery Main"}), invoke,
                *(("ui_invoke", args) for args in refusals), find, invoke, find, invoke]
    first, replies = calls_for(saved, [key], requests, origins, wire, originals, whole_stage=True)
    fixture = Receivers(journal)
    prior = fixture.sample(first)
    base = patterns.named_receiver(prior)
    require(not base["replaced"] and all(base[k] == 0 for k in ("activations", "replacementActivations", "duplicateActivations",
                                                              "pointerDown", "keyDown")),
            "primary named receiver was not unused before the first action")

    def expect(next_request, button, action="pattern-sample"):
        raw = fixture.sample(next_request, action)
        require(exact_json(patterns.named_receiver(raw), button) and raw["patternControls"] == prior["patternControls"],
                "primary named receiver or input changed outside its exact action")

    for index in (0, 6, 8):
        reply = replies[index]
        require(not reply.error and reply.body.get("found") is True and reply.body.get("automationId") == ""
                and reply.body.get("name") == patterns.IDLESS_NAME and reply.body.get("controlType") == "Button"
                and "Invoke" in (reply.body.get("patterns") or ()), "missing actual primary ID-less find")
    require(not replies[1].error and replies[1].body.get("switched") is True and
            replies[1].body.get("automationId") == fixture.owner["windows"]["main"]["automationId"],
            "primary named action did not clear its find by reselecting the original window")
    expect(first + 2, base)
    original = {**base, "activations": 1}
    replacement = {**original, "replaced": True}
    final = {**replacement, "replacementActivations": 1}
    for index in (2, 9):
        reply = replies[index]
        require(not reply.error and reply.body.get("invoked") is True and reply.body.get("method") == "InvokePattern"
                and reply.body.get("automationId") == "" and reply.body.get("name") == patterns.IDLESS_NAME
                and reply.body.get("controlType") == "Button", "missing actual primary named InvokePattern response")
    for offset in (3, 4, 5, 6, 7):
        if offset < 6:
            require(bool(replies[offset].error), "invalid or ambiguous named invocation was accepted")
        expect(first + offset, original)
    expect(first + 7, replacement, "replace-pattern-button")
    stale = replies[7].error
    require(stale == "The invocation target changed since the previous find.", "primary named stale target was not refused")
    expect(first + 8, replacement)
    expect(first + 9, replacement)
    expect(first + 10, final)
    require(exact_json(saved[key]["facts"], {"receiver": final, "method": "InvokePattern", "stale": stale}),
            "primary named safety facts differ from the original receiver")
    return key


def replay_stale_pin(saved, origins, journal, wire, originals, *, fallback):
    key = PREFIX + "stale-pin"
    marker = {"automation_id": "PatternInvoke"}
    first, replies = calls_for(saved, [key], [(tool, marker) for tool in (
        "ui_find_element", "ui_invoke", "ui_invoke", "ui_find_element", "ui_invoke")], origins, wire, originals)
    for index in (0, 3):
        require(not replies[index].error and replies[index].body.get("automationId") == "PatternInvoke",
                "stale-pin original or replacement find failed")
    for index in (1, 4):
        require(not replies[index].error, "stale-pin positive invoke was refused")
        patterns.require_invoke_reply(replies[index].body, fallback)
    stale = replies[2].error
    require(stale == (patterns.FALLBACK_IDLESS_STALE_ERROR if fallback else "The invocation target changed since the previous find."),
            "the stale pin did not report the original target change")
    witness = Receivers(journal)
    before, found, invoked = [witness.sample(first + offset)["patternControls"] for offset in range(3)]
    replaced = witness.sample(first + 2, "replace-pattern-button")["patternControls"]
    refused, rediscovered, final = [witness.sample(first + offset)["patternControls"] for offset in range(3, 6)]
    require(before == found and invoked == replaced == refused == rediscovered,
            "stale pin, find or fixture replacement changed the receiver")
    patterns.require_effect(found, invoked, "ui_invoke")
    require(final == {**replaced, "replacementInvokeCount": replaced["replacementInvokeCount"] + 1},
            "fresh pin did not reach the replacement exactly once")
    expected = {"originalBefore": found, "afterOriginal": replaced, "staleRefusal": stale,
                "afterStale": refused, "afterFreshFind": rediscovered, "afterFreshInvoke": final}
    require(exact_json(saved[key]["facts"], expected), "stale pin safety facts differ from the original receiver")
    return key


def replay_hidden_root(saved, origins, journal, wire, originals):
    key = PREFIX + "hidden-root"
    first, replies = calls_for(saved, [key], [("ui_expand", {"automation_id": patterns.BRANCH})], origins, wire, originals,
                               whole_stage=True)
    witness = Receivers(journal)
    shown = witness.sample(first)
    hidden = witness.sample(first, "hide-pattern-root", hidden=True)
    after = witness.sample(first + 1, hidden=True)
    sibling = hidden.get("patternSibling", {})
    handle = sibling.get("handle")
    require(sibling.get("visible") is True and isinstance(handle, str) and handle.isdigit() and int(handle) > 0
            and handle != witness.owner["windows"]["main"]["hwnd"] and "controls" in sibling
            and set(sibling["controls"]) == set(shown["patternControls"]) and sibling == after.get("patternSibling"),
            "hidden-root test lacks a distinct unchanged visible sibling")
    require(shown["patternControls"] == hidden["patternControls"] == after["patternControls"]
            and shown["patternControls"]["expanded"] is False and sibling["controls"]["expanded"] is False,
            "hidden-root refusal changed one of the closed receivers")
    expected = {"refusal": patterns.FALLBACK_IDLESS_STALE_ERROR, "original": after["patternControls"],
                "sibling": sibling["controls"]}
    require(replies[0].error == expected["refusal"] and exact_json(saved[key]["facts"], expected),
            "hidden-root safety facts differ from the original refusal and receiver")
    return key


def replay_additional_safety(saved, origins, journal, wire, originals, *, framework, profile):
    def run(replay, **kwargs):
        return replay(saved, origins, journal, wire, originals, **kwargs)

    result = []
    if framework == "wpf" and profile == "primary":
        result.extend(run(replay_duplicate_actions))
        result.append(run(replay_primary_idless))
    if framework != "wpf":
        result.append(run(replay_stale_pin, fallback=profile == "fallback"))
    if framework == "winforms" and profile == "primary":
        result.append(run(replay_hidden_root))
    return result
