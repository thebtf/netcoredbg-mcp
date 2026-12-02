"""Focused checks for the installed-reference catalog comparator.

The sample mirrors the captured catalog layout (`initialize`, `tools`,
`prompts`, `resources`, `resourceTemplates`, `order`, `pages`) so the negative
controls run against the same shape the real reference uses.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from tests.installed_reference_compare import differences, verify_negative_controls


def _catalog() -> dict[str, Any]:
    return {
        "initialize": {
            "protocolVersion": "2025-06-18",
            "serverInfo": {"name": "netcoredbg-mcp", "version": "0.23.17"},
            "capabilities": {"tools": {"listChanged": False}},
        },
        "tools": {
            "get_debug_state": {
                "name": "get_debug_state",
                "description": "Current session state.",
                "inputSchema": {"type": "object", "properties": {}, "required": []},
                "annotations": {"readOnlyHint": True},
            },
            "find_code_symbol": {
                "name": "find_code_symbol",
                "description": "Find a C# symbol definition by name and optional kind.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "kind": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    },
                    "required": ["name"],
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
        },
        "prompts": {
            "debug_workflow": {
                "name": "debug_workflow",
                "description": "Step-by-step debug walkthrough.",
                "arguments": [{"name": "language", "required": False}],
            }
        },
        "resources": {
            "state://current": {"uri": "state://current", "mimeType": "application/json"}
        },
        "resourceTemplates": {
            "source://{path}": {"uriTemplate": "source://{path}", "mimeType": "text/plain"}
        },
        "order": {"tools": ["get_debug_state", "find_code_symbol"]},
        "pages": {"tools": [2], "prompts": [1]},
    }


def _with_enum(values: list[Any], key: str = "flag") -> dict[str, Any]:
    schema: dict[str, Any] = {
        "tools": {"t": {"inputSchema": {"properties": {key: {"enum": values}}}}}
    }
    return schema


def test_differences_nested_schema_change_reports_pointer() -> None:
    expected = _catalog()
    actual = deepcopy(expected)
    actual["tools"]["find_code_symbol"]["inputSchema"]["properties"]["kind"]["anyOf"][0]["type"] = (
        "integer"
    )

    assert differences(expected, actual) == [
        "/tools/find_code_symbol/inputSchema/properties/kind/anyOf"
    ]


def test_differences_bool_versus_integer_reports_pointer() -> None:
    expected = {"tools": {"get_debug_state": {"annotations": {"readOnlyHint": True}}}}
    actual = {"tools": {"get_debug_state": {"annotations": {"readOnlyHint": 1}}}}

    assert differences(expected, actual) == ["/tools/get_debug_state/annotations/readOnlyHint"]


def test_differences_bool_versus_integer_inside_list_reports_list_pointer() -> None:
    path = "/tools/t/inputSchema/properties/flag/enum"

    assert differences(_with_enum([True]), _with_enum([1])) == [path]


def test_differences_integer_versus_float_inside_list_reports_list_pointer() -> None:
    path = "/tools/t/inputSchema/properties/n/enum"

    assert differences(_with_enum([1], "n"), _with_enum([1.0], "n")) == [path]


def test_differences_nested_list_member_change_reports_outer_list_pointer() -> None:
    expected: dict[str, Any] = {
        "tools": {"t": {"inputSchema": {"anyOf": [{"enum": [1, 2]}, {"type": "null"}]}}}
    }
    actual = deepcopy(expected)
    actual["tools"]["t"]["inputSchema"]["anyOf"][0]["enum"] = [1, 3]

    assert differences(expected, actual) == ["/tools/t/inputSchema/anyOf"]


def test_differences_escaped_key_reports_single_pointer() -> None:
    expected = {"resources": {"a~b/c": {"mimeType": "text/plain"}}}
    actual = {"resources": {"a~b/c": {"mimeType": "application/json"}}}

    assert differences(expected, actual) == ["/resources/a~0b~1c/mimeType"]


def test_differences_removed_and_added_tool_report_tool_pointers() -> None:
    expected = _catalog()
    actual = deepcopy(expected)
    del actual["tools"]["get_debug_state"]
    actual["tools"]["extra_tool"] = {"name": "extra_tool", "inputSchema": {"type": "object"}}

    assert differences(expected, actual) == ["/tools/extra_tool", "/tools/get_debug_state"]


def test_differences_narrowed_required_list_reports_list_pointer() -> None:
    expected = _catalog()
    actual = deepcopy(expected)
    actual["tools"]["find_code_symbol"]["inputSchema"]["required"] = []

    assert differences(expected, actual) == ["/tools/find_code_symbol/inputSchema/required"]


def test_differences_identical_catalog_is_empty() -> None:
    catalog = _catalog()

    assert differences(catalog, deepcopy(catalog)) == []


def test_verify_negative_controls_returns_both_paths() -> None:
    catalog = _catalog()

    assert verify_negative_controls(catalog) == (
        "/tools/get_debug_state",
        "/tools/find_code_symbol/inputSchema/required",
    )


def test_verify_negative_controls_leaves_catalog_untouched() -> None:
    catalog = _catalog()
    before = deepcopy(catalog)

    verify_negative_controls(catalog)

    assert differences(before, catalog) == []


def test_verify_negative_controls_rejects_tool_without_required_field() -> None:
    catalog = _catalog()
    catalog["tools"]["find_code_symbol"]["inputSchema"]["required"] = ["kind"]

    with pytest.raises(ValueError, match="required"):
        verify_negative_controls(catalog)
