"""T017: the investigation state machine of data-model.md."""

import pytest

from roottrail_domain.model import InvestigationStatus as S

ALLOWED = {
    (S.RECEIVED, S.QUEUED),
    (S.RECEIVED, S.NOT_INVESTIGATED),
    (S.QUEUED, S.RUNNING),
    (S.QUEUED, S.FAILED),
    (S.RUNNING, S.REPORTING),
    (S.RUNNING, S.HALTED),
    (S.RUNNING, S.FAILED),
    (S.RUNNING, S.QUEUED),
    (S.REPORTING, S.COMPLETED),
    (S.REPORTING, S.HALTED),
    (S.REPORTING, S.FAILED),
    (S.COMPLETED, S.PURGED),
    (S.HALTED, S.PURGED),
    (S.FAILED, S.PURGED),
    (S.NOT_INVESTIGATED, S.PURGED),
}


@pytest.mark.parametrize("source", list(S))
@pytest.mark.parametrize("target", list(S))
def test_transitions(source: S, target: S) -> None:
    assert source.can_transition_to(target) == ((source, target) in ALLOWED)


def test_terminal_and_active() -> None:
    assert {s for s in S if s.is_active} == {S.QUEUED, S.RUNNING, S.REPORTING}
    assert {s for s in S if s.is_terminal} == {
        S.COMPLETED,
        S.HALTED,
        S.FAILED,
        S.NOT_INVESTIGATED,
        S.PURGED,
    }
