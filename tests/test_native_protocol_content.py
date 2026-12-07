"""Pure comparisons of the installed prompt/resource content slice.

No process, no client and no product import: :class:`ScriptedWire` answers the
prompt and resource requests the module makes, in the same exchange shape the
installed peers produce, so every comparison runs on genuine input shapes with the
wire binding intact.
"""

from __future__ import annotations

import copy
import json

import pytest

from .installed_python_reference import REFERENCE
from .native_protocol_content import (
    NEGATIVE_PROMPTS,
    NOTICE,
    capture,
    catalog_view,
    compare,
    compare_references,
    compare_resources,
    deduplicated,
    explained_body_changes,
    observe_prompt_branch,
    prompt_variants,
    references,
    rendered,
    report_summary,
    strip_notice,
    text_digest,
    verify_capture,
)

GUIDE = (
    "Call `get_scopes()` then `get_variables(variables_reference=...)`.\n"
    "Subscribe to debug://state before the first breakpoint.\n"
)

STOPPED = (
    "Read `get_exception_info()` and `get_call_stack()`.\n"
    'For an unwrapped command use `send_request("cancel", {})`.\n'
)

STATE = '{\n  "state": "idle",\n  "stop_reason": null\n}\n'
OUTPUT = "debuggee: hello\n"


def server_catalog(tools=None):
    """A released-shaped installed catalog: two prompts, two resources, no templates."""
    return {
        "prompts": {
            "debug": {
                "name": "debug",
                "description": "Complete guide to debugging .NET apps.",
                "arguments": [],
            },
            "investigate": {
                "name": "investigate",
                "description": "Targeted investigation for a specific symptom.",
                "arguments": [
                    {"name": "symptom", "required": True},
                    {"name": "app_type", "required": False},
                ],
            },
        },
        "resources": {
            "debug://output": {
                "uri": "debug://output",
                "name": "debug_output_resource",
                "mimeType": "text/plain",
            },
            "debug://state": {
                "uri": "debug://state",
                "name": "debug_state_resource",
                "mimeType": "application/json",
            },
        },
        "resourceTemplates": {},
        "tools": tools
        if tools is not None
        else {
            "get_scopes": {"inputSchema": {"properties": {"frame_id": {}}, "required": []}},
            "get_variables": {
                "inputSchema": {"properties": {"variables_reference": {}}, "required": []}
            },
            "get_exception_info": {"inputSchema": {"properties": {}, "required": []}},
            "get_call_stack": {"inputSchema": {"properties": {}, "required": []}},
        },
    }


def answer_prompt(catalog, name, arguments, prefix=""):
    """Render one prompt the way an installed server does: refusals included."""
    if name not in catalog["prompts"]:
        return {"error": {"code": 0, "message": f"Unknown prompt: {name}"}}
    declared = {item["name"]: item["required"] for item in catalog["prompts"][name]["arguments"]}
    arguments = arguments or {}
    for value in arguments.values():
        if not isinstance(value, str):
            return {"error": {"code": -32602, "message": "Invalid request parameters", "data": ""}}
    missing = [key for key, required in declared.items() if required and key not in arguments]
    if missing:
        return {"error": {"code": 0, "message": f"Missing required arguments: {set(missing)}"}}
    description = catalog["prompts"][name]["description"]
    if name == "debug":
        messages = [{"role": "user", "content": {"type": "text", "text": prefix + GUIDE}}]
    else:
        body = (
            f"# Investigation Plan: {arguments['symptom']}\n\n"
            f"App type: {arguments.get('app_type', 'gui')}\n\n"
        )
        messages = [
            {"role": "user", "content": {"type": "text", "text": prefix + "Stopped."}},
            {"role": "assistant", "content": {"type": "text", "text": "I will look."}},
            {"role": "user", "content": {"type": "text", "text": body + STOPPED}},
        ]
    return {"result": {"description": description, "messages": messages}}


