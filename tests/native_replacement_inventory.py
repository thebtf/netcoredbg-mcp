"""Inventory what a native MCP candidate reproduces from the published Python catalog.

The inventory is a pure function over two advertisements. It launches no server and
opens no socket, and it never trusts a name: an operation that is advertised but was
not exercised stays ``UNVERIFIED``, so a field-by-field copy of the reference schemas
can never be reported as parity.

Inputs
    ``reference`` and ``candidate`` are either the catalog section itself
    (``catalog.json['catalog']``) or the whole capture envelope that wraps it under
    ``catalog``. ``observations`` carries executed results; when it is omitted the
    candidate envelope's own ``observations`` section is used if it has one.

Verdicts, in the schema cases and in the option anchors
    ``IDENTICAL`` — the two entries serialize to the same normalized structure.
    ``EQUIVALENT`` — they differ only in presentation fields (``title``,
    ``description``, ``$comment``, ``examples``). Same contract, different prose.
    ``DIFFERENT`` — a contract field differs: type, union members, enum values,
    boundary, default, required/optional, items, or extra properties.
    ``UNKNOWN`` — the entry is not an object, so nothing can be read from it. Unknown
    is never a pass: it is reported as a gap.
    An ``EQUIVALENT`` or ``DIFFERENT`` schema still proves nothing about behavior. The
    behavior, return, error, platform and framework obligations stay ``UNVERIFIED``
    until a driver hands over an executed record for that exact obligation id.

Both directions are read. A name the reference advertises and the candidate does not
is classified as an absent operation or as a missing capability profile, depending on
what the candidate's ``initialize`` result admits; a name only the candidate
advertises is reported as an extra and never subtracted from the missing list.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

PASS = "PASS"
FAIL = "FAIL"
UNVERIFIED = "UNVERIFIED"
NOT_QUALIFIED = "NOT_QUALIFIED"

FAMILIES = ("tools", "prompts", "resources", "resourceTemplates")
PROFILE_CAPABILITY = {
    "tools": "tools",
    "prompts": "prompts",
    "resources": "resources",
    "resourceTemplates": "resources",
}
PRESENTATION_KEYS = frozenset({"title", "description", "$comment", "examples"})
BOUNDARY_KEYS = (
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
)
UNION_KEYS = ("anyOf", "oneOf", "allOf")
ABSENT = {"__absent__": True}
DESKTOP_PREFIXES = ("ui_", "screenshot")
FRAMEWORKS = ("wpf", "winforms", "avalonia")
ASPECTS = ("behavior", "return", "error")

# Value types a probe offers to a property that does not declare them.
PROBE_TYPES = ("string", "integer", "number", "boolean", "object", "array", "null")
DEBUGGER_ASSETS = {
    "windows-x64": ("win64", "win64"),
    "linux-x64": ("linux-amd64", "linux-amd64"),
    "linux-arm64": ("linux-arm64", "linux-arm64"),
    "macos-x64": ("osx-amd64", None),
    "macos-arm64": ("osx-amd64", "osx-arm64"),
}
PROBE_BOUNDARIES = {
    "minimum": lambda value: value - 1,
    "maximum": lambda value: value + 1,
    "exclusiveMinimum": lambda value: value,
    "exclusiveMaximum": lambda value: value,
    "minLength": lambda value: max(0, value - 1),
    "maxLength": lambda value: value + 1,
    "minItems": lambda value: max(0, value - 1),
    "maxItems": lambda value: value + 1,
}


def inventory(
    reference: dict,
    candidate: dict,
    *,
    observations: Mapping[str, Any] | None = None,
) -> dict:
    """Compare two public catalogs shaped like ``catalog.json['catalog']``.

    ``observations`` may carry executed case records under ``cases`` and may override
    the advertised ``order``, ``pages`` and ``initialize`` sections once a live probe
    has read them; anything it does not carry is taken from the catalogs themselves.
    """
    reference_catalog = _as_catalog(reference, "reference")
    candidate_catalog = _as_catalog(candidate, "candidate")
    observations = _observations(observations, candidate)
    evidence = _evidence(observations)
    order = _section_pair(reference_catalog, candidate_catalog, observations, "order")
    pages = _section_pair(reference_catalog, candidate_catalog, observations, "pages")
    initialize = _section_pair(reference_catalog, candidate_catalog, observations, "initialize")

    coverage = _coverage(reference_catalog, candidate_catalog)
    anchors = _anchors(reference_catalog, candidate_catalog, evidence)

    schema_cases, schema_verdicts = _schema_cases(reference_catalog, candidate_catalog)
    cases = []
    cases.extend(_coverage_cases(coverage, reference_catalog, candidate_catalog, initialize))
    cases.extend(schema_cases)
    cases.extend(_order_cases(order))
    cases.extend(_page_cases(coverage, pages))
    cases.extend(_negotiation_cases(initialize))
    cases.extend(_obligation_cases(reference_catalog, candidate_catalog, evidence))
    cases.extend(_ecosystem_cases(reference_catalog, candidate_catalog, evidence))
    cases.extend(_family_obligation_cases(reference_catalog, candidate_catalog, evidence))
    cases.extend(_probe_cases(reference_catalog, candidate_catalog, evidence))
    cases.sort(key=lambda case: case["id"])

    summary = _summary(anchors, cases, schema_verdicts, reference_catalog, candidate_catalog)
    reasons = _product_reasons(cases)

    result = {
        "coverage": coverage,
        "anchors": anchors,
        "cases": cases,
        "summary": summary,
        "productStatus": NOT_QUALIFIED,
        "productReasons": reasons,
        "evidence": {
            "applied": sorted(evidence),
            "ignored": _ignored_evidence(observations),
        },
    }
    result["caseSetDigest"] = _digest(result)
    check_inventory(result)
    return result


def _digest(result: Mapping[str, Any]) -> str:
    """Fingerprint the reviewable set: anchors, options and cases, in id order."""
    payload = {
        "anchors": [
            {
                "id": anchor["id"],
                "reference": anchor["reference"]["present"],
                "candidate": anchor["candidate"]["present"],
                "options": [
                    {
                        "id": option["id"],
                        "reference": option["reference"],
                        "candidate": option["candidate"],
                    }
                    for option in anchor["options"]
                ],
            }
            for anchor in result["anchors"]
        ],
        "cases": [
            {key: value for key, value in case.items() if key != "status"}
            for case in result["cases"]
        ],
        "coverage": {
            family: {
                "reference": coverage["reference"],
                "candidate": coverage["candidate"],
                "missing": coverage["missing"],
                "extra": coverage["extra"],
            }
            for family, coverage in result["coverage"].items()
        },
    }
    return _sha(payload)


def check_inventory(result: Mapping[str, Any]) -> None:
    """Reject an inventory whose identifiers or fingerprints stop being disjoint."""
    anchor_ids = [anchor["id"] for anchor in result["anchors"]]
    if len(set(anchor_ids)) != len(anchor_ids):
        raise ValueError("anchor ids are not unique")
    case_ids = [case["id"] for case in result["cases"]]
    if len(set(case_ids)) != len(case_ids):
        raise ValueError("case ids are not unique")
    overlap = set(anchor_ids) & set(case_ids)
    if overlap:
        raise ValueError(f"anchor and case ids overlap: {sorted(overlap)}")
    applied = set(result["evidence"]["applied"])
    for anchor in result["anchors"]:
        option_ids = [option["id"] for option in anchor["options"]]
        if len(set(option_ids)) != len(option_ids):
            raise ValueError(f"option ids repeat inside {anchor['id']!r}")
        for option in anchor["options"]:
            if option["status"] in (PASS, FAIL) and option["id"] not in applied:
                raise ValueError(f"{option['id']!r} is certified without evidence")
    fingerprints = [
        case["fieldFingerprint"] for case in result["cases"] if "fieldFingerprint" in case
    ]
    if len(set(fingerprints)) != len(fingerprints):
        raise ValueError("field fingerprints are not disjoint")
    for case in result["cases"]:
        if case.get("status") in (PASS, FAIL) and case["id"] not in applied:
            raise ValueError(f"{case['id']!r} is certified without evidence")


def _as_catalog(value: Any, label: str) -> dict:
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} catalog must be a mapping, got {type(value).__name__}")
    if "tools" not in value and isinstance(value.get("catalog"), Mapping):
        value = value["catalog"]
    return dict(value)


def _observations(
    given: Mapping[str, Any] | None,
    candidate: Any,
) -> Mapping[str, Any] | None:
    """Use the caller's records, else the ones a capture envelope already carries."""
    if isinstance(given, Mapping):
        return given
    if isinstance(candidate, Mapping):
        embedded = candidate.get("observations")
        if isinstance(embedded, Mapping):
            return embedded
    return None


