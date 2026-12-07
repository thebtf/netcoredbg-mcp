import pytest

from .native_pointer_scroll_consumer import expected_scroll, require_click_effect, require_effect
from .native_window_discovery_consumer import ObservationError
from .native_window_read_pair import candidate_reference_frameworks


def test_selector_click_slice_is_native_primary_wpf_only():
    args = ('NCD-031', ('ui_click',), ('primary',), ('wpf',), 'click')
    assert candidate_reference_frameworks(*args, None) == ()
    with pytest.raises(ValueError):
        candidate_reference_frameworks(*args, ('wpf',))
    with pytest.raises(ValueError):
        candidate_reference_frameworks(*args[:2], ('fallback',), *args[3:], None)


def test_page_displacement_stays_on_requested_axis_and_clamps_at_boundary():
    report = {'scrollOffset': 28, 'scrollExtent': 270, 'scrollViewport': 57,
              'horizontalOffset': 13, 'horizontalExtent': 240, 'horizontalViewport': 108}
    assert expected_scroll(report, 'down', 3) == {'scrollOffset': 199, 'horizontalOffset': 13}
    assert expected_scroll(report, 'left', 2) == {'scrollOffset': 28, 'horizontalOffset': 0}
    assert expected_scroll(report, 'right', 3) == {'scrollOffset': 28, 'horizontalOffset': 240}
    assert expected_scroll(report, 'up', 1) == {'scrollOffset': 0, 'horizontalOffset': 13}


def test_scroll_cannot_credit_a_click_or_movement_on_the_wrong_axis():
    before = {'pid': 42, 'processStartTicks': '1500', 'hwnd': '77', 'seq': 1, 'lastSequence': 0,
              'dropped': 0, 'packets': [], 'buttonClicks': 0, 'scrollOffset': 0, 'scrollExtent': 270,
              'scrollViewport': 57, 'horizontalOffset': 13, 'horizontalExtent': 240, 'horizontalViewport': 108}
    after = {**before, 'seq': 2, 'scrollOffset': 114}
    require_effect(before, after, 'down', 2)
    for wrong in ({'scrollOffset': 57}, {'horizontalOffset': 14}, {'buttonClicks': 1},
                  {'scrollViewport': 60}, {'packets': [{'seq': 1, 'kind': 'wheel'}], 'lastSequence': 1}):
        with pytest.raises(ObservationError):
            require_effect(before, {**after, **wrong}, 'down', 2)


def test_stealth_provider_observer_requires_observed_activation_and_restoration():
    before = {'pid': 42, 'processStartTicks': '1500', 'hwnd': '77', 'seq': 1, 'lastSequence': 0,
              'dropped': 0, 'packets': [], 'buttonClicks': 0, 'providerForegroundHwnd': None,
              'foregroundHwnd': '88', 'scrollOffset': 0, 'horizontalOffset': 0}
    after = {**before, 'seq': 2, 'buttonClicks': 1, 'providerForegroundHwnd': '77'}
    require_click_effect(before, after, True, foreground_restored=True)
    for wrong in ({'providerForegroundHwnd': None}, {'providerForegroundHwnd': '99'},
                  {'foregroundHwnd': '77'}, {'foregroundHwnd': '99'}):
        with pytest.raises(ObservationError):
            require_click_effect(before, {**after, **wrong}, True, foreground_restored=True)


def test_provider_click_requires_one_activation_without_pointer_input():
    before = {'pid': 42, 'processStartTicks': '1500', 'hwnd': '77', 'seq': 1, 'lastSequence': 0,
              'dropped': 0, 'packets': [], 'buttonClicks': 0, 'scrollOffset': 0, 'horizontalOffset': 0}
    valid = {**before, 'seq': 2, 'buttonClicks': 1}
    require_click_effect(before, valid, True)
    for invalid in ({'buttonClicks': 0}, {'buttonClicks': 2}, {'scrollOffset': 50},
                    {'packets': [{'seq': 1, 'kind': 'left-down'}], 'lastSequence': 1}):
        with pytest.raises(ObservationError):
            require_click_effect(before, {**valid, **invalid}, True)
    with pytest.raises(ObservationError):
        require_click_effect(before, valid, False)