class ScriptedWire:
    """Answer like an installed peer and keep every raw exchange.

    ``mutate`` edits a reply body before it is framed, so a doctored reply is still
    a genuinely observed exchange rather than an edit made behind the wire's back.
    """

    def __init__(self, catalog, prefix="", values=None, templates=None, mutate=None):
        self.catalog = catalog
        self.prefix = prefix
        self.values = (
            values
            if values is not None
            else {"debug://state": STATE, "debug://output": OUTPUT}
        )
        self.templates = templates if templates is not None else []
        self.mutate = mutate
        self.exchanges = []
        self.next_id = 1

    async def call(self, method, params):
        request = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        self.next_id += 1
        self.exchanges.append({"request": request})
        body = self.answer(method, params)
        if self.mutate is not None:
            body = self.mutate(method, params, body)
        self.exchanges[-1]["response"] = {"jsonrpc": "2.0", "id": request["id"], **body}
        return self.exchanges[-1]

    def answer(self, method, params):
        if method == "prompts/list":
            return {"result": {"prompts": list(self.catalog["prompts"].values())}}
        if method == "resources/list":
            return {"result": {"resources": list(self.catalog["resources"].values())}}
        if method == "resources/templates/list":
            return {"result": {"resourceTemplates": list(self.templates)}}
        if method == "tools/list":
            return {
                "result": {
                    "tools": [
                        dict(entry, name=name) for name, entry in self.catalog["tools"].items()
                    ]
                }
            }
        if method == "prompts/get":
            return answer_prompt(
                self.catalog, params["name"], params.get("arguments"), self.prefix
            )
        if method == "resources/read":
            uri = params["uri"]
            if uri not in self.catalog["resources"]:
                return {"error": {"code": -32602, "message": f"Unknown resource: {uri}"}}
            return {
                "result": {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": self.catalog["resources"][uri]["mimeType"],
                            "text": self.values[uri],
                        }
                    ]
                }
            }
        raise AssertionError(f"unexpected method {method}")


def capture_now(catalog=None, **options):
    """Capture over the scripted peer and bind it, without any event loop in the test."""
    import asyncio

    wire = ScriptedWire(catalog or server_catalog(), **options)
    record = asyncio.run(capture(wire, copy.deepcopy(wire.catalog)))
    verify_capture(record, wire.exchanges)
    return record, wire


def thin_tools(*removed):
    tools = dict(server_catalog()["tools"])
    for name in removed:
        tools.pop(name, None)
    return server_catalog(tools=tools)


def test_a_reply_cannot_be_reattached_to_another_prompt_by_stored_fields():
    """The reply is bound to the request id; a stored name cannot move it."""
    reference, wire = capture_now()
    moved = copy.deepcopy(reference)
    moved["prompts"][0]["response"] = copy.deepcopy(reference["prompts"][1]["response"])
    moved["prompts"][1]["response"] = copy.deepcopy(reference["prompts"][0]["response"])
    with pytest.raises(ValueError, match="reply is not the raw wire reply"):
        verify_capture(moved, wire.exchanges)


def test_a_dropped_resource_read_is_refused_at_binding():
    reference, wire = capture_now()
    dropped = copy.deepcopy(reference)
    dropped["resources"].pop()
    with pytest.raises(ValueError, match="exactly the resources its own listing advertises"):
        verify_capture(dropped, wire.exchanges)


def test_relabeling_after_binding_is_refused():
    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE)
    candidate["prompts"][0]["label"] = "another-obligation"
    with pytest.raises(ValueError, match="changed after it was bound"):
        compare(reference, candidate)


def test_editing_a_listed_catalog_after_binding_is_refused():
    """Reference resolution reads the listed catalog, so binding must cover it."""
    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE)
    tools = candidate["lists"]["tools"]["exchanges"][0]["response"]["result"]["tools"]
    tools.pop()
    with pytest.raises(ValueError, match="changed after it was bound"):
        compare(reference, candidate)


def test_editing_the_stored_catalog_after_binding_is_refused():
    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE)
    candidate["catalog"]["tools"]["invented"] = {"properties": [], "required": []}
    with pytest.raises(ValueError, match="changed after it was bound"):
        compare(reference, candidate)


