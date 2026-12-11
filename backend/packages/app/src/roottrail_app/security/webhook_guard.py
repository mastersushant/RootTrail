"""Authentication of the intake webhooks (FR-041, research R4, T109).

`WebhookGuard.authorise` runs before the body is read, in this order:

1. the `?source=<name>` names a configured source of the endpoint's type (else 401
   `TOKEN_INVALID`: an unknown source, a source of the other type, a missing token file and a wrong
   token all look the same);
2. the caller address is inside the source's `allowed-cidrs` (else 401 as well, audited as
   `SOURCE_NOT_ALLOWED`: the same answer as an unknown name, so configured source names cannot be
   enumerated; security review L3); a source without `allowed-cidrs` (local and test profiles
   only, enforced when the endpoints are built) accepts any address. The caller address is the
   trusted Ingress hop of `X-Forwarded-For` (`roottrail.intake.trusted-proxy-hops`), read only
   when the TCP peer is one of `roottrail.intake.trusted-proxy-cidrs`; otherwise the TCP peer
   (security review M1, see `config/intake_settings.py`);
3. the bearer token equals the source's token, compared in constant time with `hmac.compare_digest`
   (else 401 `TOKEN_INVALID`).

Each rejection may write a `WEBHOOK_AUTH_REJECTED` audit event (endpoint, source instance, reason,
caller address; never the body or the token), bounded by `AuditFloodLimiter` (FR-035, security
review M2): one per caller network (/24 for IPv4, /64 for IPv6) and reason per minute, at most
`DEFAULT_REJECTION_AUDIT_CAP` per minute and replica, then only the
`roottrail.audit.rejections_suppressed` metric and one summary event per minute. The per-source
rate limit (429) comes after authentication (`source_rate_limiter`); it is counted in metrics,
not audited.
"""

import asyncio
import hmac
import ipaddress
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import timedelta
from http import HTTPStatus
from typing import Final

import structlog
from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_app.config.alert_sources import AlertSourceSettings, normalise_source_name
from roottrail_app.problem_details import ProblemError
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import AlertSourceType, AuditAction
from roottrail_safety.trace import (
    DEFAULT_REJECTION_AUDIT_CAP,
    REJECTION_AUDIT_WINDOW,
    AuditEventDraft,
    AuditEvents,
    AuditEventStore,
    AuditFloodLimiter,
    RejectionFloodSummaryAudit,
    WebhookAuthRejectedAudit,
    WebhookAuthRejectReason,
)

__all__ = [
    "AUDIT_DEDUP_WINDOW",
    "AuditWriter",
    "RejectionAuditor",
    "WebhookGuard",
    "WebhookUnauthorizedError",
    "caller_address",
    "caller_network",
    "parse_networks",
    "sql_audit_writer",
]

AUDIT_DEDUP_WINDOW: Final[timedelta] = REJECTION_AUDIT_WINDOW
UNKNOWN_ADDRESS: Final = "unknown"
_DUMMY_TOKEN: Final = b"roottrail-no-such-token-" + b"x" * 40

IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
AuditWriter = Callable[[AuditEventDraft], Awaitable[None]]
"""Appends one audit event in its own transaction."""

_log = structlog.get_logger(__name__)


class WebhookUnauthorizedError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.UNAUTHORIZED,
            "Missing or invalid webhook token for this source.",
            problem_type="webhook-unauthorized",
            title="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _parse_address(value: str) -> IpAddress | None:
    candidate = value.strip()
    if candidate.startswith("[") and "]" in candidate:  # [v6]:port
        candidate = candidate[1 : candidate.index("]")]
    elif candidate.count(":") == 1:  # v4:port
        candidate = candidate.split(":", 1)[0]
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def parse_networks(cidrs: Iterable[str]) -> tuple[IpNetwork, ...]:
    return tuple(ipaddress.ip_network(cidr, strict=True) for cidr in cidrs)


def caller_address(
    request: Request,
    trusted_proxy_hops: int,
    trusted_proxies: tuple[IpNetwork, ...] = (),
) -> IpAddress | None:
    """The caller address seen by the outermost trusted proxy, or `None` when not determinable.

    `X-Forwarded-For` is read only when the TCP peer is inside `trusted_proxies` (the Ingress
    controller; security review M1); then, with `trusted_proxy_hops = n > 0`, it is the n-th entry
    from the right (each trusted proxy appends its peer); entries further left are client-supplied
    and ignored. Otherwise (`0` hops, or a peer that is not a trusted proxy, e.g. a pod talking to
    `roottrail-api` directly) it is the TCP peer address."""
    peer = _parse_address(request.client.host) if request.client is not None else None
    if (
        trusted_proxy_hops == 0
        or peer is None
        or not any(peer in network for network in trusted_proxies)
    ):
        return peer
    entries = [
        entry
        for header in request.headers.getlist("x-forwarded-for")
        for entry in header.split(",")
        if entry.strip()
    ]
    if len(entries) < trusted_proxy_hops:
        return None
    return _parse_address(entries[-trusted_proxy_hops])


def sql_audit_writer(
    sessions: async_sessionmaker[AsyncSession], store: AuditEventStore
) -> AuditWriter:
    """Each audit event in its own short transaction (`roottrail_app` role)."""

    async def write(draft: AuditEventDraft) -> None:
        async with sessions() as session, session.begin():
            await store.append(session, draft)

    return write