def _family(catalog: Mapping[str, Any], family: str) -> dict:
    value = catalog.get(family)
    return dict(value) if isinstance(value, Mapping) else {}


def _section_pair(
    reference: Mapping[str, Any],
    candidate: Mapping[str, Any],
    observations: Mapping[str, Any] | None,
    key: str,
) -> dict:
    return {
        "reference": _section(reference, observations, key, "reference"),
        "candidate": _section(candidate, observations, key, "candidate"),
    }


def _section(
    catalog: Mapping[str, Any],
    observations: Mapping[str, Any] | None,
    key: str,
    side: str,
) -> dict:
    """Read one advertised section, preferring a live observation for that side."""
    observed = observations.get(key) if isinstance(observations, Mapping) else None
    if isinstance(observed, Mapping):
        side_value = observed.get(side)
        if isinstance(side_value, Mapping):
            return dict(side_value)
    value = catalog.get(key)
    return dict(value) if isinstance(value, Mapping) else {}


def _evidence(observations: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep only records a driver marked as executed with a pass or fail outcome."""
    evidence: dict[str, str] = {}
    records = observations.get("cases") if isinstance(observations, Mapping) else None
    if not isinstance(records, Mapping):
        return evidence
    for identifier, record in records.items():
        if not isinstance(record, Mapping) or record.get("executed") is not True:
            continue
        outcome = record.get("outcome")
        if outcome in ("pass", PASS):
            evidence[str(identifier)] = PASS
        elif outcome in ("fail", FAIL):
            evidence[str(identifier)] = FAIL
    return evidence


def _ignored_evidence(observations: Mapping[str, Any] | None) -> list[str]:
    records = observations.get("cases") if isinstance(observations, Mapping) else None
    if not isinstance(records, Mapping):
        return []
    kept = _evidence(observations)
    return sorted(str(identifier) for identifier in records if str(identifier) not in kept)


def _coverage(reference: Mapping[str, Any], candidate: Mapping[str, Any]) -> dict:
    coverage = {}
    for family in FAMILIES:
        expected = _family(reference, family)
        actual = _family(candidate, family)
        coverage[family] = {
            "reference": len(expected),
            "candidate": len(actual),
            "common": len(set(expected) & set(actual)),
            "missing": sorted(set(expected) - set(actual)),
            "extra": sorted(set(actual) - set(expected)),
        }
    return coverage


def _anchors(
    reference: Mapping[str, Any],
    candidate: Mapping[str, Any],
    evidence: Mapping[str, str],
) -> list[dict]:
    anchors: list[dict] = []
    reference_tools = _family(reference, "tools")
    candidate_tools = _family(candidate, "tools")
    for name in sorted(set(reference_tools) | set(candidate_tools)):
        expected = reference_tools.get(name)
        actual = candidate_tools.get(name)
        anchors.append(
            _anchor(
                f"tool:{name}",
                "tool",
                "tools",
                name,
                expected,
                actual,
                _tool_options(name, expected),
                _tool_options(name, actual),
                evidence,
            )
        )
        anchors.extend(_parameter_anchors(name, expected, actual, evidence))

    reference_prompts = _family(reference, "prompts")
    candidate_prompts = _family(candidate, "prompts")
    for name in sorted(set(reference_prompts) | set(candidate_prompts)):
        expected = reference_prompts.get(name)
        actual = candidate_prompts.get(name)
        anchors.append(
            _anchor(
                f"prompt:{name}",
                "prompt",
                "prompts",
                name,
                expected,
                actual,
                _prompt_options(name, expected),
                _prompt_options(name, actual),
                evidence,
            )
        )
        anchors.extend(_prompt_argument_anchors(name, expected, actual, evidence))

    for family, kind, prefix in (
        ("resources", "resource", "resource"),
        ("resourceTemplates", "resourceTemplate", "resourceTemplate"),
    ):
        expected_family = _family(reference, family)
        actual_family = _family(candidate, family)
        for name in sorted(set(expected_family) | set(actual_family)):
            expected = expected_family.get(name)
            actual = actual_family.get(name)
            anchors.append(
                _anchor(
                    f"{prefix}:{name}",
                    kind,
                    family,
                    name,
                    expected,
                    actual,
                    _entry_options(f"{prefix}:{name}", expected),
                    _entry_options(f"{prefix}:{name}", actual),
                    evidence,
                )
            )
    return anchors


def _anchor(
    identifier: str,
    kind: str,
    family: str,
    name: str,
    reference: Any,
    candidate: Any,
    reference_options: Mapping[str, str],
    candidate_options: Mapping[str, str],
    evidence: Mapping[str, str],
) -> dict:
    anchor = {
        "id": identifier,
        "profileSlot": identifier,
        "kind": kind,
        "family": family,
        "name": name,
        "audience": "public",
        "reference": {"present": isinstance(reference, Mapping)},
        "candidate": {"present": isinstance(candidate, Mapping)},
        "options": _merge_options(reference_options, candidate_options),
    }
    if kind == "parameter":
        anchor["property"] = name
    for option in anchor["options"]:
        option["status"] = evidence.get(option["id"], UNVERIFIED)
    return anchor


def _parameter_anchors(
    tool: str,
    reference: Any,
    candidate: Any,
    evidence: Mapping[str, str],
) -> list[dict]:
    expected = _properties(reference)
    actual = _properties(candidate)
    expected_required = _required(reference)
    actual_required = _required(candidate)
    anchors = []
    for name in sorted(set(expected) | set(actual)):
        identifier = f"tool:{tool}/{name}"
        expected_options = (
            _schema_options(identifier, expected[name], name in expected_required)
            if name in expected
            else {}
        )
        actual_options = (
            _schema_options(identifier, actual[name], name in actual_required)
            if name in actual
            else {}
        )
        anchors.append(
            _anchor(
                identifier,
                "parameter",
                "tools",
                name,
                expected.get(name),
                actual.get(name),
                expected_options,
                actual_options,
                evidence,
            )
        )
        anchors[-1]["tool"] = tool
    return anchors


def _prompt_argument_anchors(
    prompt: str,
    reference: Any,
    candidate: Any,
    evidence: Mapping[str, str],
) -> list[dict]:
    expected = _prompt_arguments(reference)
    actual = _prompt_arguments(candidate)
    anchors = []
    for name in sorted(set(expected) | set(actual)):
        identifier = f"prompt:{prompt}/{name}"
        expected_options = _argument_options(identifier, expected[name]) if name in expected else {}
        actual_options = _argument_options(identifier, actual[name]) if name in actual else {}
        anchors.append(
            _anchor(
                identifier,
                "promptArgument",
                "prompts",
                name,
                expected.get(name),
                actual.get(name),
                expected_options,
                actual_options,
                evidence,
            )
        )
        anchors[-1]["prompt"] = prompt
    return anchors


def _argument_options(identifier: str, argument: Mapping[str, Any]) -> dict[str, str]:
    required = argument.get("required") is True
    return {
        f"{identifier}/{'required' if required else 'omit'}": "required" if required else "omission"
    }


def _properties(tool: Any) -> dict:
    if not isinstance(tool, Mapping):
        return {}
    schema = tool.get("inputSchema")
    if not isinstance(schema, Mapping):
        return {}
    properties = schema.get("properties")
    return dict(properties) if isinstance(properties, Mapping) else {}


def _required(tool: Any) -> set[str]:
    if not isinstance(tool, Mapping):
        return set()
    schema = tool.get("inputSchema")
    if not isinstance(schema, Mapping):
        return set()
    required = schema.get("required")
    return (
        {item for item in required if isinstance(item, str)}
        if isinstance(required, list)
        else set()
    )


def _prompt_arguments(prompt: Any) -> dict:
    if not isinstance(prompt, Mapping):
        return {}
    arguments = prompt.get("arguments")
    if not isinstance(arguments, list):
        return {}
    found = {}
    for argument in arguments:
        if isinstance(argument, Mapping) and isinstance(argument.get("name"), str):
            found[argument["name"]] = dict(argument)
    return found


def _tool_options(name: str, tool: Any) -> dict[str, str]:
    if not isinstance(tool, Mapping):
        return {}
    options: dict[str, str] = {}
    annotations = tool.get("annotations")
    if isinstance(annotations, Mapping):
        for key in sorted(annotations):
            options[f"tool:{name}/annotation:{key}={_literal(annotations[key])}"] = "annotation"
    output = tool.get("outputSchema")
    options[f"tool:{name}/return:{'schema' if isinstance(output, Mapping) else 'absent'}"] = (
        "return"
    )
    return options


def _prompt_options(name: str, prompt: Any) -> dict[str, str]:
    if not isinstance(prompt, Mapping):
        return {}
    options: dict[str, str] = {}
    arguments = prompt.get("arguments")
    count = len(arguments) if isinstance(arguments, list) else 0
    options[f"prompt:{name}/arguments:{count}"] = "arguments"
    description = prompt.get("description")
    options[
        f"prompt:{name}/description:{'present' if isinstance(description, str) else 'absent'}"
    ] = "presentation"
    return options


def _entry_options(prefix: str, entry: Any) -> dict[str, str]:
    if not isinstance(entry, Mapping):
        return {}
    options: dict[str, str] = {}
    for key in sorted(entry):
        if key in ("name", "uri", "uriTemplate", "mimeType"):
            options[f"{prefix}/field:{key}={_literal(entry[key])}"] = "field"
    return options


def _merge_options(
    reference: Mapping[str, str],
    candidate: Mapping[str, str],
) -> list[dict]:
    merged = []
    for identifier in sorted(set(reference) | set(candidate)):
        merged.append(
            {
                "id": identifier,
                "kind": reference.get(identifier) or candidate.get(identifier),
                "reference": identifier in reference,
                "candidate": identifier in candidate,
            }
        )
    return merged


def _schema_options(
    prefix: str,
    schema: Any,
    required: bool,
) -> dict[str, str]:
    if not isinstance(schema, Mapping):
        return {}
    options: dict[str, str] = {}
    options[f"{prefix}/{'required' if required else 'omit'}"] = (
        "required" if required else "omission"
    )
    if "default" in schema:
        options[f"{prefix}/default:{_literal(schema['default'])}"] = "default"
    types = _branch_types(schema)
    if len(types) > 1:
        options[f"{prefix}/union:{'|'.join(types)}"] = "union"
    elif types:
        options[f"{prefix}/type:{types[0]}"] = "type"
    if _nested_union(schema):
        options[f"{prefix}/union:nested"] = "union"
    items = _items_label(schema)
    if items:
        options[f"{prefix}/items:{items}"] = "items"
    if "additionalProperties" in schema:
        options[f"{prefix}/additionalProperties:{_literal(schema['additionalProperties'])}"] = (
            "additional"
        )
    for keyword in BOUNDARY_KEYS:
        if keyword in schema:
            options[f"{prefix}/boundary:{keyword}={_literal(schema[keyword])}"] = "boundary"
    for value in _enum_values(schema):
        options[f"{prefix}/enum:{_literal(value)}"] = "enum"
    return options


def _union_members(node: Any) -> list:
    if not isinstance(node, Mapping):
        return []
    members = []
    for key in UNION_KEYS:
        value = node.get(key)
        if isinstance(value, list):
            members.extend(item for item in value if isinstance(item, Mapping))
    return members


def _branch_types(node: Any) -> list[str]:
    members = _union_members(node)
    if members:
        found: set[str] = set()
        for member in members:
            found.update(_branch_types(member))
        return sorted(found)
    kind = node.get("type") if isinstance(node, Mapping) else None
    return [kind] if isinstance(kind, str) else []


def _count_unions(node: Any) -> int:
    if isinstance(node, Mapping):
        total = 1 if _union_members(node) else 0
        return total + sum(_count_unions(value) for value in node.values())
    if isinstance(node, list):
        return sum(_count_unions(item) for item in node)
    return 0


def _nested_union(schema: Mapping[str, Any]) -> bool:
    root = 1 if _union_members(schema) else 0
    return _count_unions(schema) > root


def _items_label(schema: Mapping[str, Any]) -> str | None:
    for node in [schema, *_union_members(schema)]:
        items = node.get("items") if isinstance(node, Mapping) else None
        if isinstance(items, Mapping):
            kind = items.get("type")
            return kind if isinstance(kind, str) else "schema"
    return None


def _enum_values(node: Any) -> list:
    found: list = []

    def walk(value: Any) -> None:
        if isinstance(value, Mapping):
            enum = value.get("enum")
            if isinstance(enum, list):
                found.extend(enum)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(node)
    unique: dict[str, Any] = {}
    for value in found:
        unique.setdefault(_canonical(value), value)
    return [unique[key] for key in sorted(unique)]


def _coverage_cases(
    coverage: Mapping[str, Any],
    reference: Mapping[str, Any],
    candidate: Mapping[str, Any],
    initialize: Mapping[str, Any],
) -> list[dict]:
    cases = []
    for family in FAMILIES:
        for name in coverage[family]["missing"]:
            classification, reason = _classify_absence(family, candidate, initialize)
            cases.append(
                {
                    "id": f"absence:{family}#{name}",
                    "kind": "absence",
                    "family": family,
                    "name": name,
                    "classification": classification,
                    "reason": reason,
                }
            )
        for name in coverage[family]["extra"]:
            cases.append(
                {
                    "id": f"coverage:{family}:extra#{name}",
                    "kind": "coverage",
                    "family": family,
                    "name": name,
                    "verdict": "EXTRA",
                    "detail": "the candidate advertises a name the reference does not",
                }
            )
    return cases


def _classify_absence(
    family: str,
    candidate: Mapping[str, Any],
    initialize: Mapping[str, Any],
) -> tuple[str, str]:
    capabilities = initialize.get("candidate")
    capabilities = capabilities.get("capabilities") if isinstance(capabilities, Mapping) else None
    if not isinstance(capabilities, Mapping):
        return (
            "profile_unknown",
            "the candidate advertises no initialize capabilities, so a missing operation "
            "cannot be separated from a missing profile",
        )
    key = PROFILE_CAPABILITY[family]
    if key not in capabilities:
        return (
            "profile_missing",
            f"the candidate never advertises the {key!r} capability, so the operation is "
            "absent together with its profile",
        )
    if not _family(candidate, family):
        return (
            "profile_missing",
            f"the candidate advertises {key!r} but publishes no {family} entries",
        )
    return (
        "operation_absent",
        f"the candidate publishes {family} but not this name",
    )


def _schema_cases(
    reference: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> tuple[list[dict], dict[str, int]]:
    cases: list[dict] = []
    verdicts = dict.fromkeys(("IDENTICAL", "EQUIVALENT", "DIFFERENT", "UNKNOWN"), 0)
    for family in FAMILIES:
        expected_family = _family(reference, family)
        actual_family = _family(candidate, family)
        for name in sorted(set(expected_family) & set(actual_family)):
            expected = expected_family[name]
            actual = actual_family[name]
            if not isinstance(expected, Mapping) or not isinstance(actual, Mapping):
                verdicts["UNKNOWN"] += 1
                cases.append(
                    {
                        "id": f"schema:{family}#{name}",
                        "profileSlot": _profile_slot(family, name, ""),
                        "kind": "schema",
                        "family": family,
                        "name": name,
                        "verdict": "UNKNOWN",
                        "detail": "an entry is not an object, so equivalence cannot be read",
                        "reference": _jsonable(expected),
                        "candidate": _jsonable(actual),
                    }
                )
                continue
            differences = _field_differences(expected, actual, owner=f"{family}#{name}")
            if not differences:
                verdicts["IDENTICAL"] += 1
                continue
            verdicts[
                "EQUIVALENT" if all(d["presentation"] for d in differences) else "DIFFERENT"
            ] += 1
            for difference in differences:
                cases.append(
                    {
                        "id": f"schema:{family}#{name}{difference['pointer']}",
                        "profileSlot": _profile_slot(family, name, difference["pointer"]),
                        "kind": "schema",
                        "family": family,
                        "name": name,
                        "pointer": difference["pointer"],
                        "verdict": "EQUIVALENT" if difference["presentation"] else "DIFFERENT",
                        "presentation": difference["presentation"],
                        "reference": difference["reference"],
                        "candidate": difference["candidate"],
                        "fieldFingerprint": difference["fieldFingerprint"],
                    }
                )
    return cases, verdicts


def _field_differences(
    expected: Any,
    actual: Any,
    pointer: str = "",
    owner: str = "",
) -> list[dict]:
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        found: list[dict] = []
        for key in sorted(set(expected) | set(actual)):
            child = _child(pointer, key)
            if key not in expected:
                found.append(_difference(child, ABSENT, actual[key], owner))
            elif key not in actual:
                found.append(_difference(child, expected[key], ABSENT, owner))
            else:
                found.extend(_field_differences(expected[key], actual[key], child, owner))
        return found
    if isinstance(expected, list) and isinstance(actual, list):
        if _canonical(_comparable(pointer, expected)) == _canonical(_comparable(pointer, actual)):
            return []
        if _sorted_key(pointer) or len(expected) != len(actual):
            return [_difference(pointer, expected, actual, owner)]
        found = []
        for index, (left, right) in enumerate(zip(expected, actual)):
            found.extend(_field_differences(left, right, f"{pointer}/{index}", owner))
        return found
    if _canonical(_comparable(pointer, expected)) == _canonical(_comparable(pointer, actual)):
        return []
    return [_difference(pointer, expected, actual, owner)]


def _difference(pointer: str, expected: Any, actual: Any, owner: str) -> dict:
    """Fingerprint one field, binding it to the operation that owns it.

    The owner is part of the payload: two operations can differ in the same pointer
    with the same two values, and those are two review items, not one repeated one.
    """
    payload = {
        "owner": owner,
        "pointer": pointer,
        "reference": _jsonable(expected),
        "candidate": _jsonable(actual),
    }
    return {
        **payload,
        "presentation": _presentation_change(pointer, expected, actual),
        "fieldFingerprint": _sha(payload),
    }


def _child(pointer: str, key: str) -> str:
    return pointer + "/" + key.replace("~", "~0").replace("/", "~1")


def _schema_context(pointer: str) -> str:
    parts = pointer.split("/")[1:]
    context = "entry"
    for part in parts:
        if context == "presentation":
            return context
        if context in ("entry", "schema", "argument") and part in PRESENTATION_KEYS:
            context = "presentation"
        elif context == "entry" and part in ("inputSchema", "outputSchema"):
            context = "schema"
        elif context == "entry" and part == "arguments":
            context = "arguments"
        elif context == "arguments":
            context = "argument"
        elif context == "schemas":
            context = "schema"
        elif context == "schema" and part in (
            *UNION_KEYS,
            "prefixItems",
            "properties",
            "patternProperties",
            "definitions",
            "$defs",
            "dependentSchemas",
        ):
            context = "schemas"
        elif context == "schema" and part in (
            "items",
            "additionalProperties",
            "contains",
            "if",
            "then",
            "else",
            "not",
            "propertyNames",
            "unevaluatedProperties",
            "unevaluatedItems",
        ):
            context = "schema"
        else:
            context = "literal"
    return context


def _presentation_change(pointer: str, expected: Any, actual: Any) -> bool:
    if _schema_context(pointer) == "presentation":
        return True
    if pointer.rsplit("/", 1)[-1] not in UNION_KEYS or _schema_context(pointer) != "schemas":
        return False
    if not isinstance(expected, list) or not isinstance(actual, list):
        return False
    return _canonical(_comparable(pointer, expected, True)) == _canonical(
        _comparable(pointer, actual, True)
    )


def _profile_slot(family: str, name: str, pointer: str) -> str:
    """Name the review slot a schema difference occupies.

    A difference inside a declared property lands on ``tool:<name>/<property>`` so it
    lines up with that property's anchor; anything else lands on the entry itself.
    """
    if family != "tools":
        return f"{family}:{name}"
    marker = "/properties/"
    if marker in pointer:
        rest = pointer.split(marker, 1)[1]
        return f"tool:{name}/{rest.split('/', 1)[0]}"
    return f"tool:{name}"


def _sorted_key(pointer: str) -> bool:
    """Lists whose order carries no meaning: union members, enums and required names."""
    last = pointer.rsplit("/", 1)[-1]
    return (last in UNION_KEYS or last in ("enum", "required")) and _schema_context(
        pointer.rpartition("/")[0]
    ) == "schema"


def _comparable(pointer: str, value: Any, semantic: bool = False) -> Any:
    """Normalize order-insensitive lists so a reordering is not a contract change."""
    if isinstance(value, Mapping):
        return {
            key: _comparable(_child(pointer, key), item, semantic)
            for key, item in value.items()
            if not semantic or _schema_context(_child(pointer, key)) != "presentation"
        }
    if isinstance(value, list):
        items = [
            _comparable(f"{pointer}/{index}", item, semantic) for index, item in enumerate(value)
        ]
        if _sorted_key(pointer):
            return sorted(_canonical(item) for item in items)
        return items
    return value


def _order_cases(order: Mapping[str, Any]) -> list[dict]:
    cases = []
    for family in FAMILIES:
        expected = order["reference"].get(family)
        actual = order["candidate"].get(family)
        if not isinstance(expected, list) or not isinstance(actual, list):
            continue
        if expected == actual:
            continue
        shared = [name for name in expected if name in actual]
        moved = [name for name in shared if actual.index(name) != expected.index(name)]
        cases.append(
            {
                "id": f"order:{family}",
                "kind": "order",
                "family": family,
                "verdict": "DIFFERENT",
                "proves": "listing-order-only",
                "missing": [name for name in expected if name not in actual],
                "extra": [name for name in actual if name not in expected],
                "moved": moved,
                "reference": list(expected),
                "candidate": list(actual),
            }
        )
    return cases


def _page_cases(
    coverage: Mapping[str, Any],
    pages: Mapping[str, Any],
) -> list[dict]:
    cases = []
    for family in FAMILIES:
        expected = pages["reference"].get(family)
        actual = pages["candidate"].get(family)
        for side, value, advertised in (
            ("reference", expected, coverage[family]["reference"]),
            ("candidate", actual, coverage[family]["candidate"]),
        ):
            if not isinstance(value, list):
                continue
            if not all(isinstance(item, int) for item in value) or sum(value) == advertised:
                continue
            cases.append(
                {
                    "id": f"page:{family}#{side}",
                    "kind": "page",
                    "family": family,
                    "side": side,
                    "verdict": "INCONSISTENT",
                    "pages": list(value),
                    "advertised": advertised,
                    "detail": "the advertised page totals do not add up to the entries published",
                }
            )
        if not isinstance(expected, list) or not isinstance(actual, list):
            continue
        if expected == actual:
            continue
        cases.append(
            {
                "id": f"page:{family}",
                "kind": "page",
                "family": family,
                "verdict": "DIFFERENT",
                "reference": list(expected),
                "candidate": list(actual),
            }
        )
    return cases


def _negotiation_cases(initialize: Mapping[str, Any]) -> list[dict]:
    expected = initialize["reference"]
    actual = initialize["candidate"]
    if not isinstance(expected, Mapping) or not isinstance(actual, Mapping):
        if not expected and not actual:
            return []
        return [
            {
                "id": "negotiation#initialize",
                "kind": "negotiation",
                "verdict": "UNKNOWN",
                "detail": "one side advertises no initialize result to compare",
            }
        ]
    cases = []
    for difference in _field_differences(expected, actual, owner="initialize"):
        cases.append(
            {
                "id": f"negotiation{difference['pointer'] or '#'}",
                "kind": "negotiation",
                "pointer": difference["pointer"],
                "verdict": "DIFFERENT",
                "reference": difference["reference"],
                "candidate": difference["candidate"],
                "fieldFingerprint": difference["fieldFingerprint"],
            }
        )
    return cases


def _obligation_cases(
    reference: Mapping[str, Any],
    candidate: Mapping[str, Any],
    evidence: Mapping[str, str],
) -> list[dict]:
    expected = _family(reference, "tools")
    actual = _family(candidate, "tools")
    cases = []
    for name in sorted(set(expected) | set(actual)):
        expected_tool = expected.get(name)
        actual_tool = actual.get(name)
        schema_evidence = {
            "reference": {
                "inputSchema": isinstance(_properties_source(expected_tool), Mapping),
                "outputSchema": isinstance(
                    expected_tool.get("outputSchema")
                    if isinstance(expected_tool, Mapping)
                    else None,
                    Mapping,
                ),
            },
            "candidate": {
                "inputSchema": isinstance(_properties_source(actual_tool), Mapping),
                "outputSchema": isinstance(
                    actual_tool.get("outputSchema") if isinstance(actual_tool, Mapping) else None,
                    Mapping,
                ),
            },
        }
        for aspect in ASPECTS:
            identifier = f"obligation:{aspect}#{name}"
            cases.append(
                {
                    "id": identifier,
                    "kind": "obligation",
                    "aspect": aspect,
                    "family": "tools",
                    "name": name,
                    "status": evidence.get(identifier, UNVERIFIED),
                    "certifiedBySchema": False,
                    "detail": _aspect_detail(aspect),
                    "schemaEvidence": schema_evidence,
                }
            )
    return cases


def _family_obligation_cases(
    reference: Mapping[str, Any],
    candidate: Mapping[str, Any],
    evidence: Mapping[str, str],
) -> list[dict]:
    """Prompts and resources carry their own unproven payloads, not only tool calls."""
    cases = []
    for family, kind, aspect in (
        ("prompts", "prompt", "prompt"),
        ("resources", "resource", "resource"),
    ):
        expected = _family(reference, family)
        actual = _family(candidate, family)
        for name in sorted(set(expected) | set(actual)):
            identifier = f"obligation:{aspect}#{name}"
            cases.append(
                {
                    "id": identifier,
                    "kind": "obligation",
                    "aspect": aspect,
                    "family": family,
                    "name": name,
                    "status": evidence.get(identifier, UNVERIFIED),
                    "certifiedBySchema": False,
                    "detail": (
                        "the rendered prompt messages, their roles and their text"
                        if kind == "prompt"
                        else "the bytes, mimeType and update behavior of the resource read"
                    ),
                }
            )
    return cases


def _probe_cases(
    reference: Mapping[str, Any],
    candidate: Mapping[str, Any],
    evidence: Mapping[str, str],
) -> list[dict]:
    """Name the call a later driver has to make, one probe per declared property.

    Every probe is a plan, not a result: without an executed record for its exact id
    it stays ``UNVERIFIED``. A schema can name a rejection rule; only the run can show
    the value is actually rejected.
    """
    expected = _family(reference, "tools")
    actual = _family(candidate, "tools")
    cases = {}
    for side, tools in (("reference", expected), ("candidate", actual)):
        for name, tool in tools.items():
            schema = _properties_source(tool)
            if not isinstance(schema, Mapping):
                continue
            properties = schema.get("properties")
            if not isinstance(properties, Mapping):
                continue
            required = _required(tool)
            for parameter, definition in properties.items():
                for probe in _parameter_probes(
                    name, parameter, definition, parameter in required, evidence
                ):
                    row = cases.setdefault(probe["id"], {**probe, "declaredBy": []})
                    row["declaredBy"].append(side)
    return list(cases.values())


def _parameter_probes(
    tool: str,
    parameter: str,
    schema: Any,
    required: bool,
    evidence: Mapping[str, str],
) -> list[dict]:
    probes: list[dict] = []
    identifier = f"tool:{tool}/{parameter}"
    if required:
        probes.append(
            _probe(
                f"{identifier}/missing-required",
                "invalid",
                "missing-required",
                "call the operation without this required argument",
            )
        )
    else:
        probes.append(
            _probe(
                f"{identifier}/omitted",
                "invalid",
                "omitted",
                "call the operation and omit this optional argument",
            )
        )
    declared = _accepted_types(schema)
    for wrong in _type_mismatches(declared):
        probes.append(
            _probe(
                f"{identifier}/rejects:{wrong}",
                "invalid",
                f"rejects:{wrong}",
                f"pass {wrong} where {', '.join(declared)} is declared",
            )
        )
    for keyword, value in _boundaries(schema):
        for probe_value in _boundary_values(keyword, value):
            probes.append(
                _probe(
                    f"{identifier}/boundary:{keyword}={probe_value}",
                    "boundary",
                    f"boundary:{keyword}={probe_value}",
                    f"send {keyword}={value} with a value of {probe_value}",
                )
            )
        probes.append(
            _probe(
                f"{identifier}/inside:{keyword}={value}",
                "boundary",
                f"inside:{keyword}={value}",
                f"send {keyword}={value} with a value at the declared limit",
            )
        )
    for value in _enum_values(schema):
        probes.append(
            _probe(
                f"{identifier}/enum:{_literal(value)}",
                "boundary",
                f"enum:{_literal(value)}",
                "send this accepted value",
            )
        )
    probes.append(
        _probe(
            f"{identifier}/equivalence:valid",
            "equivalence",
            "equivalence:valid",
            "send an accepted value and compare the returned payload with the reference",
        )
    )
    for probe in probes:
        probe["status"] = evidence.get(probe["id"], UNVERIFIED)
        probe["certifiedBySchema"] = False
    return probes


def _probe(identifier: str, kind: str, label: str, plan: str) -> dict:
    return {
        "id": identifier,
        "kind": "probe",
        "probeKind": kind,
        "label": label,
        "plan": plan,
    }


def _accepted_types(schema: Any) -> list[str]:
    return _branch_types(schema) or ["any"]


def _type_mismatches(declared: list[str]) -> list[str]:
    """Near-miss values a declared type should refuse; only a run proves that it does.

    The list stays short on purpose: one wrong scalar, one wrong structured value and
    ``null`` where it is not admitted. A full cross product of JSON types would pad the
    case set without adding a decision.
    """
    if "any" in declared:
        return []
    wanted = ["string", "integer", "array", "null"]
    found: list[str] = []
    for wrong in wanted:
        if _compatible(wrong, declared):
            continue
        found.append(wrong)
    return found


def _compatible(probe_type: str, declared: list[str]) -> bool:
    if "any" in declared or probe_type in declared:
        return True
    return probe_type == "integer" and "number" in declared


def _boundaries(schema: Any) -> list[tuple[str, Any]]:
    if not isinstance(schema, Mapping):
        return []
    found = []
    for keyword in PROBE_BOUNDARIES:
        value = schema.get(keyword)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            found.append((keyword, value))
    return found


def _boundary_values(keyword: str, value: Any) -> list[Any]:
    """The value that should cross the declared limit, one step out or exactly on it."""
    maker = PROBE_BOUNDARIES[keyword]
    produced = maker(value)
    if produced == value and keyword in ("exclusiveMinimum", "exclusiveMaximum"):
        return [value]
    if produced == value:
        return []
    return [produced]


def _properties_source(tool: Any) -> Any:
    return tool.get("inputSchema") if isinstance(tool, Mapping) else None


def _aspect_detail(aspect: str) -> str:
    if aspect == "behavior":
        return "what the operation does with the same arguments; no schema states this"
    if aspect == "return":
        return (
            "the payload and side effects a call produces; an outputSchema declares "
            "shape, not values"
        )
    return (
        "the error a call raises and the frames a consumer sees; no MCP schema covers error frames"
    )


def _ecosystem_cases(
    reference: Mapping[str, Any],
    candidate: Mapping[str, Any],
    evidence: Mapping[str, str],
) -> list[dict]:
    expected = _family(reference, "tools")
    actual = _family(candidate, "tools")
    desktop = sorted(
        name for name in expected.keys() | actual.keys() if name.startswith(DESKTOP_PREFIXES)
    )
    cases = []
    for rid, (released_asset, native_asset) in DEBUGGER_ASSETS.items():
        identifier = f"obligation:rid#{rid}"
        cases.append(
            {
                "id": identifier,
                "kind": "obligation",
                "aspect": "rid",
                "family": "ecosystem",
                "name": rid,
                "debuggerAssets": {"reference": released_asset, "candidate": native_asset},
                "sources": [
                    "v0.23.17:src/netcoredbg_mcp/setup/netcoredbg.py:_detect_platform",
                    "host/NetCoreDbg.Mcp.Stateless/NativeSetup.cs:CurrentAsset",
                ],
                "status": evidence.get(identifier, UNVERIFIED),
                "certifiedBySchema": False,
                "detail": (
                    "Server platform to qualify. Debugger asset selection is a source observation, "
                    "not a verified native, translated or manual installation."
                ),
            }
        )
    if not desktop:
        return cases
    for label in ("windows-desktop", *FRAMEWORKS):
        aspect = "platform" if label == "windows-desktop" else "framework"
        identifier = f"obligation:{aspect}#{label}"
        cases.append(
            {
                "id": identifier,
                "kind": "obligation",
                "aspect": aspect,
                "family": "ecosystem",
                "name": label,
                "tools": desktop,
                "applicablePlatform": "windows-x64",
                "otherPlatforms": "Verify negotiated absence or refusal without desktop actions.",
                "source": "README.md:Desktop UI",
                "status": evidence.get(identifier, UNVERIFIED),
                "certifiedBySchema": False,
                "detail": f"{label} behavior is not stated by any tool schema",
            }
        )
    return cases


def _summary(
    anchors: list[dict],
    cases: list[dict],
    schema_verdicts: dict[str, int],
    reference: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> dict:
    obligations = {"pass": 0, "fail": 0, "unverified": 0}
    for case in cases:
        if case["kind"] == "obligation":
            status = case.get("status", UNVERIFIED)
            if status == PASS:
                obligations["pass"] += 1
            elif status == FAIL:
                obligations["fail"] += 1
            else:
                obligations["unverified"] += 1
    return {
        "anchors": len(anchors),
        "parameters": {
            "reference": _parameter_total(_family(reference, "tools")),
            "candidate": _parameter_total(_family(candidate, "tools")),
        },
        "cases": len(cases),
        "schemaVerdicts": schema_verdicts,
        "obligations": obligations,
    }


def _parameter_total(tools: Mapping[str, Any]) -> int:
    total = 0
    for tool in tools.values():
        schema = _properties_source(tool)
        if isinstance(schema, Mapping):
            properties = schema.get("properties")
            total += len(properties) if isinstance(properties, Mapping) else 0
    return total


def _product_reasons(cases: list[dict]) -> list[dict]:
    groups: dict[str, list[str]] = {}
    for case in cases:
        code = _reason_code(case)
        if code:
            groups.setdefault(code, []).append(case["id"])

    return [
        {"code": code, "count": len(groups[code]), "examples": sorted(groups[code])[:5]}
        for code in sorted(groups)
    ]


def _reason_code(case: Mapping[str, Any]) -> str | None:
    kind = case["kind"]
    if kind == "absence":
        return (
            "missing_operation"
            if case["classification"] == "operation_absent"
            else "missing_profile"
        )
    if kind == "coverage":
        return "extra_operation"
    if kind == "schema":
        return (
            "schema_difference"
            if case["verdict"] == "DIFFERENT"
            else ("schema_unknown" if case["verdict"] == "UNKNOWN" else None)
        )
    if kind == "order":
        return "order_difference"
    if kind == "page":
        return "page_difference"
    if kind == "negotiation":
        return "negotiation_difference"
    if kind == "probe" and case.get("status") != PASS:
        return "failed_probe" if case.get("status") == FAIL else "unverified_probe"
    if kind == "obligation":
        if case.get("status") == FAIL:
            return "failed_obligation"
        if case.get("status") != PASS:
            return "unverified_obligation"
    return None


def _jsonable(value: Any) -> Any:
    if value is ABSENT:
        return dict(ABSENT)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return repr(value)


def _literal(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    return _canonical(_jsonable(value))


def _canonical(value: Any) -> str:
    return json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()