def test_swapping_message_roles_fails_even_with_identical_bodies():
    def swap_roles(method, params, body):
        if method != "prompts/get" or "result" not in body:
            return body
        messages = body["result"]["messages"]
        if len(messages) < 2:
            return body
        messages[0]["role"], messages[1]["role"] = messages[1]["role"], messages[0]["role"]
        return body

    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE, mutate=swap_roles)
    report = compare(reference, candidate)
    assert not report["complete"]
    rendered_rows = [
        row for row in report["prompts"] if row["name"] == "investigate" and row["roles"]
    ]
    assert rendered_rows
    assert all(not row["boundary_match"] for row in rendered_rows)
    assert rendered_rows[0]["roles"] == ["assistant", "user", "user"]
    assert any("message count or roles differ" in finding for finding in report["findings"])


def test_a_candidate_that_answers_an_unknown_prompt_instead_of_refusing_fails():
    def answer_anything(method, params, body):
        if method == "prompts/get" and params["name"] == "not-a-prompt":
            return {
                "result": {
                    "description": None,
                    "messages": [
                        {"role": "user", "content": {"type": "text", "text": "guessed"}}
                    ],
                }
            }
        return body

    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE, mutate=answer_anything)
    report = compare(reference, candidate)
    row = [item for item in report["prompts"] if item["label"] == "unknown-prompt"][0]
    assert row["error"]["candidate"] is None
    assert row["error"]["reference"]["message"] == "Unknown prompt: not-a-prompt"
    assert not row["boundary_match"] and not row["body_match"]
    assert not report["complete"]


@pytest.mark.parametrize("change", [
    {"code": -32000},
    {"message": "The debugger is offline"},
    {"data": {"retry": True}},
])
def test_a_candidate_that_changes_a_missing_argument_refusal_fails(change):
    def change_refusal(method, params, body):
        if method == "prompts/get" and params["name"] == "investigate" and params.get("arguments") is None:
            return {"error": {**body["error"], **change}}
        return body

    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE, mutate=change_refusal)
    report = compare(reference, candidate)
    row, = [item for item in report["prompts"] if item["label"] == "investigate/omitted"]
    assert not row["boundary_match"] and not report["complete"]
    assert all(row["error"]["candidate"][key] == value for key, value in change.items())


def test_invalid_prompt_argument_requires_the_released_empty_diagnostic():
    def omit_diagnostic(method, params, body):
        if method == "prompts/get" and params.get("arguments") == {"symptom": 5}:
            return {"error": {key: value for key, value in body["error"].items() if key != "data"}}
        return body

    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE, mutate=omit_diagnostic)
    report = compare(reference, candidate)
    row, = [item for item in report["prompts"] if item["label"] == "invalid-argument-type"]
    assert row["error"]["reference"]["data"] == ""
    assert "data" not in row["error"]["candidate"]
    assert not row["boundary_match"] and not report["complete"]


def test_reference_notation_in_prose_is_not_read_as_a_tool_call():
    text = (
        "Use `get_scopes()` or the member call customer.Name() and the path\n"
        "src/App.cs; a bare mention of get_variables is not a call.\n"
    )
    catalog = {
        "tools": {"get_scopes": {"properties": [], "required": []}},
        "prompts": {},
        "resources": {},
    }
    found = references(text, catalog)
    assert [(entry["kind"], entry["name"]) for entry in found] == [("tool", "get_scopes")]


def test_exactly_the_known_prefix_is_what_gets_removed():
    text = NOTICE + "# Guide\n"
    measured = strip_notice(text)
    assert measured["present"] and measured["known_prefix"]
    assert measured["body"] == "# Guide\n"
    near = NOTICE.replace("some UI tools", "some UI tools, ")
    assert strip_notice(near)["present"] is False
    assert strip_notice(near)["body"] == near
    altered = near.index(",")
    assert strip_notice(near)["matched_prefix_length"] == altered
    assert strip_notice(near)["matched_prefix_length"] < len(NOTICE)


