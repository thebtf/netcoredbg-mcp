"""Exercise the rendered selector sequence on the original held-modifier receiver."""

import asyncio

from .native_physical_click_consumer import DesktopWitness
from .native_provider_evidence import original_tool_pairs, require_single_lifetime
from .native_window_discovery_consumer import Call, DecoyOracle, Recorder, call, read_observation, require, wait_for_phase, witness_log

PREDECESSOR = "9b69f270740b885ad29dcff277bdad7ef42b62bd"
ROWS = ("Row_3", "Row_5", "Row_7")
HOLD, GET, CLICK, RELEASE = "ui_hold_modifiers", "ui_get_held_modifiers", "ui_click", "ui_release_modifiers"
PROFILE = {"NATIVE_DISCOVERY_HELD_MODIFIERS": "1"}
STAGES = (
    (HOLD, {"modifiers": ["ctrl"]}, (), None, 'ui_hold_modifiers(modifiers=["ctrl"])'),
    (GET, {}, (), None, None),
    *((CLICK, {"automation_id": row}, tuple(range(index + 1)), index, f'ui_click(automation_id="{row}")')
      for index, row in enumerate(ROWS)),
    (GET, {}, (0, 1, 2), None, None),
    (RELEASE, {"modifiers": "all"}, (0, 1, 2), None, 'ui_release_modifiers(modifiers="all")'),
    (GET, {}, (0, 1, 2), None, None),
)


def predecessor():
    try:
        from . import native_held_modifier_consumer
    except ImportError as error:
        raise ValueError(f"Integrate the reviewed #542 fixture and observer derived from {PREDECESSOR}") from error
    return native_held_modifier_consumer


def predecessor_sample(sample):
    fixture = sample["fixture"]
    selection = fixture["heldSelection"]
    require(tuple(row["id"] for row in selection["rows"]) == ROWS, "Missing literal row selectors")
    return {**sample, "fixture": {**fixture, "heldSelection": {**selection, "rows": [
        {**row, "id": f"HeldModifierRow{index}"} for index, row in enumerate(selection["rows"])
    ]}}}


def check_stage(spec, reply, before, after, identity, sequence, *, clear=False):
    held = predecessor()
    tool, arguments, selected, index, _literal = spec
    logical = held.Stage("get-clear" if clear else str(sequence), held.CLICK if index is not None else tool, selected, index)
    if index is None:
        held.check_reply(logical, reply, predecessor_sample(before))
    else:
        require(reply.name == CLICK and reply.arguments == arguments and not reply.error
                and reply.body.get("clicked") is True and reply.body.get("automationId") == ROWS[index]
                and reply.body.get("method") == "MouseClick", "Literal selector did not produce a physical row click")
    held.check_step(logical, predecessor_sample(before), predecessor_sample(after), identity, sequence)


