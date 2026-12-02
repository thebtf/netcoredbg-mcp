"""Compare MCP reference documents by JSON Pointer, reporting changed arrays as a unit."""

from __future__ import annotations

import copy
from typing import Any

REMOVED_TOOL_CONTROL = "get_debug_state"
REQUIRED_LIST_CONTROL_TOOL = "find_code_symbol"
REQUIRED_LIST_CONTROL_FIELD = "name"


def differences(expected: Any, actual: Any) -> list[str]:
    """Return the sorted JSON Pointers where `actual` departs from `expected`.

    A difference at the document root is reported as the empty pointer.
    """
    found: list[str] = []
    _compare(expected, actual, "", found)
    return sorted(found)


def verify_negative_controls(catalog: dict[str, Any]) -> tuple[str, str]:
    """Prove the comparator names a lost tool and a narrowed required list.

    Both controls run on their own disposable deep copies, so the given catalog
    is never a mutation target. Returns the two reported pointers in that order:
    the removed tool, then the changed required list.
    """
    tools = catalog.get("tools")
    if not isinstance(tools, dict):
        raise ValueError("catalog['tools'] must be an object")
    if REMOVED_TOOL_CONTROL not in tools:
        raise ValueError(f"catalog['tools'] has no {REMOVED_TOOL_CONTROL!r} tool")

    control_tool = tools.get(REQUIRED_LIST_CONTROL_TOOL)
    if not isinstance(control_tool, dict):
        raise ValueError(f"catalog['tools'] has no {REQUIRED_LIST_CONTROL_TOOL!r} tool")
    schema = control_tool.get("inputSchema")
    if not isinstance(schema, dict):
        raise ValueError(f"{REQUIRED_LIST_CONTROL_TOOL!r} has no inputSchema object")
    required = schema.get("required")
    if not isinstance(required, list) or REQUIRED_LIST_CONTROL_FIELD not in required:
        raise ValueError(
            f"{REQUIRED_LIST_CONTROL_TOOL!r} inputSchema.required has no "
            f"{REQUIRED_LIST_CONTROL_FIELD!r} field"
        )

    without_tool = copy.deepcopy(catalog)
    del without_tool["tools"][REMOVED_TOOL_CONTROL]
    removed_tool_path = f"/tools/{_escape(REMOVED_TOOL_CONTROL)}"
    _require_exact_diff(differences(catalog, without_tool), [removed_tool_path], "removed tool")

    without_required = copy.deepcopy(catalog)
    without_required["tools"][REQUIRED_LIST_CONTROL_TOOL]["inputSchema"]["required"] = [
        field for field in required if field != REQUIRED_LIST_CONTROL_FIELD
    ]
    required_path = f"/tools/{_escape(REQUIRED_LIST_CONTROL_TOOL)}/inputSchema/required"
    _require_exact_diff(
        differences(catalog, without_required),
        [required_path],
        "narrowed required list",
    )
    return removed_tool_path, required_path


def _require_exact_diff(found: list[str], expected: list[str], label: str) -> None:
    if found != expected:
        raise AssertionError(f"{label}: expected {expected}, got {found}")


def _compare(expected: Any, actual: Any, pointer: str, found: list[str]) -> None:
    if type(expected) is not type(actual):
        found.append(pointer)
        return

    if isinstance(expected, dict):
        for key in sorted(expected.keys() | actual.keys()):
            child = f"{pointer}/{_escape(key)}"
            if key not in expected or key not in actual:
                found.append(child)
                continue
            _compare(expected[key], actual[key], child, found)
        return

    if isinstance(expected, list):
        if len(expected) != len(actual) or any(
            differences(left, right) for left, right in zip(expected, actual)
        ):
            found.append(pointer)
        return

    if expected != actual:
        found.append(pointer)


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")