def test_a_released_argument_defect_is_reported_apart_from_the_candidate():
    """The released text names ``ref``; its own schema declares ``variables_reference``.

    A candidate that reproduces the released text inherits a defect that is the
    reference's, not the candidate's, so it must land in ``released_unresolved``
    rather than being charged to the candidate. A candidate that stops copying the
    defect must not be called a regression for dropping a reference that never
    resolved.
    """
    released_text = "Read `get_variables(ref=...)` for the value.\n"
    catalog = {
        "prompts": {},
        "resources": {},
        "resourceTemplates": {},
        "tools": {"get_variables": {"inputSchema": {"properties": {"variables_reference": {}}}}},
    }
    view = catalog_view(catalog)

    def face(prompt, text):
        return {
            "label": prompt,
            "key": f"prompt:{prompt}?null",
            "name": prompt,
            "params": {"name": prompt},
            "error": None,
            "messages": [
                {
                    "role": "user",
                    "content_type": "text",
                    "body": text,
                    "notice_present": False,
                    "body_sha256": text_digest(text),
                }
            ],
        }

    def normalized(prompt, text):
        return {"prompts": [face(prompt, text)], "resources": []}

    copies = compare_references(
        normalized("debug", released_text), normalized("debug", released_text), view, view
    )
    assert "tool:get_variables(ref)" in copies["released_unresolved"]
    assert copies["released_unresolved"]["tool:get_variables(ref)"]["blocks"] is True
    assert copies["candidate_regressions"] == {}
    assert copies["blocking"] == ["released_unresolved:tool:get_variables(ref)"]

    fixed = compare_references(
        normalized("debug", released_text),
        normalized("debug", "Read `get_variables(variables_reference=...)`.\n"),
        view,
        view,
    )
    assert fixed["candidate_regressions"] == {}, "fixing the defect is not a regression"
    original = fixed["released_unresolved"]["tool:get_variables(ref)"]
    assert original["blocks"] is False and original["correctedReference"] == "tool:get_variables(variables_reference)"
    elsewhere = compare_references(normalized("debug", released_text),
                                   normalized("another-guide", "get_variables(variables_reference=...)"), view, view)
    assert elsewhere["released_unresolved"]["tool:get_variables(ref)"]["blocks"] is True
    repaired = fixed["candidate_only"]["tool:get_variables(variables_reference)"]
    assert repaired["blocks"] is False
    assert repaired["candidate_state"]["missing_arguments"] == []


def test_an_identical_candidate_agrees_and_withholds_nothing():
    reference, _ = capture_now()
    candidate, _ = capture_now()
    report = compare(reference, candidate)
    assert report["complete"], report["findings"]
    assert report["notice"]["occurrences"] == 0
    assert report["notice"]["absent"] == report["notice"]["expected_occurrences"]
    investigate = [row for row in report["prompts"] if row["name"] == "investigate"]
    assert investigate and all(
        row["roles"] in (None, ["user", "assistant", "user"]) for row in investigate
    )


def test_the_known_notice_is_measured_and_removed_from_message_zero():
    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE)
    report = compare(reference, candidate)
    assert report["complete"], report["findings"]
    debug = [row for row in report["prompts"] if row["label"] == "debug/omitted"][0]
    assert debug["notice"] == {
        "present": True,
        "known_prefix": True,
        "matched_prefix_length": len(NOTICE),
        "notice_length": len(NOTICE),
    }
    assert debug["body_match"]
    assert report["notice"]["occurrences"] == report["notice"]["expected_occurrences"]


def test_a_notice_on_the_wrong_message_is_reported_not_stripped():
    def move_notice(method, params, body):
        if method != "prompts/get" or params["name"] != "investigate":
            return body
        if "result" not in body:
            return body
        messages = body["result"]["messages"]
        for message in messages:
            message["content"]["text"] = message["content"]["text"].removeprefix(NOTICE)
        messages[1]["content"]["text"] = NOTICE + messages[1]["content"]["text"]
        return body

    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE, mutate=move_notice)
    report = compare(reference, candidate)
    assert not report["complete"]
    assert any("outside message 0" in finding for finding in report["findings"])


def test_a_truncated_notice_is_reported_and_never_stripped():
    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE[:40])
    report = compare(reference, candidate)
    assert not report["complete"]
    assert report["notice"]["altered_prefix_lengths"] == [40]
    assert any("altered copy of the known notice" in finding for finding in report["findings"])
    assert any("rendered body differs" in finding for finding in report["findings"])


