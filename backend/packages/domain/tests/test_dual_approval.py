"""Dual-approval waiver rules (FR-042, FR-045, Principle IV; T150b, reused by T175c/T175d)."""

from datetime import UTC, datetime

import pytest

from roottrail_domain.dual_approval import (
    REASON_LENGTH,
    Approval,
    ApproverGroups,
    DuplicateApprovalError,
    DuplicateKind,
    NotAnApproverError,
)
from roottrail_domain.errors import AccessDeniedError, ConflictError, ValidationFailedError
from roottrail_domain.model import Caller

AT = datetime(2026, 12, 11, tzinfo=UTC)
GROUPS = ApproverGroups(("tech-lead", "product-lead"))


def caller(subject: str, *groups: str) -> Caller:
    return Caller(subject=subject, groups=frozenset(groups))


def approval(subject: str, group: str) -> Approval:
    return Approval(subject=subject, group=group, reason="low-volume service", at=AT)


def test_groups_must_be_two_distinct_non_blank_names() -> None:
    for bad in ((), ("tech-lead",), ("tech-lead", "tech-lead"), ("tech-lead", " ")):
        with pytest.raises(ValueError, match="approver groups"):
            ApproverGroups(bad)


def test_a_caller_outside_the_approver_groups_is_refused() -> None:
    with pytest.raises(NotAnApproverError) as raised:
        GROUPS.group_for(caller("mallory", "ops", "platform"), ())
    assert isinstance(raised.value, AccessDeniedError)
    assert not GROUPS.is_approver(caller("mallory", "ops"))
    assert GROUPS.is_approver(caller("tina", "tech-lead"))


def test_the_group_comes_from_the_callers_own_groups() -> None:
    assert GROUPS.group_for(caller("tina", "tech-lead", "ops"), ()) == "tech-lead"
    assert GROUPS.group_for(caller("paul", "product-lead"), ()) == "product-lead"


def test_a_member_of_both_groups_takes_the_group_still_missing() -> None:
    both = caller("bea", "tech-lead", "product-lead")
    assert GROUPS.group_for(both, ()) == "tech-lead"
    assert GROUPS.group_for(both, (approval("tina", "tech-lead"),)) == "product-lead"


def test_the_same_user_cannot_approve_twice() -> None:
    existing = (approval("bea", "tech-lead"),)
    with pytest.raises(DuplicateApprovalError) as raised:
        GROUPS.group_for(caller("bea", "tech-lead", "product-lead"), existing)
    assert raised.value.kind is DuplicateKind.SAME_USER
    assert isinstance(raised.value, ConflictError)


def test_a_second_member_of_the_same_group_is_refused() -> None:
    existing = (approval("tina", "tech-lead"),)
    with pytest.raises(DuplicateApprovalError) as raised:
        GROUPS.group_for(caller("tom", "tech-lead"), existing)
    assert raised.value.kind is DuplicateKind.SAME_GROUP


def test_complete_only_with_one_approval_per_group_by_different_users() -> None:
    assert not GROUPS.is_complete(())
    assert not GROUPS.is_complete((approval("tina", "tech-lead"),))
    assert GROUPS.is_complete((approval("tina", "tech-lead"), approval("paul", "product-lead")))
    assert not GROUPS.is_complete((approval("bea", "tech-lead"), approval("bea", "product-lead")))


def test_reason_is_required_within_3_to_2000_characters() -> None:
    assert REASON_LENGTH == (3, 2000)
    assert ApproverGroups.require_reason("  low volume  ") == "low volume"
    for bad in ("", "  ", "ab", "x" * 2001):
        with pytest.raises(ValidationFailedError):
            ApproverGroups.require_reason(bad)
