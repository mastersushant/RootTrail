"""Dual-approval waiver rules (FR-042, FR-045, Principle IV; plan P14, P19).

A waiver needs one authenticated approval from each configured approver group
(`roottrail.benchmark.waiver.approver-groups`: tech lead and product lead), by two different
users. The same rules apply to assist-gate waivers (T150b), memory-promotion waivers (T175c) and
release-gate waivers (T175d), so they live here, below every package that needs them.

- The approver is the caller's own SSO subject, and the group comes from the caller's own SSO
  groups; nothing about the approver is taken from the request.
- A caller in none of the groups is refused (`NotAnApproverError`, 403).
- A second approval by the same user, or by a second member of a group that already approved, is
  refused (`DuplicateApprovalError`, 409). A member of both groups takes the group still missing.
- A reason of 3-2,000 characters is required; the caller stores it redacted (FR-009).
"""

from collections.abc import Sequence
from enum import StrEnum, unique
from typing import Final

from pydantic import AwareDatetime, Field

from roottrail_domain.errors import AccessDeniedError, ConflictError, ValidationFailedError
from roottrail_domain.model import Caller
from roottrail_domain.model.values import DomainValue

__all__ = [
    "REASON_LENGTH",
    "Approval",
    "ApproverGroups",
    "DuplicateApprovalError",
    "DuplicateKind",
    "NotAnApproverError",
]

REASON_LENGTH: Final = (3, 2000)
"""Allowed length of an approval reason (data-model.md `AssistGateWaiver.approvals`)."""


class Approval(DomainValue):
    """One recorded approval: `{subject, group, reason, at}`; `reason` is stored redacted."""

    subject: str = Field(min_length=1, max_length=256)
    group: str = Field(min_length=1, max_length=256)
    reason: str = Field(min_length=1)
    at: AwareDatetime


class NotAnApproverError(AccessDeniedError):
    def __init__(self) -> None:
        super().__init__("the caller belongs to none of the waiver approver groups")


@unique
class DuplicateKind(StrEnum):
    SAME_USER = "SAME_USER"
    SAME_GROUP = "SAME_GROUP"


class DuplicateApprovalError(ConflictError):
    def __init__(self, kind: DuplicateKind) -> None:
        detail = (
            "this user already approved the waiver"
            if kind is DuplicateKind.SAME_USER
            else "the caller's approver group already approved the waiver"
        )
        super().__init__(detail)
        self.kind = kind


class ApproverGroups:
    """The configured approver groups and the rules of a two-group approval."""

    def __init__(self, groups: Sequence[str]) -> None:
        names = tuple(groups)
        if len(names) != 2 or len(set(names)) != 2 or any(not g.strip() for g in names):
            msg = "exactly two distinct, non-blank approver groups are needed"
            raise ValueError(msg)
        self._groups = names

    @property
    def groups(self) -> tuple[str, ...]:
        return self._groups

    def is_approver(self, caller: Caller) -> bool:
        return any(group in caller.groups for group in self._groups)

    def group_for(self, caller: Caller, existing: Sequence[Approval]) -> str:
        """The group the caller approves for, given the approvals already recorded.

        Raises `NotAnApproverError` (no approver group) and `DuplicateApprovalError` (the caller
        already approved, or every group of the caller already approved).
        """
        mine = [group for group in self._groups if group in caller.groups]
        if not mine:
            raise NotAnApproverError
        if any(a.subject == caller.subject for a in existing):
            raise DuplicateApprovalError(DuplicateKind.SAME_USER)
        approved = {a.group for a in existing}
        for group in mine:
            if group not in approved:
                return group
        raise DuplicateApprovalError(DuplicateKind.SAME_GROUP)

    def is_complete(self, approvals: Sequence[Approval]) -> bool:
        """One approval from each group, by different users."""
        by_group = {a.group: a.subject for a in approvals if a.group in self._groups}
        return len(by_group) == len(self._groups) and len(set(by_group.values())) == len(
            self._groups
        )

    @staticmethod
    def require_reason(reason: str) -> str:
        """The trimmed reason; `ValidationFailedError` unless 3-2,000 characters."""
        text = reason.strip()
        low, high = REASON_LENGTH
        if not low <= len(text) <= high:
            msg = f"a reason of {low}-{high} characters is required"
            raise ValidationFailedError(msg)
        return text