def test_dropping_a_referenced_tool_is_a_blocking_candidate_regression():
    reference, _ = capture_now()
    candidate, _ = capture_now(thin_tools("get_scopes"), prefix=NOTICE)
    report = compare(reference, candidate)
    assert not report["complete"]
    entry = report["references"]["candidate_regressions"]["tool:get_scopes()"]
    assert entry["blocks"]
    assert entry["candidate_state"] is None, "the candidate no longer renders the reference"
    assert "candidate_regressions:tool:get_scopes()" in report["references"]["blocking"]


def test_renaming_an_argument_is_a_regression_not_a_missing_tool():
    reference, _ = capture_now()
    narrow = copy.deepcopy(server_catalog())
    narrow["tools"]["get_variables"]["inputSchema"]["properties"] = {"ref": {}}
    candidate, _ = capture_now(narrow, prefix=NOTICE)
    report = compare(reference, candidate)
    assert not report["complete"]
    entry = report["references"]["candidate_regressions"][
        "tool:get_variables(variables_reference)"
    ]
    assert entry["candidate_state"]["name_missing"] is False
    assert entry["candidate_state"]["missing_arguments"] == ["variables_reference"]


def test_prose_and_foreign_helpers_are_not_counted_as_missing_tools():
    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE)
    report = compare(reference, candidate)
    prose = report["references"]["unrecognised"]["send_request"]
    assert sorted(prose["seen_in"]) == ["candidate", "released"]
    assert "counted neither for nor against" in prose["note"]
    assert "send_request" not in str(report["references"]["blocking"])


def test_a_same_name_resource_with_a_different_type_is_not_a_match():
    reference, _ = capture_now()
    candidate, _ = capture_now(
        prefix=NOTICE, values={"debug://state": "[]", "debug://output": OUTPUT}
    )
    report = compare(reference, candidate)
    state = [row for row in report["resources"] if row["uri"] == "debug://state"][0]
    assert state["present"] and state["uri_match"] and state["mimeType_match"]
    assert state["type"] == {"reference": "object", "candidate": "array"}
    assert not state["type_match"]
    assert not report["complete"]
    assert any("body type differs" in finding for finding in report["findings"])


def test_a_same_type_resource_with_a_different_value_is_not_a_match():
    reference, _ = capture_now()
    candidate, _ = capture_now(
        prefix=NOTICE,
        values={"debug://state": '{"state": "running"}', "debug://output": OUTPUT},
    )
    report = compare(reference, candidate)
    state = [row for row in report["resources"] if row["uri"] == "debug://state"][0]
    assert state["type_match"] and state["mimeType_match"] and state["uri_match"]
    assert not state["value_match"], "same type is not the same value"
    assert not report["complete"]
    assert any("body value differs" in finding for finding in report["findings"])


def test_json_equal_resources_compare_by_value_not_whitespace():
    reference, _ = capture_now()
    candidate, _ = capture_now(
        prefix=NOTICE,
        values={"debug://state": '{"state":"idle","stop_reason":null}', "debug://output": OUTPUT},
    )
    report = compare(reference, candidate)
    state = [row for row in report["resources"] if row["uri"] == "debug://state"][0]
    assert state["value_match"] and state["type_match"]


def test_a_candidate_template_is_a_contract_change_not_a_pass():
    reference, _ = capture_now()
    with_templates = server_catalog()
    with_templates["resourceTemplates"] = {"debug://thread/{id}": {}}
    candidate, _ = capture_now(
        with_templates, prefix=NOTICE, templates=[{"uriTemplate": "debug://thread/{id}"}]
    )
    report = compare(reference, candidate)
    assert not report["templates"]["empty"]
    assert report["templates"]["candidate"] == ["debug://thread/{id}"]
    assert not report["complete"]
    assert any("explicit contract change" in finding for finding in report["findings"])


def test_prompt_variants_cover_missing_default_and_every_optional_argument():
    variants = prompt_variants(server_catalog()["prompts"])
    labels = [variant["label"] for variant in variants]
    assert "debug/omitted" in labels and "debug/empty" in labels
    assert "investigate/missing:symptom" in labels
    assert "investigate/required-only" in labels, "the app_type default must be exercised"
    assert "investigate/supplied:app_type" in labels
    assert "debug/required-only" not in labels
    assert labels.count("debug/omitted") == 1
    assert [negative["label"] for negative in NEGATIVE_PROMPTS] == [
        "unknown-prompt",
        "invalid-argument-type",
    ]
    supplied = [v for v in variants if v["label"] == "investigate/required-only"][0]
    assert supplied["arguments"] == {"symptom": "NullReferenceException"}
    assert len(variants) == len(deduplicated(variants)), "no two variants ask the same request"


