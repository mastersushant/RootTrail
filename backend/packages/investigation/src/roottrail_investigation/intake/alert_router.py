"""Maps an alert to an onboarded service (FR-003, data-model.md `AlertRoutingRule`).

Rules are tried in ascending `priority` (then service id and rule id, so ties are deterministic);
the first rule whose `source_type` (null = any) and every matcher match wins. Matchers follow the
Prometheus/Alertmanager semantics: a missing label equals the empty string, and regular expressions
are fully anchored. No match → the alert is recorded as `NOT_ONBOARDED` and not investigated.
Only rules of enabled (onboarded) services are given to the router. An alert source may be limited
to some services (`roottrail.alert-sources.<name>.services`, security review M3): rules of other
services are then skipped for its alerts, as if they did not exist.
"""

import re
from collections.abc import Iterable, Mapping, Set
from functools import lru_cache
from typing import Annotated, Final, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from roottrail_domain.model import AlertSourceType, MatcherOp

LABEL_NAME_PATTERN: Final = r"^[A-Za-z_][A-Za-z0-9_]*$"
MAX_MATCHER_VALUE: Final = 1024


@lru_cache(maxsize=1024)
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)


class RouteMatcher(BaseModel):
    """One `{label, op, value}` matcher of a routing rule."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    label: Annotated[str, Field(pattern=LABEL_NAME_PATTERN, max_length=128)]
    op: MatcherOp
    value: Annotated[str, Field(max_length=MAX_MATCHER_VALUE)]

    @model_validator(mode="after")
    def _valid_regex(self) -> Self:
        if self.op in {MatcherOp.REGEX, MatcherOp.NOT_REGEX}:
            try:
                _compiled(self.value)
            except re.error:
                msg = "matcher value is not a valid regular expression"
                raise ValueError(msg) from None
        return self

    def matches(self, labels: Mapping[str, str]) -> bool:
        actual = labels.get(self.label, "")
        match self.op:
            case MatcherOp.EQUAL:
                return actual == self.value
            case MatcherOp.NOT_EQUAL:
                return actual != self.value
            case MatcherOp.REGEX:
                return _compiled(self.value).fullmatch(actual) is not None
            case MatcherOp.NOT_REGEX:
                return _compiled(self.value).fullmatch(actual) is None


class RoutingRule(BaseModel):
    """An `AlertRoutingRule` of an enabled service."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    service_id: UUID
    priority: int
    source_type: AlertSourceType | None = None
    matchers: tuple[RouteMatcher, ...] = ()
    rule_id: UUID | None = None
    service_key: str | None = None
    """For the per-source service allow-list; a rule without one never passes a non-empty list."""

    def matches(self, source_type: AlertSourceType, labels: Mapping[str, str]) -> bool:
        if self.source_type is not None and self.source_type is not source_type:
            return False
        return all(matcher.matches(labels) for matcher in self.matchers)


class AlertRouter:
    """First match by priority wins."""

    def __init__(self, rules: Iterable[RoutingRule]) -> None:
        self._rules = sorted(
            rules, key=lambda r: (r.priority, str(r.service_id), str(r.rule_id or ""))
        )

    def route(
        self,
        source_type: AlertSourceType,
        labels: Mapping[str, str],
        services: Set[str] = frozenset(),
    ) -> UUID | None:
        """The id of the service the alert belongs to, or `None` (not onboarded). `services`: the
        source's service-key allow-list (empty = every service)."""
        for rule in self._rules:
            if services and rule.service_key not in services:
                continue
            if rule.matches(source_type, labels):
                return rule.service_id
        return None
