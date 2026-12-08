import pytest

from .native_file_open_clock import calibrate_record


def receipt():
    return {
        'kind': 'completed', 'pid': 42, 'birth': 900, 'stopped': True, 'frequency': 10_000_000,
        'EventsLost': 0, 'LogBuffersLost': 0, 'RealTimeBuffersLost': 0, 'sourceEventsLost': 0,
        'before': {'Pid': 42, 'Tid': 51, 'Qpc': 105}, 'after': {'Pid': 42, 'Tid': 51, 'Qpc': 125},
    }


def test_calibration_compares_raw_create_times_to_independent_brackets():
    assert calibrate_record(receipt(), 42, 900, {'before': (10_100, 10_900), 'after': (12_100, 12_900)}) == {
        'before': 10_500, 'after': 12_500,
    }


@pytest.mark.parametrize('change', [
    {'birth': 901}, {'stopped': False}, {'EventsLost': 1}, {'RealTimeBuffersLost': 1},
    {'after': {'Pid': 43, 'Tid': 51, 'Qpc': 125}}, {'after': {'Pid': 42, 'Tid': 51, 'Qpc': 106}},
])
def test_calibration_rejects_missing_custody_loss_or_unrelated_open(change):
    with pytest.raises(ValueError):
        calibrate_record({**receipt(), **change}, 42, 900, {'before': (10_100, 10_900), 'after': (12_100, 12_900)})
