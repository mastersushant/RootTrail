"""T018: domain errors."""

from roottrail_domain.errors import (
    ConflictError,
    DomainError,
    InvalidStateTransitionError,
    OptimisticLockError,
)


def test_hierarchy_and_message() -> None:
    error = InvalidStateTransitionError("Investigation", "COMPLETED", "RUNNING")
    assert isinstance(error, ConflictError)
    assert isinstance(error, DomainError)
    assert issubclass(OptimisticLockError, ConflictError)
    assert str(error) == "Investigation: transition COMPLETED -> RUNNING is not allowed"
