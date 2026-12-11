"""T109 / T110 unit tests: caller address, audit de-duplication and the token bucket (FR-041).

The Postgres-backed behaviour (401/403/429 over HTTP, audit rows) is in
tests/safety/test_webhook_hardening.py.
"""

from datetime import UTC, datetime, timedelta
from typing import Final

import pytest
from fastapi import Request
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from roottrail_app.config.alert_sources import AlertSourceSettings, RateLimitSettings
from roottrail_app.config.intake_settings import IntakeSettings
from roottrail_app.security.source_rate_limiter import RateLimitedError, SourceRateLimiter
from roottrail_app.security.webhook_guard import (
    AUDIT_DEDUP_WINDOW,
    RejectionAuditor,
    caller_address,
    caller_network,
    parse_networks,
)
from roottrail_domain.clock import FixedClock
from roottrail_safety.trace import (
    AuditEventDraft,
    RejectionFloodSummaryAudit,
    WebhookAuthRejectedAudit,
    WebhookAuthRejectReason,
)

T0: Final = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
INGRESS: Final = parse_networks(["10.1.0.0/16"])
"""The trusted Ingress controller network of these tests (`trusted-proxy-cidrs`)."""


def request(*forwarded: str, peer: str = "10.1.1.1") -> Request:
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded]
    return Request(
        {"type": "http", "method": "POST", "path": "/", "headers": headers, "client": (peer, 1)}
    )


@pytest.mark.parametrize(
    ("forwarded", "hops", "expected"),
    [
        (("203.0.113.7",), 1, "203.0.113.7"),
        (("10.0.0.1, 203.0.113.7",), 1, "203.0.113.7"),  # the client-supplied entry is ignored
        (("10.0.0.1", "203.0.113.7"), 1, "203.0.113.7"),  # repeated header lines
        (("198.51.100.1, 203.0.113.7",), 2, "198.51.100.1"),
        (("203.0.113.7:4711",), 1, "203.0.113.7"),
        (("[2001:db8::1]:443",), 1, "2001:db8::1"),
        (("::ffff:203.0.113.7",), 1, "203.0.113.7"),
        ((), 1, None),  # no trusted hop: no address
        (("203.0.113.7",), 2, None),
        (("not-an-address",), 1, None),
        (("203.0.113.7",), 0, "10.1.1.1"),  # no proxy: the TCP peer
    ],
)
def test_caller_address_is_the_trusted_hop(
    forwarded: tuple[str, ...], hops: int, expected: str | None
) -> None:
    address = caller_address(request(*forwarded), hops, INGRESS)
    assert (str(address) if address is not None else None) == expected


@pytest.mark.parametrize(
    ("peer", "proxies"),
    [
        ("10.99.1.1", INGRESS),  # a pod reaching roottrail-api directly, not the Ingress
        ("10.1.1.1", ()),  # no trusted proxies configured: X-Forwarded-For is never read
    ],
)
def test_forwarded_for_is_ignored_unless_the_peer_is_a_trusted_proxy(
    peer: str, proxies: tuple[object, ...]
) -> None:
    """Security review M1: a spoofed X-Forwarded-For from an untrusted peer is not believed."""
    spoofed = request("10.42.0.5", peer=peer)
    address = caller_address(spoofed, 1, INGRESS if proxies else ())
    assert str(address) == peer


def test_trusted_proxy_cidrs_setting_is_validated() -> None:
    assert IntakeSettings(trusted_proxy_cidrs=("10.1.0.0/16",)).trusted_proxy_cidrs == (
        "10.1.0.0/16",
    )
    with pytest.raises(ValueError, match="trusted-proxy-cidrs"):
        IntakeSettings(trusted_proxy_cidrs=("10.1.1.1/16",))


@pytest.mark.parametrize(
    ("address", "network"),
    [
        ("192.0.2.77", "192.0.2.0/24"),
        ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),
        ("::ffff:192.0.2.77", "192.0.2.0/24"),
        ("unknown", "unknown"),
    ],
)
def test_caller_network_aggregates_v4_per_24_and_v6_per_64(address: str, network: str) -> None:
    assert caller_network(address) == network


def rejection(address: str, reason: WebhookAuthRejectReason) -> WebhookAuthRejectedAudit:
    return WebhookAuthRejectedAudit(
        endpoint="/api/v1/intake/alertmanager",
        source_instance="am",
        reason=reason,
        caller_address=address,
    )


