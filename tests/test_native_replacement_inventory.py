"""Controls for the native replacement inventory over the frozen Python catalog.

The fixture is the published reference itself, so these checks exercise the real
baseline. Every synthetic candidate is a deep copy, which also proves the inventory
never mutates its inputs.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from tests.native_replacement_inventory import (
    FAIL,
    NOT_QUALIFIED,
    PASS,
    UNVERIFIED,
    check_inventory,
    inventory,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "installed_python_0.23.17"
BASELINE = {"tools": 135, "prompts": 8, "resources": 4, "resourceTemplates": 0}
BASELINE_PARAMETERS = 391
BASELINE_ANCHORS = 543


def _capture() -> dict[str, Any]:
    return json.loads((FIXTURE / "catalog.json").read_text(encoding="utf-8"))


def _catalog() -> dict[str, Any]:
    return _capture()["catalog"]


def _cases(result: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [case for case in result["cases"] if case["kind"] == kind]


def _anchors(result: dict[str, Any], identifier: str) -> dict[str, Any]:
    return next(anchor for anchor in result["anchors"] if anchor["id"] == identifier)


def _obligation_ids(result: dict[str, Any]) -> list[str]:
    return [case["id"] for case in _cases(result, "obligation")]


def _executed(identifiers: list[str], outcome: str) -> dict[str, Any]:
    return {
        "cases": {identifier: {"executed": True, "outcome": outcome} for identifier in identifiers}
    }


def test_inventory_published_baseline_counts_and_anchors() -> None:
    result = inventory(_catalog(), _catalog())

    assert {family: result["coverage"][family]["reference"] for family in BASELINE} == BASELINE
    assert result["summary"]["parameters"]["reference"] == BASELINE_PARAMETERS
    assert result["summary"]["anchors"] == BASELINE_ANCHORS
    assert len(result["anchors"]) == BASELINE_ANCHORS


def test_inventory_published_baseline_covers_prompt_arguments_once() -> None:
    catalog = _catalog()

    anchors = inventory(catalog, catalog)["anchors"]
    prompt_arguments = [anchor for anchor in anchors if anchor["kind"] == "promptArgument"]

    assert len(prompt_arguments) == sum(
        len(prompt.get("arguments", [])) for prompt in catalog["prompts"].values()
    )


def test_inventory_accepts_the_capture_envelope() -> None:
    capture = _capture()

    result = inventory(capture, copy.deepcopy(capture))

    assert result["coverage"]["tools"]["common"] == BASELINE["tools"]


def test_inventory_does_not_mutate_either_side() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    before = copy.deepcopy(candidate)

    inventory(reference, candidate)

    assert candidate == before


def test_inventory_schema_copy_is_not_parity_without_execution() -> None:
    catalog = _catalog()

    result = inventory(catalog, copy.deepcopy(catalog))

    assert result["productStatus"] == NOT_QUALIFIED
    assert result["summary"]["obligations"]["pass"] == 0
    assert result["summary"]["obligations"]["unverified"] == len(_obligation_ids(result))


def test_inventory_schema_copy_names_schema_identity_without_certifying_behavior() -> None:
    catalog = _catalog()

    result = inventory(catalog, copy.deepcopy(catalog))

    assert _cases(result, "schema") == []
    assert all(case["status"] == UNVERIFIED for case in _cases(result, "obligation"))


def test_inventory_always_refuse_candidate_reports_failed_obligations() -> None:
    catalog = _catalog()
    printed = inventory(catalog, copy.deepcopy(catalog))
    identifiers = _obligation_ids(printed)

    result = inventory(catalog, copy.deepcopy(catalog), observations=_executed(identifiers, "fail"))

    assert result["summary"]["obligations"]["pass"] == 0
    assert any(reason["code"] == "failed_obligation" for reason in result["productReasons"])


def test_inventory_executed_pass_is_the_only_route_to_a_certified_obligation() -> None:
    catalog = _catalog()
    identifiers = _obligation_ids(inventory(catalog, copy.deepcopy(catalog)))

    result = inventory(
        catalog,
        copy.deepcopy(catalog),
        observations=_executed(identifiers[:1], "pass"),
    )

    certified = [case for case in _cases(result, "obligation") if case["status"] == PASS]
    assert [case["id"] for case in certified] == identifiers[:1]


def test_inventory_omitting_the_optional_flag_marks_option_omission() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["add_breakpoint"]["inputSchema"]["required"] = [
        "file",
        "line",
        "condition",
    ]

    result = inventory(reference, candidate)
    options = {
        option["id"]: option
        for option in _anchors(result, "tool:add_breakpoint/condition")["options"]
    }

    assert options["tool:add_breakpoint/condition/omit"]["reference"] is True
    assert options["tool:add_breakpoint/condition/omit"]["candidate"] is False


def test_inventory_newly_required_parameter_is_a_schema_difference() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["add_breakpoint"]["inputSchema"]["required"] = [
        "file",
        "line",
        "condition",
    ]

    result = inventory(reference, candidate)
    required = [case for case in _cases(result, "schema") if case["pointer"].endswith("/required")]

    assert [case["verdict"] for case in required] == ["DIFFERENT"]


def test_inventory_presentation_only_change_is_equivalent() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["add_breakpoint"]["description"] = "Reworded prose."
    candidate["tools"]["get_variables"]["inputSchema"]["properties"]["count"]["title"] = (
        "Count of Variables"
    )

    result = inventory(reference, candidate)

    assert {case["verdict"] for case in _cases(result, "schema")} == {"EQUIVALENT"}


@pytest.mark.parametrize(("before", "after"), [(False, 0), ([True], [1]), ({"x": False}, {"x": 0})])
def test_inventory_distinguishes_booleans_from_numbers(before, after) -> None:
    reference = _catalog()
    field = reference["tools"]["find_code_symbol"]["inputSchema"]["properties"]["name"]
    field["default"] = before
    candidate = copy.deepcopy(reference)
    candidate["tools"]["find_code_symbol"]["inputSchema"]["properties"]["name"]["default"] = after
    rows = _cases(inventory(reference, candidate), "schema")
    assert any(
        row["pointer"].startswith("/inputSchema/properties/name/default")
        and row["verdict"] == "DIFFERENT"
        for row in rows
    )


def test_property_named_title_is_a_real_argument_and_default_is_literal():
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    props = candidate["tools"]["find_code_symbol"]["inputSchema"]["properties"]
    props["title"] = {"type": "string"}
    rows = _cases(inventory(reference, candidate), "schema")
    assert [(row["pointer"], row["verdict"]) for row in rows] == [
        ("/inputSchema/properties/title", "DIFFERENT")
    ]


def test_union_member_prose_and_reordering_do_not_change_accepted_values():
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    branches = candidate["tools"]["get_variables"]["inputSchema"]["properties"]["count"]["anyOf"]
    branches[0]["description"] = "Updated documentation"
    branches.reverse()
    rows = _cases(inventory(reference, candidate), "schema")
    assert [row["verdict"] for row in rows] == ["EQUIVALENT"]
    branches[0]["type"] = "array"
    assert [row["verdict"] for row in _cases(inventory(reference, candidate), "schema")] == [
        "DIFFERENT"
    ]


def test_inventory_default_change_is_different() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["start_debug"]["inputSchema"]["properties"]["pre_build"]["default"] = False

    result = inventory(reference, candidate)
    cases = _cases(result, "schema")

    assert [(case["pointer"], case["verdict"]) for case in cases] == [
        ("/inputSchema/properties/pre_build/default", "DIFFERENT")
    ]


def test_inventory_non_object_entry_is_unknown_not_equivalent() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["get_debug_state"] = "get_debug_state"

    result = inventory(reference, candidate)
    cases = _cases(result, "schema")

    assert [case["verdict"] for case in cases] == ["UNKNOWN"]


def test_inventory_missing_name_with_the_profile_present_is_an_absent_operation() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    del candidate["tools"]["get_progress"]

    result = inventory(reference, candidate)

    assert result["coverage"]["tools"]["missing"] == ["get_progress"]
    assert [(case["name"], case["classification"]) for case in _cases(result, "absence")] == [
        ("get_progress", "operation_absent")
    ]


def test_inventory_missing_family_without_its_capability_is_a_missing_profile() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["prompts"] = {}
    candidate["order"]["prompts"] = []
    candidate["pages"]["prompts"] = [0]
    del candidate["initialize"]["capabilities"]["prompts"]

    result = inventory(reference, candidate)
    classifications = {case["classification"] for case in _cases(result, "absence")}

    assert classifications == {"profile_missing"}


def test_inventory_silent_candidate_leaves_a_missing_name_unclassified() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    del candidate["tools"]["get_progress"]
    del candidate["initialize"]

    result = inventory(reference, candidate)

    assert {case["classification"] for case in _cases(result, "absence")} == {"profile_unknown"}


def test_inventory_candidate_extra_is_reported_and_never_subtracted_from_missing() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    del candidate["tools"]["get_progress"]
    candidate["tools"]["extra_probe"] = {
        "name": "extra_probe",
        "inputSchema": {"properties": {}, "type": "object"},
    }

    result = inventory(reference, candidate)

    assert result["coverage"]["tools"]["missing"] == ["get_progress"]
    assert result["coverage"]["tools"]["extra"] == ["extra_probe"]
    assert [case["name"] for case in _cases(result, "coverage")] == ["extra_probe"]


def test_inventory_reads_both_directions_in_one_pass() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["get_variables"]["inputSchema"]["properties"]["limit"] = {"type": "integer"}
    del candidate["tools"]["get_variables"]["inputSchema"]["properties"]["filter"]

    result = inventory(reference, candidate)

    assert "tool:get_variables/limit" in {anchor["id"] for anchor in result["anchors"]}
    assert "tool:get_variables/filter" in {anchor["id"] for anchor in result["anchors"]}
    assert result["summary"]["parameters"] == {
        "reference": BASELINE_PARAMETERS,
        "candidate": BASELINE_PARAMETERS,
    }


def test_inventory_parameter_anchor_carries_union_boundary_and_default_options() -> None:
    catalog = _catalog()

    result = inventory(catalog, copy.deepcopy(catalog))
    options = {
        option["kind"] for option in _anchors(result, "tool:debuggee_activity/window_ms")["options"]
    }

    assert {"boundary", "default", "type"} <= options


def test_inventory_nested_union_is_detected_below_a_union_branch() -> None:
    catalog = _catalog()

    result = inventory(catalog, copy.deepcopy(catalog))
    options = {
        option["id"].rsplit("/", 1)[-1]
        for option in _anchors(result, "tool:start_debug/env")["options"]
    }

    assert "union:nested" in options


def test_inventory_enum_option_is_generated_per_value() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["find_code_symbol"]["inputSchema"]["properties"]["kind"]["anyOf"][0][
        "enum"
    ] = ["class", "method"]
    candidate["tools"]["find_code_symbol"]["inputSchema"]["properties"]["kind"]["anyOf"].append(
        {"type": "string", "enum": ["class", "method"]}
    )

    result = inventory(reference, candidate)
    options = {option["id"] for option in _anchors(result, "tool:find_code_symbol/kind")["options"]}

    assert {
        'tool:find_code_symbol/kind/enum:"class"',
        'tool:find_code_symbol/kind/enum:"method"',
    } <= options


def test_inventory_order_reversal_is_reported_with_moved_names() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["order"]["tools"] = list(reversed(candidate["order"]["tools"]))

    result = inventory(reference, candidate)
    order = _cases(result, "order")

    assert len(order) == 1
    assert result["summary"]["schemaVerdicts"]["DIFFERENT"] == 0
    assert order[0]["missing"] == []
    assert len(order[0]["moved"]) == len(reference["order"]["tools"]) - 1


def test_multiple_differences_in_one_schema_produce_one_entry_verdict() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    tool = candidate["tools"]["find_code_symbol"]
    tool["description"] = "New prose"
    tool["inputSchema"]["properties"]["name"]["type"] = "number"
    tool["inputSchema"]["required"] = []
    result = inventory(reference, candidate)
    counts = result["summary"]["schemaVerdicts"]
    assert counts["DIFFERENT"] == 1 and counts["EQUIVALENT"] == 0
    assert sum(counts.values()) == sum(len(reference[f]) for f in BASELINE)


def test_inventory_matching_order_produces_no_order_case() -> None:
    catalog = _catalog()

    assert _cases(inventory(catalog, copy.deepcopy(catalog)), "order") == []


def test_inventory_page_total_that_does_not_add_up_is_inconsistent() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    del candidate["tools"]["get_progress"]
    candidate["order"]["tools"] = [
        name for name in candidate["order"]["tools"] if name != "get_progress"
    ]

    result = inventory(reference, candidate)
    pages = [case for case in _cases(result, "page") if case.get("side") == "candidate"]

    assert [(case["verdict"], case["pages"]) for case in pages] == [("INCONSISTENT", [135])]


def test_inventory_negotiation_difference_names_the_changed_capability() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["initialize"]["capabilities"]["prompts"]["listChanged"] = True

    result = inventory(reference, candidate)

    assert [case["pointer"] for case in _cases(result, "negotiation")] == [
        "/capabilities/prompts/listChanged"
    ]


def test_inventory_observed_sections_override_the_advertised_ones() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    observed = {"order": {"candidate": {"tools": list(reversed(reference["order"]["tools"]))}}}

    result = inventory(reference, candidate, observations=observed)

    assert [case["id"] for case in _cases(result, "order")] == ["order:tools"]


def test_inventory_schema_case_names_the_parameter_slot_it_belongs_to() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["get_variables"]["inputSchema"]["properties"]["start"]["default"] = 0

    result = inventory(reference, candidate)

    assert [case["profileSlot"] for case in _cases(result, "schema")] == [
        "tool:get_variables/start"
    ]


def test_inventory_field_fingerprints_are_disjoint_and_content_addressed() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["get_variables"]["inputSchema"]["properties"]["start"]["default"] = 0
    candidate["tools"]["get_variables"]["inputSchema"]["properties"]["count"]["type"] = "string"

    result = inventory(reference, candidate)
    fingerprints = [case["fieldFingerprint"] for case in _cases(result, "schema")]
    first = _cases(result, "schema")[0]
    payload = json.dumps(
        {
            "owner": f"tools#{first['name']}",
            "pointer": first["pointer"],
            "reference": first["reference"],
            "candidate": first["candidate"],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )

    assert len(set(fingerprints)) == len(fingerprints)
    assert hashlib.sha256(payload.encode("utf-8")).hexdigest() == first["fieldFingerprint"]


def test_inventory_is_deterministic_and_ids_do_not_collide() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    del candidate["tools"]["get_progress"]
    candidate["tools"]["extra_probe"] = {"name": "extra_probe", "inputSchema": {}}
    candidate["tools"]["start_debug"]["inputSchema"]["properties"]["program"]["type"] = "integer"

    first = inventory(reference, candidate)
    second = inventory(copy.deepcopy(reference), copy.deepcopy(candidate))

    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_inventory_unexecuted_record_stays_unverified() -> None:
    catalog = _catalog()
    identifiers = _obligation_ids(inventory(catalog, copy.deepcopy(catalog)))
    observations = {
        "cases": {
            identifiers[0]: {"executed": False, "outcome": "pass"},
            identifiers[1]: {"outcome": "pass"},
        }
    }

    result = inventory(catalog, copy.deepcopy(catalog), observations=observations)
    statuses = {case["id"]: case["status"] for case in _cases(result, "obligation")}

    assert statuses[identifiers[0]] == UNVERIFIED
    assert statuses[identifiers[1]] == UNVERIFIED
    assert result["evidence"]["ignored"] == sorted(identifiers[:2])


def test_inventory_failed_obligation_is_reported_as_fail() -> None:
    catalog = _catalog()
    identifiers = _obligation_ids(inventory(catalog, copy.deepcopy(catalog)))

    result = inventory(
        catalog,
        copy.deepcopy(catalog),
        observations=_executed(identifiers[:1], "fail"),
    )
    statuses = {case["id"]: case["status"] for case in _cases(result, "obligation")}

    assert statuses[identifiers[0]] == FAIL


def test_check_inventory_rejects_a_certified_obligation_without_evidence() -> None:
    catalog = _catalog()
    result = inventory(catalog, copy.deepcopy(catalog))
    tampered = copy.deepcopy(result)
    _cases(tampered, "obligation")[0]["status"] = PASS

    with pytest.raises(ValueError, match="certified without evidence"):
        check_inventory(tampered)


def test_check_inventory_rejects_duplicate_field_fingerprints() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["get_variables"]["inputSchema"]["properties"]["start"]["default"] = 0
    candidate["tools"]["get_variables"]["inputSchema"]["properties"]["count"]["default"] = 1
    result = inventory(reference, candidate)
    tampered = copy.deepcopy(result)
    cases = _cases(tampered, "schema")
    cases[1]["fieldFingerprint"] = cases[0]["fieldFingerprint"]

    with pytest.raises(ValueError, match="fingerprints are not disjoint"):
        check_inventory(tampered)


def test_inventory_resource_template_family_is_inventoried_when_present() -> None:
    reference = _catalog()
    reference["resourceTemplates"] = {
        "debug://thread/{id}": {
            "name": "thread",
            "uriTemplate": "debug://thread/{id}",
            "mimeType": "application/json",
        }
    }
    candidate = copy.deepcopy(reference)
    del candidate["resourceTemplates"]["debug://thread/{id}"]

    result = inventory(reference, candidate)

    assert result["coverage"]["resourceTemplates"] == {
        "reference": 1,
        "candidate": 0,
        "common": 0,
        "missing": ["debug://thread/{id}"],
        "extra": [],
    }


def test_inventory_product_reasons_are_grouped_and_counted() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    del candidate["tools"]["get_progress"]
    candidate["tools"]["extra_probe"] = {"name": "extra_probe", "inputSchema": {}}

    result = inventory(reference, candidate)
    reasons = {reason["code"]: reason["count"] for reason in result["productReasons"]}

    assert reasons["missing_operation"] == 1
    assert reasons["extra_operation"] == 1
    assert reasons["unverified_obligation"] == len(_obligation_ids(result))


def _probes(result: dict[str, Any], prefix: str) -> dict[str, dict[str, Any]]:
    return {case["id"]: case for case in _cases(result, "probe") if case["id"].startswith(prefix)}


def test_inventory_required_property_probe_is_missing_required_not_omission() -> None:
    catalog = _catalog()

    probes = _probes(inventory(catalog, copy.deepcopy(catalog)), "tool:add_breakpoint/file/")

    assert "tool:add_breakpoint/file/missing-required" in probes
    assert "tool:add_breakpoint/file/omitted" not in probes


def test_inventory_optional_property_probe_is_omission_not_missing_required() -> None:
    catalog = _catalog()

    probes = _probes(inventory(catalog, copy.deepcopy(catalog)), "tool:add_breakpoint/condition/")

    assert "tool:add_breakpoint/condition/omitted" in probes
    assert "tool:add_breakpoint/condition/missing-required" not in probes


def test_inventory_boundary_probes_sit_on_and_just_past_each_declared_limit() -> None:
    catalog = _catalog()

    probes = _probes(
        inventory(catalog, copy.deepcopy(catalog)), "tool:debuggee_activity/window_ms/"
    )

    assert {
        "tool:debuggee_activity/window_ms/inside:minimum=1",
        "tool:debuggee_activity/window_ms/boundary:minimum=0",
        "tool:debuggee_activity/window_ms/inside:maximum=30000",
        "tool:debuggee_activity/window_ms/boundary:maximum=30001",
    } <= set(probes)


def test_inventory_list_property_gets_value_type_rejection_probes() -> None:
    catalog = _catalog()

    probes = _probes(
        inventory(catalog, copy.deepcopy(catalog)), "tool:configure_exceptions/filters/"
    )

    assert {"tool:configure_exceptions/filters/rejects:string"} <= set(probes)


def test_inventory_probe_is_unverified_even_though_the_schema_names_the_rule() -> None:
    catalog = _catalog()

    probes = _probes(
        inventory(catalog, copy.deepcopy(catalog)), "tool:debuggee_activity/window_ms/"
    )

    assert all(probe["status"] == UNVERIFIED for probe in probes.values())
    assert all(probe["certifiedBySchema"] is False for probe in probes.values())


def test_inventory_executed_probe_control_records_its_outcome() -> None:
    catalog = _catalog()
    result = inventory(catalog, copy.deepcopy(catalog))
    identifier = "tool:debuggee_activity/window_ms/boundary:maximum=30001"

    executed = inventory(
        catalog, copy.deepcopy(catalog), observations=_executed([identifier], "pass")
    )
    statuses = {case["id"]: case.get("status") for case in executed["cases"]}

    assert statuses[identifier] == PASS
    assert {case["id"]: case.get("status") for case in result["cases"]}[identifier] == UNVERIFIED


def test_inventory_prompt_payload_obligation_exists_per_prompt() -> None:
    catalog = _catalog()

    obligations = {
        case["id"]
        for case in _cases(inventory(catalog, copy.deepcopy(catalog)), "obligation")
        if case.get("aspect") == "prompt"
    }

    assert obligations == {f"obligation:prompt#{name}" for name in catalog["prompts"]}


def test_inventory_resource_payload_obligation_exists_per_resource() -> None:
    catalog = _catalog()

    obligations = {
        case["id"]
        for case in _cases(inventory(catalog, copy.deepcopy(catalog)), "obligation")
        if case.get("aspect") == "resource"
    }

    assert obligations == {f"obligation:resource#{uri}" for uri in catalog["resources"]}


def test_inventory_console_runtime_ids_are_obligations_without_a_catalog_claim() -> None:
    catalog = _catalog()

    result = inventory(catalog, copy.deepcopy(catalog))
    rids = {
        case["name"]: case["status"]
        for case in _cases(result, "obligation")
        if case.get("aspect") == "rid"
    }

    assert set(rids) == {"windows-x64", "linux-x64", "linux-arm64", "macos-x64", "macos-arm64"}
    by_rid = {row["name"]: row for row in result["cases"] if row.get("aspect") == "rid"}
    assert by_rid["macos-x64"]["debuggerAssets"] == {"reference": "osx-amd64", "candidate": None}
    assert by_rid["macos-arm64"]["debuggerAssets"] == {
        "reference": "osx-amd64",
        "candidate": "osx-arm64",
    }
    assert set(rids.values()) == {UNVERIFIED}


def test_inventory_desktop_and_framework_obligations_stay_unverified() -> None:
    catalog = _catalog()

    result = inventory(catalog, copy.deepcopy(catalog))
    ecosystem = [
        case
        for case in _cases(result, "obligation")
        if case.get("aspect") in ("platform", "framework")
    ]

    frameworks = {row["name"]: row for row in ecosystem if row["aspect"] == "framework"}
    assert set(frameworks) == {"wpf", "winforms", "avalonia"}
    desktop = {name for name in catalog["tools"] if name.startswith("ui_")}
    assert all(desktop <= set(row["tools"]) for row in frameworks.values())
    assert all(case["status"] == UNVERIFIED for case in ecosystem)


def test_inventory_order_difference_is_not_counted_as_behavior_proof() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["order"]["tools"] = list(reversed(candidate["order"]["tools"]))

    result = inventory(reference, candidate)
    order = _cases(result, "order")[0]

    assert order["proves"] == "listing-order-only"
    assert all(case["status"] == UNVERIFIED for case in _cases(result, "obligation"))


def test_inventory_reworded_prompt_arguments_do_not_become_a_pass() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["prompts"]["debug-scenario"]["description"] = "Different wording."
    candidate["prompts"]["debug-scenario"]["arguments"][0]["description"] = "Other text."

    result = inventory(reference, candidate)

    assert _cases(result, "schema")
    assert all(case["verdict"] == "EQUIVALENT" for case in _cases(result, "schema"))
    assert result["summary"]["obligations"]["pass"] == 0


def test_inventory_digest_changes_when_a_probe_or_option_changes() -> None:
    reference = _catalog()
    baseline = inventory(reference, copy.deepcopy(reference))

    candidate = copy.deepcopy(reference)
    candidate["tools"]["get_variables"]["inputSchema"]["properties"]["start"]["default"] = 0
    changed = inventory(reference, candidate)

    assert changed["caseSetDigest"] != baseline["caseSetDigest"]


def test_inventory_digest_is_stable_across_repeat_runs() -> None:
    reference = _catalog()

    first = inventory(reference, copy.deepcopy(reference))
    second = inventory(copy.deepcopy(reference), copy.deepcopy(reference))

    assert first["caseSetDigest"] == second["caseSetDigest"]


def test_inventory_digest_ignores_execution_outcome() -> None:
    catalog = _catalog()
    identifier = "obligation:behavior#add_breakpoint"

    unevaluated = inventory(catalog, copy.deepcopy(catalog))
    evaluated = inventory(
        catalog, copy.deepcopy(catalog), observations=_executed([identifier], "pass")
    )

    assert unevaluated["caseSetDigest"] == evaluated["caseSetDigest"]


def test_inventory_same_difference_in_two_tools_keeps_two_disjoint_fingerprints() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    for tool in ("get_variables", "get_threads"):
        candidate["tools"][tool]["description"] = "Shared replacement prose."
    for tool in ("get_scopes", "get_call_stack"):
        candidate["tools"][tool]["inputSchema"]["properties"] = {
            "frame_id": {
                "anyOf": [{"type": "integer"}, {"type": "null"}],
                "default": 7,
                "title": "Frame Id",
            }
        }
        candidate["tools"][tool]["inputSchema"].pop("required", None)

    result = inventory(reference, candidate)
    schema = _cases(result, "schema")
    fingerprints = [case["fieldFingerprint"] for case in schema]

    assert len(fingerprints) == len(set(fingerprints))
    assert {case["name"] for case in schema} == {
        "get_variables",
        "get_threads",
        "get_scopes",
        "get_call_stack",
    }


def test_inventory_probes_cover_candidate_extra_operations_too() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    candidate["tools"]["extra_probe"] = {
        "name": "extra_probe",
        "inputSchema": {
            "type": "object",
            "properties": {"mode": {"type": "string"}},
            "required": ["mode"],
        },
    }

    result = inventory(reference, candidate)
    probes = _probes(result, "tool:extra_probe/")

    assert "tool:extra_probe/mode/missing-required" in probes


def test_inventory_keeps_obligations_for_missing_tools_and_suppressed_parameters() -> None:
    reference = _catalog()
    candidate = copy.deepcopy(reference)
    del candidate["tools"]["find_code_symbol"]
    del candidate["tools"]["ui_find_element"]["inputSchema"]["properties"]["name"]
    del candidate["prompts"]["debug"]

    result = inventory(reference, candidate)

    assert "tool:find_code_symbol/name/missing-required" in _probes(
        result, "tool:find_code_symbol/"
    )
    assert "tool:ui_find_element/name/omitted" in _probes(result, "tool:ui_find_element/")
    assert "obligation:prompt#debug" in _obligation_ids(result)
