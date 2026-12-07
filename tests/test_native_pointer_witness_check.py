import pytest

from .native_physical_click_consumer import require_delivery, require_no_delivery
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


def physical_interval():
    before = {**sample(4, 0, 0, []), 'dpi': 144, 'buttonClicks': 0}
    packet = {'screenX': -2080, 'screenY': 152, 'clientX': 15, 'clientY': 30, 'mapped': True,
              'dpi': 144, 'signature': 0x4E434442, 'right': False}
    after = {**before, 'seq': 5, 'lastSequence': 2, 'buttonClicks': 1,
             'packets': [{**packet, 'seq': 1, 'kind': 'left-down', 'left': True},
                         {**packet, 'seq': 2, 'kind': 'left-up', 'left': False}]}
    return before, after


def test_real_delivery_oracle_accepts_one_signed_pair_at_the_requested_physical_point():
    before, after = physical_interval()
    assert len(require_delivery(before, after, {'x': -2080, 'y': 152}, client=(15, 30), dpi=144)) == 2
    require_no_delivery(before, {**before, 'seq': 5})


@pytest.mark.parametrize('altered', [{'signature': 0}, {'dpi': 96}, {'screenX': 2080}, {'clientY': 31},
                                     {'kind': 'right-up'}, {'left': True}])
def test_click_oracle_does_not_credit_wrong_dispatch_even_if_the_button_activated(altered):
    before, after = physical_interval()
    after['packets'][1].update(altered)
    with pytest.raises(ValueError):
        require_delivery(before, after, {'x': -2080, 'y': 152}, client=(15, 30), dpi=144)


def test_refusal_oracle_detects_even_a_lone_release_at_the_wrong_receiver():
    before, after = physical_interval()
    after.update(lastSequence=1, buttonClicks=0, packets=[{**after['packets'][1], 'seq': 1}])
    with pytest.raises(ValueError, match='unexpected button input'):
        require_no_delivery(before, after)
