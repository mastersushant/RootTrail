"""T076: first matching routing rule by priority; no match → not onboarded (FR-003)."""

import uuid

import pytest
from pydantic import ValidationError

from roottrail_domain.model import AlertSourceType, MatcherOp
from roottrail_investigation.intake import AlertRouter, RouteMatcher, RoutingRule

PAYMENTS = uuid.UUID("00000000-0000-7000-8000-000000000001")
CHECKOUT = uuid.UUID("00000000-0000-7000-8000-000000000002")


def rule(
    service: uuid.UUID,
    priority: int,
    *matchers: tuple[str, MatcherOp, str],
    source: AlertSourceType | None = None,
) -> RoutingRule:
    return RoutingRule(
        service_id=service,
        priority=priority,
        source_type=source,
        matchers=tuple(RouteMatcher(label=lbl, op=op, value=v) for lbl, op, v in matchers),
    )


def test_first_match_by_ascending_priority() -> None:
    router = AlertRouter(
        [
            rule(CHECKOUT, 20, ("namespace", MatcherOp.EQUAL, "shop")),
            rule(PAYMENTS, 10, ("service", MatcherOp.REGEX, "pay.*")),
        ]
    )
    labels = {"namespace": "shop", "service": "payments-api"}
    assert router.route(AlertSourceType.ALERTMANAGER, labels) == PAYMENTS
    assert router.route(AlertSourceType.ALERTMANAGER, {"namespace": "shop"}) == CHECKOUT


def test_no_match_means_not_onboarded() -> None:
    router = AlertRouter([rule(PAYMENTS, 1, ("service", MatcherOp.EQUAL, "payments"))])
    assert router.route(AlertSourceType.GRAFANA, {"service": "other"}) is None
    assert AlertRouter([]).route(AlertSourceType.GRAFANA, {"service": "payments"}) is None


def test_source_type_restricts_a_rule() -> None:
    router = AlertRouter(
        [rule(PAYMENTS, 1, ("service", MatcherOp.EQUAL, "p"), source=AlertSourceType.GRAFANA)]
    )
    assert router.route(AlertSourceType.ALERTMANAGER, {"service": "p"}) is None
    assert router.route(AlertSourceType.GRAFANA, {"service": "p"}) == PAYMENTS


@pytest.mark.parametrize(
    ("op", "value", "labels", "expected"),
    [
        (MatcherOp.EQUAL, "", {}, True),  # a missing label equals ""
        (MatcherOp.NOT_EQUAL, "prod", {"env": "dev"}, True),
        (MatcherOp.NOT_EQUAL, "prod", {"env": "prod"}, False),
        (MatcherOp.REGEX, "pro", {"env": "prod"}, False),  # fully anchored
        (MatcherOp.REGEX, "pro.", {"env": "prod"}, True),
        (MatcherOp.NOT_REGEX, "dev|test", {"env": "prod"}, True),
        (MatcherOp.NOT_REGEX, "dev|test", {"env": "test"}, False),
    ],
)
def test_matcher_semantics(
    op: MatcherOp, value: str, labels: dict[str, str], *, expected: bool
) -> None:
    assert RouteMatcher(label="env", op=op, value=value).matches(labels) is expected


def test_all_matchers_of_a_rule_must_match() -> None:
    router = AlertRouter(
        [
            rule(
                PAYMENTS,
                1,
                ("service", MatcherOp.EQUAL, "p"),
                ("env", MatcherOp.EQUAL, "prod"),
            )
        ]
    )
    assert router.route(AlertSourceType.ALERTMANAGER, {"service": "p"}) is None
    assert router.route(AlertSourceType.ALERTMANAGER, {"service": "p", "env": "prod"}) == PAYMENTS


def test_invalid_regex_or_label_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RouteMatcher(label="env", op=MatcherOp.REGEX, value="(")
    with pytest.raises(ValidationError):
        RouteMatcher(label="bad-label", op=MatcherOp.EQUAL, value="x")
