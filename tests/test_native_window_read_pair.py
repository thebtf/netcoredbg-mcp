import pytest

from .native_window_discovery_consumer import Call, ObservationError, Recorder
from .native_window_read_pair import (
    candidate_reference_frameworks,
    compare_pair,
    diagnostic_profiles,
    drained,
)


def test_first_named_action_keeps_all_three_primary_fixtures_and_never_uses_the_wheel():
    frameworks = ("wpf", "winforms", "avalonia")
    assert candidate_reference_frameworks("NCD-030", ("ui_invoke",), ("primary",), frameworks,
                                          "first-named", None) == ()
    with pytest.raises(ValueError, match="requires only native primary invoke"):
        candidate_reference_frameworks("NCD-030", ("ui_invoke",), ("fallback",), frameworks,
                                       "first-named", None)
    with pytest.raises(ValueError, match="wrong reference fixture set"):
        candidate_reference_frameworks("NCD-030", ("ui_invoke",), ("primary",), frameworks,
                                       "first-named", ("wpf",))


@pytest.mark.parametrize(("card", "tools", "profiles", "frameworks", "reference", "selected"), [
    ("NCD-043", ("start_debug", "ui_realize_virtualized_item", "ui_click", "stop_debug"),
     ("primary",), ("wpf",), None, ()),
    ("NCD-043", ("start_debug", "ui_realize_virtualized_item", "ui_click", "stop_debug"),
     ("primary",), ("wpf",), ("wpf",), None),
    ("NCD-043", ("start_debug", "ui_realize_virtualized_item", "ui_click", "stop_debug"),
     ("primary", "fallback"), ("wpf",), None, None),
    ("NCD-043", ("start_debug", "ui_realize_virtualized_item", "ui_click", "stop_debug"),
     ("primary",), ("wpf", "winforms"), None, None),
    ("NCD-031", ("start_debug", "ui_realize_virtualized_item", "ui_click", "stop_debug"),
     ("primary",), ("wpf",), None, None),
    ("NCD-043", ("start_debug", "ui_realize_virtualized_item", "ui_click_at", "stop_debug"),
     ("primary",), ("wpf",), None, None),
])
def test_literal_grid_dispatch_admits_only_the_candidate_wpf_prompt(card, tools, profiles, frameworks, reference, selected):
    arguments = card, tools, profiles, frameworks, "literal-prompt-grid", reference
    if selected is None:
        with pytest.raises(ValueError):
            candidate_reference_frameworks(*arguments)
    else:
        assert candidate_reference_frameworks(*arguments) == selected


@pytest.mark.parametrize("profiles", [("primary",), ("fallback",), ("primary", "fallback")])
def test_long_batch_scope_only_admits_the_requested_wpf_batch_profiles(profiles):
    tools = ("ui_send_keys_batch",)
    scope = "owned-text-long-batch"
    assert candidate_reference_frameworks("NCD-032", tools, profiles, ("wpf",), scope, None) == ()
    with pytest.raises(ValueError, match="only the installed WPF batch tool"):
        candidate_reference_frameworks("NCD-032", tools + ("ui_send_keys",), profiles, ("wpf",), scope, None)
    with pytest.raises(ValueError, match="only the installed WPF batch tool"):
        candidate_reference_frameworks("NCD-032", tools, profiles, ("winforms",), scope, None)
    with pytest.raises(ValueError, match="wrong reference fixture set"):
        candidate_reference_frameworks("NCD-032", tools, profiles, ("wpf",), scope, ("wpf",))


def test_hover_scope_admits_only_native_primary_wpf_hover():
    tools, profiles, frameworks = ("ui_hover",), ("primary",), ("wpf",)
    assert candidate_reference_frameworks("NCD-031", tools, profiles, frameworks, "owned-hover", None) == ()
    for card, selected_tools, selected_profiles, selected_frameworks in (
        ("NCD-032", tools, profiles, frameworks),
        ("NCD-031", tools + ("ui_send_keys_batch",), profiles, frameworks),
        ("NCD-031", tools, ("fallback",), frameworks),
        ("NCD-031", tools, profiles, ("winforms",)),
    ):
        with pytest.raises(ValueError, match="only the installed native primary WPF route"):
            candidate_reference_frameworks(card, selected_tools, selected_profiles, selected_frameworks, "owned-hover", None)
    with pytest.raises(ValueError, match="wrong reference fixture set"):
        candidate_reference_frameworks("NCD-031", tools, profiles, frameworks, "owned-hover", frameworks)


def test_fallback_scoped_click_replays_only_the_installed_native_wpf_clicks():
    scope = "fallback-scoped-click"
    args = ("NCD-031", ("ui_click",), ("fallback",), ("wpf",), scope)
    assert candidate_reference_frameworks(*args, None) == ()
    with pytest.raises(ValueError, match="wrong reference fixture set"):
        candidate_reference_frameworks(*args, ("wpf",))
    for tools, profiles in ((args[1], ("primary",)), (("ui_click", "ui_right_click"), args[2])):
        with pytest.raises(ValueError, match="only the installed native fallback WPF route"):
            candidate_reference_frameworks(args[0], tools, profiles, *args[3:], None)


def test_only_the_requested_backend_runs_in_a_diagnostic():
    assert diagnostic_profiles("primary") == ("primary",)
    assert diagnostic_profiles("fallback") == ("fallback",)
    assert diagnostic_profiles("both") == ("primary", "fallback")
    with pytest.raises(ValueError, match="unknown installed backend"):
        diagnostic_profiles("other")


def test_a_missing_decoy_or_an_unobserved_exit_cannot_admit_another_window():
    row = {"pid": 11, "exit_code": 0, "remaining_observed_processes": 0, "forced": False}
    other = {**row, "pid": 21}
    assert drained({"peer": row, "decoy": other})
    assert not drained({"peer": row})
    for key, value in (("forced", True), ("remaining_observed_processes", 1), ("exit_code", None),
                       ("exit_code", False), ("remaining_observed_processes", False)):
        assert not drained({"peer": row, "decoy": {**other, key: value}})
        assert not drained({"peer": row, "decoy": {**other, key: value}})


def test_two_empty_or_different_observations_do_not_count_as_the_same_read():
    peers = (Recorder("wpf", "reference"), Recorder("wpf", "candidate"))
    tools = ("ui_read_text",)
    with pytest.raises(ValueError, match="missing"):
        compare_pair(*peers, tools)
    for peer, name in zip(peers, ("First", "Other"), strict=True):
        request = {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": tools[0], "arguments": {}},
        }
        response = {"jsonrpc": "2.0", "id": 4, "result": {"structuredContent": {"text": name}}}
        peer.record(
            "tool:ui_read_text",
            "read control",
            {"text": name},
            [Call(tools[0], {}, request, response)],
        )
    with pytest.raises(ObservationError):
        compare_pair(*peers, tools)
