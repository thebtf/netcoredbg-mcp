"""Live NCD-043 prompt producers and semantic replay of their original conversations."""

import asyncio
from functools import partial
from pathlib import Path

from . import native_installed_pair as pair
from . import native_protocol_content as content
from . import native_protocol_content_runner as runner
from . import native_protocol_prompt_exception as exception
from . import native_protocol_prompt_examples as examples
from . import native_protocol_qualification as qualification
from .native_protocol_prompt_examples import ordered_exchanges
from .native_replacement_verify import require, target_path

DEBUG = "promptExamples"
EXCEPTION = "promptException"


def member(side, journey):
    return f"raw/prompt-{journey}/{side}.json"


def child_count(platform):
    from . import native_protocol_qualification_desktop as desktop

    return len(runner.SIDES) * len((DEBUG, EXCEPTION)) + desktop.child_count(platform)


def capture(checkout, work, output, candidate, reference, adapter, diagnostics):
    from . import native_protocol_qualification_desktop as desktop

    origin = qualification.qualification_origin(candidate, reference)

    def record(name, original):
        qualification.retain_original(output, name, origin, original)

    capture_console_prompts(checkout, work, candidate.executable, reference.executable, adapter, diagnostics, record)
    desktop.capture(checkout, work, diagnostics, candidate, reference, adapter, record)


def capture_console_prompts(checkout, work, candidate, reference, adapter, diagnostics, record, *,
                            journeys=(DEBUG, EXCEPTION)):
    for journey in journeys:
        prepare = {DEBUG: runner.active_stage.prepare, EXCEPTION: exception.prepare}[journey]
        stage = work / journey
        stage.mkdir()
        for side, entry in (("reference", reference), ("candidate", candidate)):
            workspace = stage / side
            prepared = prepare(checkout, stage / f"{side}-fixture")
            env = pair.environment(workspace, entry, adapter)
            env.update(runner.owned_build_environment(workspace))
            if side == "candidate":
                pair.require_no_python(env)
            original = asyncio.run(runner.capture(
                entry, ["--legacy-compat"] if side == "candidate" else [], Path(prepared["source"]).parent,
                workspace, env, stage / f"{side}.stderr", diagnostics / "raw" / f"{journey}-{side}-failure.json", prepared,
                prompt_examples_only=journey == DEBUG, prompt_exception_only=journey == EXCEPTION,
                released_prompt=side == "reference", prompt_stale_example=journey == EXCEPTION,
            ))
            record(member(side, journey), original)


def binding(wire_member, anchor, **extra):
    return {"member": wire_member, "renderId": anchor["promptRequestId"], "callId": anchor["toolRequestId"],
            "literal": anchor["literal"], "messageIndex": anchor["messageIndex"], "line": anchor["line"], **extra}


def reply_at(wire, request_id):
    return next(row["response"] for row in ordered_exchanges(wire["frames"]) if row["request"]["id"] == request_id)


def operand(reply, request_id, *tail):
    prefix = ["structuredContent"] if "structuredContent" in reply["result"] else ["content", 0, "text"]
    return {"replyId": request_id, "path": [*prefix, *tail]}


def paired_variant(reference, candidate, profile):
    left, right = ({row["request"]["params"]["name"]: row for row in ordered_exchanges(wire["frames"])
                    if row["request"]["method"] == "prompts/get"} for wire in (reference, candidate))
    before, after = left[profile], right[profile]
    left_params, right_params = (dict(row["request"]["params"]["arguments"]) for row in (before, after))
    left_result, right_result = (row["response"]["result"] for row in (before, after))
    old_body, new_body = (result["messages"][0]["content"]["text"] for result in (left_result, right_result))
    if profile == "debug-scenario":
        for params, wire in ((left_params, reference), (right_params, candidate)):
            require(params.pop("file_hint") == wire[EXCEPTION]["prepared"]["source"], "Wrong example fixture path")
        old_body = old_body.replace(before["request"]["params"]["arguments"]["file_hint"], "<owned-fixture>")
        new_body = new_body.replace(after["request"]["params"]["arguments"]["file_hint"], "<owned-fixture>")
    require(left_params == right_params and new_body.startswith(content.NOTICE)
            and left_result.get("description") == right_result.get("description")
            and left_result["messages"][0]["role"] == right_result["messages"][0]["role"] == "user"
            and content.explained_body_changes(old_body, new_body[len(content.NOTICE):], prompt_name=profile,
                                               message_index=0) is not None,
            f"The installed runtime variants differ for {profile}")
    return after


