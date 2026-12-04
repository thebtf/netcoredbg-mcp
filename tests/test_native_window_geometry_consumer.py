from copy import deepcopy

import pytest

from .native_window_discovery_consumer import ObservationError
from .native_window_geometry_consumer import closed_secondary, require_clamp, resize_report, same_windows
from .native_window_state_consumer import TITLES, snapshot
from .test_native_window_focus_consumer import observation


def scene():
    raw = observation()
    for w in raw['focus']['windows']:
        w.update(title=TITLES[w['role']], visualState='Normal', stateChanges=0, closedEvents=0)
    return raw


def report():
    after = snapshot(scene()); b = after['windows']['B']; b['dpi'] = 144
    size = {'width': 360, 'height': 195}; b['rect'].update(x=24, y=36, **size)
    px = {'left': 24, 'top': 36, 'right': 384, 'bottom': 231}
    req = {'width': 180, 'height': 90, 'unit': 'uia_pattern_units', 'coordinate_space': 'UIA.TransformPattern.Resize'}
    geom = {'status':'available', 'hwnd':int(b['hwnd']), 'dpi':{'value':144}, 'dpi_scale':{'reference_dpi':96, 'value':1.5}}
    comp = {'status':'MISMATCH', 'mismatch_fields':['uia_width','uia_height','window_width','window_height'], 'requested':req, 'actual':{}}
    for key, api in [('uia_bounds','UIA.BoundingRectangle'), ('window_bounds','GetWindowRect')]:
        geom[key] = {'physical_px':px.copy(), 'dip':{k:v/1.5 for k,v in px.items()}, 'coordinate_space':'screen', 'source_api':api}
        comp['actual'][key] = {**size,'unit':'physical_px','source_api':api}
    return {'resized':True,'width':180,'height':90,'window_title':TITLES['B'],'request':req,'geometry':geom,'target_comparability':comp}, after


def test_constrained_dimensions_are_not_fabricated_as_exact_at_144_dpi():
    body, after = report()
    assert resize_report(body, after, 180, 90) == 'MISMATCH'
    for wrong in ('target', 'dip', 'classification', 'physical'):
        damaged = deepcopy(body)
        if wrong == 'target': damaged['geometry']['hwnd'] = int(after['windows']['A']['hwnd'])
        if wrong == 'dip': damaged['geometry']['window_bounds']['dip']['right'] = 384
        if wrong == 'classification': damaged['target_comparability']['status'] = 'MATCHED'
        if wrong == 'physical': damaged['geometry']['window_bounds']['physical_px']['right'] = 180
        with pytest.raises(ObservationError): resize_report(damaged, after, 180, 90)


def test_unchanged_or_only_partially_constrained_bounds_are_not_a_clamp():
    before = {'width':630, 'height':345}
    require_clamp(before, {'width':360, 'height':195}, 240, 130, 144, 'MISMATCH')
    for wrong in (before, {'width':360, 'height':345}, {'width':400, 'height':200}):
        with pytest.raises(ObservationError): require_clamp(before, wrong, 240, 130, 144, 'MISMATCH')


def test_geometry_change_of_sibling_is_detected_before_comparing_reply():
    before = snapshot(scene()); after = deepcopy(before)
    after['windows']['A']['rect']['x'] += 10
    with pytest.raises(ObservationError, match='parent'): same_windows(before, after)


@pytest.mark.parametrize('change', ['x', 'width', 'dpi', 'missing', 'unobserved'])
def test_foreign_window_cannot_move_or_lose_physical_evidence(change):
    from .native_window_geometry_consumer import fixed_decoy
    from .test_native_window_focus_consumer import _decoy
    a, b = _decoy(1), _decoy(2)
    for v in (a, b): v.update(rect={'x': 31, 'y': -17, 'width': 320, 'height': 200}, dpi=144)
    fixture = snapshot(scene())
    assert fixed_decoy((1, a), (2, b), fixture)['physicalRect']['y'] == -17
    if change == 'missing': b.pop('dpi')
    elif change == 'unobserved': a['rect'] = b['rect'] = None
    elif change == 'dpi': b['dpi'] = 96
    else: b['rect'][change] += 1
    with pytest.raises(ObservationError): fixed_decoy((1, a), (2, b), fixture)


def test_only_closed_event_and_original_surviving_parent_confirm_destruction():
    raw = scene(); before = snapshot(raw)
    b = raw['focus']['windows'][1]; b.update(visible=False, rect=None, closedEvents=1)
    closed_secondary(before, raw)
    b['closedEvents'] = 0
    with pytest.raises(ObservationError, match='Closed event'): closed_secondary(before, raw)
    b['closedEvents'] = 1; raw['focus']['windows'][0]['closedEvents'] = 1
    with pytest.raises(ObservationError, match='parent'): closed_secondary(before, raw)