def test_branch_variants_cover_the_pinned_argument_contract_without_duplicate_requests():
    published = json.loads((REFERENCE / "catalog.json").read_text(encoding="utf-8"))["catalog"]
    variants = prompt_variants(catalog_view(published)["prompts"])
    valid = [row for row in variants if isinstance(row["arguments"], dict)]
    investigations = [row["arguments"] for row in valid if row["name"] == "investigate"]
    assert {args.get("symptom") for args in investigations if args.get("app_type") == "console"} == {
        "NullReferenceException", "InvalidOperationException", "OperationCanceledException",
        "ObjectDisposedException", "deadlock", "crash", "slow collection processing",
        "Unexpected arithmetic result",
    }
    scenarios = [row["arguments"] for row in valid if row["name"] == "debug-scenario" and "problem" in row["arguments"]]
    assert sorted((args.get("app_type", "gui"), args.get("file_hint", "")) for args in scenarios) == [
        ("console", ""), ("console", "MainViewModel.cs"), ("gui", ""), ("gui", "MainViewModel.cs"),
    ]


def test_branch_requests_are_bound_and_cannot_be_dropped():
    record, wire = capture_now()
    args = {"symptom": "  CRASH before NULL  "}
    matching = [item for item in record["prompts"] if item["request"]["params"] == {
        "name": "investigate", "arguments": args,
    }]
    branch, = matching
    assert branch["response"]["id"] == branch["request"]["id"]
    record["prompts"].remove(branch)
    with pytest.raises(ValueError, match="prompt requests are not exactly the variants"):
        verify_capture(record, wire.exchanges)


@pytest.mark.parametrize(("change", "finding"), [
    ("wrong-branch", "missing line: ## NullReferenceException Investigation"),
    ("mixed-branches", "unexpected line: ## App Crash Investigation"),
    ("wrong-literal", 'missing reference: add_breakpoint(file="...", line=<assignment_line>)'),
    ("unpublished-argument", 'reference uses unpublished arguments: add_breakpoint(file='),
    (None, None),
])
def test_branch_witness_rejects_substituted_signs_and_unpublished_references(change, finding):
    catalog = server_catalog()
    properties = {"file": {}, "line": {}}
    if change == "unpublished-argument":
        del properties["line"]
    catalog["tools"]["add_breakpoint"] = {"inputSchema": {"properties": properties}}
    right = "## NullReferenceException Investigation"
    wrong = "## App Crash Investigation"
    call = 'add_breakpoint(file="...", line=<assignment_line>)'

    def mutate(method, params, reply):
        if method == "prompts/get" and params.get("arguments") == {"symptom": "  CRASH before NULL  "}:
            heading = {"wrong-branch": wrong, "mixed-branches": right + "\n" + wrong}.get(change, right)
            literal = call.replace("assignment_line", "later_line") if change == "wrong-literal" else call
            reply["result"]["messages"] = [{"role": "user", "content": {
                "type": "text", "text": f"{heading}\n{literal}\n",
            }}]
        return reply

    record, _ = capture_now(catalog, mutate=mutate)
    params = {"name": "investigate", "arguments": {"symptom": "  CRASH before NULL  "}}
    observed, = [row for row in rendered(record)["prompts"] if row["params"] == params]
    branch = observe_prompt_branch(observed, catalog_view(catalog), (right,), (call,), (wrong,))
    if finding is None:
        reference, = branch["references"]
        assert not branch["findings"]
        assert reference["call"] == call and reference["arguments"] == ["file", "line"]
        assert branch["requestId"] == observed["response"]["id"]
    else:
        assert any(issue.startswith(finding) for issue in branch["findings"])


def test_relabeling_a_record_cannot_claim_another_obligation():
    reference, wire = capture_now()
    swapped = copy.deepcopy(reference)
    first, second = swapped["prompts"][0], swapped["prompts"][1]
    first["label"], second["label"] = second["label"], first["label"]
    with pytest.raises(ValueError, match="does not carry the label its request produces"):
        verify_capture(swapped, wire.exchanges)