def caller_network(address: str) -> str:
    """The de-duplication key of a caller: its /24 (IPv4) or /64 (IPv6), so one host cannot
    write one audit event per address of its prefix (security review M2)."""
    parsed = _parse_address(address)
    if parsed is None:
        return UNKNOWN_ADDRESS
    prefix = 24 if parsed.version == 4 else 64
    return str(ipaddress.ip_network(f"{parsed}/{prefix}", strict=False))


class RejectionAuditor:
    """`WEBHOOK_AUTH_REJECTED` within the bounds of `AuditFloodLimiter` (module docstring)."""

    def __init__(
        self,
        writer: AuditWriter | None,
        clock: Clock | None = None,
        *,
        cap: int = DEFAULT_REJECTION_AUDIT_CAP,
    ) -> None:
        self._writer = writer
        self._clock = clock or SystemClock()
        self._limiter = AuditFloodLimiter("webhook", cap=cap, clock=self._clock)

    @property
    def tracked_keys(self) -> int:
        return self._limiter.tracked_keys

    async def rejected(self, rejection: WebhookAuthRejectedAudit) -> None:
        key = (caller_network(rejection.caller_address), rejection.reason)
        decision = self._limiter.admit(key)
        if decision.write:  # logged like the audit: bounded (suppressed ones are only counted)
            _log.info(
                "intake_auth_rejected",
                reason=rejection.reason.value,
                endpoint=rejection.endpoint,
                source=rejection.source_instance,
            )
        if self._writer is None:
            return
        if decision.summary is not None:
            await self._write(
                AuditEvents.rejection_flood_summary(
                    AuditAction.WEBHOOK_AUTH_REJECTED,
                    RejectionFloodSummaryAudit(
                        endpoint=rejection.endpoint,
                        window_start=decision.summary.window_start,
                        suppressed=decision.summary.suppressed,
                    ),
                ),
                rejection.reason,
            )
        if decision.write and not await self._write(
            AuditEvents.webhook_auth_rejected(rejection), rejection.reason
        ):
            self._limiter.forget(key)  # the next rejection writes again

    async def _write(self, draft: AuditEventDraft, reason: WebhookAuthRejectReason) -> bool:
        if self._writer is None:  # pragma: no cover - checked by the caller
            return False
        try:
            await self._writer(draft)
        except Exception:  # noqa: BLE001 - the 401 stands
            _log.exception("intake_auth_rejected_audit_failed", reason=reason.value)
            return False
        return True


class WebhookGuard:
    def __init__(
        self,
        sources: Mapping[str, AlertSourceSettings],
        auditor: RejectionAuditor | None = None,
        *,
        trusted_proxy_hops: int = 1,
        trusted_proxy_cidrs: Iterable[str] = (),
    ) -> None:
        self._sources = dict(sources)
        self._auditor = auditor or RejectionAuditor(None)
        self._hops = trusted_proxy_hops
        self._proxies = parse_networks(trusted_proxy_cidrs)
        self._networks: dict[str, tuple[IpNetwork, ...] | None] = {
            name: (
                tuple(ipaddress.ip_network(c, strict=True) for c in source.allowed_cidrs)
                if source.allowed_cidrs is not None
                else None
            )
            for name, source in self._sources.items()
        }

    async def authorise(
        self,
        request: Request,
        source: str,
        credentials: HTTPAuthorizationCredentials | None,
        source_type: AlertSourceType,
    ) -> str:
        """The normalised name of the authenticated, allow-listed source; raises
        `WebhookUnauthorizedError` (401) after auditing, for every reason (L3)."""
        name = normalise_source_name(source)
        config = self._sources.get(name)
        address = caller_address(request, self._hops, self._proxies)
        endpoint = request.url.path

        async def reject(reason: WebhookAuthRejectReason) -> None:
            await self._auditor.rejected(
                WebhookAuthRejectedAudit(
                    endpoint=endpoint[:200],
                    source_instance=name if config is not None else None,
                    reason=reason,
                    caller_address=str(address) if address is not None else UNKNOWN_ADDRESS,
                )
            )

        if config is None or config.type is not source_type:
            _token_matches(credentials, None)  # same work as a wrong token
            await reject(WebhookAuthRejectReason.TOKEN_INVALID)
            raise WebhookUnauthorizedError
        networks = self._networks[name]
        if networks is not None and (
            address is None or not any(address in network for network in networks)
        ):
            _token_matches(credentials, None)  # same work as a wrong token
            await reject(WebhookAuthRejectReason.SOURCE_NOT_ALLOWED)
            raise WebhookUnauthorizedError
        expected = await asyncio.to_thread(config.read_token, name)
        if not _token_matches(credentials, expected.get_secret_value() if expected else None):
            await reject(WebhookAuthRejectReason.TOKEN_INVALID)
            raise WebhookUnauthorizedError
        return name


def _token_matches(credentials: HTTPAuthorizationCredentials | None, expected: str | None) -> bool:
    """Constant-time comparison; also spends the comparison when nothing is configured."""
    given = (
        credentials.credentials.encode()
        if credentials is not None and credentials.scheme.lower() == "bearer"
        else b""
    )
    if expected is None:
        hmac.compare_digest(given, _DUMMY_TOKEN)
        return False
    return hmac.compare_digest(given, expected.encode()) and bool(given)
