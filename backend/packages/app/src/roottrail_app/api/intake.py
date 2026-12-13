"""`POST /api/v1/intake/alertmanager` and `/intake/grafana`: alert webhooks (FR-001, R4).

`?source=<name>` selects `roottrail.alert-sources.<name>`. Before the body is read,
`roottrail_app.security.webhook_guard.WebhookGuard` checks the caller address against the source's
`allowed-cidrs` and the bearer token in constant time (401 for both; an unknown source, a source
of the other type, a caller outside the allow-list, a missing token file and a wrong token all look
the same), auditing rejections as `WEBHOOK_AUTH_REJECTED` (bounded per caller network and per
minute); then
`SourceRateLimiter` applies the per-source token bucket (429 + `Retry-After`, counted in metrics,
not audited) (FR-041, research R4). Then the body (at most `MAX_BODY_BYTES`, else 413) is parsed
and normalised (400 when malformed: nothing recorded, not audited, logged and counted in
`roottrail.intake.rejected{reason}`), and all alerts are recorded, deduplicated and grouped in one
transaction (`AlertIntakeService`; the per-service hourly cap gives `CAPPED`) before the 202.
Investigation starts asynchronously in `roottrail-worker`.

Each source also keeps its interim flood guard (security review M3): a cap on new investigations
per rolling hour (`RATE_LIMITED` dispositions, audited) and an optional service allow-list
(`SourcePolicy`, config/alert_sources).

The request and response schemas are declared literally from contracts/openapi.yaml
(`AlertmanagerWebhook`, `GrafanaWebhook`, `IntakeAccepted`) because the body is read raw (size
limit, own error handling) rather than through a FastAPI model.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Annotated, Any, Final

import structlog
from fastapi import APIRouter, Query, Request, Security
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from opentelemetry import metrics
from opentelemetry.metrics import Counter, Meter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_app.api.openapi import problem_responses
from roottrail_app.config.alert_sources import AlertSourceSettings
from roottrail_app.config.settings import Profile, Settings
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.source_rate_limiter import SourceRateLimiter
from roottrail_app.security.webhook_guard import (
    RejectionAuditor,
    WebhookGuard,
    WebhookUnauthorizedError,
    sql_audit_writer,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import AlertSourceType
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    GrafanaNormaliser,
    IntakeKillSwitch,
    InvalidAlertPayloadError,
    NormalisedAlert,
    SourcePolicy,
    sql_intake_unit_of_work,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor, Redactor
from roottrail_safety.trace import AuditEventStore

MAX_BODY_BYTES: Final = 8 * 1024 * 1024
"""Upper bound of a webhook body (1000 alerts with labels and annotations fit easily)."""

_log = structlog.get_logger(__name__)

webhook_token = HTTPBearer(scheme_name="webhookToken", auto_error=False)

router = APIRouter(prefix="/api/v1/intake", tags=["intake"])


@dataclass(frozen=True, slots=True)
class IntakeMetrics:
    """`roottrail.intake.rejected{reason}`: malformed or oversized bodies (400/413)."""

    rejected: Counter

    @classmethod
    def create(cls, meter: Meter | None = None) -> "IntakeMetrics":
        return cls(
            rejected=(meter or metrics.get_meter("roottrail_app")).create_counter(
                "roottrail.intake.rejected",
                unit="{request}",
                description="Intake webhook bodies rejected as malformed (400) or too large (413)",
            )
        )


@dataclass(frozen=True, slots=True)
class IntakeEndpoints:
    """What the intake routes need; stored on `app.state.intake` by `create_app`."""

    sources: Mapping[str, AlertSourceSettings]
    alertmanager: AlertmanagerNormaliser
    grafana: GrafanaNormaliser
    intake: AlertIntakeService
    policies: Mapping[str, SourcePolicy]
    """Per-source flood guard and service allow-list, keyed like `sources`."""
    max_body_bytes: int = MAX_BODY_BYTES
    guard: WebhookGuard | None = None
    """Allow-list, token and `WEBHOOK_AUTH_REJECTED` audit; `build_intake_endpoints` always sets
    it. `None` (tests only): token check over `sources` without allow-list hops or auditing."""
    rate_limiter: SourceRateLimiter | None = None
    """Per-source token bucket; `build_intake_endpoints` always sets it. `None`: no limit."""
    metrics: IntakeMetrics = field(default_factory=IntakeMetrics.create)


class PayloadTooLargeError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            "The webhook body is too large.",
            problem_type="payload-too-large",
        )


class InvalidPayloadError(ProblemError):
    def __init__(self, reason: str) -> None:
        super().__init__(
            HTTPStatus.BAD_REQUEST, reason, problem_type="invalid-payload", title="Invalid payload"
        )


# --- contract schemas (contracts/openapi.yaml) --------------------------------------------------

_STR: Final = {"type": "string"}
_STR_MAP: Final = {"type": "object", "additionalProperties": _STR}
_DATE_TIME: Final = {"type": "string", "format": "date-time"}

ALERTMANAGER_WEBHOOK_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": ["version", "status", "alerts"],
    "properties": {
        "version": _STR,
        "groupKey": _STR,
        "status": {"type": "string", "enum": ["firing", "resolved"]},
        "receiver": _STR,
        "externalURL": _STR,
        "alerts": {
            "type": "array",
            "maxItems": 1000,
            "items": {
                "type": "object",
                "required": ["status", "labels", "startsAt"],
                "properties": {
                    "status": {"type": "string", "enum": ["firing", "resolved"]},
                    "labels": _STR_MAP,
                    "annotations": _STR_MAP,
                    "startsAt": _DATE_TIME,
                    "endsAt": _DATE_TIME,
                    "generatorURL": _STR,
                    "fingerprint": _STR,
                },
            },
        },
    },
}
GRAFANA_WEBHOOK_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": ["status", "alerts"],
    "properties": {
        "status": _STR,
        "orgId": {"type": "integer"},
        "externalURL": _STR,
        "alerts": {
            "type": "array",
            "maxItems": 1000,
            "items": {
                "type": "object",
                "properties": {
                    "status": _STR,
                    "labels": _STR_MAP,
                    "annotations": _STR_MAP,
                    "startsAt": _DATE_TIME,
                    "endsAt": _DATE_TIME,
                    "generatorURL": _STR,
                    "fingerprint": _STR,
                    "silenceURL": _STR,
                    "dashboardURL": _STR,
                    "panelURL": _STR,
                    "values": {"type": "object"},
                },
            },
        },
    },
}
_INTAKE_ACCEPTED: Final[dict[str, Any]] = {
    "description": "Alerts recorded",
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "alerts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "alertId": {"type": "string", "format": "uuid"},
                                "disposition": {
                                    "type": "string",
                                    "enum": [
                                        "INVESTIGATED",
                                        "NOT_ONBOARDED",
                                        "STOPPED",
                                        "CAPPED",
                                        "RATE_LIMITED",
                                        "DEDUPLICATED",
                                    ],
                                },
                                "investigationId": {
                                    "type": ["string", "null"],
                                    "format": "uuid",
                                },
                            },
                        },
                    }
                },
            }
        }
    },
}


def _responses() -> dict[int | str, dict[str, Any]]:
    responses = problem_responses(
        {
            400: "Malformed payload (invalid JSON, schema violation, more than 1000 alerts)",
            401: "Missing or invalid webhook token, or caller address not in the source"
            " allow-list (FR-041); audited",
            413: "Body too large",
            429: "Per-source rate limit exceeded (FR-041); Retry-After header set",
        }
    )
    responses[202] = _INTAKE_ACCEPTED
    return responses


def _request_body(schema: dict[str, Any]) -> dict[str, Any]:
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": schema}}}}


SourceParam = Annotated[
    str,
    Query(description="Configured source instance name; selects the expected token"),
]
TokenParam = Annotated[HTTPAuthorizationCredentials | None, Security(webhook_token)]


@router.post(
    "/alertmanager",
    summary="Receive an Alertmanager webhook (FR-001)",
    status_code=HTTPStatus.ACCEPTED,
    response_model=None,
    responses=_responses(),
    openapi_extra=_request_body(ALERTMANAGER_WEBHOOK_SCHEMA),
)
async def receive_alertmanager(
    request: Request, source: SourceParam, credentials: TokenParam
) -> JSONResponse:
    return await _receive(request, source, credentials, AlertSourceType.ALERTMANAGER)


@router.post(
    "/grafana",
    summary="Receive a Grafana unified alerting webhook (FR-001)",
    status_code=HTTPStatus.ACCEPTED,
    response_model=None,
    responses=_responses(),
    openapi_extra=_request_body(GRAFANA_WEBHOOK_SCHEMA),
)
async def receive_grafana(
    request: Request, source: SourceParam, credentials: TokenParam
) -> JSONResponse:
    return await _receive(request, source, credentials, AlertSourceType.GRAFANA)


async def _receive(
    request: Request,
    source: str,
    credentials: HTTPAuthorizationCredentials | None,
    source_type: AlertSourceType,
) -> JSONResponse:
    state: object = getattr(request.app.state, "intake", None)
    endpoints = state if isinstance(state, IntakeEndpoints) else None
    # Check on arrival (FR-017, FR-038): freeze the kill-switch state before anything can wait on
    # the database, so a recovery before the write cannot start an alert that arrived blocked.
    arrival = endpoints.intake.arrival() if endpoints is not None else None
    guard = (endpoints.guard if endpoints is not None else None) or WebhookGuard(
        endpoints.sources if endpoints is not None else {}, trusted_proxy_hops=0
    )
    name = await guard.authorise(request, source, credentials, source_type)
    if endpoints is None:  # pragma: no cover - without sources every call is rejected above
        raise WebhookUnauthorizedError
    if endpoints.rate_limiter is not None:
        endpoints.rate_limiter.check(name)
    try:
        body = await _read_body(request, endpoints.max_body_bytes)
    except PayloadTooLargeError:
        _rejected(endpoints, name, source_type, "PAYLOAD_TOO_LARGE")
        raise
    normaliser = (
        endpoints.alertmanager if source_type is AlertSourceType.ALERTMANAGER else endpoints.grafana
    )
    try:
        alerts: list[NormalisedAlert] = await asyncio.to_thread(normaliser.normalise, body, name)
    except InvalidAlertPayloadError as exc:
        _rejected(endpoints, name, source_type, "INVALID_PAYLOAD")
        raise InvalidPayloadError(str(exc)) from None
    results = await endpoints.intake.ingest(alerts, endpoints.policies[name], arrival=arrival)
    return JSONResponse(
        status_code=HTTPStatus.ACCEPTED,
        content={
            "alerts": [
                {
                    "alertId": str(result.alert_id),
                    "disposition": result.disposition.value,
                    "investigationId": (
                        str(result.investigation_id) if result.investigation_id else None
                    ),
                }
                for result in results
            ]
        },
    )


def _rejected(
    endpoints: IntakeEndpoints, source: str, source_type: AlertSourceType, reason: str
) -> None:
    """A malformed or oversized body: logged and counted, never audited (spec edge cases)."""
    _log.info(
        "intake_payload_rejected", source=source, source_type=source_type.value, reason=reason
    )
    endpoints.metrics.rejected.add(1, {"reason": reason})


async def _read_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise PayloadTooLargeError
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise PayloadTooLargeError
        chunks.append(chunk)
    return b"".join(chunks)


def api_redactor(settings: Settings) -> PipelineRedactor | None:
    """The API's redactor (intake redaction, audit scrubbing), or `None` in a local/test process
    without a redaction key and without alert sources. Fails closed otherwise: the pilot profile
    and any process with configured alert sources need `roottrail.redaction.hmac-key-file`."""
    required = settings.profile is Profile.PILOT or bool(settings.alert_sources)
    if not required and not settings.redaction.hmac_key_file.is_file():
        return None
    key = settings.redaction.load_hmac_key().get_secret_value()
    return PipelineRedactor(HmacPseudonymiser(key))


def build_intake_endpoints(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    redactor: Redactor,
    clock: Clock | None = None,
    *,
    kill_switch: IntakeKillSwitch | None = None,
) -> IntakeEndpoints:
    """The intake routes' dependencies. Inline tokens and sources without `allowed-cidrs` only in
    the local and test profiles (FR-041)."""
    if not settings.profile.allows_dev_overrides:
        inline = sorted(name for name, s in settings.alert_sources.items() if s.token is not None)
        if inline:
            msg = (
                f"alert sources {inline} set an inline token; use the token file outside local/test"
            )
            raise ValueError(msg)
        open_sources = sorted(
            name for name, s in settings.alert_sources.items() if s.allowed_cidrs is None
        )
        if open_sources:
            msg = f"alert sources {open_sources} need allowed-cidrs outside local/test (FR-041)"
            raise ValueError(msg)
    clock = clock or SystemClock()
    dev = settings.profile.allows_dev_overrides
    audit = AuditEventStore(redactor)
    return IntakeEndpoints(
        guard=WebhookGuard(
            settings.alert_sources,
            RejectionAuditor(sql_audit_writer(sessions, audit), clock),
            trusted_proxy_hops=settings.intake.trusted_proxy_hops,
            trusted_proxy_cidrs=settings.intake.trusted_proxy_cidrs,
        ),
        rate_limiter=SourceRateLimiter(
            {name: source.rate_limit for name, source in settings.alert_sources.items()}
        ),
        sources=dict(settings.alert_sources),
        alertmanager=AlertmanagerNormaliser(
            redactor, clock, volatile_labels=settings.intake.volatile()
        ),
        grafana=GrafanaNormaliser(redactor, clock, volatile_labels=settings.intake.volatile()),
        intake=AlertIntakeService(
            sql_intake_unit_of_work(sessions, audit), clock, kill_switch=kill_switch
        ),
        policies={
            name: SourcePolicy(
                source.investigation_cap(dev_profile=dev), frozenset(source.services)
            )
            for name, source in settings.alert_sources.items()
        },
    )