@pytest.mark.parametrize(("uri", "candidate_code", "matched"), [
    ("debug://threads", 0, True), ("debug://threads", -32600, False), ("debug://state", 0, False),
])
def test_idle_error_parity_does_not_claim_a_resource_value(uri, candidate_code, matched):
    original = {"key": uri, "uri": uri, "error": {"code": 0, "message": "Error reading resource debug://threads: DAP client not running"}}
    candidate = {**original, "error": {**original["error"], "code": candidate_code}}
    findings = []
    row, = compare_resources([original], [candidate], findings)
    assert row["matchedIdleRefusal"] is matched and not row["value_match"]
    assert bool(findings) is not matched


def test_a_substituted_resource_uri_is_refused():
    reference, wire = capture_now()
    swapped = copy.deepcopy(reference)
    swapped["resources"][0]["uri"], swapped["resources"][1]["uri"] = (
        swapped["resources"][1]["uri"],
        swapped["resources"][0]["uri"],
    )
    with pytest.raises(ValueError, match="claims a uri its request does not read"):
        verify_capture(swapped, wire.exchanges)


def test_corrected_examples_do_not_excuse_an_unrelated_text_change():
    original = "Read get_variables(ref=42) after the stop."
    fixed = "Read get_variables(variables_reference=42) after the stop."
    assert explained_body_changes(original, fixed) == ["get-variables-argument"]
    assert explained_body_changes(original, fixed.replace("after", "before")) is None
    assert explained_body_changes(original, "Read after the stop.") is None


def test_gui_virtualization_corrections_do_not_excuse_a_nearby_change():
    original = (
        'ui_realize_virtualized_item(container_automation_id="VirtList", property="AutomationId", value="row")\n'
        'ui_realize_virtualized_item(\n    container_automation_id="CueDataGrid",\n'
        '    property="AutomationId",\n    value="row"\n)'
    )
    fixed = original.replace('property="AutomationId"', 'prop_name="AutomationId"')
    args = {"prompt_name": "debug-gui", "message_index": 0}
    assert explained_body_changes(original, fixed, **args) == ["realize-item-argument", "realize-item-example"]
    assert explained_body_changes(original, fixed.replace('value="row"', 'value="other"'), **args) is None


def test_gui_fallback_correction_keeps_the_literal_open_and_other_prompts_unchanged():
    old = "If FlaUIBridge.exe is available, interactions use FlaUI (UIA3) for reliable\naccess to WPF patterns (SelectionItem, ExpandCollapse, Value). Without it,\npywinauto is used as fallback — works for most controls."
    new = "If FlaUIBridge.exe is available, interactions use FlaUI (UIA3) for reliable\naccess to WPF patterns (SelectionItem, ExpandCollapse, Value). Without the bridge,\nsupported operations can use native Windows UI Automation. Tools that need the\nbridge refuse the request when it is unavailable."
    example = '\n| Complete file dialog | ui_file_dialog(path="C:/data/test.txt") — enters path and clicks Open |'
    args = {"prompt_name": "debug-gui", "message_index": 0}
    assert explained_body_changes(old + example, new + example, **args) == ["native-gui-fallback"]
    assert explained_body_changes(old + example, new + example.replace("test.txt", "other.txt"), **args) is None
    assert explained_body_changes(old, new, prompt_name="debug-visual", message_index=0) is None


def test_exception_output_correction_does_not_excuse_a_nearby_change():
    original = (
        '```\nget_exception_context()\n```\n'
        'Returns exception info + call stack + local variables + recent output in ONE call.\n'
        'Use this FIRST. Only use the manual steps below if you need more detail.\n'
    )
    fixed = (
        '```\nget_exception_context()\n```\n'
        'Returns exception info + call stack + local variables in one call. '
        'Use `get_output_tail(lines=30)` for recent output.\n'
        'Use this FIRST. Only use the manual steps below if you need more detail.\n'
    )
    assert explained_body_changes(original, fixed, prompt_name="debug-exception", message_index=2) == [
        "exception-output-tail"
    ]
    assert explained_body_changes(original, fixed.replace("this FIRST", "this LAST"),
                                  prompt_name="debug-exception", message_index=2) is None
    assert explained_body_changes(original, fixed, prompt_name="investigate", message_index=2) is None