async def test_rejections_are_audited_once_per_address_and_reason_per_minute() -> None:
    written: list[AuditEventDraft] = []

    async def write(draft: AuditEventDraft) -> None:
        written.append(draft)

    clock = FixedClock(T0)
    auditor = RejectionAuditor(write, clock)
    token, source = (
        WebhookAuthRejectReason.TOKEN_INVALID,
        WebhookAuthRejectReason.SOURCE_NOT_ALLOWED,
    )

    for _ in range(3):
        await auditor.rejected(rejection("192.0.2.1", token))
    await auditor.rejected(rejection("192.0.2.1", source))  # another reason
    await auditor.rejected(rejection("192.0.2.2", token))  # same /24: not audited again
    await auditor.rejected(rejection("198.51.100.2", token))  # another network
    clock.set(T0 + AUDIT_DEDUP_WINDOW - timedelta(seconds=1))
    await auditor.rejected(rejection("192.0.2.1", token))  # same minute
    clock.set(T0 + AUDIT_DEDUP_WINDOW)
    await auditor.rejected(rejection("192.0.2.1", token))  # the next minute

    audits = [d.after for d in written if isinstance(d.after, WebhookAuthRejectedAudit)]
    assert len(audits) == len(written)
    assert [(a.caller_address, a.reason) for a in audits] == [
        ("192.0.2.1", token),
        ("192.0.2.1", source),
        ("198.51.100.2", token),
        ("192.0.2.1", token),
    ]


async def test_rejection_audits_from_many_addresses_are_capped_with_a_summary() -> None:
    """Security review M2: 20000 distinct IPv6 /64s in one minute write at most `cap` events,
    keep O(cap) state, and the next minute writes one summary of the rest."""
    written: list[AuditEventDraft] = []

    async def write(draft: AuditEventDraft) -> None:
        written.append(draft)

    clock = FixedClock(T0)
    auditor = RejectionAuditor(write, clock, cap=60)
    reason = WebhookAuthRejectReason.TOKEN_INVALID
    for i in range(20_000):
        await auditor.rejected(rejection(f"2001:db8:{i // 65536:x}:{i % 65536:x}::1", reason))
    assert len(written) == 60
    assert auditor.tracked_keys == 60
    clock.set(T0 + AUDIT_DEDUP_WINDOW)
    await auditor.rejected(rejection("192.0.2.1", reason))
    summaries = [d.after for d in written if isinstance(d.after, RejectionFloodSummaryAudit)]
    assert len(summaries) == 1
    assert summaries[0].suppressed == 20_000 - 60
    assert summaries[0].window_start == T0
    assert len(written) == 62  # the summary, then the new minute's first rejection


async def test_a_failed_audit_write_is_retried_by_the_next_rejection() -> None:
    attempts: list[AuditEventDraft] = []

    async def flaky(draft: AuditEventDraft) -> None:
        attempts.append(draft)
        if len(attempts) == 1:
            msg = "database down"
            raise OSError(msg)

    auditor = RejectionAuditor(flaky, FixedClock(T0))
    reason = WebhookAuthRejectReason.TOKEN_INVALID
    await auditor.rejected(rejection("192.0.2.1", reason))  # swallowed: the 401 stands
    await auditor.rejected(rejection("192.0.2.1", reason))
    await auditor.rejected(rejection("192.0.2.1", reason))
    assert len(attempts) == 2


def test_token_bucket_burst_refill_and_retry_after() -> None:
    now = [0.0]
    reader = InMemoryMetricReader()
    limiter = SourceRateLimiter(
        {"am": RateLimitSettings()},
        monotonic=lambda: now[0],
        meter=MeterProvider(metric_readers=[reader]).get_meter("t"),
    )

    assert all(limiter.try_acquire("am") is None for _ in range(50))  # burst 50
    assert limiter.try_acquire("am") == 1
    with pytest.raises(RateLimitedError) as raised:
        limiter.check("am")
    assert raised.value.status == 429
    assert raised.value.headers == {"Retry-After": "1"}
    now[0] = 0.1  # 10/s: one token back
    assert limiter.try_acquire("am") is None
    assert limiter.try_acquire("am") == 1
    now[0] = 100.0  # refills up to the burst only
    assert sum(limiter.try_acquire("am") is None for _ in range(60)) == 50


def test_slow_rate_gives_longer_retry_after_and_sources_are_independent() -> None:
    limiter = SourceRateLimiter(
        {"slow": RateLimitSettings(requests_per_second=0.2, burst=1), "fast": RateLimitSettings()},
        monotonic=lambda: 0.0,
    )
    assert limiter.try_acquire("slow") is None
    assert limiter.try_acquire("slow") == 5
    assert limiter.try_acquire("fast") is None


def test_allowed_cidrs_and_rate_limit_settings() -> None:
    source = AlertSourceSettings.model_validate(
        {
            "type": "ALERTMANAGER",
            "allowed-cidrs": ["10.0.0.0/8", "2001:db8::/32"],
            "rate-limit": {"requests_per_second": 5, "burst": 20},
        }
    )
    assert source.allowed_cidrs == ("10.0.0.0/8", "2001:db8::/32")
    assert source.rate_limit == RateLimitSettings(requests_per_second=5, burst=20)
    plain = AlertSourceSettings.model_validate({"type": "GRAFANA"})
    assert plain.allowed_cidrs is None
    assert plain.rate_limit == RateLimitSettings(requests_per_second=10, burst=50)
    for bad in (
        {"allowed_cidrs": ["10.0.0.1/8"]},  # host bits set
        {"allowed_cidrs": ["not-a-network"]},
        {"rate_limit": {"requests_per_second": 0}},
        {"rate_limit": {"burst": 0}},
    ):
        with pytest.raises(ValueError, match="validation error"):
            AlertSourceSettings.model_validate({"type": "GRAFANA", **bad})
