"""Runtime smoke operation adapters."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, cast

from ..ui import provider_text
from ..ui.focus import assert_focus
from ..ui.grid import (
    assert_grid_range,
    assert_grid_rows,
    click_grid_row,
    double_click_grid_row,
    ensure_grid_row_visible,
    read_grid_selected_rows,
    read_grid_state,
    right_click_grid_row,
    select_grid_range,
    select_grid_row,
    select_grid_rows_by_identities,
    snapshot_grid,
)
from ..ui.key_sequence import run_scoped_key_sequence
from ..ui.list_items import invoke_list_item, toggle_list_item_child
from ..ui.text import assert_text_selection, read_textbox_state

BackendProvider = Callable[[], Awaitable[Any]]
OperationAdapterMap = dict[str, Callable[..., Awaitable[dict[str, Any]]]]
STATE_CHANGE_SETTLE_SECONDS = 0.5
SELECTED_PAYLOAD_SETTLE_ATTEMPTS = 10
SELECTED_PAYLOAD_SETTLE_INTERVAL_SECONDS = 0.1


def ui_operation_adapters(
    ensure_ui_connected: BackendProvider,
    *,
    observation_ui_connected: BackendProvider | None = None,
    session: Any | None = None,
) -> OperationAdapterMap:
    """Build runtime smoke UI operation adapters."""
    observation_provider = observation_ui_connected or ensure_ui_connected

    async def ensure_connected(**_: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        return {
            "status": "PASS",
            "reason": "ui backend connected",
            "backend": type(backend).__name__,
        }

    async def disconnect(**_: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        disconnect_backend = getattr(backend, "disconnect", None)
        if not callable(disconnect_backend):
            return _adapter_blocked("ui.disconnect", "UI backend has no disconnect operation")
        await disconnect_backend()
        return {
            "status": "PASS",
            "reason": "ui backend disconnected",
            "backend": type(backend).__name__,
        }

    async def grid_snapshot(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        return await snapshot_grid(
            backend,
            _selector(args),
            rows=args.get("rows"),
            columns=args.get("columns"),
        )

    async def grid_get_state(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        return await read_grid_state(
            backend,
            _selector(args),
            rows=args.get("rows"),
            columns=args.get("columns"),
            identity=dict(args.get("identity") or {}),
        )

    async def grid_viewport(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        identity = dict(args.get("identity") or {})
        rows = dict(args.get("rows") or {})
        expect = dict(args.get("expect") or {})
        columns = _viewport_columns(identity)
        result = await snapshot_grid(backend, selector, rows=rows, columns=columns)
        if _is_non_pass_result(result):
            return cast(dict[str, Any], result)
        if not isinstance(result, Mapping):
            return _viewport_blocked(
                reason="grid viewport snapshot returned non-object result",
                selector=selector,
            )
        visible_rows = result.get("visible_rows")
        if not isinstance(visible_rows, list):
            return _viewport_blocked(
                reason="grid viewport visible row evidence unavailable",
                selector=selector,
            )
        viewport_bounds = await _viewport_bounds_from_backend(backend, selector)
        visible_rows = _rows_inside_viewport(visible_rows, viewport_bounds)

        selected_rows = _selected_viewport_rows_from_visible(visible_rows, identity)
        if expect.get("selected_payload_preserved") is True and not selected_rows:
            selected_rows, blocked = await _selected_viewport_rows_from_backend(
                backend,
                selector,
                identity,
            )
            if blocked is not None:
                return blocked

        return {
            "status": "PASS",
            "snapshot": _viewport_snapshot_from_rows(
                result,
                visible_rows=visible_rows,
                selected_rows=selected_rows,
                identity=identity,
            ),
            "phase": args.get("phase"),
            "probe_name": args.get("probe_name"),
        }

    async def grid_select_range(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        return await select_grid_range(
            backend,
            _selector(args),
            int(args["start_index"]),
            int(args["end_index"]),
        )

    async def grid_assert_range(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        return await assert_grid_range(
            backend,
            _selector(args),
            int(args["start_index"]),
            int(args["end_index"]),
        )

    async def grid_select_row(**args: Any) -> dict[str, Any]:
        row_index, row_key, blocked = _grid_row_request(
            args.get("row"),
            adapter="ui.grid.select_row",
        )
        if blocked is not None:
            return blocked
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        return await select_grid_row(
            backend,
            _selector(args),
            row_index=row_index,
            row_key=row_key,
            rows=args.get("rows"),
            columns=args.get("columns"),
            identity=dict(args.get("identity") or {}),
            ensure_visible=args.get("ensure_visible") is True,
            max_scrolls=args.get("max_scrolls"),
            scroll_settle_ms=args.get("scroll_settle_ms"),
        )

    async def grid_ensure_visible(**args: Any) -> dict[str, Any]:
        row_index, row_key, blocked = _grid_row_request(
            args.get("row"),
            adapter="ui.grid.ensure_visible",
        )
        if blocked is not None:
            return blocked
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        return await ensure_grid_row_visible(
            backend,
            _selector(args),
            row_index=row_index,
            row_key=row_key,
            rows=args.get("rows"),
            columns=args.get("columns"),
            identity=dict(args.get("identity") or {}),
            max_scrolls=args.get("max_scrolls"),
            scroll_settle_ms=args.get("scroll_settle_ms"),
        )

    async def grid_click_row(**args: Any) -> dict[str, Any]:
        row_index, row_key, blocked = _grid_row_request(
            args.get("row"),
            adapter="ui.grid.click_row",
        )
        if blocked is not None:
            return blocked
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        return await click_grid_row(
            backend,
            _selector(args),
            row_index=row_index,
            row_key=row_key,
            column=args.get("column"),
            rows=args.get("rows"),
            columns=args.get("columns"),
            identity=dict(args.get("identity") or {}),
            ensure_visible=args.get("ensure_visible") is True,
            max_scrolls=args.get("max_scrolls"),
            scroll_settle_ms=args.get("scroll_settle_ms"),
        )

    async def grid_right_click_row(**args: Any) -> dict[str, Any]:
        row_index, row_key, blocked = _grid_row_request(
            args.get("row"),
            adapter="ui.grid.right_click_row",
        )
        if blocked is not None:
            return blocked
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        return await right_click_grid_row(
            backend,
            _selector(args),
            row_index=row_index,
            row_key=row_key,
            column=args.get("column"),
            rows=args.get("rows"),
            columns=args.get("columns"),
            identity=dict(args.get("identity") or {}),
            ensure_visible=args.get("ensure_visible") is True,
            max_scrolls=args.get("max_scrolls"),
            scroll_settle_ms=args.get("scroll_settle_ms"),
        )

    async def grid_double_click_row(**args: Any) -> dict[str, Any]:
        row_index, row_key, blocked = _grid_row_request(
            args.get("row"),
            adapter="ui.grid.double_click_row",
        )
        if blocked is not None:
            return blocked
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        return await double_click_grid_row(
            backend,
            _selector(args),
            row_index=row_index,
            row_key=row_key,
            column=args.get("column"),
            rows=args.get("rows"),
            columns=args.get("columns"),
            identity=dict(args.get("identity") or {}),
            ensure_visible=args.get("ensure_visible") is True,
            max_scrolls=args.get("max_scrolls"),
            scroll_settle_ms=args.get("scroll_settle_ms"),
        )

    async def grid_select_indices(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        indices, blocked = _grid_selection_indices(args.get("indices"))
        if blocked is not None:
            return blocked
        if not indices:
            return _adapter_blocked(
                "ui.grid.select_indices",
                "indices list cannot be empty",
            )
        grid_select_range = getattr(backend, "grid_select_range", None)
        contiguous_range = _contiguous_index_range(indices)
        if contiguous_range is not None and callable(grid_select_range):
            start_index, end_index = contiguous_range
            try:
                result = await grid_select_range(selector, start_index, end_index)
            except Exception as exc:
                return _adapter_blocked("ui.grid.select_indices", str(exc))
            if not isinstance(result, dict):
                return _adapter_blocked(
                    "ui.grid.select_indices",
                    "grid_select_range returned non-object result",
                )
            selected = dict(result)
            selected.setdefault("status", "PASS")
            selected["selector"] = selector
            selected["selected_indices"] = indices
            selected["selected_count"] = len(indices)
            return selected
        automation_id = selector.get("automation_id") or selector.get("automationId")
        if not automation_id:
            return _adapter_blocked(
                "ui.grid.select_indices",
                "grid selection requires an automation_id selector",
            )
        multi_select = getattr(backend, "multi_select", None)
        if not callable(multi_select):
            return _adapter_blocked(
                "ui.grid.select_indices",
                "multi-select backend capability unavailable",
            )
        try:
            selected_count = await multi_select(str(automation_id), indices)
        except Exception as exc:
            return _adapter_blocked("ui.grid.select_indices", str(exc))
        if selected_count < len(indices):
            return {
                **_adapter_blocked(
                    "ui.grid.select_indices",
                    "multi-select backend did not select all requested rows",
                ),
                "selected_count": selected_count,
                "requested_indices": indices,
            }
        return {
            "status": "PASS",
            "selector": selector,
            "selected_indices": indices,
            "selected_count": selected_count,
        }

    async def grid_select_identities(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        raw_row_identities = args.get("row_identities")
        if not isinstance(raw_row_identities, list) or not raw_row_identities:
            return _adapter_blocked(
                "ui.grid.select_identities",
                "row_identities list cannot be empty",
            )
        row_identities = [str(item).strip() for item in raw_row_identities]
        if any(not item for item in row_identities):
            return _adapter_blocked(
                "ui.grid.select_identities",
                "row_identities list cannot contain empty values",
            )
        return await select_grid_rows_by_identities(
            backend,
            _selector(args),
            row_identities,
            rows=args.get("rows"),
            columns=args.get("columns"),
            identity=dict(args.get("identity") or {}),
        )

    async def grid_assert_rows(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        return await assert_grid_rows(
            backend,
            _selector(args),
            list(args["rows"]),
            columns=args.get("columns"),
        )

    async def list_invoke(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        result = await invoke_list_item(
            backend,
            _selector(args),
            item=dict(args["item"]),
            invoke=str(args.get("invoke", "default")),
        )
        return await _settle_after_state_change(result)

    async def list_toggle_child(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        result = await toggle_list_item_child(
            backend,
            _selector(args),
            item=dict(args["item"]),
            child=dict(args["child"]),
            target_state=args.get("target_state"),
        )
        return await _settle_after_state_change(result)

    async def focus_assert(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        return await assert_focus(backend, _selector(args))

    async def get_property(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        property_name = str(args.get("property_name") or args.get("property") or "")
        text_properties = {"text", "value", "valuetext"}
        if property_name.lower() in text_properties:
            try:
                result = await backend.extract_text(**_selector_kwargs(selector))
            except Exception as exc:
                return _adapter_blocked("ui.get_property", str(exc))
            if _is_selector_miss(result):
                return _selector_blocked(selector, result=result)
            if not _is_backend_success(result):
                return _backend_failure_result(result, operation="ui.get_property")
            return {
                "status": "PASS",
                "property": property_name,
                "value": str(result.get("text", "")),
                "result": _bounded_ui_result(result),
            }

        try:
            result = await backend.find_element(**_selector_kwargs(selector))
        except Exception as exc:
            return _adapter_blocked("ui.get_property", str(exc))
        if _is_selector_miss(result):
            return _selector_blocked(selector, result=result)
        if not _is_backend_success(result):
            return _backend_failure_result(result, operation="ui.get_property")
        property_keys = {
            "automationid": "automationId",
            "automation_id": "automationId",
            "name": "name",
            "controltype": "controlType",
            "control_type": "controlType",
            "classname": "className",
            "class_name": "className",
        }
        key = property_keys.get(property_name.lower(), property_name)
        return {
            "status": "PASS",
            "property": property_name,
            "value": result.get(key),
            "result": _bounded_ui_result(result),
        }

    async def click(*, app_dispatch_only: bool = False, **args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        method = (
            getattr(backend, "invoke_element_app_dispatch", None)
            if app_dispatch_only
            else backend.invoke_element
        )
        if not callable(method):
            return _adapter_blocked(
                "ui.click", "UI backend has no app-dispatch-only invoke operation"
            )
        try:
            result = await method(**_selector_kwargs(selector))
        except Exception as exc:
            blocked = {"status": "BLOCKED", "reason": str(exc)}
            if app_dispatch_only:
                blocked["providerOutcome"] = "unknown"
            if not app_dispatch_only and _is_selector_miss(blocked):
                return _selector_blocked(selector, result=blocked)
            return {
                "status": "BLOCKED",
                "reason": (
                    "app-dispatch failed; provider outcome may be unknown"
                    if app_dispatch_only else str(exc)
                ),
                "requested": {"selector": selector},
                "accepted": {
                    "backend": "connected UI backend supporting ui.click via invoke_element"
                },
                "next_step": "Inspect UI backend or bridge transport diagnostics.",
                "result": blocked,
            }
        if _is_selector_miss(result) and not (
            isinstance(result, dict) and result.get("providerOutcome") == "unknown"
        ):
            return _selector_blocked(selector, result=_bounded_ui_result(result))
        if not _is_backend_success(result):
            bounded = _bounded_ui_result(result) if isinstance(result, dict) else result
            failed = _backend_failure_result(bounded, operation="ui.click")
            failed["selector"] = selector
            return failed

        bounded = _bounded_ui_result(result)
        if result.get("invoked") is not True:
            return {
                "status": "BLOCKED",
                "reason": "click activation evidence failed",
                "requested": {"clicked": bool(result.get("invoked", False))},
                "accepted": {"clicked": True, "invoked": True},
                "next_step": (
                    "Return positive invoke/click evidence before treating ui.click as successful."
                ),
                "selector": selector,
                "result": bounded,
            }
        output: dict[str, Any] = {
            "status": "PASS",
            "clicked": True,
            "method": str(result.get("method") or "invoke_element"),
            "selector": selector,
            "result": bounded,
        }
        for key in (
            "automationId",
            "automation_id",
            "name",
            "controlType",
            "control_type",
            "className",
            "class_name",
        ):
            if key in result:
                output[key] = result[key]
        return await _settle_after_state_change(output)

    async def click_app_dispatch(**args: Any) -> dict[str, Any]:
        return await click(app_dispatch_only=True, **args)

    async def coordinate_click_variant(
        *,
        args: dict[str, Any],
        adapter_name: str,
        backend_method_name: str,
        click_kind: str,
        clicked_key: str,
    ) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        try:
            result = await backend.find_element(**_selector_kwargs(selector))
        except Exception as exc:
            blocked = {"status": "BLOCKED", "reason": str(exc)}
            # Some backend wrappers surface selector misses as exceptions.
            if _is_selector_miss(blocked):
                return _selector_blocked(selector, result=blocked)
            return {
                "status": "BLOCKED",
                "reason": str(exc),
                "requested": {"selector": selector},
                "accepted": {
                    "backend": f"connected UI backend supporting {adapter_name}",
                },
                "next_step": "Inspect UI backend or bridge transport diagnostics.",
                "result": blocked,
            }
        if not isinstance(result, dict):
            failed = _backend_failure_result(result, operation=adapter_name)
            failed["selector"] = selector
            return failed
        if _is_selector_miss(result):
            return _selector_blocked(selector, result=_bounded_ui_result(result))
        if not _is_backend_success(result):
            failed = _backend_failure_result(_bounded_ui_result(result), operation=adapter_name)
            failed["selector"] = selector
            return failed
        center = _element_center(result)
        if center is None:
            return {
                "status": "BLOCKED",
                "reason": "click target rectangle unavailable",
                "requested": {"selector": selector},
                "accepted": {
                    "rect": "object with x/y/width/height or left/top/right/bottom",
                },
                "next_step": "Return target rectangle evidence before coordinate click.",
                "selector": selector,
                "result": _bounded_ui_result(result),
            }
        click_at = getattr(backend, backend_method_name, None)
        if not callable(click_at):
            blocked = _adapter_blocked(
                adapter_name,
                f"{backend_method_name} backend capability unavailable",
            )
            blocked["selector"] = selector
            return blocked
        x, y = center
        try:
            click_result = click_at(x, y)
            if asyncio.iscoroutine(click_result) or isinstance(click_result, Awaitable):
                await click_result
        except Exception as exc:
            return {
                "status": "BLOCKED",
                "reason": str(exc),
                "requested": {"selector": selector, "position": {"x": x, "y": y}},
                "accepted": {
                    "backend": f"connected UI backend supporting {backend_method_name}",
                },
                "next_step": "Inspect UI backend or bridge transport diagnostics.",
                "selector": selector,
                "result": _bounded_ui_result(result),
            }
        output: dict[str, Any] = {
            "status": "PASS",
            "clicked": True,
            clicked_key: True,
            "click_kind": click_kind,
            "method": backend_method_name,
            "selector": selector,
            "position": {"x": x, "y": y},
            "result": _bounded_ui_result(result),
        }
        for key in (
            "automationId",
            "automation_id",
            "name",
            "controlType",
            "control_type",
            "className",
            "class_name",
        ):
            if key in result:
                output[key] = result[key]
        return await _settle_after_state_change(output)

    async def right_click(**args: Any) -> dict[str, Any]:
        return await coordinate_click_variant(
            args=args,
            adapter_name="ui.right_click",
            backend_method_name="right_click_at",
            click_kind="right",
            clicked_key="right_clicked",
        )

    async def double_click(**args: Any) -> dict[str, Any]:
        return await coordinate_click_variant(
            args=args,
            adapter_name="ui.double_click",
            backend_method_name="double_click_at",
            click_kind="double",
            clicked_key="double_clicked",
        )

    async def find_element(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        try:
            return cast(dict[str, Any], await backend.find_element(**_selector_kwargs(selector)))
        except Exception as exc:
            return _adapter_blocked("ui.find_element", str(exc))

    async def hover(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        hover_element = getattr(backend, "hover_element", None)
        if not callable(hover_element):
            return {
                "status": "BLOCKED",
                "reason": "selector-scoped pointer hover backend capability unavailable",
                "requested": {"adapter": "ui.hover", "selector": selector},
                "accepted": {"backend": "FlaUI hover_element"},
                "next_step": "Use a FlaUI backend that implements selector-scoped pointer hover.",
            }
        try:
            result = await hover_element(
                **_selector_kwargs(selector),
                timeout_ms=args.get("timeout_ms", 5000),
            )
        except Exception as exc:
            return _adapter_blocked("ui.hover", str(exc))
        if not isinstance(result, dict):
            return _adapter_blocked("ui.hover", "hover backend returned non-object result")
        return result

    async def set_focus(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        client = getattr(backend, "client", None)
        if client is not None:
            try:
                result = await client.call("set_focus", _bridge_selector_kwargs(selector))
            except Exception as exc:
                return _adapter_blocked("ui.set_focus", str(exc))
            return result if isinstance(result, dict) else {"status": "PASS", "result": result}
        result = await assert_focus(backend, selector)
        if str(result.get("status", "PASS")).upper() != "PASS":
            return result
        return {"status": "PASS", "focused": True, "result": result}

    async def send_keys_focused(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        keys = str(args.get("keys") or "")
        send_keys = getattr(backend, "send_keys", None)
        if not callable(send_keys):
            return _adapter_blocked(
                "ui.send_keys_focused",
                "focused key input service unavailable",
            )
        result = send_keys(keys)
        if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
            result = await result
        if _is_non_pass_result(result):
            return cast(dict[str, Any], result)
        return {"status": "PASS", "keys": keys, "result": result}

    async def text_assert(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        try:
            text_result = await backend.extract_text(**_selector_kwargs(selector))
        except Exception as exc:
            result = {"status": "BLOCKED", "reason": str(exc)}
            if _is_selector_miss(result):
                return _selector_blocked(selector, result=result)
            return {
                "status": "BLOCKED",
                "reason": str(exc),
                "requested": {"selector": selector},
                "accepted": {"backend": "connected UI backend supporting ui.text.assert"},
                "next_step": "Inspect UI backend or bridge transport diagnostics.",
                "result": result,
            }
        if not isinstance(text_result, dict):
            return {
                "status": "FAIL",
                "matched": False,
                "reason": "text backend returned non-object result",
                "result": text_result,
            }
        backend_status = str(text_result.get("status", "PASS")).upper()
        if backend_status not in {"PASS", "OK", "SUCCESS"}:
            if _is_selector_miss(text_result):
                return _selector_blocked(selector, result=text_result)
            result = dict(text_result)
            result.setdefault("matched", False)
            result.setdefault("result", text_result)
            return result
        text = str(text_result.get("text", ""))
        contains = args.get("contains")
        equals = args.get("equals")
        must_exist = bool(args.get("must_exist", True))
        if must_exist and not text:
            return {
                "status": "FAIL",
                "matched": False,
                "reason": "text target did not exist or had no text",
                "result": text_result,
            }
        if contains is not None and str(contains) not in text:
            return {
                "status": "FAIL",
                "matched": False,
                "reason": "text did not contain expected value",
                "expected": str(contains),
                "actual": text,
            }
        if equals is not None and str(equals) != text:
            return {
                "status": "FAIL",
                "matched": False,
                "reason": "text did not equal expected value",
                "expected": str(equals),
                "actual": text,
            }
        return {"status": "PASS", "matched": True, "text": text, "result": text_result}

    async def text_read(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        try:
            text_result = await backend.extract_text(**_selector_kwargs(selector))
        except Exception as exc:
            result = {"status": "BLOCKED", "reason": str(exc)}
            if _is_selector_miss(result):
                return _selector_blocked(selector, result=result)
            return {
                "status": "BLOCKED",
                "reason": str(exc),
                "requested": {"selector": selector},
                "accepted": {"backend": "connected UI backend supporting ui.text.read"},
                "next_step": "Inspect UI backend or bridge transport diagnostics.",
                "result": result,
            }
        if not isinstance(text_result, dict):
            return {
                "status": "FAIL",
                "reason": "text backend returned non-object result",
                "selector": selector,
                "result": text_result,
            }
        if _is_selector_miss(text_result):
            return _selector_blocked(selector, result=_bounded_text_result(text_result))
        if not _is_backend_success(text_result):
            result = _bounded_text_result(text_result)
            result["status"] = str(text_result.get("status") or "FAIL")
            result["reason"] = str(text_result.get("reason") or "text read failed")
            result["selector"] = selector
            return result
        result = _bounded_text_result(text_result)
        result["status"] = "PASS"
        result["text"] = str(text_result.get("text", ""))
        result["selector"] = selector
        return result

    async def text_get_state(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        return await read_textbox_state(backend, _selector(args))

    async def text_assert_selection(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(observation_provider)
        if isinstance(backend, dict):
            return backend
        selector = _selector(args)
        selection_start = _non_bool_int(args.get("selection_start"))
        selection_end = _non_bool_int(args.get("selection_end"))
        if selection_start is None or selection_end is None:
            return {
                "status": "FAIL",
                "matched": False,
                "reason": "selection_start and selection_end are required",
                "selector": selector,
            }
        return await assert_text_selection(
            backend,
            selector,
            selection_start=selection_start,
            selection_end=selection_end,
        )

    async def text_set_text(**args: Any) -> dict[str, Any]:
        selector = args.get("selector")
        if args.get("replacement_mode") == "provider_value" and isinstance(selector, dict):
            selector = dict(selector)
            for alias, canonical in (
                ("automationId", "automation_id"),
                ("controlType", "control_type"),
            ):
                if alias not in selector:
                    continue
                value = selector.pop(alias)
                if canonical in selector and selector[canonical] != value:
                    return provider_text.blocked("invalid_selector")
                selector[canonical] = value
        return await provider_text.replace_for_session(
            session,
            selector=selector,
            text=args.get("text"),
            replacement_mode=args.get("replacement_mode"),
        )

    async def invoke(*, app_dispatch_only: bool = False, **args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        fallback = None if app_dispatch_only else args.get("fallback_key_sequence")
        selector = _selector(args)
        method = (
            getattr(backend, "invoke_element_app_dispatch", None)
            if app_dispatch_only
            else backend.invoke_element
        )
        if not callable(method):
            return _adapter_blocked(
                "ui.invoke", "UI backend has no app-dispatch-only invoke operation"
            )
        try:
            result = await method(**_selector_kwargs(selector))
            if _is_selector_miss(result) and not (
                isinstance(result, dict) and result.get("providerOutcome") == "unknown"
            ):
                return _selector_blocked(selector, result=result)
            if not _should_use_invoke_fallback(result, fallback):
                return await _settle_after_state_change(result)
            primary_error = str(result.get("reason") or result)
        except Exception as exc:
            if fallback is None:
                result = {"status": "BLOCKED", "reason": str(exc)}
                if app_dispatch_only:
                    result["providerOutcome"] = "unknown"
                if not app_dispatch_only and _is_selector_miss(result):
                    return _selector_blocked(selector, result=result)
                return {
                    "status": "BLOCKED",
                    "reason": (
                        "app-dispatch failed; provider outcome may be unknown"
                        if app_dispatch_only else str(exc)
                    ),
                    "requested": {"selector": selector},
                    "accepted": {"backend": "connected UI backend supporting ui.invoke"},
                    "next_step": "Inspect UI backend or bridge transport diagnostics.",
                    "result": result,
                }
            primary_error = str(exc)

        result = await _invoke_fallback_key_sequence(
            backend,
            fallback,
            primary_error=primary_error,
        )
        return await _settle_after_state_change(result)

    async def invoke_app_dispatch(**args: Any) -> dict[str, Any]:
        return await invoke(app_dispatch_only=True, **args)

    async def drag(**args: Any) -> dict[str, Any]:
        backend = await _backend_or_blocked(ensure_ui_connected)
        if isinstance(backend, dict):
            return backend
        source = dict(args.get("source") or {})
        path = _mapping_list(args.get("path"))
        drop = dict(args.get("drop") or {})
        expect = dict(args.get("expect") or {})
        identity = dict(args.get("identity") or {})
        cancel = dict(args.get("cancel") or {})
        cancel_key = _drag_cancel_key(cancel)
        modifiers = [str(modifier) for modifier in args.get("modifiers") or []]
        speed_ms = _positive_int(args.get("duration_ms"), default=200)
        selected_payload_before: list[dict[str, Any]] = []
        selected_payload_selector = (
            _selector_from_endpoint(source)
            or _selector_from_endpoint(drop)
            or {}
        )
        if expect.get("selected_payload_preserved") is True:
            try:
                selected_payload_before, blocked = await _selected_viewport_rows_from_backend(
                    backend,
                    selected_payload_selector,
                    identity,
                )
            except Exception as exc:
                return _drag_backend_exception_blocked("selected payload preflight", exc)
            if blocked is not None:
                return blocked

        grid_drag_row_to_row = getattr(backend, "grid_drag_row_to_row", None)
        if (
            cancel_key is None
            and callable(grid_drag_row_to_row)
            and _should_use_grid_row_to_row_drag(
            source=source,
            path=path,
            drop=drop,
        )
        ):
            source_row_index, source_row_key = _grid_row_drag_request(source)
            target_row_index, target_row_key = _grid_row_drag_request(drop)
            raw_rows = drop.get("rows")
            if not isinstance(raw_rows, Mapping):
                raw_rows = args.get("rows")
            grid_rows = (
                dict(raw_rows)
                if isinstance(raw_rows, Mapping)
                else {"visible_only": True}
            )
            raw_columns = drop.get("columns")
            if not isinstance(raw_columns, list):
                raw_columns = args.get("columns")
            grid_columns = (
                [str(item) for item in raw_columns if item]
                if isinstance(raw_columns, list)
                else _viewport_columns(identity)
            )
            try:
                result = await grid_drag_row_to_row(
                    dict(drop.get("selector") or source.get("selector") or {}),
                    source_row_key=source_row_key,
                    source_row_index=source_row_index,
                    target_row_key=target_row_key,
                    target_row_index=target_row_index,
                    identity=identity,
                    rows=grid_rows,
                    columns=grid_columns,
                    max_scrolls=_int_or_none(drop.get("max_scrolls")),
                    scroll_settle_ms=_int_or_none(drop.get("scroll_settle_ms")),
                    speed_ms=speed_ms,
                    hold_modifiers=modifiers,
                )
            except Exception as exc:
                return _drag_backend_exception_blocked("grid row-to-row drag", exc)
            if not isinstance(result, dict):
                return {
                    "status": "FAIL",
                    "reason": "grid row-to-row drag backend returned non-object result",
                    "result": result,
                }
            return await _drag_result_with_selected_payload(
                backend=backend,
                result=result,
                source=source,
                drop=drop,
                path=path,
                identity=identity,
                expect=expect,
                selected_payload_selector=selected_payload_selector,
                selected_payload_before=selected_payload_before,
                modifiers=modifiers,
            )

        try:
            route, route_evidence, blocked = await _drag_route(
                backend,
                source=source,
                path=path,
                drop=drop,
                identity=identity,
            )
        except Exception as exc:
            return _drag_backend_exception_blocked("drag route resolution", exc)
        if blocked is not None:
            return blocked

        use_path_drag = _requires_path_drag(path) or cancel_key is not None
        resolved_path_points: list[dict[str, int]] = []
        try:
            if use_path_drag:
                backend_drag_path = getattr(backend, "drag_path", None)
                if not callable(backend_drag_path):
                    return _path_drag_blocked("path-aware drag backend unavailable")
                resolved_path_points, blocked = await _drag_path_points(
                    backend,
                    source=source,
                    path=path,
                    drop=drop,
                    route=route,
                    route_evidence=route_evidence,
                )
                if blocked is not None:
                    return blocked
                drag_path_kwargs: dict[str, Any] = {
                    "speed_ms": speed_ms,
                    "hold_modifiers": modifiers,
                }
                if cancel_key is not None:
                    drag_path_kwargs["cancel_key"] = cancel_key
                result = await backend_drag_path(resolved_path_points, **drag_path_kwargs)
            else:
                backend_drag = getattr(backend, "drag", None)
                if not callable(backend_drag):
                    return _adapter_blocked("ui.drag", "drag backend unavailable")
                result = await backend_drag(
                    route["from_x"],
                    route["from_y"],
                    route["to_x"],
                    route["to_y"],
                    speed_ms=speed_ms,
                    hold_modifiers=modifiers,
                )
        except Exception as exc:
            return _adapter_blocked("ui.drag", str(exc))
        if not isinstance(result, dict):
            return {
                "status": "FAIL",
                "reason": "ui.drag backend returned non-object result",
                "result": result,
            }

        return await _drag_result_with_selected_payload(
            backend=backend,
            result=result,
            source=source,
            drop=drop,
            path=path,
            identity=identity,
            expect=expect,
            selected_payload_selector=selected_payload_selector,
            selected_payload_before=selected_payload_before,
            modifiers=modifiers,
            route=route,
            route_evidence=route_evidence,
            use_path_drag=use_path_drag,
            cancel_key=cancel_key,
        )

    adapters: OperationAdapterMap = {
        "ui.ensure_connected": ensure_connected,
        "ui.disconnect": disconnect,
        "ui.grid.get_state": grid_get_state,
        "ui.grid.snapshot": grid_snapshot,
        "ui.grid.viewport": grid_viewport,
        "ui.grid.ensure_visible": grid_ensure_visible,
        "ui.grid.select_indices": grid_select_indices,
        "ui.grid.select_identities": grid_select_identities,
        "ui.grid.select_range": grid_select_range,
        "ui.grid.assert_range": grid_assert_range,
        "ui.grid.select_row": grid_select_row,
        "ui.grid.click_row": grid_click_row,
        "ui.grid.right_click_row": grid_right_click_row,
        "ui.grid.double_click_row": grid_double_click_row,
        "ui.grid.assert_rows": grid_assert_rows,
        "ui.list.invoke_item": list_invoke,
        "ui.list.toggle_item_child": list_toggle_child,
        "ui.focus.assert": focus_assert,
        "ui.text.assert": text_assert,
        "ui.text.read": text_read,
        "ui.text.get_state": text_get_state,
        "ui.text.assert_selection": text_assert_selection,
        "ui.text.set_text": text_set_text,
        "ui.get_property": get_property,
        "ui.click": click,
        "ui.click.app_dispatch": click_app_dispatch,
        "ui.right_click": right_click,
        "ui.double_click": double_click,
        "ui.find_element": find_element,
        "ui.hover": hover,
        "ui.set_focus": set_focus,
        "ui.send_keys_focused": send_keys_focused,
        "ui.invoke": invoke,
        "ui.invoke.app_dispatch": invoke_app_dispatch,
        "ui.drag": drag,
    }
    if session is not None:
        adapters.update(_session_operation_adapters(session))
    return adapters


def _session_operation_adapters(session: Any) -> OperationAdapterMap:
    from ..ui.input_monitor import create_default_runtime_input_monitor

    input_monitor = create_default_runtime_input_monitor()

    async def launch(**args: Any) -> dict[str, Any]:
        launch_service = getattr(session, "launch", None)
        if launch_service is None:
            return _adapter_blocked("launch", "launch service unavailable")
        launch_args = {
            "program": str(args.get("program") or ""),
            "cwd": args.get("cwd"),
            "args": args.get("args"),
            "env": args.get("env"),
            "stop_at_entry": bool(args.get("stop_at_entry", False)),
            "pre_build": bool(args.get("pre_build", False)),
            "build_project": args.get("build_project"),
            "build_configuration": str(args.get("build_configuration") or "Debug"),
        }
        try:
            result = await launch_service(**launch_args)
        except Exception as exc:
            return _adapter_blocked("launch", str(exc))
        if _is_non_pass_result(result):
            return cast(dict[str, Any], result)
        return {"status": "PASS", "reason": "launch completed", "result": result}

    async def debug_evaluate(**args: Any) -> dict[str, Any]:
        expression = str(args.get("expression") or "")
        requested_thread, thread_error = _requested_thread_id(args.get("thread_id"))
        if thread_error is not None:
            return {
                **_adapter_blocked("debug.evaluate", thread_error),
                "value": None,
            }
        frame_name = args.get("frame_name")
        if frame_name is not None and (
            not isinstance(frame_name, str) or not frame_name.strip() or requested_thread is None
        ):
            return _adapter_blocked(
                "debug.evaluate", "frame_name requires a named frame and thread_id"
            )
        quick_evaluate = getattr(session, "quick_evaluate", None)
        evaluate = getattr(session, "evaluate", None)
        state = getattr(getattr(session, "state", None), "state", None)
        state_value = str(getattr(state, "value", state))
        try:
            if callable(quick_evaluate) and state_value == "running":
                # Only a running target pauses and resumes, so only that route
                # needs a thread: the caller's previously observed live thread.
                # A stopped target keeps its existing frame selection. The
                # default route is called exactly as before so existing
                # sessions and doubles keep their call shape.
                if requested_thread is None:
                    result = await quick_evaluate(expression)
                elif frame_name is None:
                    result = await quick_evaluate(expression, thread_id=requested_thread)
                else:
                    result = await quick_evaluate(
                        expression, thread_id=requested_thread, frame_name=frame_name
                    )
            else:
                if evaluate is None:
                    return _adapter_blocked(
                        "debug.evaluate",
                        "debug evaluation service unavailable",
                    )
                if frame_name is None:
                    result = await evaluate(expression)
                else:
                    frame_id = await session.resolve_evaluation_frame(requested_thread, frame_name)
                    result = await evaluate(expression, frame_id=frame_id)
                    if isinstance(result, dict) and "error" not in result:
                        result = {**result, "thread_id": requested_thread, "frame_id": frame_id}
        except Exception as exc:
            return {
                **_adapter_blocked("debug.evaluate", str(exc)),
                "value": None,
            }
        if not isinstance(result, dict):
            return {"status": "PASS", "value": result}
        if _is_non_pass_result(result):
            return result
        if "error" in result:
            return {
                "status": "BLOCKED",
                "reason": str(result["error"]),
                "value": None,
                "result": result,
            }
        output = {
            "status": "PASS",
            "value": result.get("result", result.get("value")),
            "type": result.get("type"),
            "result": result,
        }
        # Only metadata the session actually reported is forwarded, so the
        # sample provenance never claims a thread or frame the adapter did not
        # observe. The requested id is never promoted to an observation.
        for field in ("thread_id", "frame_id"):
            observed, _ = _requested_thread_id(result.get(field))
            if observed is not None:
                output[field] = observed
        return output

    async def debug_stop(**args: Any) -> dict[str, Any]:
        mode = str(args.get("mode") or "graceful")
        if mode != "graceful":
            return _adapter_blocked("debug.stop", f"unsupported debug.stop mode: {mode}")
        stop = getattr(session, "stop", None)
        if stop is None:
            return _adapter_blocked("debug.stop", "debug stop service unavailable")
        try:
            result = stop()
            if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
                result = await result
        except Exception as exc:
            return {"status": "FAIL", "mode": mode, "reason": str(exc)}
        if _is_non_pass_result(result):
            return cast(dict[str, Any], result)
        return {"status": "PASS", "mode": mode, "result": result}

    async def process_registry_count(**_: Any) -> dict[str, Any]:
        registry = getattr(session, "process_registry", None)
        if registry is None:
            return _adapter_blocked(
                "process.registry.count",
                "process registry service unavailable",
            )
        try:
            registry.reap_stale()
            status = registry.status()
            remaining_owners = registry.owner_count
        except Exception as exc:
            return _adapter_blocked("process.registry.count", str(exc))
        alive = [entry for entry in status if bool(entry.get("alive"))]
        return {
            "status": "FAIL" if remaining_owners and not alive else "PASS",
            "count": len(alive),
            "alive": alive,
            "remaining_owners": remaining_owners,
            **(
                {"reason": "No live observations, but trusted process owners remain registered"}
                if remaining_owners and not alive else {}
            ),
        }

    async def fixture_restore(**args: Any) -> dict[str, Any]:
        validate_path = getattr(session, "validate_path", None)
        if validate_path is None:
            return _adapter_blocked("fixture.restore", "path validation service unavailable")
        try:
            target_path = str(validate_path(str(args.get("path") or ""), must_exist=False))
            project_path = getattr(session, "project_path", None)
            if not project_path:
                raise ValueError("Project root is required for fixture restore")
            try:
                Path(target_path).resolve().relative_to(Path(project_path).resolve())
            except ValueError as exc:
                raise ValueError("Restore path outside project root") from exc
        except ValueError as exc:
            return _adapter_blocked("fixture.restore", str(exc))
        baseline_file = args.get("baseline_file")
        content = args.get("baseline_text")
        source = "baseline_text"
        if content is None:
            source = "baseline_file"
            if not baseline_file:
                return _adapter_blocked(
                    "fixture.restore",
                    "fixture restore requires baseline_text or baseline_file",
                )
            try:
                source_path = str(validate_path(str(baseline_file), must_exist=True))
                content = Path(source_path).read_text(encoding="utf-8")
            except (OSError, UnicodeError, ValueError) as exc:
                return _adapter_blocked(
                    "fixture.restore",
                    f"fixture baseline read failed: {exc}",
                )
        if not isinstance(content, str):
            return _adapter_blocked("fixture.restore", "fixture restore content must be text")
        target = Path(target_path)
        if not target.parent.is_dir():
            return _adapter_blocked(
                "fixture.restore",
                f"restore parent directory does not exist: {target.parent}",
            )
        try:
            target.write_text(content, encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            return _adapter_blocked(
                "fixture.restore",
                f"fixture restore write failed: {exc}",
            )
        return {
            "status": "PASS",
            "path": target_path,
            "source": source,
            "char_count": len(content),
            "byte_count": len(content.encode("utf-8")),
        }

    async def runtime_input_monitor_check(**args: Any) -> dict[str, Any]:
        return input_monitor.check(**args)

    async def debug_hygiene_preflight(**args: Any) -> dict[str, Any]:
        from .hygiene import RuntimeHygieneService

        service = getattr(session, "hygiene", None) or RuntimeHygieneService(session)
        result = await service.preflight(
            file=str(args["file"]) if args.get("file") else None,
            clear_breakpoints=bool(args.get("clear_breakpoints", True)),
            clear_trace_log=bool(args.get("clear_trace_log", True)),
            clear_exception_filters=bool(args.get("clear_exception_filters", False)),
        )
        return result.to_dict()

    async def debug_tracepoint(**args: Any) -> dict[str, Any]:
        from .tracepoint_policy import (
            SAFE_TRACEPOINT_EXPRESSION_GUIDANCE,
            tracepoint_expression_policy_error,
        )

        file = str(args.get("file") or "")
        line = _int_or_none(args.get("line"))
        expression = str(args.get("expression") or "")
        if not file or line is None:
            return _adapter_blocked(
                "debug.tracepoint",
                "debug.tracepoint requires file and integer line",
            )
        policy_error = tracepoint_expression_policy_error(expression)
        if policy_error is not None:
            return {
                "status": "FAIL",
                "operation": "debug.tracepoint",
                "classification": "UNSAFE_EXPRESSION",
                "reason": "unsafe tracepoint expression",
                "file": file,
                "line": line,
            }
        require_sync = getattr(session, "_require_confirmed_breakpoint_sync", None)
        if callable(require_sync):
            try:
                require_sync(file)
            except RuntimeError as exc:
                return _adapter_blocked("debug.tracepoint", str(exc))
        manager = _session_tracepoint_manager(session, create=True)
        if manager is None:
            return _adapter_blocked(
                "debug.tracepoint",
                "tracepoint manager service unavailable",
            )

        tracepoint = manager.find_tracepoint_for_location(file, line)
        created_tracepoint = False
        if tracepoint is None:
            tracepoint = manager.add(file, line, expression)
            created_tracepoint = True
        else:
            existing_expression = str(getattr(tracepoint, "expression", "") or "")
            if (
                existing_expression != expression
                or tracepoint_expression_policy_error(existing_expression) is not None
            ):
                return {
                    "status": "BLOCKED",
                    "operation": "debug.tracepoint",
                    "classification": "TRACEPOINT_POLICY_CONFLICT",
                    "reason": "existing tracepoint expression conflicts with requested expression",
                    "file": file,
                    "line": line,
                    "existing_tracepoint_id": tracepoint.id,
                    "accepted": {
                        "expression": SAFE_TRACEPOINT_EXPRESSION_GUIDANCE,
                    },
                    "next_step": (
                        "Run debug_hygiene_preflight or remove the existing tracepoint "
                        "before retrying."
                    ),
                }
        had_live_breakpoint = _tracepoint_has_live_breakpoint(session, tracepoint)
        try:
            if not had_live_breakpoint:
                await _arm_tracepoint_breakpoint(session, tracepoint, file=file, line=line)
        except Exception as exc:
            retained = _tracepoint_has_live_breakpoint(session, tracepoint)
            if (created_tracepoint or not had_live_breakpoint) and not retained:
                manager.remove(tracepoint.id)
            return {
                **_adapter_blocked(
                    "debug.tracepoint",
                    f"debug.tracepoint breakpoint arming failed: {exc}",
                ),
                "file": file,
                "line": line,
                "tracepoint_id": tracepoint.id,
                "retained": retained,
            }

        logs = [
            _trace_entry_payload(entry)
            for entry in manager.get_log(tracepoint_id=tracepoint.id)
        ]
        hit_count = max(int(getattr(tracepoint, "hit_count", 0)), len(logs))
        return {
            "status": "PASS",
            "tracepoint_id": tracepoint.id,
            "file": tracepoint.file,
            "line": tracepoint.line,
            "expression": tracepoint.expression,
            "phase": str(args.get("phase") or ""),
            "hit_count": hit_count,
            "logs": logs,
            "evidence_ref": f"tracepoint:{tracepoint.id}",
        }

    async def debug_tracepoint_remove(**args: Any) -> dict[str, Any]:
        manager = _session_tracepoint_manager(session, create=False)
        if manager is None:
            return _adapter_blocked(
                "debug.tracepoint.remove",
                "tracepoint manager service unavailable",
            )
        tracepoint_id = str(args.get("tracepoint_id") or "")
        file = str(args.get("file") or "")
        line = _int_or_none(args.get("line"))
        tracepoint = manager.tracepoints.get(tracepoint_id)
        if tracepoint is None and file and line is not None:
            candidate = manager.find_tracepoint_for_location(file, line)
            if candidate is not None:
                tracepoint = candidate
        if tracepoint is None and ":" in tracepoint_id:
            raw_file, raw_line = tracepoint_id.rsplit(":", 1)
            parsed_line = _int_or_none(raw_line)
            if parsed_line is not None:
                candidate = manager.find_tracepoint_for_location(raw_file, parsed_line)
                if candidate is not None:
                    tracepoint = candidate
        if tracepoint is None:
            return {
                "status": "PASS",
                "removed": False,
                "tracepoint_id": tracepoint_id,
            }

        remove_breakpoint = getattr(session, "remove_breakpoint", None)
        if not callable(remove_breakpoint):
            return _adapter_blocked(
                "debug.tracepoint.remove", "breakpoint removal service unavailable"
            )
        await remove_breakpoint(
            tracepoint.file, int(tracepoint.line), tracepoint_id=tracepoint.id
        )
        manager.remove(tracepoint.id)
        return {
            "status": "PASS",
            "removed": True,
            "tracepoint_id": tracepoint.id,
            "file": tracepoint.file,
            "line": tracepoint.line,
            "hit_count": int(getattr(tracepoint, "hit_count", 0)),
        }

    async def debug_trace_log_clear(**_: Any) -> dict[str, Any]:
        manager = _session_tracepoint_manager(session, create=False)
        if manager is None:
            return {"status": "PASS", "cleared": 0}
        return {"status": "PASS", "cleared": manager.clear_log()}

    return {
        "launch": launch,
        "debug.evaluate": debug_evaluate,
        "debug.tracepoint": debug_tracepoint,
        "debug.tracepoint.remove": debug_tracepoint_remove,
        "debug.trace_log.clear": debug_trace_log_clear,
        "debug_hygiene_preflight": debug_hygiene_preflight,
        "debug.stop": debug_stop,
        "process.registry.count": process_registry_count,
        "fixture.restore": fixture_restore,
        "runtime.input_monitor.check": runtime_input_monitor_check,
    }


def _session_tracepoint_manager(session: Any, *, create: bool) -> Any:
    manager = getattr(session, "_tracepoint_manager", None)
    if manager is None and create:
        from .tracepoints import TracepointManager

        manager = TracepointManager()
        setattr(session, "_tracepoint_manager", manager)
    return manager


async def _arm_tracepoint_breakpoint(
    session: Any,
    tracepoint: Any,
    *,
    file: str,
    line: int,
) -> None:
    add_breakpoint = getattr(session, "add_breakpoint", None)
    if not callable(add_breakpoint):
        raise RuntimeError("debug breakpoint arming service unavailable")
    bp = await add_breakpoint(file, line, tracepoint_id=tracepoint.id)
    tracepoint.breakpoint_id = getattr(bp, "id", None)
    tracepoint.dap_line = getattr(bp, "dap_line", None)


def _tracepoint_has_live_breakpoint(session: Any, tracepoint: Any) -> bool:
    registry = getattr(session, "breakpoints", None)
    get_for_file = getattr(registry, "get_for_file", None)
    if not callable(get_for_file):
        return False
    try:
        breakpoints = get_for_file(str(getattr(tracepoint, "file", "")))
    except (AttributeError, TypeError):
        return False
    tracepoint_line = _int_or_none(getattr(tracepoint, "line", None))
    tracepoint_dap_line = _int_or_none(getattr(tracepoint, "dap_line", None))
    tracepoint_lines = {
        line for line in (tracepoint_line, tracepoint_dap_line) if line is not None
    }
    if not tracepoint_lines:
        return False
    for bp in breakpoints:
        breakpoint_lines = {
            line
            for line in (
                _int_or_none(getattr(bp, "line", None)),
                _int_or_none(getattr(bp, "dap_line", None)),
            )
            if line is not None
        }
        if (
            tracepoint_lines & breakpoint_lines
            and tracepoint.id in getattr(bp, "tracepoint_owners", set())
        ):
            return True
    return False


def _trace_entry_payload(entry: Any) -> dict[str, Any]:
    return {
        "timestamp": getattr(entry, "timestamp", None),
        "file": getattr(entry, "file", None),
        "line": getattr(entry, "line", None),
        "expression": getattr(entry, "expression", None),
        "value": getattr(entry, "value", None),
        "thread_id": getattr(entry, "thread_id", None),
        "tracepoint_id": getattr(entry, "tracepoint_id", None),
    }


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _requested_thread_id(value: Any) -> tuple[int | None, str | None]:
    """Return the requested live thread id, or the reason it is not usable.

    ``(None, None)`` means the caller did not ask for a thread, which keeps the
    previous selection behaviour. The value must already be a positive integer;
    it is not coerced from a string or a float, because a mistyped id would then
    look like an observed thread. The session still validates that the debugger
    actually observes the id before pausing.
    """
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None, f"thread_id must be a positive integer, got {value!r}"
    return value, None


async def _drag_route(
    backend: Any,
    *,
    source: dict[str, Any],
    path: list[dict[str, Any]],
    drop: dict[str, Any],
    identity: Mapping[str, Any],
) -> tuple[dict[str, int], dict[str, Any], dict[str, Any] | None]:
    source_point, source_evidence, blocked = await _resolve_drag_endpoint(
        backend,
        source,
        role="source",
        identity=identity,
    )
    if blocked is not None:
        return {}, {}, blocked
    source_kind = str(source.get("kind") or _endpoint_kind(source) or "")

    target_payload = drop or (path[-1] if path else {})
    if source_kind == "guarded_child" and target_payload.get("relative_to") == "source":
        target_point = _source_offset_point(source_point, target_payload)
        if target_point is None:
            return (
                {},
                {},
                _drag_blocked(
                    reason="drag target source-relative offset is invalid",
                    requested={"target": target_payload},
                    accepted={"target": "relative_to source with numeric x and y offsets"},
                    next_step="Provide numeric source-relative drag endpoint offsets.",
                ),
            )
        target_evidence = {
            "point": dict(target_payload),
            "resolution": "guarded_source_offset",
        }
    else:
        fallback_selector = _selector_from_endpoint(source) or _selector_from_endpoint(
            target_payload
        )
        target_point, target_evidence, blocked = await _resolve_drag_endpoint(
            backend,
            target_payload,
            role="target",
            identity=identity,
            fallback_selector=fallback_selector,
        )
        if blocked is not None:
            return {}, {}, blocked

    if source_kind in {"row_index", "row_identity"} and isinstance(
        target_evidence.get("ensure_visible_result"), Mapping
    ):
        refreshed_source_point, refreshed_source_evidence, blocked = await _resolve_drag_endpoint(
            backend,
            source,
            role="source",
            identity=identity,
        )
        if blocked is not None:
            return (
                {},
                {},
                _drag_blocked(
                    reason="drag source row no longer visible after target ensure-visible",
                    requested={"source": source, "target": target_payload},
                    accepted={
                        "source": "row-based source that remains visible after target realization",
                        "target": "row-based drop endpoint with bounded ensure-visible evidence",
                    },
                    next_step=(
                        "Use a closer row-based drop target, or add backend support that "
                        "preserves the drag start anchor across target-side scrolling."
                    ),
                ),
            )
        source_point = refreshed_source_point
        source_evidence = refreshed_source_evidence

    route_evidence = {
        "source": source,
        "target": target_payload,
        "source_bounds": source_evidence.get("bounds"),
        "target_bounds": target_evidence.get("bounds"),
        "source_identity": source_evidence.get("identity"),
        "target_identity": target_evidence.get("identity"),
        "source_point": source_point,
        "target_point": target_point,
    }
    if source_kind == "guarded_child":
        route_evidence.update(
            {
                "admitted_target": source_evidence["admitted_target"],
                "admitted_window": source_evidence["admitted_window"],
                "admission_stability": source_evidence["admission_stability"],
                "resolved_source": source_point,
                "resolved_drop": target_point,
                "source_resolution": "guarded_child",
            }
        )
    if isinstance(target_evidence.get("ensure_visible_result"), Mapping):
        route_evidence["target_ensure_visible_result"] = dict(
            target_evidence["ensure_visible_result"]
        )
    source_point = (
        _route_point_from_relative_waypoint(
            route_evidence,
            prefix="source",
            waypoint=path[0] if path else {},
        )
        or source_point
    )
    target_point = (
        _route_point_from_relative_waypoint(
            route_evidence,
            prefix="target",
            waypoint=path[-1] if path else {},
        )
        or target_point
    )
    route_evidence["source_point"] = source_point
    route_evidence["target_point"] = target_point
    if source_kind == "guarded_child":
        route_evidence["resolved_source"] = source_point
        route_evidence["resolved_drop"] = target_point

    route = {
        "from_x": source_point["x"],
        "from_y": source_point["y"],
        "to_x": target_point["x"],
        "to_y": target_point["y"],
    }
    return (route, route_evidence, None)


def _route_point_from_relative_waypoint(
    route_evidence: Mapping[str, Any],
    *,
    prefix: str,
    waypoint: Mapping[str, Any],
) -> dict[str, int] | None:
    relative_to = str(waypoint.get("relative_to") or "")
    if prefix == "source" and relative_to != "source":
        return None
    if prefix == "target" and relative_to not in {"drop", "target"}:
        return None
    point = _relative_point_from_evidence(route_evidence, prefix, waypoint)
    if point is None:
        return None
    return {"x": point[0], "y": point[1]}


def _source_offset_point(
    source_point: Mapping[str, Any],
    endpoint: Mapping[str, Any],
) -> dict[str, int] | None:
    try:
        return {
            "x": round(float(source_point["x"]) + float(endpoint["x"])),
            "y": round(float(source_point["y"]) + float(endpoint["y"])),
        }
    except (KeyError, TypeError, ValueError):
        return None


def _requires_path_drag(path: list[dict[str, Any]]) -> bool:
    return len(path) > 2 or any("hold_ms" in point for point in path)


def _drag_cancel_key(cancel: dict[str, Any]) -> str | None:
    key = cancel.get("key")
    if key is None:
        return None
    key_text = str(key).lower()
    return "escape" if key_text in {"escape", "esc"} else key_text


def _drag_cleanup_evidence(
    result: dict[str, Any],
) -> dict[str, Any] | None:
    explicit_cleanup = _mapping_evidence_from_result(result, "cleanup")
    if explicit_cleanup is not None:
        return explicit_cleanup

    cleanup: dict[str, Any] = {}
    for source in (result, result.get("result"), result.get("route_evidence")):
        if not isinstance(source, Mapping):
            continue
        for key in ("modifier_cleanup", "pointer_cleanup"):
            value = source.get(key)
            if isinstance(value, Mapping):
                cleanup[key] = dict(value)
    return cleanup or None


def _should_use_grid_row_to_row_drag(
    *,
    source: Mapping[str, Any],
    path: list[dict[str, Any]],
    drop: Mapping[str, Any],
) -> bool:
    source_kind = str(source.get("kind") or _endpoint_kind(dict(source)) or "")
    drop_kind = str(drop.get("kind") or _endpoint_kind(dict(drop)) or "")
    if source_kind not in {"row_index", "row_identity"}:
        return False
    if drop_kind not in {"row_index", "row_identity"}:
        return False
    if drop.get("ensure_visible") is not True:
        return False
    source_selector = _selector_from_endpoint(source)
    drop_selector = _selector_from_endpoint(drop)
    if not source_selector or not drop_selector or source_selector != drop_selector:
        return False
    if len(path) > 2:
        return False
    return all(
        str(point.get("relative_to") or "") in {"source", "drop", "target"}
        for point in path
        if isinstance(point, Mapping)
    )


def _grid_row_drag_request(endpoint: Mapping[str, Any]) -> tuple[int | None, str | None]:
    kind = str(endpoint.get("kind") or _endpoint_kind(dict(endpoint)) or "")
    if kind == "row_index":
        return _non_bool_int(endpoint.get("row_index")), None
    if kind == "row_identity":
        value = str(endpoint.get("row_identity") or "")
        return None, value or None
    return None, None


async def _drag_result_with_selected_payload(
    *,
    backend: Any,
    result: dict[str, Any],
    source: dict[str, Any],
    drop: dict[str, Any],
    path: list[dict[str, Any]],
    identity: dict[str, Any],
    expect: dict[str, Any],
    selected_payload_selector: dict[str, Any],
    selected_payload_before: list[dict[str, Any]],
    modifiers: list[str],
    route: dict[str, int] | None = None,
    route_evidence: dict[str, Any] | None = None,
    use_path_drag: bool = False,
    cancel_key: str | None = None,
) -> dict[str, Any]:
    selected_payload: dict[str, Any] | None = None
    if expect.get("selected_payload_preserved") is True:
        selected_before_refs = _selected_payload_refs(selected_payload_before)
        try:
            selected_payload_after, blocked = await _selected_viewport_rows_after_drag(
                backend,
                selected_payload_selector,
                identity,
                expected_refs=selected_before_refs,
            )
        except Exception as exc:
            return _drag_backend_exception_blocked("selected payload postflight", exc)
        if blocked is not None:
            return blocked
        selected_after_refs = _selected_payload_refs(selected_payload_after)
        selected_payload = {
            "before": selected_before_refs,
            "after": selected_after_refs,
            "preserved": (
                bool(selected_before_refs)
                and selected_before_refs == selected_after_refs
                and len(selected_before_refs) == len(set(selected_before_refs))
                and len(selected_after_refs) == len(set(selected_after_refs))
            ),
        }

    backend_route = _mapping_evidence_from_result(result, "route_evidence") or {}
    path_points = result.get("path_points")
    hold_points = result.get("hold_points")
    final_pointer = result.get("final_pointer")
    if use_path_drag and _is_backend_success(result) and not _has_backend_path_evidence(
        result,
        backend_route,
    ):
        return _path_drag_blocked("path-aware drag backend did not return route evidence")
    merged_route_evidence = {
        **(route_evidence or {}),
        **backend_route,
        "modifiers": modifiers,
    }
    if merged_route_evidence.get("source_resolution") == "guarded_child":
        merged_route_evidence["pointer_invocations"] = (
            1 if _is_backend_success(result) else 0
        )
    if route is not None:
        merged_route_evidence["start"] = {"x": route["from_x"], "y": route["from_y"]}
        merged_route_evidence["drop"] = {"x": route["to_x"], "y": route["to_y"]}
    if isinstance(path_points, list):
        merged_route_evidence["move_points"] = list(path_points)
    if isinstance(hold_points, list):
        merged_route_evidence["hold_points"] = list(hold_points)
    if isinstance(final_pointer, Mapping):
        merged_route_evidence["final_pointer"] = dict(final_pointer)
    if selected_payload is not None:
        merged_route_evidence["selected_payload"] = selected_payload
    status = str(result.get("status", "PASS")).upper()
    output: dict[str, Any] = {
        "status": status,
        "backend": type(backend).__name__,
        "route_evidence": merged_route_evidence,
        "result": result,
    }
    no_op = _mapping_evidence_from_result(result, "no_op")
    if no_op is not None:
        output["no_op"] = no_op
    cleanup = _drag_cleanup_evidence(result)
    if cleanup is not None:
        output["cleanup"] = cleanup
    target_ensure_visible_result = merged_route_evidence.get("target_ensure_visible_result")
    if isinstance(target_ensure_visible_result, Mapping):
        output["drop_ensure_visible_result"] = dict(target_ensure_visible_result)
    cancel_evidence = result.get("cancel")
    if isinstance(cancel_evidence, Mapping):
        output["cancel"] = dict(cancel_evidence)
    elif cancel_key is not None:
        output["cancel"] = {"key": cancel_key, "sent": True}
    if selected_payload is not None:
        output["selected_payload"] = selected_payload
    if (
        status == "PASS"
        and expect.get("selected_payload_preserved") is True
        and selected_payload is not None
        and selected_payload.get("preserved") is not True
    ):
        output["status"] = "FAIL"
        output["reason"] = "selected payload was not preserved after drag"
    if status != "PASS":
        output["reason"] = str(result.get("reason") or "ui.drag backend did not pass")
        for key in ("reason", "requested", "accepted", "next_step"):
            if key in result:
                output[key] = result[key]
    return output


def _mapping_evidence_from_result(
    result: Mapping[str, Any],
    key: str,
) -> dict[str, Any] | None:
    value = result.get(key)
    if isinstance(value, Mapping):
        return dict(value)
    route_evidence = result.get("route_evidence")
    if isinstance(route_evidence, Mapping):
        nested = route_evidence.get(key)
        if isinstance(nested, Mapping):
            return dict(nested)
    return None


async def _drag_path_points(
    backend: Any,
    *,
    source: dict[str, Any],
    path: list[dict[str, Any]],
    drop: dict[str, Any],
    route: dict[str, int],
    route_evidence: dict[str, Any],
) -> tuple[list[dict[str, int]], dict[str, Any] | None]:
    points: list[dict[str, int]] = []
    for waypoint in path:
        point, blocked = await _resolve_drag_waypoint(
            backend,
            waypoint,
            source=source,
            drop=drop,
            route_evidence=route_evidence,
        )
        if blocked is not None:
            return [], blocked
        points.append(point)

    start = {"x": route["from_x"], "y": route["from_y"]}
    end = {"x": route["to_x"], "y": route["to_y"]}
    if not points or not _same_point(points[0], start):
        points.insert(0, start)
    if not _same_point(points[-1], end):
        points.append(end)
    return points, None


async def _resolve_drag_waypoint(
    backend: Any,
    waypoint: dict[str, Any],
    *,
    source: dict[str, Any],
    drop: dict[str, Any],
    route_evidence: dict[str, Any],
) -> tuple[dict[str, int], dict[str, Any] | None]:
    screen = _screen_point(waypoint)
    if screen is not None:
        return _point_payload(screen, waypoint), None

    relative_to = str(waypoint.get("relative_to") or "")
    if relative_to == "source":
        point = _relative_point_from_evidence(route_evidence, "source", waypoint)
        if point is not None:
            return _point_payload(point, waypoint), None
    elif relative_to in {"drop", "target"}:
        point = _relative_point_from_evidence(route_evidence, "target", waypoint)
        if point is not None:
            return _point_payload(point, waypoint), None
    elif relative_to in {"viewport", "grid"}:
        selector = (
            _selector_from_endpoint(waypoint)
            or _selector_from_endpoint(source)
            or _selector_from_endpoint(drop)
        )
        if not selector:
            return {}, _drag_blocked(
                reason="drag waypoint viewport selector unavailable",
                requested={"waypoint": waypoint},
                accepted={"selector": "viewport waypoint selector or source/drop selector"},
                next_step="Provide selector on viewport-relative drag waypoints.",
            )
        evidence, blocked = await _resolve_viewport_bounds(
            backend,
            selector,
            role="waypoint",
        )
        if blocked is not None:
            return {}, blocked
        bounds = evidence.get("bounds")
        if isinstance(bounds, Mapping):
            point = _relative_point(bounds, waypoint)
            if point is not None:
                return _point_payload(point, waypoint), None

    return {}, _drag_blocked(
        reason="drag waypoint requires coordinate resolution",
        requested={"waypoint": waypoint},
        accepted={"relative_to": "screen, source, drop, target, viewport, or grid"},
        next_step="Provide a drag waypoint that resolves to screen coordinates.",
    )


async def _resolve_drag_endpoint(
    backend: Any,
    endpoint: dict[str, Any],
    *,
    role: str,
    identity: Mapping[str, Any] | None = None,
    fallback_selector: dict[str, Any] | None = None,
) -> tuple[dict[str, int], dict[str, Any], dict[str, Any] | None]:
    point = _screen_point(endpoint)
    if point is not None:
        return {"x": point[0], "y": point[1]}, {"point": endpoint}, None

    relative_to = str(endpoint.get("relative_to") or "")
    if relative_to in {"viewport", "grid"}:
        selector = _selector_from_endpoint(endpoint) or dict(fallback_selector or {})
        if not selector:
            return {}, {}, _drag_blocked(
                reason=f"drag {role} viewport selector unavailable",
                requested={role: endpoint},
                accepted={f"{role}.selector": "grid selector or source/drop selector fallback"},
                next_step=(
                    f"Provide {role}.selector or a source/drop selector for "
                    "viewport-relative coordinates."
                ),
            )
        evidence, blocked = await _resolve_viewport_bounds(backend, selector, role=role)
        if blocked is not None:
            return {}, {}, blocked
        bounds = evidence.get("bounds")
        if isinstance(bounds, Mapping):
            relative_point = _relative_point(bounds, endpoint)
            if relative_point is not None:
                return (
                    {"x": relative_point[0], "y": relative_point[1]},
                    {
                        "bounds": bounds,
                        "identity": evidence.get("identity"),
                        "point": endpoint,
                    },
                    None,
                )

    kind = str(endpoint.get("kind") or _endpoint_kind(endpoint) or "")
    if kind == "point":
        point = _screen_point(endpoint.get("point"))
        if point is None:
            return {}, {}, _drag_blocked(
                reason=f"drag {role} requires screen coordinates",
                requested={role: endpoint},
                accepted={f"{role}.point": "screen coordinate object"},
                next_step=f"Provide {role}.point using relative_to: screen.",
            )
        return {"x": point[0], "y": point[1]}, {"point": endpoint.get("point")}, None

    if kind == "guarded_child":
        return await _resolve_guarded_child_endpoint(backend, endpoint, role=role)

    if kind == "selector":
        selector = dict(endpoint.get("selector") or endpoint)
        return await _resolve_selector_endpoint(backend, selector, role=role)

    if kind in {"row_index", "row_identity"}:
        selector = dict(endpoint.get("selector") or {})
        if not selector:
            return {}, {}, _drag_blocked(
                reason=f"drag {role} row source requires selector",
                requested={role: endpoint},
                accepted={f"{role}.selector": "grid selector for visible row lookup"},
                next_step=f"Provide {role}.selector with {role}.{kind}.",
            )
        endpoint_identity = _identity_from_endpoint(endpoint, identity)
        ensure_visible_result: dict[str, Any] | None = None
        if endpoint.get("ensure_visible") is True:
            ensure_visible_result, blocked = await _ensure_drag_row_endpoint_visible(
                backend,
                selector,
                endpoint,
                role=role,
                kind=kind,
                identity=endpoint_identity,
            )
            if blocked is not None:
                return {}, {}, blocked
        snapshot, blocked = await _grid_snapshot_for_drag(
            backend,
            selector,
            role=role,
            identity=endpoint_identity,
        )
        if blocked is not None:
            return {}, {}, blocked
        row, blocked = _row_from_drag_endpoint(
            snapshot,
            endpoint,
            role=role,
            kind=kind,
            identity=endpoint_identity,
        )
        if blocked is not None:
            return {}, {}, blocked
        bounds = _bounds_from_mapping(row)
        if bounds is None:
            return {}, {}, _drag_blocked(
                reason=f"drag {role} row bounds unavailable",
                requested={role: endpoint},
                accepted={"row.bounds": "visible row bounding rectangle"},
                next_step="Use a UI backend that returns row bounds in grid snapshot evidence.",
            )
        return (
            _center_point(bounds),
            {
                "bounds": bounds,
                "identity": _row_identity(row, endpoint_identity),
                "row": _compact_row_ref(row, endpoint_identity),
                **(
                    {"ensure_visible_result": ensure_visible_result}
                    if ensure_visible_result is not None
                    else {}
                ),
            },
            None,
        )

    if kind == "cached_element":
        return _resolve_cached_element_endpoint(backend, endpoint, role=role)

    return {}, {}, _drag_blocked(
        reason=f"drag {role} requires coordinate resolution",
        requested={role: endpoint},
        accepted={
            f"{role}.kind": "point, selector, row_index, or row_identity with resolvable bounds"
        },
        next_step="Provide a resolvable drag endpoint for ui.drag.",
    )


async def _resolve_guarded_child_endpoint(
    backend: Any,
    endpoint: Mapping[str, Any],
    *,
    role: str,
) -> tuple[dict[str, int], dict[str, Any], dict[str, Any] | None]:
    resolver = getattr(backend, "resolve_guarded_child", None)
    request = endpoint.get("guarded_child")
    if not callable(resolver) or not isinstance(request, Mapping):
        return (
            {},
            {},
            _drag_blocked(
                reason=f"drag {role} guarded child resolver unavailable",
                requested={role: dict(endpoint)},
                accepted={"backend": "resolve_guarded_child-capable UI backend"},
                next_step="Use the FlaUI guarded-child backend for this drag source.",
            ),
        )
    result = await resolver(
        dict(request.get("parent") or {}),
        dict(request.get("predicate") or {}),
        int(request.get("maximum_nodes") or 0),
    )
    if not isinstance(result, Mapping):
        return (
            {},
            {},
            _guarded_drag_blocked(
                role, endpoint, "guarded child resolver returned non-object result"
            ),
        )
    status = str(result.get("status") or "").upper()
    if status == "BLOCKED":
        return (
            {},
            {},
            _drag_blocked(
                reason=str(result.get("reason") or "IDENTITY_UNAVAILABLE"),
                requested={role: dict(endpoint), "match_count": result.get("match_count")},
                accepted={"status": "ADMITTED with one stable contained child"},
                next_step=(
                    "Correct child uniqueness, identity stability, or containment "
                    "before input."
                ),
            ),
        )
    if status != "ADMITTED" or set(result) != {
        "status",
        "match_count",
        "target",
        "window",
        "stability",
    }:
        return (
            {},
            {},
            _guarded_drag_blocked(role, endpoint, "guarded child admission schema is invalid"),
        )
    target = result.get("target")
    window = result.get("window")
    stability = result.get("stability")
    if (
        not isinstance(target, Mapping)
        or not isinstance(window, Mapping)
        or not isinstance(stability, Mapping)
    ):
        return (
            {},
            {},
            _guarded_drag_blocked(role, endpoint, "guarded child admission schema is invalid"),
        )
    active_pid = getattr(backend, "process_id", None)
    if (
        result.get("match_count") != 1
        or stability != {"reads": 2, "matched": True}
        or not isinstance(active_pid, int)
        or isinstance(active_pid, bool)
        or target.get("process_id") != active_pid
        or window.get("process_id") != active_pid
        or target.get("hwnd") != window.get("hwnd")
    ):
        return (
            {},
            {},
            _guarded_drag_blocked(role, endpoint, "guarded child admission identity mismatch"),
        )
    rectangle = _guarded_physical_rectangle(target.get("rectangle"))
    client_rectangle = _guarded_physical_rectangle(window.get("client_rectangle"))
    center = target.get("center")
    if (
        rectangle is None
        or client_rectangle is None
        or not isinstance(center, Mapping)
        or not _guarded_rectangle_contains(client_rectangle, rectangle)
    ):
        return (
            {},
            {},
            _guarded_drag_blocked(role, endpoint, "guarded child admission geometry is invalid"),
        )
    try:
        point = {"x": int(center["x"]), "y": int(center["y"])}
    except (KeyError, TypeError, ValueError):
        return (
            {},
            {},
            _guarded_drag_blocked(role, endpoint, "guarded child admission center is invalid"),
        )
    if not (
        rectangle["left"] <= point["x"] < rectangle["right"]
        and rectangle["top"] <= point["y"] < rectangle["bottom"]
    ):
        return (
            {},
            {},
            _guarded_drag_blocked(role, endpoint, "guarded child admission center is invalid"),
        )
    bounds = {
        "x": rectangle["left"],
        "y": rectangle["top"],
        "width": rectangle["right"] - rectangle["left"],
        "height": rectangle["bottom"] - rectangle["top"],
    }
    return (
        point,
        {
            "bounds": bounds,
            "identity": str(
                target.get("automation_id") or target.get("name") or target.get("control_type")
            ),
            "admitted_target": dict(target),
            "admitted_window": dict(window),
            "admission_stability": dict(stability),
        },
        None,
    )


def _guarded_drag_blocked(
    role: str,
    endpoint: Mapping[str, Any],
    reason: str,
) -> dict[str, Any]:
    return _drag_blocked(
        reason=reason,
        requested={role: dict(endpoint)},
        accepted={"result": "complete ADMITTED guarded-child schema"},
        next_step="Refresh guarded-child admission before pointer input.",
    )


def _guarded_physical_rectangle(value: Any) -> dict[str, int] | None:
    expected = {"left", "top", "right", "bottom", "unit", "coordinate_space"}
    if not isinstance(value, Mapping) or set(value) != expected:
        return None
    if value.get("unit") != "physical_px" or value.get("coordinate_space") != "screen":
        return None
    coordinates: dict[str, int] = {}
    for key in ("left", "top", "right", "bottom"):
        coordinate = value.get(key)
        if not isinstance(coordinate, int) or isinstance(coordinate, bool):
            return None
        coordinates[key] = coordinate
    if coordinates["right"] <= coordinates["left"] or coordinates["bottom"] <= coordinates["top"]:
        return None
    return coordinates


def _guarded_rectangle_contains(container: Mapping[str, int], child: Mapping[str, int]) -> bool:
    return (
        child["left"] >= container["left"]
        and child["top"] >= container["top"]
        and child["right"] <= container["right"]
        and child["bottom"] <= container["bottom"]
    )


async def _resolve_selector_endpoint(
    backend: Any,
    selector: dict[str, Any],
    *,
    role: str,
) -> tuple[dict[str, int], dict[str, Any], dict[str, Any] | None]:
    find_element = getattr(backend, "find_element", None)
    if not callable(find_element):
        return {}, {}, _drag_blocked(
            reason=f"drag {role} selector lookup unavailable",
            requested={role: selector},
            accepted={"backend": "find_element-capable UI backend"},
            next_step="Use a UI backend that can resolve selectors to element bounds.",
        )
    result = await find_element(**_selector_kwargs(selector))
    if not isinstance(result, Mapping):
        return {}, {}, _drag_blocked(
            reason=f"drag {role} selector lookup returned non-object result",
            requested={role: selector},
            accepted={"selector": "unique visible element selector"},
            next_step="Inspect the backend selector lookup response.",
        )
    if not _is_backend_success(result):
        return {}, {}, _drag_blocked(
            reason=str(result.get("reason") or f"drag {role} selector lookup failed"),
            requested={role: selector},
            accepted={"selector": "unique visible element selector"},
            next_step="Update the selector so it resolves successfully before dragging.",
        )
    if not result.get("found", True):
        return {}, {}, _drag_blocked(
            reason=f"drag {role} selector not found",
            requested={role: selector},
            accepted={"selector": "unique visible element selector"},
            next_step="Update the selector so it resolves to one visible element.",
        )
    bounds = _bounds_from_mapping(result)
    if bounds is None:
        return {}, {}, _drag_blocked(
            reason=f"drag {role} selector bounds unavailable",
            requested={role: selector},
            accepted={"selector.bounds": "element bounding rectangle"},
            next_step="Use a UI backend that returns element bounds.",
        )
    return _center_point(bounds), {"bounds": bounds, "identity": _selector_identity(result)}, None


async def _resolve_viewport_bounds(
    backend: Any,
    selector: dict[str, Any],
    *,
    role: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    _, evidence, blocked = await _resolve_selector_endpoint(backend, selector, role=role)
    if blocked is None:
        evidence["resolution"] = "find_element"
        return evidence, None

    if not _selector_lookup_miss_allows_grid_snapshot(blocked):
        return {}, blocked

    if not _selector_allows_grid_snapshot(selector):
        return {}, blocked

    snapshot, snapshot_blocked = await _grid_snapshot_for_drag(
        backend,
        selector,
        role=role,
        identity={},
    )
    if snapshot_blocked is not None:
        blocked["grid_snapshot_fallback"] = {
            "status": "BLOCKED",
            "reason": snapshot_blocked.get("reason", "grid snapshot fallback failed"),
        }
        return {}, blocked

    bounds = _grid_bounds_from_snapshot(snapshot)
    if bounds is None:
        return {}, _drag_blocked(
            reason=f"drag {role} viewport bounds unavailable",
            requested={role: selector},
            accepted={
                "grid_snapshot": "PASS with grid_bounds or visible row bounds",
                "selector": "unique visible element selector",
            },
            next_step=(
                "Update the UI backend so grid_snapshot returns grid_bounds, "
                "or provide a selector that find_element can resolve to bounds."
            ),
        )

    return {
        "bounds": bounds,
        "identity": _grid_selector_identity(selector, snapshot),
        "resolution": "grid_snapshot",
    }, None


def _selector_allows_grid_snapshot(selector: Mapping[str, Any]) -> bool:
    control_type = selector.get("control_type") or selector.get("controlType")
    if control_type is None:
        return True
    return str(control_type).lower() in {"datagrid", "data_grid", "table", "custom", "list"}


def _selector_lookup_miss_allows_grid_snapshot(blocked: Mapping[str, Any]) -> bool:
    reason = str(blocked.get("reason") or "").lower()
    return any(
        marker in reason
        for marker in (
            "selector not found",
            "selector bounds unavailable",
        )
    )


def _grid_selector_identity(selector: Mapping[str, Any], snapshot: Mapping[str, Any]) -> str:
    return str(
        selector.get("automation_id")
        or selector.get("automationId")
        or selector.get("name")
        or snapshot.get("automationId")
        or snapshot.get("automation_id")
        or snapshot.get("name")
        or ""
    )


def _resolve_cached_element_endpoint(
    backend: Any,
    endpoint: Mapping[str, Any],
    *,
    role: str,
) -> tuple[dict[str, int], dict[str, Any], dict[str, Any] | None]:
    cached_element = endpoint.get("cached_element")
    if isinstance(cached_element, Mapping):
        entry = dict(cached_element)
        cache_key = entry.get("automation_id") or entry.get("automationId") or entry.get("id")
    else:
        cache_key = str(cached_element or "")
        cache = _backend_element_cache(backend)
        if cache is None:
            return {}, {}, _drag_blocked(
                reason=f"drag {role} cached element lookup unavailable",
                requested={role: endpoint},
                accepted={"backend.element_cache": "mapping of cached element refs to bounds"},
                next_step="Populate or expose backend element_cache before using cached_element.",
            )
        cached_entry = cache.get(cache_key)
        entry = dict(cached_entry) if isinstance(cached_entry, Mapping) else {}

    if not entry:
        return {}, {}, _drag_blocked(
            reason=f"drag {role} cached element not found",
            requested={role: endpoint},
            accepted={"cached_element": "existing backend element cache key or bounds object"},
            next_step="Refresh UI evidence or provide a cached_element value that exists.",
        )
    bounds = _bounds_from_mapping(entry)
    if bounds is None:
        return {}, {}, _drag_blocked(
            reason=f"drag {role} cached element bounds unavailable",
            requested={role: endpoint},
            accepted={"cached_element.bounds": "element bounding rectangle"},
            next_step="Use cached element evidence that includes bounds or rect.",
        )
    identity = str(
        entry.get("name")
        or entry.get("automation_id")
        or entry.get("automationId")
        or cache_key
        or ""
    )
    return _center_point(bounds), {"bounds": bounds, "identity": identity}, None


def _backend_element_cache(backend: Any) -> Mapping[str, Any] | None:
    cache = getattr(backend, "element_cache", None)
    if isinstance(cache, Mapping):
        return cache
    private_cache = getattr(backend, "_element_cache", None)
    if isinstance(private_cache, Mapping):
        return private_cache
    return None


async def _grid_snapshot_for_drag(
    backend: Any,
    selector: dict[str, Any],
    *,
    role: str,
    identity: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    grid_snapshot = getattr(backend, "grid_snapshot", None)
    if callable(grid_snapshot):
        result = await grid_snapshot(
            selector,
            rows={"visible_only": True},
            columns=_viewport_columns(identity),
        )
    else:
        grid_visible_rows = getattr(backend, "grid_visible_rows", None)
        if not callable(grid_visible_rows):
            return {}, _drag_blocked(
                reason=f"drag {role} row lookup unavailable",
                requested={role: {"selector": selector}},
                accepted={"backend": "grid_snapshot or grid_visible_rows capable UI backend"},
                next_step="Use a UI backend with visible row evidence.",
            )
        result = await grid_visible_rows(selector)
    if not isinstance(result, Mapping):
        return {}, _drag_blocked(
            reason=f"drag {role} grid lookup returned non-object result",
            requested={role: {"selector": selector}},
            accepted={"grid_result": "object with visible_rows"},
            next_step="Inspect the UI backend grid snapshot implementation.",
        )
    status = str(result.get("status", "PASS")).upper()
    if status not in {"PASS", "OK", "SUCCESS"}:
        return {}, _drag_blocked(
            reason=str(result.get("reason") or f"drag {role} grid lookup failed"),
            requested={role: {"selector": selector}},
            accepted={"grid_result": "PASS with visible_rows"},
            next_step="Resolve the grid selector or backend capability before dragging.",
        )
    return dict(result), None


async def _ensure_drag_row_endpoint_visible(
    backend: Any,
    selector: dict[str, Any],
    endpoint: dict[str, Any],
    *,
    role: str,
    kind: str,
    identity: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if kind not in {"row_index", "row_identity"}:
        return None, _drag_blocked(
            reason=f"drag {role} ensure-visible requires row endpoint",
            requested={role: endpoint},
            accepted={f"{role}.kind": "row_index or row_identity"},
            next_step=f"Use {role}.ensure_visible only with row_index or row_identity targets.",
        )

    row_index = endpoint.get("row_index") if kind == "row_index" else None
    row_key = str(endpoint.get("row_identity") or "") if kind == "row_identity" else None
    rows = (
        dict(endpoint.get("rows"))
        if isinstance(endpoint.get("rows"), Mapping)
        else {"visible_only": True}
    )
    columns = (
        [str(item) for item in endpoint.get("columns", []) if item]
        if isinstance(endpoint.get("columns"), list)
        else _viewport_columns(identity)
    )
    result = await ensure_grid_row_visible(
        backend,
        selector,
        row_index=row_index,
        row_key=row_key,
        identity=identity,
        rows=rows,
        columns=columns,
        max_scrolls=endpoint.get("max_scrolls"),
        scroll_settle_ms=endpoint.get("scroll_settle_ms"),
    )
    if _is_backend_success(result):
        return dict(result), None
    blocked = dict(result) if isinstance(result, Mapping) else {}
    status = str(blocked.get("status", "BLOCKED")).upper()
    blocked["status"] = status if status in {"FAIL", "BLOCKED", "IMPASSE"} else "BLOCKED"
    blocked.setdefault(
        "reason",
        f"grid ensure-visible failed before drag {role} resolution",
    )
    blocked["drop_ensure_visible_result"] = result
    blocked["action_skipped"] = True
    return None, blocked


def _row_from_drag_endpoint(
    snapshot: dict[str, Any],
    endpoint: dict[str, Any],
    *,
    role: str,
    kind: str,
    identity: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    rows = snapshot.get("visible_rows")
    if not isinstance(rows, list):
        return {}, _drag_blocked(
            reason=f"drag {role} visible row evidence unavailable",
            requested={role: endpoint},
            accepted={"visible_rows": "list of visible row objects"},
            next_step="Use a grid backend that returns visible row evidence.",
        )

    if kind == "row_index":
        try:
            raw_row_index = endpoint.get("row_index")
            if raw_row_index is None:
                raise ValueError("missing row_index")
            row_index = int(raw_row_index)
        except (TypeError, ValueError):
            row_index = -1
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            try:
                raw_visible_index = (
                    row.get("row_index")
                    if row.get("row_index") is not None
                    else row.get("index")
                )
                if raw_visible_index is None:
                    raise ValueError("missing row index")
                visible_index = int(raw_visible_index)
            except (TypeError, ValueError):
                visible_index = -1
            if visible_index == row_index:
                return dict(row), None
        return {}, _drag_blocked(
            reason=f"drag {role} row index not visible",
            requested={role: endpoint},
            accepted={"row_index": "currently visible row index"},
            next_step="Scroll the grid or choose a visible row index before dragging.",
        )

    requested_identity = str(endpoint.get("row_identity") or "")
    matches = [
        dict(row)
        for row in rows
        if isinstance(row, Mapping)
        and _row_matches_identity(row, requested_identity, identity)
    ]
    if len(matches) == 1:
        return matches[0], None
    if not matches:
        return {}, _drag_blocked(
            reason=f"drag {role} row identity not visible",
            requested={role: endpoint},
            accepted={"row_identity": "visible row identity"},
            next_step="Use a visible row identity or scroll the grid before dragging.",
        )
    return {}, _drag_blocked(
        reason="duplicate row identity",
        requested={"row_identity": requested_identity},
        accepted={"row_identity": "unique visible row identity"},
        next_step="Disambiguate the row with row_index or cached_element.",
    )


def _endpoint_kind(endpoint: dict[str, Any]) -> str | None:
    for key in ("row_index", "row_identity", "cached_element", "point"):
        if endpoint.get(key) is not None:
            return key
    if endpoint.get("selector") or endpoint.get("automation_id") or endpoint.get("automationId"):
        return "selector"
    return None


def _identity_from_endpoint(
    endpoint: Mapping[str, Any],
    fallback: Mapping[str, Any] | None,
) -> dict[str, Any]:
    endpoint_identity = endpoint.get("identity")
    if isinstance(endpoint_identity, Mapping):
        return dict(endpoint_identity)
    return dict(fallback or {})


def _row_matches_identity(
    row: Mapping[str, Any],
    requested_identity: str,
    identity: Mapping[str, Any],
) -> bool:
    if not requested_identity:
        return False
    candidates = {
        _row_identity(row, identity),
        str(row.get("automation_id") or ""),
        str(row.get("name") or ""),
    }
    cells = row.get("cells")
    if isinstance(cells, Mapping):
        candidates.update(str(value) for value in cells.values())
    cell_values = row.get("cell_values")
    if isinstance(cell_values, list):
        for cell in cell_values:
            if isinstance(cell, Mapping):
                candidates.add(str(cell.get("text") or ""))
    return requested_identity in candidates


def _row_identity(row: Mapping[str, Any], identity: Mapping[str, Any] | None = None) -> str:
    cells = row.get("cells")
    if isinstance(cells, Mapping):
        for key in _viewport_columns(identity or {}):
            if cells.get(key):
                return str(cells[key])
        for value in cells.values():
            if value:
                return str(value)
    cell_values = row.get("cell_values")
    if isinstance(cell_values, list):
        for cell in cell_values:
            if isinstance(cell, Mapping) and cell.get("text"):
                return str(cell["text"])
    for key in ("stable_id", "id", "automation_id", "automationId", "name"):
        if row.get(key):
            return str(row[key])
    return f"row:{row.get('row_index', row.get('index'))}"


def _compact_row_ref(
    row: Mapping[str, Any],
    identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "index": row.get("row_index", row.get("index")),
        "automation_id": row.get("automation_id"),
        "identity": _row_identity(row, identity),
    }


def _viewport_columns(identity: Mapping[str, Any]) -> list[str]:
    columns: list[str] = []
    column = identity.get("column")
    if column:
        columns.append(str(column))
    raw_columns = identity.get("columns")
    if isinstance(raw_columns, list):
        columns.extend(str(item) for item in raw_columns if item)
    elif raw_columns:
        columns.append(str(raw_columns))
    return list(dict.fromkeys(columns))


def _viewport_snapshot_from_rows(
    result: Mapping[str, Any],
    *,
    visible_rows: list[Any],
    selected_rows: list[dict[str, Any]],
    identity: Mapping[str, Any],
) -> dict[str, Any]:
    compact_rows = [
        _viewport_row_ref(row, identity)
        for row in visible_rows
        if isinstance(row, Mapping)
    ]
    indices: list[int] = []
    for row in compact_rows:
        index = row.get("index")
        if isinstance(index, int):
            indices.append(index)
    identity_strategy = _viewport_identity_strategy(identity, compact_rows)
    return {
        "first_visible_index": min(indices) if indices else None,
        "last_visible_index": max(indices) if indices else None,
        "visible_rows": compact_rows,
        "selected_rows": selected_rows,
        "row_count": result.get("row_count"),
        "identity_strategy": identity_strategy,
    }


async def _viewport_bounds_from_backend(
    backend: Any,
    selector: dict[str, Any],
) -> dict[str, int] | None:
    find_element = getattr(backend, "find_element", None)
    if not callable(find_element):
        return None
    try:
        result = await find_element(**_selector_kwargs(selector))
    except Exception:
        return None
    if not isinstance(result, Mapping) or not _is_backend_success(result):
        return None
    return _bounds_from_mapping(result)


def _rows_inside_viewport(
    rows: list[Any],
    viewport_bounds: Mapping[str, int] | None,
) -> list[Any]:
    if viewport_bounds is None:
        return rows
    filtered: list[Any] = []
    saw_row_bounds = False
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        row_bounds = _bounds_from_mapping(row)
        if row_bounds is None:
            continue
        saw_row_bounds = True
        if _bounds_intersect(row_bounds, viewport_bounds):
            filtered.append(row)
    if saw_row_bounds and filtered:
        return filtered
    return rows


def _bounds_intersect(
    left: Mapping[str, int],
    right: Mapping[str, int],
) -> bool:
    return (
        left["x"] < right["x"] + right["width"]
        and left["x"] + left["width"] > right["x"]
        and left["y"] < right["y"] + right["height"]
        and left["y"] + left["height"] > right["y"]
    )


def _viewport_row_ref(row: Mapping[str, Any], identity: Mapping[str, Any]) -> dict[str, Any]:
    row_identity, derived = _viewport_row_identity(row, identity)
    return {
        "index": _viewport_row_index(row),
        "identity": row_identity,
        "derived": derived,
    }


def _viewport_row_identity(
    row: Mapping[str, Any],
    identity: Mapping[str, Any],
) -> tuple[str, bool]:
    column = identity.get("column")
    cells = row.get("cells")
    if column and isinstance(cells, Mapping) and cells.get(str(column)):
        return str(cells[str(column)]), False
    for key in ("stable_id", "id", "automation_id", "name"):
        if row.get(key):
            return str(row[key]), False
    if isinstance(cells, Mapping):
        values = [str(value) for value in cells.values() if value]
        if values:
            return "|".join(values), False
    return f"row:{_viewport_row_index(row)}", True


def _viewport_row_index(row: Mapping[str, Any]) -> int | None:
    row_index = _int_or_none(row.get("row_index"))
    if row_index is not None:
        return row_index
    return _int_or_none(row.get("index"))


def _viewport_identity_strategy(
    identity: Mapping[str, Any],
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    column = identity.get("column")
    strategy: dict[str, Any] = (
        {"kind": "configured_column", "column": str(column)}
        if column
        else {"kind": "row_evidence"}
    )
    if any(bool(row.get("derived")) for row in rows):
        strategy["derived"] = True
    return strategy


def _selected_viewport_rows_from_visible(
    visible_rows: list[Any],
    identity: Mapping[str, Any],
) -> list[dict[str, Any]]:
    return [
        _viewport_row_ref(row, identity)
        for row in visible_rows
        if isinstance(row, Mapping) and bool(row.get("selected"))
    ]


async def _selected_viewport_rows_from_backend(
    backend: Any,
    selector: dict[str, Any],
    identity: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    grid_selected_rows = getattr(backend, "grid_selected_rows", None)
    if not callable(grid_selected_rows):
        return [], _viewport_blocked(
            reason="selected row evidence unavailable",
            selector=selector,
        )
    result = await read_grid_selected_rows(
        backend,
        selector,
        columns=_viewport_columns(identity),
    )
    if _is_non_pass_result(result):
        return [], {
            **dict(result),
            "status": "BLOCKED",
            "reason": str(result.get("reason") or "selected row evidence unavailable"),
        }
    selected_rows = result.get("selected_rows")
    if not isinstance(selected_rows, list):
        return [], _viewport_blocked(
            reason="selected row evidence unavailable",
            selector=selector,
        )
    return [
        _viewport_row_ref(row, identity)
        for row in selected_rows
        if isinstance(row, Mapping)
    ], None


async def _selected_viewport_rows_after_drag(
    backend: Any,
    selector: dict[str, Any],
    identity: Mapping[str, Any],
    *,
    expected_refs: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    last_rows: list[dict[str, Any]] = []
    for attempt in range(SELECTED_PAYLOAD_SETTLE_ATTEMPTS):
        rows, blocked = await _selected_viewport_rows_from_backend(
            backend,
            selector,
            identity,
        )
        if blocked is not None:
            return rows, blocked
        last_rows = rows
        refs = _selected_payload_refs(rows)
        if refs == expected_refs and len(refs) == len(set(refs)):
            return rows, None
        if attempt < SELECTED_PAYLOAD_SETTLE_ATTEMPTS - 1:
            await asyncio.sleep(SELECTED_PAYLOAD_SETTLE_INTERVAL_SECONDS)
    return last_rows, None


def _selected_payload_refs(rows: list[dict[str, Any]]) -> list[str]:
    return [str(row["identity"]) for row in rows if row.get("identity") is not None]


def _viewport_blocked(
    *,
    reason: str,
    selector: dict[str, Any],
) -> dict[str, Any]:
    return {
        "status": "BLOCKED",
        "reason": reason,
        "requested": {"selector": selector, "probe": "ui.grid.viewport"},
        "accepted": {
            "selected_rows": "before and after selected row identities",
            "visible_rows": "visible row identities with row bounds or indices",
        },
        "next_step": "Use a UI backend that returns grid viewport and selected row evidence.",
    }


def _grid_row_request(
    raw_row: Any,
    *,
    adapter: str,
) -> tuple[int | None, str | None, dict[str, Any] | None]:
    if not isinstance(raw_row, Mapping):
        return None, None, _grid_row_blocked(
            adapter=adapter,
            reason="invalid grid row payload",
            requested={"row": raw_row},
        )
    if "index" in raw_row:
        row_index = _int_or_none(raw_row.get("index"))
        if row_index is None:
            return None, None, _grid_row_blocked(
                adapter=adapter,
                reason="invalid grid row index",
                requested={"index": raw_row.get("index")},
            )
        return row_index, None, None
    row_key = raw_row.get("identity", raw_row.get("key"))
    if row_key is None or not str(row_key):
        return None, None, _grid_row_blocked(
            adapter=adapter,
            reason="invalid grid row identity",
            requested={"row": dict(raw_row)},
        )
    return None, str(row_key), None


def _grid_row_blocked(
    *,
    adapter: str,
    reason: str,
    requested: dict[str, Any],
) -> dict[str, Any]:
    return {
        "status": "BLOCKED",
        "reason": reason,
        "requested": requested,
        "accepted": {"row": "object with integer index or string identity"},
        "next_step": f"Provide a visible row payload for {adapter}.",
    }




def _selector_identity(result: Mapping[str, Any]) -> str:
    return str(
        result.get("automationId")
        or result.get("automation_id")
        or result.get("name")
        or ""
    )


def _bounds_from_mapping(value: Mapping[str, Any]) -> dict[str, int] | None:
    for key in ("bounds", "rect", "grid_bounds", "viewport_bounds"):
        bounds = _bounds_from_raw_mapping(value.get(key))
        if bounds is not None:
            return bounds
    return None


def _grid_bounds_from_snapshot(snapshot: Mapping[str, Any]) -> dict[str, int] | None:
    for key in ("grid_bounds", "viewport_bounds", "bounds", "rect"):
        raw = snapshot.get(key)
        bounds = _bounds_from_raw_mapping(raw)
        if bounds is not None:
            return bounds

    visible_rows = snapshot.get("visible_rows")
    if not isinstance(visible_rows, list):
        return None
    row_bounds = [
        bounds
        for row in visible_rows
        if isinstance(row, Mapping)
        for bounds in _candidate_bounds_from_row(row)
        if bounds is not None
    ]
    if not row_bounds:
        return None

    left = min(bounds["x"] for bounds in row_bounds)
    top = min(bounds["y"] for bounds in row_bounds)
    right = max(bounds["x"] + bounds["width"] for bounds in row_bounds)
    bottom = max(bounds["y"] + bounds["height"] for bounds in row_bounds)
    return {
        "x": left,
        "y": top,
        "width": right - left,
        "height": bottom - top,
    }


def _bounds_from_raw_mapping(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        bounds = {
            "x": round(float(raw["x"])),
            "y": round(float(raw["y"])),
            "width": round(float(raw["width"])),
            "height": round(float(raw["height"])),
        }
    except (KeyError, TypeError, ValueError):
        return None
    if bounds["width"] <= 0 or bounds["height"] <= 0:
        return None
    return bounds


def _candidate_bounds_from_row(row: Mapping[str, Any]) -> list[dict[str, int] | None]:
    return [
        _bounds_from_raw_mapping(row.get(key))
        for key in ("bounds", "rect", "grid_bounds", "viewport_bounds")
    ]


def _center_point(bounds: Mapping[str, int]) -> dict[str, int]:
    return {
        "x": int(bounds["x"] + bounds["width"] / 2),
        "y": int(bounds["y"] + bounds["height"] / 2),
    }


def _point_drag_route(
    *,
    source: dict[str, Any],
    path: list[dict[str, Any]],
    drop: dict[str, Any],
) -> tuple[dict[str, int], dict[str, Any] | None]:
    if source.get("kind") != "point":
        return {}, _drag_blocked(
            reason="drag source requires coordinate resolution",
            requested={"source": source},
            accepted={"source.kind": "point with screen coordinates"},
            next_step="Resolve row or selector sources to screen coordinates before ui.drag.",
        )

    start = _screen_point(source.get("point"))
    end = _screen_point(drop) or _screen_point(path[-1] if path else None)
    if start is None or end is None:
        return {}, _drag_blocked(
            reason="drag route requires screen coordinates",
            requested={"source": source, "path": path, "drop": drop},
            accepted={
                "source.point": "screen coordinate object",
                "drop": "screen coordinate object or final screen waypoint",
            },
            next_step="Provide source.point and drop using relative_to: screen.",
        )
    return {
        "from_x": start[0],
        "from_y": start[1],
        "to_x": end[0],
        "to_y": end[1],
    }, None


def _mapping_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _screen_point(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, Mapping):
        return None
    if str(value.get("relative_to") or "screen") != "screen":
        return None
    try:
        return round(float(value["x"])), round(float(value["y"]))
    except (KeyError, TypeError, ValueError):
        return None


def _selector_from_endpoint(endpoint: Mapping[str, Any]) -> dict[str, Any] | None:
    selector = endpoint.get("selector")
    if isinstance(selector, Mapping):
        return dict(selector)
    if endpoint.get("automation_id") or endpoint.get("automationId") or endpoint.get("name"):
        return _selector_kwargs(dict(endpoint))
    return None


def _relative_point_from_evidence(
    route_evidence: Mapping[str, Any],
    prefix: str,
    waypoint: Mapping[str, Any],
) -> tuple[int, int] | None:
    raw_point = route_evidence.get(f"{prefix}_point")
    if (
        prefix == "source"
        and route_evidence.get("source_resolution") == "guarded_child"
        and isinstance(raw_point, Mapping)
    ):
        offset = _source_offset_point(raw_point, waypoint)
        if offset is not None:
            return offset["x"], offset["y"]
    bounds = route_evidence.get(f"{prefix}_bounds")
    if isinstance(bounds, Mapping):
        point = _relative_point(bounds, waypoint)
        if point is not None:
            return point
    if isinstance(raw_point, Mapping):
        return _screen_point({"x": raw_point.get("x"), "y": raw_point.get("y")})
    return None


def _relative_point(
    bounds: Mapping[str, Any],
    waypoint: Mapping[str, Any],
) -> tuple[int, int] | None:
    try:
        x = _relative_axis(float(bounds["x"]), float(bounds["width"]), waypoint["x"])
        y = _relative_axis(float(bounds["y"]), float(bounds["height"]), waypoint["y"])
    except (KeyError, TypeError, ValueError):
        return None
    return int(round(x)), int(round(y))


def _relative_axis(origin: float, size: float, raw_value: Any) -> float:
    value = float(raw_value)
    if 0.0 <= value <= 1.0:
        return origin + (size * value)
    return origin + value


def _point_payload(point: tuple[int, int], source: Mapping[str, Any]) -> dict[str, int]:
    payload = {"x": point[0], "y": point[1]}
    if "hold_ms" in source:
        payload["hold_ms"] = _non_negative_int(source["hold_ms"])
    return payload


def _same_point(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    return left.get("x") == right.get("x") and left.get("y") == right.get("y")


def _non_negative_int(value: Any) -> int:
    try:
        candidate = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, candidate)


def _non_bool_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _positive_int(value: Any, *, default: int) -> int:
    if value is None:
        return default
    try:
        candidate = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, candidate)


def _grid_selection_indices(value: Any) -> tuple[list[int], dict[str, Any] | None]:
    raw_indices = value or []
    if not isinstance(raw_indices, list):
        return [], _adapter_blocked(
            "ui.grid.select_indices",
            "indices must be a list",
        )
    indices: list[int] = []
    for raw_index in raw_indices:
        if isinstance(raw_index, bool):
            return [], _adapter_blocked(
                "ui.grid.select_indices",
                "indices must be non-negative integers",
            )
        if isinstance(raw_index, int):
            index = raw_index
        elif isinstance(raw_index, str) and raw_index.strip().isdigit():
            index = int(raw_index)
        else:
            return [], _adapter_blocked(
                "ui.grid.select_indices",
                "indices must be non-negative integers",
            )
        if index < 0:
            return [], _adapter_blocked(
                "ui.grid.select_indices",
                "indices must be non-negative integers",
            )
        indices.append(index)
    return indices, None


def _contiguous_index_range(indices: list[int]) -> tuple[int, int] | None:
    if not indices:
        return None
    start = min(indices)
    end = max(indices)
    if sorted(indices) != list(range(start, end + 1)):
        return None
    return start, end


def _drag_blocked(
    *,
    reason: str,
    requested: dict[str, Any],
    accepted: dict[str, Any],
    next_step: str,
) -> dict[str, Any]:
    return {
        "status": "BLOCKED",
        "reason": reason,
        "requested": requested,
        "accepted": accepted,
        "next_step": next_step,
    }


def _path_drag_blocked(reason: str) -> dict[str, Any]:
    return {
        "status": "BLOCKED",
        "reason": reason,
        "requested": {
            "adapter": "ui.drag",
            "capability": "path-aware drag",
        },
        "accepted": {
            "backend": "FlaUI drag_path",
            "capability": "real pointer path with waypoint holds",
        },
        "next_step": (
            "Use the FlaUI bridge backend for release-critical path-aware drag proof."
        ),
    }


def _drag_backend_exception_blocked(operation: str, exc: Exception) -> dict[str, Any]:
    return {
        "status": "BLOCKED",
        "reason": f"{operation} raised exception",
        "requested": {
            "adapter": "ui.drag",
            "operation": operation,
        },
        "accepted": {
            "backend": "UI backend calls return structured PASS/BLOCKED results",
        },
        "next_step": "Inspect the UI backend selector and grid evidence logs.",
        "exception": {
            "type": type(exc).__name__,
            "message": str(exc),
        },
    }


def _has_backend_path_evidence(
    result: Mapping[str, Any],
    backend_route: Mapping[str, Any],
) -> bool:
    top_level_evidence = (
        isinstance(result.get("path_points"), list)
        and bool(result.get("path_points"))
        and isinstance(result.get("final_pointer"), Mapping)
    )
    route_evidence = (
        isinstance(backend_route.get("move_points"), list)
        and bool(backend_route.get("move_points"))
        and isinstance(backend_route.get("final_pointer"), Mapping)
    )
    return top_level_evidence or route_evidence


async def _settle_after_state_change(result: dict[str, Any]) -> dict[str, Any]:
    status = str(result.get("status", "PASS")).upper()
    if status not in {"PASS", "OK", "SUCCESS"}:
        return result

    await asyncio.sleep(STATE_CHANGE_SETTLE_SECONDS)
    settled = dict(result)
    settled.setdefault("settled_ms", int(STATE_CHANGE_SETTLE_SECONDS * 1000))
    return settled


async def _backend_or_blocked(ensure_ui_connected: BackendProvider) -> Any:
    last_error: Exception | None = None
    for delay in (0.0, 0.1, 0.2, 0.5, 1.0):
        if delay:
            await asyncio.sleep(delay)
        try:
            return await ensure_ui_connected()
        except Exception as exc:
            last_error = exc

    assert last_error is not None
    return {
        "status": "BLOCKED",
        "reason": str(last_error),
        "operation": "ui backend connect",
    }


def _adapter_blocked(adapter: str, reason: str) -> dict[str, Any]:
    return {
        "status": "BLOCKED",
        "reason": reason,
        "requested": {"adapter": adapter},
        "accepted": {"adapter_names": [adapter]},
        "next_step": f"Connect a service adapter for {adapter}.",
    }


def _is_selector_miss(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    status = str(result.get("status", "PASS")).upper()
    if status not in {"FAIL", "BLOCKED", "NOT_FOUND"}:
        return False
    if result.get("found") is False:
        return True
    reason = str(result.get("reason") or result.get("error") or "").lower()
    return any(
        marker in reason
        for marker in (
            "not found",
            "not_found",
            "no element",
            "no such element",
            "no matching element",
            "selector not found",
            "unable to find",
        )
    )


def _is_non_pass_result(result: Any) -> bool:
    if not isinstance(result, dict) or "status" not in result:
        return False
    status = str(result.get("status", "PASS")).upper()
    return status not in {"PASS", "OK", "SUCCESS"}


def _is_backend_success(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    return str(result.get("status", "PASS")).upper() in {"PASS", "OK", "SUCCESS"}


def _backend_failure_result(result: Any, *, operation: str) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {
            "status": "FAIL",
            "reason": f"{operation} returned non-object result",
            "result": result,
        }
    failure = dict(result)
    failure.setdefault("status", "FAIL")
    failure.setdefault("reason", f"{operation} failed")
    return failure


def _selector_blocked(
    selector: dict[str, Any],
    *,
    result: dict[str, Any],
) -> dict[str, Any]:
    return {
        "status": "BLOCKED",
        "reason": "selector not found",
        "requested": {"selector": selector},
        "accepted": {
            "selector_keys": [
                "automation_id",
                "name",
                "control_type",
                "root_id",
                "xpath",
            ]
        },
        "next_step": "Inspect the fixture UI tree and update the selector.",
        "result": result,
    }


def _bounded_text_result(result: dict[str, Any]) -> dict[str, Any]:
    allowed_keys = (
        "status",
        "text",
        "source",
        "found",
        "reason",
        "error",
        "matched",
        "automation_id",
        "name",
        "control_type",
    )
    return {key: result[key] for key in allowed_keys if key in result}


def _bounded_ui_result(result: dict[str, Any]) -> dict[str, Any]:
    unbounded_keys = {"full_tree", "raw_tree", "ui_tree", "window_tree"}
    return {key: value for key, value in result.items() if key not in unbounded_keys}


def _element_center(result: Mapping[str, Any]) -> tuple[int, int] | None:
    rect = result.get("rect", result.get("rectangle"))
    if not isinstance(rect, Mapping):
        return None
    if all(key in rect for key in ("x", "y", "width", "height")):
        try:
            return (
                int(float(rect["x"]) + float(rect["width"]) / 2),
                int(float(rect["y"]) + float(rect["height"]) / 2),
            )
        except (TypeError, ValueError):
            return None
    if all(key in rect for key in ("left", "top", "right", "bottom")):
        try:
            return (
                int((float(rect["left"]) + float(rect["right"])) / 2),
                int((float(rect["top"]) + float(rect["bottom"])) / 2),
            )
        except (TypeError, ValueError):
            return None
    return None


def _selector(args: dict[str, Any]) -> dict[str, Any]:
    if "selector" not in args:
        return {}
    selector = args["selector"]
    if not isinstance(selector, dict):
        raise TypeError("selector must be an object when provided")
    return dict(selector)


def _should_use_invoke_fallback(result: Any, fallback: Any) -> bool:
    if fallback is None or not isinstance(result, dict):
        return False
    return str(result.get("status", "")).upper() in {
        "FAIL",
        "BLOCKED",
        "UNSUPPORTED",
        "AMBIGUOUS",
    }


async def _invoke_fallback_key_sequence(
    backend: Any,
    fallback: Any,
    *,
    primary_error: str,
) -> dict[str, Any]:
    if not isinstance(fallback, dict):
        return {
            "status": "FAIL",
            "reason": "fallback_key_sequence must be an object",
            "primary_error": primary_error,
        }

    selector = _fallback_selector(fallback)
    if isinstance(selector, dict) and selector.get("status") == "FAIL":
        return {
            **selector,
            "primary_error": primary_error,
        }
    modifiers = fallback.get("modifiers") or []
    keys = fallback.get("keys") or []
    if not isinstance(modifiers, list) or not isinstance(keys, list):
        return {
            "status": "FAIL",
            "reason": "fallback_key_sequence modifiers and keys must be lists",
            "primary_error": primary_error,
        }

    fallback_result = await run_scoped_key_sequence(
        backend,
        selector,
        modifiers=[str(item) for item in modifiers],
        keys=[str(item) for item in keys],
    )
    status = str(fallback_result.get("status", "PASS")).upper()
    return {
        "status": status,
        "invoked": status == "PASS",
        "method": "fallback_key_sequence",
        "primary_error": primary_error,
        "fallback": fallback_result,
    }


def _fallback_selector(fallback: dict[str, Any]) -> dict[str, Any]:
    selector_source = fallback.get("selector")
    if selector_source is not None:
        if not isinstance(selector_source, dict):
            return {
                "status": "FAIL",
                "reason": "fallback_key_sequence.selector must be an object",
            }
        return dict(selector_source)

    return {
        key: fallback[key]
        for key in (
            "automation_id",
            "automationId",
            "name",
            "control_type",
            "controlType",
            "root_id",
            "rootAutomationId",
            "xpath",
        )
        if fallback.get(key)
    }


def _selector_kwargs(selector: dict[str, Any]) -> dict[str, Any]:
    return {
        "automation_id": selector.get("automation_id") or selector.get("automationId"),
        "name": selector.get("name"),
        "control_type": selector.get("control_type") or selector.get("controlType"),
        "root_id": selector.get("root_id") or selector.get("rootAutomationId"),
        "xpath": selector.get("xpath"),
    }


def _bridge_selector_kwargs(selector: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if selector.get("automation_id") or selector.get("automationId"):
        params["automationId"] = selector.get("automation_id") or selector.get("automationId")
    if selector.get("name"):
        params["name"] = selector["name"]
    if selector.get("control_type") or selector.get("controlType"):
        params["controlType"] = selector.get("control_type") or selector.get("controlType")
    if selector.get("root_id") or selector.get("rootAutomationId"):
        params["rootAutomationId"] = selector.get("root_id") or selector.get("rootAutomationId")
    if selector.get("xpath"):
        params["xpath"] = selector["xpath"]
    return params