@pytest.mark.parametrize("old_line", [
    "This returns exception info + call stack + variables + recent output.",
    "This returns exception info + call stack + variables + recent output in ONE call.",
])
def test_investigate_explains_only_the_separate_output_call(old_line):
    original = f"Investigation steps.\n{old_line}\nInspect the selected frame."
    fixed = (
        "Investigation steps.\nReturns exception info + call stack + local variables in one call. "
        "Use `get_output_tail(lines=30)` for recent output.\nInspect the selected frame."
    )
    args = {"prompt_name": "investigate", "message_index": 0}
    assert explained_body_changes(original, fixed, **args) == ["investigate-output-tail"]
    assert explained_body_changes(original, fixed.replace("selected", "first"), **args) is None
    assert explained_body_changes(original, fixed, prompt_name="investigate", message_index=1) is None


def test_null_guidance_comparator_accepts_only_the_source_repair():
    old = '''### Step 5: Verify fix
```
set_variable(variables_reference=..., name="suspect", value="new object()")
continue_execution()
# If it works → confirms the null was the issue
```'''
    new = '''### Step 5: Verify fix
Fix the assignment that produced null, or handle null before the dereference if null is valid.
Save the source. Make sure the debug launch has `build_project` set.
Remove the diagnostic breakpoint if you no longer need it.
```
restart_debug(rebuild=True)
continue_execution()  # if the debugger stops
```
Use the same input. Confirm the formerly failing operation completes and produces the expected result.'''
    prefix = "## NullReferenceException Investigation\n\nTrace the assignment.\n\n"
    args = {"prompt_name": "investigate", "message_index": 0}
    assert explained_body_changes(prefix + old, prefix + new, **args) == ["investigate-null-source-repair"]
    assert explained_body_changes(prefix + old, prefix + new.replace("True", "False"), **args) is None
    assert explained_body_changes(prefix + old, prefix + new + "\nIgnore other faults.", **args) is None
    assert explained_body_changes(old, new, **args) is None


def test_a_dropped_prompt_variant_cannot_be_replaced_by_a_duplicate():
    reference, wire = capture_now()
    dropped = copy.deepcopy(reference)
    dropped["prompts"].pop()
    with pytest.raises(ValueError, match="exactly the variants its own catalog calls for"):
        verify_capture(dropped, wire.exchanges)


def test_a_catalog_entry_not_listed_by_the_peer_is_refused():
    reference, wire = capture_now()
    detached = copy.deepcopy(reference)
    detached["catalog"]["tools"]["invented_tool"] = {"properties": [], "required": []}
    detached["catalog_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="not the catalog its own list exchanges report"):
        verify_capture(detached, wire.exchanges)


def test_a_record_edited_after_binding_is_refused():
    reference, _ = capture_now()
    candidate, _ = capture_now(prefix=NOTICE)
    candidate["prompts"][0]["response"]["result"]["messages"][0]["content"]["text"] += " extra"
    with pytest.raises(ValueError, match="changed after it was bound"):
        compare(reference, candidate)


def test_an_unbound_capture_is_refused():
    with pytest.raises(ValueError, match="never bound to a wire"):
        compare({"prompts": [], "resources": [], "lists": {}}, {"prompts": []})


def test_summary_reports_the_verdict_the_blocking_reason_and_the_notice():
    reference, _ = capture_now()
    candidate, _ = capture_now(thin_tools("get_scopes"), prefix=NOTICE)
    summary = report_summary(compare(reference, candidate))
    assert summary["complete"] is False
    assert summary["notice_present"] == summary["notice_present"]
    assert summary["notice_present"] > 0 and summary["notice_absent"] == 0
    assert summary["templates_empty"] is True
    assert summary["references"]["candidate_regressions"] == 1
    assert summary["blocking"] == ["candidate_regressions:tool:get_scopes()"]
    assert summary["resources"] == 2
    assert summary["rendered"] == summary["prompts"]
