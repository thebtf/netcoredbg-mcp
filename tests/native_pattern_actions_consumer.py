"""Read the WPF receiver's actual pattern state on the existing installed client session."""

import asyncio

from .native_window_discovery_consumer import (
    Oracle,
    call,
    read_observation,
    require,
    require_fresh_pair,
    state,
    witness_log,
)

TOOLS = ("ui_toggle", "ui_expand", "ui_collapse")
TOGGLE = "PatternToggle"
BRANCH = "PatternBranch"
FIELDS = {
    "checked",
    "expanded",
    "checkedCount",
    "uncheckedCount",
    "expandedCount",
    "collapsedCount",
}
UNSUPPORTED = "FlaUI bridge required for ExpandCollapsePattern"
NO_XPATH = (
    "XPath search requires FlaUI backend. "
    "Use automationId/name/controlType for toggle on pywinauto."
)


class PatternOracle(Oracle):
    commands = ("pattern-sample",)

    async def sample(self, bound, next_request):
        seq = self.send("pattern-sample")
        async with asyncio.timeout(15):
            while True:
                raw = read_observation(self.directory)
                if raw and raw.get("seq") == seq:
                    require(
                        not any(r["seq"] == seq for r in raw["rejections"]),
                        "pattern sample refused",
                    )
                    own = state(raw, required=("main",))
                    require(
                        own["pid"] == bound["pid"]
                        and own["started"] == bound["started"]
                        and own["windows"]["main"]["hwnd"] == bound["windows"]["main"]["hwnd"],
                        "pattern sample belongs to another window or lifetime",
                    )
                    values = raw.get("patternControls")
                    require(
                        isinstance(values, dict)
                        and set(values) == FIELDS
                        and all(
                            type(v) is (int if k.endswith("Count") else bool)
                            for k, v in values.items()
                        ),
                        "fixture did not publish its real values and transition counts",
                    )
                    witness_log(self.directory, "pattern-sample", raw, next_request=next_request)
                    return values
                await asyncio.sleep(0.08)


def require_effect(before, after, tool, *, refused=False):
    expected = before.copy()
    if not refused:
        if tool == "ui_toggle":
            expected["checked"] = not before["checked"]
            expected["checkedCount" if expected["checked"] else "uncheckedCount"] += 1
        elif tool in ("ui_expand", "ui_collapse"):
            expand = tool == "ui_expand"
            if before["expanded"] != expand:
                expected["expanded"] = expand
                expected["expandedCount" if expand else "collapsedCount"] += 1
        else:
            raise ValueError(f"unknown pattern {tool}")
    require(after == expected, f"{tool} receiver: expected {expected}, observed {after}")


async def observe(wire, recorder, directory, bound, decoy, *, fallback, check_envelope):
    oracle = PatternOracle(directory)
    oracle.sequence = read_observation(directory)["seq"]
    previous = await oracle.sample(bound, wire.next_id)
    require(not any(previous.values()), f"pattern controls did not start untouched: {previous}")
    decoy_before = await decoy.bracket()
    witness_log(decoy.directory, "before-patterns", decoy_before[1], next_request=wire.next_id)
    actions = [
        (
            "ui_toggle",
            {
                "automation_id": TOGGLE,
                "name": "Pattern option",
                "control_type": "CheckBox",
                "root_id": "PatternGroup",
            },
            None,
        ),
        (
            "ui_toggle",
            {"xpath": "//*[@AutomationId='PatternToggle']"},
            NO_XPATH if fallback else None,
        ),
    ]
    if fallback:
        actions.append(("ui_toggle", {"automation_id": TOGGLE}, None))
    for tool in ("ui_expand", "ui_expand", "ui_collapse", "ui_collapse"):
        actions.append((tool, {"automation_id": BRANCH}, UNSUPPORTED if fallback else None))

    absent = "AbsentPatternBranch"
    actions.append(
        (
            "ui_expand",
            {"automation_id": absent},
            UNSUPPORTED
            if fallback
            else f"FlaUI bridge error: Internal error: Element not found: {absent}",
        )
    )
    calls = {tool: [] for tool in TOOLS}
    facts = {tool: [] for tool in TOOLS}
    for tool, args, refusal in actions:
        answer = await call(wire, tool, args)
        current = await oracle.sample(bound, wire.next_id)
        check_envelope(answer, "running", error=refusal)
        require_effect(previous, current, tool, refused=refusal is not None)
        if refusal:
            require(
                answer.error == refusal,
                f"{tool} did not return its documented refusal: {answer.envelope}",
            )
            data = {"error": answer.error}
        else:
            require(answer.error is None, f"{tool} refused a supported action: {answer.error}")
            body = answer.body
            if tool == "ui_toggle":
                data = {
                    k: body.get(k)
                    for k in ("toggled", "newState", "automationId", "name", "controlType")
                }
                require(
                    data["toggled"] is True
                    and data["newState"] == ("On" if current["checked"] else "Off")
                    and data["automationId"] == TOGGLE
                    and data["name"] == "Pattern option"
                    and data["controlType"] == "CheckBox",
                    f"toggle reply differs from its receiver: {data}",
                )
            else:
                result_key = "expanded" if tool == "ui_expand" else "collapsed"
                data = body
                require(
                    body.get(result_key) is True
                    and body.get("automation_id") == BRANCH
                    and body.get("was_already") is (current == previous),
                    f"{tool} reply differs from its receiver: {body}",
                )
        calls[tool].append(answer)
        facts[tool].append({"reply": data, "before": previous, "after": current})
        previous = current
    decoy_after = require_fresh_pair(decoy_before, await decoy.bracket(), bound)
    witness_log(decoy.directory, "after-patterns", decoy_after, next_request=wire.next_id)
    for tool in TOOLS:
        recorder.record(
            "tool:" + tool,
            f"{tool}: compared the public reply with independent WPF state",
            {"observations": facts[tool]},
            calls[tool],
        )