def replay_console_prompt(reference, candidate, *, journey, profile):
    observations = {}
    for side, original in (("reference", reference), ("candidate", candidate)):
        runner.verify_frames(original, side)
        prepared = original[journey]["prepared"]
        if journey == DEBUG:
            verdict = examples.verify(original, prepared)
        else:
            verdict = exception.verify(original, prepared, target_path(original[journey]["workspace"]), released=side == "reference",
                                       stale_example=True)
        observations[side] = asyncio.run(verdict)
    left, right = (observations[side] for side in runner.SIDES)
    wire_member = member("candidate", journey)
    extra = {}
    if profile == "debug":
        anchors = list(right["examples"].values())
    elif profile == "debug-mistakes":
        stale = right["staleExample"]
        scope = reply_at(candidate, stale["scopesRequestId"])
        _, scope_body = qualification.prompt_tool_payload(scope["result"])
        scope_index, = [index for index, row in enumerate(scope_body["data"]) if row["name"] == "Locals"]
        source = operand(scope, stale["scopesRequestId"], "data", scope_index, "variablesReference")
        require(stale["refusal"] is not None, "The retired reference was accepted")
        anchors = [{**stale, **stale[label]} for label in ("current", "stale")]
        extra["promptUses"] = [binding(wire_member, anchor, column=anchor["column"],
                                       operandSources={"variables_reference": source},
                                       **({"refusal": stale["refusal"]} if label == "stale" else {}))
                               for label, anchor in zip(("current", "stale"), anchors, strict=True)]
    elif profile == "debug-exception":
        anchors = [*right["examples"].values(), *right["recovery"]["examples"].values()]
        ids = {label: row["toolRequestId"] for label, row in right["examples"].items()}
        sources = {ids["scopes"]: {"frame_id": operand(reply_at(candidate, ids["stack"]), ids["stack"], "data", "frames", 0, "id")},
                   ids["variables"]: {"variables_reference": operand(reply_at(candidate, ids["scopes"]), ids["scopes"],
                                                                     "data", 0, "variablesReference")}}
        extra["promptUses"] = [binding(wire_member, row, **({"operandSources": sources[row["toolRequestId"]]}
                                                        if row["toolRequestId"] in sources else {})) for row in anchors]
    else:
        extra["pairedRuntimeRenders"] = [paired_variant(reference, candidate, profile)]
        anchors = [row for row in right["consolePlans"][profile].values()
                   if row["literal"] in ("get_exception_context()", "continue_execution()", "stop_debug()")]
    require(bool(anchors), f"No actually exercised prompt examples for {profile}")
    uses = extra.pop("promptUses", None) or [binding(wire_member, anchor) for anchor in anchors]
    return {"prompt": profile, "calls": [anchor["toolRequestId"] for anchor in anchors]}, left, {
        **right, **extra, "promptUses": uses,
    }


def replay_escape_hatch(reference, candidate):
    checks = []
    for side, original in (("reference", reference), ("candidate", candidate)):
        runner.verify_frames(original, side)
        catalog = content.catalog_of(original["capture"])
        render, = [row for row in ordered_exchanges(original["frames"])
                   if row["request"].get("params") == {"name": "dap-escape-hatch"}]
        text = render["response"]["result"]["messages"][0]["content"]["text"]
        require("send_request(command, args)" in text and "send_request" not in catalog["tools"],
                "The DAP client helper was mistaken for a public MCP tool")
        checks.append({"requestId": render["request"]["id"], "publicTool": False})
    return {"method": "prompts/get", "name": "dap-escape-hatch"}, *checks


def console_prompt_observers():
    _, profiles = qualification.profile_catalog()
    result: dict = {"prompt:dap-escape-hatch": (("raw/reference.json", "raw/candidate.json"), replay_escape_hatch)}
    for key, (name, _) in profiles.items():
        if name not in ("debug", "debug-mistakes", "debug-exception", "debug-scenario", "investigate"):
            continue
        journey = DEBUG if name == "debug" else EXCEPTION
        result[key] = (tuple(member(side, journey) for side in runner.SIDES),
                       partial(replay_console_prompt, journey=journey, profile=name))
    return result


def observers(platform):
    from . import native_protocol_qualification_desktop as desktop

    return {**console_prompt_observers(), **desktop.observers(platform)}