async def journey(wire, fixture, directory, decoy_directory, framework, side):
    from .native_protocol_qualification_desktop import locate

    held = predecessor()
    render = await wire.call("prompts/get", {"name": "debug-gui"})
    for *_stage, literal in STAGES:
        if literal:
            locate(render, literal, after_heading="### Ctrl+click multi-select workflow")
    oracle, decoy = held.SelectionOracle(directory), DecoyOracle(decoy_directory)
    with DesktopWitness() as desktop:
        require(not held.pressed(desktop), "A foreign button or key was already down")
        launched = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent), "env": {
            **PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(directory),
        }, "pre_build": False, "stop_at_entry": False, "stealth_mode": False})
        require(not launched.error and launched.body.get("success") is True, "Could not start the modifier fixture")
        bound = await wait_for_phase(oracle, "main", required=("main",), next_request=wire.next_id)
        owner = await call(wire, "get_debug_state")
        require(not owner.error and owner.body.get("debuggeePid") == bound["pid"], "Wrong modifier owner")
        held.check_setup(await call(wire, "ui_find_element", held.LIST))
        hwnd = int(bound["windows"]["main"]["hwnd"])

        async def sample(label):
            sequence = oracle.send(held.SAMPLE)
            async with asyncio.timeout(8):
                while True:
                    raw = read_observation(directory)
                    if isinstance(raw, dict) and raw.get("seq") == sequence:
                        break
                    await asyncio.sleep(.025)
            rows = []
            for row in raw["heldSelection"]["rows"]:
                point = row["point"]
                client, dpi = desktop.local(hwnd, point)
                rows.append({"hit": list(desktop.hit(point)), "client": list(client), "dpi": dpi})
            record = {"fixture": raw, "desktop": {"foreground": desktop.foreground(), "owner": desktop.owner(hwnd),
                                                  "pressed": held.pressed(desktop), "rows": rows}}
            witness_log(directory, label, record, next_request=wire.next_id)
            return record

        async def foreign(label):
            _, row = await decoy.bracket()
            require(row["pid"] != bound["pid"] and desktop.owner(int(row["handle"])) == row["pid"], "Wrong modifier decoy")
            witness_log(decoy_directory, label, row, next_request=wire.next_id)
            return row

        decoy_before = await foreign("before")
        before = await sample("before")
        identity = held.receiver_id(before["fixture"])
        held.check_sample(predecessor_sample(before), identity, 1, (), False)
        for index, spec in enumerate(STAGES):
            tool, arguments, _, row, _ = spec
            require(desktop.foreground() == hwnd and desktop.owner(hwnd) == bound["pid"]
                    and held.pressed(desktop) == before["desktop"]["pressed"], "Modifier dispatch lost its owner or key state")
            if row is not None:
                point = before["fixture"]["heldSelection"]["rows"][row]["point"]
                require(desktop.hit(point) == (hwnd, bound["pid"]), "Literal row no longer receives the click")
            reply = await call(wire, tool, arguments)
            after = await sample(str(index))
            check_stage(spec, reply, before, after, identity, index + 2, clear=index == len(STAGES) - 1)
            before = after
        held.check_decoy(decoy_before, await foreign("after"), before["fixture"])
    return Recorder(framework, side)


def replay(frames, fixture, decoy, processes):
    from .native_window_read_pair import drained

    held = predecessor()
    pairs = original_tool_pairs(frames)
    calls = [Call(**row["request"]["params"], request=row["request"], response=row["response"])
             for row in pairs.values()]
    require([row.name for row in calls] == ["start_debug", "get_debug_state", "ui_find_element",
                                          *(spec[0] for spec in STAGES), "stop_debug"], "Wrong modifier action order")
    start, owner, lookup, *actions, stop = calls
    require(start.arguments.get("stealth_mode") is False and start.arguments["env"].items() >= PROFILE.items(),
            "Wrong modifier receiver launch")
    held.check_setup(lookup)
    main, first, *samples = fixture
    require(main["label"] == "main" and main["nextRequest"] == owner.request["id"]
            and first["label"] == "before" and first["nextRequest"] == actions[0].request["id"]
            and [row["label"] for row in decoy] == ["before", "after"]
            and [row["nextRequest"] for row in decoy] == [actions[0].request["id"], stop.request["id"]],
            "Modifier samples did not bracket the original dispatch")
    before = first["observation"]
    identity = held.receiver_id(before["fixture"])
    require(held.receiver_id(main["observation"]) == identity and not owner.error
            and owner.body.get("debuggeePid") == identity[0], "Wrong modifier receiver incarnation")
    held.check_sample(predecessor_sample(before), identity, 1, (), False)
    origins = {}
    for index, (spec, reply, sample, following) in enumerate(zip(STAGES, actions, samples, (*actions[1:], stop), strict=True)):
        require(sample["label"] == str(index) and sample["nextRequest"] == following.request["id"] == reply.request["id"] + 1,
                "Modifier sample did not follow its original request")
        after = sample["observation"]
        check_stage(spec, reply, before, after, identity, index + 2, clear=index == len(STAGES) - 1)
        before = after
        origins[index] = {"firstRequest": reply.request["id"], "nextStageRequest": sample["nextRequest"]}
    require_single_lifetime(pairs, origins)
    held.check_decoy(*(row["observation"] for row in decoy), first["observation"]["fixture"])
    require(drained(processes) and processes["decoy"]["pid"] == decoy[0]["observation"]["pid"],
            "The modifier receiver and decoy did not drain")
    return {"pid": identity[0], "processStartTicks": identity[1], "hwnd": identity[2],
            "selected": before["fixture"]["heldSelection"]["selected"], "requests": origins}
