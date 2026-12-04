import pytest

from .native_pointer_witness_check import check, delta


def sample(seq, cursor, dropped, numbers):
    return {'pid': 41, 'processStartTicks': '125000', 'hwnd': '98', 'seq': seq,
            'lastSequence': cursor, 'dropped': dropped, 'packets': [{'seq': n} for n in numbers]}


def test_interval_is_complete_when_only_older_events_were_dropped():
    before = sample(2, 4, 0, range(1, 5))
    assert delta(before, sample(3, 6, 4, (5, 6))) == [{'seq': 5}, {'seq': 6}]
    assert delta(before, sample(3, 4, 2, (3, 4))) == []


@pytest.mark.parametrize('changed', [{'pid': 42}, {'processStartTicks': '125001'}, {'hwnd': '99'}, {'seq': 2},
                                     {'packets': [{'seq': 5}, {'seq': 5}]}, {'dropped': 5, 'packets': [{'seq': 6}]},
                                     {'lastSequence': 1000000000000}])
def test_a_gap_or_replaced_receiver_cannot_prove_an_interval(changed):
    with pytest.raises(ValueError):
        delta(sample(2, 4, 0, range(1, 5)), {**sample(3, 6, 4, (5, 6)), **changed})


def test_off_worker_refusal_precedes_looking_for_the_executable(monkeypatch):
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'self-hosted')
    with pytest.raises(ValueError, match='GitHub-hosted'):
        check('not-a-fixture.exe')
