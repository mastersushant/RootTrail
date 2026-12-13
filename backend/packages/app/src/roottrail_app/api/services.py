"""`/api/v1/services`: onboard, list, read and update services (FR-034, FR-040).

- `GET /services`, `GET /services/{key}`: any role; only services the caller may see (others 404).
- `POST /services`: OPERATOR plus the platform-operator group (global action), else 403; 201.
- `PUT /services/{key}`: OPERATOR allowed to configure the service; `If-Match` names the version
  read (`"3"`, `W/"3"` or `3`), else 412; the posting mode is changed only through
  `PUT /services/{key}/posting-mode` (T150), so a PUT must keep it.
- Restricted fields (security review H1, research R14): routing rules, data sources (connection,
  scope, link template), the shadow/incident channels, the owning groups (they grant access), the
  budget (every field) and the hourly investigation cap (`maxInvestigationsPerHour`, decided
  2026-12-12) may be set or changed only by the platform-operator group, except the fields named in
  `roottrail.security.owner-changeable-service-fields` (channels only, decided 2026-12-11; both
  by default), which an OPERATOR of an owning group may change on their own service. Any other
  OPERATOR change to a restricted field gets 403
  `restricted-change` naming the fields (`fields`), nothing is stored. Routing priorities are
  0-10000; below 100 they are reserved for the platform group, and a rule that matches every alert
  (only wildcard `=~`, `!=`, `!~` matchers) is a 422.
- `PUT /services/{key}/posting-mode` (T150, T150a): OPERATOR allowed to configure the service;
  SHADOW -> ASSIST through the assist gate (409 with `assistGate` when refused), a reason is
  required (422), ASSIST needs an incident channel (422). `GET /services/{key}/assist-gate`: any
  role that may see the service, and members of the waiver approver groups for every service.
- `POST /services/{key}/assist-gate/waiver-approvals` (T150b, FR-045): members of
  `roottrail.benchmark.waiver.approver-groups` for any service (else 403); the caller's own subject
  and group are recorded, a reason of 3-2000 characters is required (422), a second approval by the
  same user or group is 409; answers the gate with the pending or active waiver.

Rule violations are 422 with the list of problems (`errors`), never echoing the submitted values;
malformed JSON or wrong types are 400. Request and response schemas are declared literally from
contracts/openapi.yaml (`ServiceWrite`, `Service`), and the body is validated by `ServiceWriteBody`.
"""

import re
from decimal import Decimal
from http import HTTPStatus
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Header, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.openapi import problem_responses
from roottrail_app.api.problems import problem_response
from roottrail_app.config.settings import Settings
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.dependencies import (
    ForbiddenError,
    Principal,
    PrincipalDep,
    SecurityDep,
    require_role,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.dual_approval import (
    ApproverGroups,
    DuplicateApprovalError,
    NotAnApproverError,
)
from roottrail_domain.errors import NotFoundError, OptimisticLockError, ValidationFailedError
from roottrail_domain.model import (
    SERVICE_KEY_PATTERN,
    AlertSourceType,
    ConnectorType,
    DataSourceKind,
    MatcherOp,
    PostingMode,
    Role,
)
from roottrail_investigation.catalog import (
    AssistGate,
    AssistGateRefusedError,
    AssistGateStatus,
    AssistGateThresholds,
    AssistGateWaiverLookup,
    AssistGateWaiverView,
    BudgetSpec,
    DataSourceSpec,
    IncidentChannelRequiredError,
    PostingModeReasonError,
    PostingModeService,
    RestrictedChangeError,
    RoutingRuleSpec,
    ServiceCatalogService,
    ServiceDefinition,
    ServiceKeyTakenError,
    ServiceRecord,
    ServiceValidationError,
)
from roottrail_investigation.catalog.assist_gate_waiver_service import (
    AssistGateWaiverService,
    StoredAssistGateWaivers,
    WaiverLimits,
)
from roottrail_investigation.intake import RouteMatcher
from roottrail_knowledge.kpi import KpiQueries, StormDefinition
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.redaction import Redactor
from roottrail_safety.trace import AuditEventStore, ContentScrubber, GateFigures

router = APIRouter(prefix="/api/v1/services", tags=["services"])

# --- request model ----------------------------------------------------------------------------


class _Body(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")


class MatcherBody(_Body):
    label: str
    op: MatcherOp
    value: str


class RoutingRuleBody(_Body):
    priority: int = 0
    source_type: AlertSourceType | None = None
    matchers: list[MatcherBody] = Field(default_factory=list[MatcherBody])


class DataSourceBody(_Body):
    kind: DataSourceKind
    connector_type: ConnectorType
    connection_ref: str
    scope: dict[str, Any]
    link_template: str | None = None


class BudgetBody(_Body):
    wall_clock_seconds: int = 480
    max_tokens: int
    max_tool_calls: int
    max_rounds: int = 3


class ServiceWriteBody(_Body):
    """contracts/openapi.yaml `ServiceWrite` (shapes only; rules are the catalog's)."""

    key: str
    display_name: str
    posting_mode: PostingMode
    shadow_channel: str
    incident_channel: str | None = None
    data_sources: list[DataSourceBody]
    routing_rules: list[RoutingRuleBody]
    budget: BudgetBody
    correlation_window_seconds: int = 600
    confidence_threshold: Decimal = Decimal("0.5")
    lookback_telemetry_minutes: int = 60
    lookback_changes_hours: int = 24
    owning_groups: list[str] = Field(default_factory=list[str])
    enabled: bool = False
    max_investigations_per_hour: int = 20


# --- contract schemas (contracts/openapi.yaml) --------------------------------------------------

_POSTING_MODE: Final = {"type": "string", "enum": ["SHADOW", "ASSIST"]}
SERVICE_WRITE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": [
        "key",
        "displayName",
        "postingMode",
        "shadowChannel",
        "dataSources",
        "routingRules",
        "budget",
    ],
    "properties": {
        "key": {"type": "string", "pattern": SERVICE_KEY_PATTERN},
        "displayName": {"type": "string"},
        "postingMode": _POSTING_MODE,
        "shadowChannel": {"type": "string"},
        "incidentChannel": {"type": ["string", "null"]},
        "dataSources": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["kind", "connectorType", "connectionRef", "scope"],
                "properties": {
                    "kind": {"type": "string", "enum": ["METRICS", "LOGS", "KUBERNETES", "GIT"]},
                    "connectorType": {
                        "type": "string",
                        "enum": ["prometheus", "elasticsearch", "opensearch", "kubernetes", "git"],
                    },
                    "connectionRef": {"type": "string"},
                    "scope": {"type": "object"},
                    "linkTemplate": {"type": "string"},
                },
            },
        },
        "routingRules": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "priority": {"type": "integer", "minimum": 0, "maximum": 10000},
                    "sourceType": {
                        "type": ["string", "null"],
                        "enum": ["ALERTMANAGER", "GRAFANA", None],
                    },
                    "matchers": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["label", "op", "value"],
                            "properties": {
                                "label": {"type": "string"},
                                "op": {"type": "string", "enum": ["=", "!=", "=~", "!~"]},
                                "value": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
        "budget": {
            "type": "object",
            "required": ["maxTokens", "maxToolCalls"],
            "properties": {
                "wallClockSeconds": {
                    "type": "integer",
                    "default": 480,
                    "minimum": 180,
                    "maximum": 900,
                },
                "maxTokens": {"type": "integer", "minimum": 30000},
                "maxToolCalls": {"type": "integer", "minimum": 4},
                "maxRounds": {"type": "integer", "default": 3, "minimum": 1, "maximum": 5},
            },
        },
        "correlationWindowSeconds": {"type": "integer", "default": 600},
        "confidenceThreshold": {
            "type": "number",
            "default": 0.5,
            "minimum": 0.1,
            "maximum": 0.95,
        },
        "lookbackTelemetryMinutes": {"type": "integer", "default": 60},
        "lookbackChangesHours": {"type": "integer", "default": 24},
        "owningGroups": {"type": "array", "items": {"type": "string"}, "default": []},
        "enabled": {"type": "boolean", "default": False},
        "maxInvestigationsPerHour": {
            "type": "integer",
            "default": 20,
            "minimum": 1,
            "maximum": 200,
        },
    },
}
SERVICE_SCHEMA: Final[dict[str, Any]] = {
    "allOf": [
        SERVICE_WRITE_SCHEMA,
        {
            "type": "object",
            "properties": {
                "id": {"type": "string", "format": "uuid"},
                "version": {"type": "integer"},
                "killSwitchActive": {"type": "boolean"},
            },
        },
    ]
}


def _json(schema: dict[str, Any], description: str) -> dict[str, Any]:
    return {"description": description, "content": {"application/json": {"schema": schema}}}


_WRITE_BODY: Final = {
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": SERVICE_WRITE_SCHEMA}},
    }
}

# --- posting mode and assist gate (T150, T150a; contracts/openapi.yaml) --------------------------

_TIMESTAMP: Final = {"type": "string", "format": "date-time"}
_NULLABLE_TIMESTAMP: Final = {"type": ["string", "null"], "format": "date-time"}
ASSIST_GATE_WAIVER_SCHEMA: Final[dict[str, Any]] = {
    "type": ["object", "null"],
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "status": {
            "type": "string",
            "enum": ["PENDING_APPROVAL", "ACTIVE", "EXPIRED", "SUPERSEDED", "CANCELLED"],
        },
        "approvals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "group": {"type": "string"},
                    "reason": {"type": "string"},
                    "at": _TIMESTAMP,
                },
            },
        },
        "requestedAt": _TIMESTAMP,
        "activatedAt": _NULLABLE_TIMESTAMP,
        "expiresAt": _NULLABLE_TIMESTAMP,
        "cancelsAt": _NULLABLE_TIMESTAMP,
        "gateFiguresAtActivation": {"type": ["object", "null"]},
    },
}
ASSIST_GATE_STATUS_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": [
        "met",
        "top1Accuracy",
        "gradedCount",
        "requiredTop1Accuracy",
        "requiredGraded",
        "lookbackDays",
    ],
    "properties": {
        "met": {"type": "boolean"},
        "top1Accuracy": {"type": ["number", "null"]},
        "gradedCount": {"type": "integer"},
        "requiredTop1Accuracy": {"type": "number"},
        "requiredGraded": {"type": "integer"},
        "lookbackDays": {"type": "integer"},
        "computedAt": _TIMESTAMP,
        "waiverActive": {"type": "boolean"},
        "waiver": ASSIST_GATE_WAIVER_SCHEMA,
    },
}
_POSTING_MODE_BODY: Final = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["mode", "reason"],
                    "properties": {
                        "mode": _POSTING_MODE,
                        "reason": {"type": "string", "minLength": 3},
                    },
                }
            }
        },
    }
}
_GATE_REFUSED_RESPONSE: Final = {
    "description": "Assist gate not met (FR-044); mode unchanged; refusal audited",
    "content": {
        "application/problem+json": {
            "schema": {
                "allOf": [
                    {"$ref": "#/components/schemas/Problem"},
                    {
                        "type": "object",
                        "required": ["assistGate"],
                        "properties": {"assistGate": ASSIST_GATE_STATUS_SCHEMA},
                    },
                ]
            }
        }
    },
}

# --- errors -----------------------------------------------------------------------------------


class ServiceNotFoundError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.NOT_FOUND, "No such service.", problem_type="not-found")


class ServiceRulesError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "The service definition violates onboarding rules.",
            problem_type="service-invalid",
            title="Invalid service",
        )


class RestrictedFieldsError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.FORBIDDEN,
            "Only the platform-operator group may change routing rules, data sources, channels,"
            " owning groups, the budget or the hourly investigation cap.",
            problem_type="restricted-change",
            title="Forbidden",
        )


def _restricted_response(request: Request, fields: tuple[str, ...]) -> JSONResponse:
    error = RestrictedFieldsError()
    return problem_response(
        error.status,
        detail=error.detail,
        problem_type=error.problem_type,
        title=error.title,
        instance=request.url.path,
        extensions={"fields": list(fields)},
    )


class VersionMismatchError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.PRECONDITION_FAILED,
            "The service changed since it was read; reload it and retry.",
            problem_type="version-mismatch",
            title="Precondition failed",
        )


class CatalogUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Service configuration is unavailable.")


def _rules_response(request: Request, problems: list[str]) -> JSONResponse:
    error = ServiceRulesError()
    return problem_response(
        error.status,
        detail=error.detail,
        problem_type=error.problem_type,
        title=error.title,
        instance=request.url.path,
        extensions={"errors": problems},
    )


class PostingModeUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Posting-mode changes are unavailable.")


class PostingModeReasonRequiredError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "A reason of 3-2000 characters is required to change the posting mode.",
            problem_type="reason-required",
            title="Reason required",
        )


class IncidentChannelMissingError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "ASSIST needs an incident channel; set incidentChannel on the service first.",
            problem_type="incident-channel-required",
            title="Incident channel required",
        )


def _gate_refused_response(request: Request, status: AssistGateStatus) -> JSONResponse:
    return problem_response(
        HTTPStatus.CONFLICT,
        detail="The assist gate is not met: the service stays in SHADOW (FR-044).",
        problem_type="assist-gate-not-met",
        title="Assist gate not met",
        instance=request.url.path,
        extensions={"assistGate": gate_json(status)},
    )


def _decimal(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _figures_json(figures: GateFigures) -> dict[str, Any]:
    return {
        "top1Accuracy": _decimal(figures.top1_accuracy),
        "gradedCount": figures.graded_count,
        "requiredTop1Accuracy": float(figures.required_top1_accuracy),
        "requiredGraded": figures.required_graded,
        "lookbackDays": figures.lookback_days,
    }


def waiver_json(waiver: AssistGateWaiverView) -> dict[str, Any]:
    return {
        "id": str(waiver.id),
        "status": waiver.status.value,
        "approvals": [
            {"subject": a.subject, "group": a.group, "reason": a.reason, "at": a.at.isoformat()}
            for a in waiver.approvals
        ],
        "requestedAt": waiver.requested_at.isoformat(),
        "activatedAt": waiver.activated_at.isoformat() if waiver.activated_at else None,
        "expiresAt": waiver.expires_at.isoformat() if waiver.expires_at else None,
        "cancelsAt": waiver.cancels_at.isoformat() if waiver.cancels_at else None,
        "gateFiguresAtActivation": (
            _figures_json(waiver.gate_figures) if waiver.gate_figures is not None else None
        ),
    }


def gate_json(status: AssistGateStatus) -> dict[str, Any]:
    """contracts/openapi.yaml `AssistGateStatus`."""
    return {
        "met": status.met,
        **_figures_json(status.figures()),
        "computedAt": status.computed_at.isoformat(),
        "waiverActive": status.waiver_active,
        "waiver": waiver_json(status.waiver) if status.waiver is not None else None,
    }


class PostingModeBody(_Body):
    mode: PostingMode
    reason: str | None = None


# --- dependencies and mapping -----------------------------------------------------------------


async def service_catalog(request: Request) -> ServiceCatalogService:
    catalog: object = getattr(request.app.state, "service_catalog", None)
    if not isinstance(catalog, ServiceCatalogService):
        raise CatalogUnavailableError
    return catalog


CatalogDep = Annotated[ServiceCatalogService, Depends(service_catalog)]
OperatorDep = Annotated[Principal, Depends(require_role(Role.OPERATOR))]
KeyParam = Annotated[str, Path(pattern=SERVICE_KEY_PATTERN)]


async def _parse_body(request: Request) -> ServiceWriteBody:
    raw = await request.body()
    try:
        return ServiceWriteBody.model_validate_json(raw)
    except ValidationError as exc:
        errors: list[Any] = [
            {"loc": ["body", *error["loc"][:4]], "type": error["type"]} for error in exc.errors()
        ]
        raise RequestValidationError(errors) from None


def to_definition(body: ServiceWriteBody) -> ServiceDefinition:
    """Raises `ValidationError` for matcher shapes (label names, regular expressions)."""
    return ServiceDefinition(
        key=body.key,
        display_name=body.display_name,
        posting_mode=body.posting_mode,
        shadow_channel_ref=body.shadow_channel,
        incident_channel_ref=body.incident_channel,
        budget=BudgetSpec(
            wall_clock_s=body.budget.wall_clock_seconds,
            max_tokens=body.budget.max_tokens,
            max_tool_calls=body.budget.max_tool_calls,
            max_rounds=body.budget.max_rounds,
        ),
        correlation_window_s=body.correlation_window_seconds,
        confidence_threshold=body.confidence_threshold,
        lookback_telemetry_min=body.lookback_telemetry_minutes,
        lookback_changes_h=body.lookback_changes_hours,
        owning_groups=tuple(body.owning_groups),
        enabled=body.enabled,
        max_investigations_per_hour=body.max_investigations_per_hour,
        data_sources=tuple(
            DataSourceSpec(
                kind=s.kind,
                connector_type=s.connector_type,
                connection_ref=s.connection_ref,
                scope=s.scope,
                link_template=s.link_template,
            )
            for s in body.data_sources
        ),
        routing_rules=tuple(
            RoutingRuleSpec(
                priority=r.priority,
                source_type=r.source_type,
                matchers=tuple(
                    RouteMatcher(label=m.label, op=m.op, value=m.value) for m in r.matchers
                ),
            )
            for r in body.routing_rules
        ),
    )


def _matcher_problems(exc: ValidationError) -> list[str]:
    """Which matcher rule failed, without the submitted values."""
    problems: set[str] = set()
    for error in exc.errors():
        if "label" in (str(part) for part in error["loc"]):
            problems.add("routingRules: a matcher label is not a Prometheus label name")
        else:
            problems.add("routingRules: a matcher value is too long or not a valid regex")
    return sorted(problems)


def to_json(record: ServiceRecord) -> dict[str, Any]:
    d = record.definition
    return {
        "id": str(record.id),
        "version": record.version,
        "killSwitchActive": record.kill_switch_active,
        "key": d.key,
        "displayName": d.display_name,
        "postingMode": d.posting_mode.value,
        "shadowChannel": d.shadow_channel_ref,
        "incidentChannel": d.incident_channel_ref,
        "dataSources": [
            {
                "kind": s.kind.value,
                "connectorType": s.connector_type.value,
                "connectionRef": s.connection_ref,
                "scope": s.scope,
                **({"linkTemplate": s.link_template} if s.link_template is not None else {}),
            }
            for s in d.data_sources
        ],
        "routingRules": [
            {
                "priority": r.priority,
                "sourceType": r.source_type.value if r.source_type else None,
                "matchers": [
                    {"label": m.label, "op": m.op.value, "value": m.value} for m in r.matchers
                ],
            }
            for r in d.routing_rules
        ],
        "budget": {
            "wallClockSeconds": d.budget.wall_clock_s,
            "maxTokens": d.budget.max_tokens,
            "maxToolCalls": d.budget.max_tool_calls,
            "maxRounds": d.budget.max_rounds,
        },
        "correlationWindowSeconds": d.correlation_window_s,
        "confidenceThreshold": float(d.confidence_threshold),
        "lookbackTelemetryMinutes": d.lookback_telemetry_min,
        "lookbackChangesHours": d.lookback_changes_h,
        "owningGroups": list(d.owning_groups),
        "enabled": d.enabled,
        "maxInvestigationsPerHour": d.max_investigations_per_hour,
    }


_IF_MATCH: Final = re.compile(r'^\s*(?:W/)?"?(\d{1,9})"?\s*$')


def _expected_version(if_match: str) -> int:
    match = _IF_MATCH.fullmatch(if_match)
    if match is None:
        raise VersionMismatchError
    return int(match.group(1))


def _etag(record: ServiceRecord) -> dict[str, str]:
    return {"ETag": f'"{record.version}"'}


# --- routes -----------------------------------------------------------------------------------


@router.get(
    "",
    summary="List onboarded services",
    response_model=None,
    responses={200: _json({"type": "array", "items": SERVICE_SCHEMA}, "OK")},
)
async def list_services(
    principal: PrincipalDep, security: SecurityDep, catalog: CatalogDep
) -> JSONResponse:
    scope = await security.access_policy.visible_services(principal.caller)
    return JSONResponse([to_json(r) for r in await catalog.records(scope)])


@router.post(
    "",
    summary="Onboard a service (FR-034) - OPERATOR",
    status_code=HTTPStatus.CREATED,
    response_model=None,
    responses={
        201: _json(SERVICE_SCHEMA, "Created"),
        **problem_responses({403: None, 422: "The definition violates onboarding rules"}),
    },
    openapi_extra=_WRITE_BODY,
)
async def create_service(
    request: Request, principal: OperatorDep, catalog: CatalogDep
) -> JSONResponse:
    if not principal.is_platform_operator:
        raise ForbiddenError
    body = await _parse_body(request)
    try:
        definition = to_definition(body)
    except ValidationError as exc:
        return _rules_response(request, _matcher_problems(exc))
    try:
        record = await catalog.create(
            definition,
            actor=principal.caller.subject,
            role=Role.OPERATOR,
            platform_operator=principal.is_platform_operator,
        )
    except RestrictedChangeError as exc:
        return _restricted_response(request, exc.fields)
    except ServiceValidationError as exc:
        return _rules_response(request, list(exc.problems))
    except ServiceKeyTakenError:
        return _rules_response(request, ["key is already used by another service"])
    return JSONResponse(
        to_json(record),
        status_code=HTTPStatus.CREATED,
        headers={**_etag(record), "Location": f"/api/v1/services/{record.definition.key}"},
    )


@router.get(
    "/{key}",
    summary="Read a service",
    response_model=None,
    responses={200: _json(SERVICE_SCHEMA, "OK")},
)
async def get_service(
    key: KeyParam, principal: PrincipalDep, security: SecurityDep, catalog: CatalogDep
) -> JSONResponse:
    scope = await security.access_policy.visible_services(principal.caller)
    record = await catalog.find(key, scope)
    if record is None:
        raise ServiceNotFoundError
    return JSONResponse(to_json(record), headers=_etag(record))


@router.put(
    "/{key}",
    summary="Update service configuration - OPERATOR, audited (If-Match = version)",
    response_model=None,
    responses={
        200: _json(SERVICE_SCHEMA, "OK"),
        **problem_responses(
            {
                403: "Not allowed to configure this service, or a restricted field (routing"
                " rules, data sources, channels, owning groups) changed without the"
                " platform-operator group",
                412: "The service changed since it was read",
            }
        ),
    },
    openapi_extra=_WRITE_BODY,
)
async def update_service(
    request: Request,
    key: KeyParam,
    if_match: Annotated[str, Header(alias="If-Match")],
    principal: OperatorDep,
    security: SecurityDep,
    catalog: CatalogDep,
) -> JSONResponse:
    scope = await security.access_policy.visible_services(principal.caller)
    current = await catalog.find(key, scope)
    if current is None:
        raise ServiceNotFoundError
    if not security.access_policy.may_configure(
        principal.caller, frozenset(current.definition.owning_groups)
    ):
        raise ForbiddenError
    expected = _expected_version(if_match)
    body = await _parse_body(request)
    try:
        definition = to_definition(body)
    except ValidationError as exc:
        return _rules_response(request, _matcher_problems(exc))
    try:
        record = await catalog.update(
            key,
            definition,
            expected_version=expected,
            actor=principal.caller.subject,
            role=Role.OPERATOR,
            platform_operator=principal.is_platform_operator,
            scope=scope,
            owner_changeable=security.owner_changeable_fields,
            owner_allowed_channels=security.owner_allowed_channels,
        )
    except RestrictedChangeError as exc:
        return _restricted_response(request, exc.fields)
    except NotFoundError:
        raise ServiceNotFoundError from None
    except OptimisticLockError:
        raise VersionMismatchError from None
    except ServiceValidationError as exc:
        return _rules_response(request, list(exc.problems))
    return JSONResponse(to_json(record), headers=_etag(record))


async def posting_modes(request: Request) -> PostingModeService:
    service: object = getattr(request.app.state, "posting_modes", None)
    if not isinstance(service, PostingModeService):
        raise PostingModeUnavailableError
    return service


PostingModesDep = Annotated[PostingModeService, Depends(posting_modes)]


@router.put(
    "/{key}/posting-mode",
    summary="Switch shadow/assist (FR-022, FR-044, US4-2 to US4-4) - OPERATOR, audited",
    response_model=None,
    responses={
        200: _json(SERVICE_SCHEMA, "OK"),
        409: _GATE_REFUSED_RESPONSE,
        **problem_responses(
            {
                403: "Not allowed to configure this service",
                404: "No such service (or not visible to the caller)",
                422: "ASSIST requested without incident channel, or no reason",
            }
        ),
    },
    openapi_extra=_POSTING_MODE_BODY,
)
async def change_posting_mode(
    request: Request,
    key: KeyParam,
    principal: OperatorDep,
    security: SecurityDep,
    catalog: CatalogDep,
    modes: PostingModesDep,
) -> JSONResponse:
    """SHADOW -> ASSIST only through the assist gate or an ACTIVE waiver; ASSIST -> SHADOW always.
    A reason is required (422 without); 409 with `assistGate` when refused (audited)."""
    scope = await security.access_policy.visible_services(principal.caller)
    current = await catalog.find(key, scope)
    if current is None:
        raise ServiceNotFoundError
    if not security.access_policy.may_configure(
        principal.caller, frozenset(current.definition.owning_groups)
    ):
        raise ForbiddenError
    try:
        body = PostingModeBody.model_validate_json(await request.body())
    except ValidationError as exc:
        errors: list[Any] = [
            {"loc": ["body", *error["loc"][:2]], "type": error["type"]} for error in exc.errors()
        ]
        raise RequestValidationError(errors) from None
    try:
        record = await modes.change(
            key,
            body.mode,
            body.reason,
            actor=principal.caller.subject,
            role=Role.OPERATOR,
            scope=scope,
        )
    except PostingModeReasonError:
        raise PostingModeReasonRequiredError from None
    except IncidentChannelRequiredError:
        raise IncidentChannelMissingError from None
    except NotFoundError:
        raise ServiceNotFoundError from None
    except AssistGateRefusedError as exc:
        return _gate_refused_response(request, exc.status)
    return JSONResponse(to_json(record), headers=_etag(record))


@router.get(
    "/{key}/assist-gate",
    summary="Current shadow-to-assist accuracy gate status of a service (FR-044, FR-045)",
    response_model=None,
    responses={
        200: _json(ASSIST_GATE_STATUS_SCHEMA, "OK"),
        **problem_responses({404: None}),
    },
)
async def get_assist_gate(
    key: KeyParam, principal: PrincipalDep, security: SecurityDep, modes: PostingModesDep
) -> JSONResponse:
    """Computed from stored grades now; any role that may see the service."""
    scope = await security.access_policy.visible_services(principal.caller)
    if principal.caller.groups & security.waiver_approver_groups:
        scope = None  # waiver approvers may read the gate of any service (T150b, FR-045)
    try:
        _, status = await modes.gate_status(key, scope)
    except NotFoundError:
        raise ServiceNotFoundError from None
    return JSONResponse(gate_json(status))


# --- assist-gate waiver approvals (T150b, FR-045) ---------------------------------------------

_WAIVER_APPROVAL_BODY: Final = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["reason"],
                    "properties": {"reason": {"type": "string", "minLength": 3, "maxLength": 2000}},
                }
            }
        },
    }
}


class WaiversUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Assist-gate waivers are unavailable.")


class NotAWaiverApproverError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.FORBIDDEN,
            "Only members of the waiver approver groups may approve a waiver.",
            problem_type="forbidden",
            title="Forbidden",
        )


class DuplicateWaiverApprovalError(ProblemError):
    def __init__(self, detail: str) -> None:
        super().__init__(
            HTTPStatus.CONFLICT, detail, problem_type="duplicate-approval", title="Conflict"
        )


class WaiverReasonRequiredError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "A reason of 3-2000 characters is required to approve a waiver.",
            problem_type="reason-required",
            title="Reason required",
        )


class WaiverApprovalBody(_Body):
    reason: str


async def assist_gate_waivers(request: Request) -> AssistGateWaiverService:
    service: object = getattr(request.app.state, "assist_gate_waivers", None)
    if not isinstance(service, AssistGateWaiverService):
        raise WaiversUnavailableError
    return service


WaiversDep = Annotated[AssistGateWaiverService, Depends(assist_gate_waivers)]


@router.post(
    "/{key}/assist-gate/waiver-approvals",
    summary="Approve an assist-gate waiver for a service (FR-045) - approver group member",
    response_model=None,
    responses={
        200: _json(ASSIST_GATE_STATUS_SCHEMA, "Approval recorded; `waiver` shows the waiver"),
        **problem_responses(
            {
                403: None,
                404: None,
                409: "The same user already approved this waiver, or the caller's approver"
                " group already approved it",
            }
        ),
    },
    openapi_extra=_WAIVER_APPROVAL_BODY,
)
async def approve_assist_gate_waiver(
    request: Request,
    key: KeyParam,
    principal: PrincipalDep,
    catalog: CatalogDep,
    waivers: WaiversDep,
    modes: PostingModesDep,
) -> JSONResponse:
    """The caller's own SSO subject and approver group are recorded (none from the request)."""
    if not waivers.is_approver(principal.caller):
        raise NotAWaiverApproverError
    try:
        body = WaiverApprovalBody.model_validate_json(await request.body())
    except ValidationError as exc:
        errors: list[Any] = [
            {"loc": ["body", *error["loc"][:2]], "type": error["type"]} for error in exc.errors()
        ]
        raise RequestValidationError(errors) from None
    record = await catalog.find(key)  # approvals are global actions: any service
    if record is None:
        raise ServiceNotFoundError
    try:
        await waivers.approve(record.id, principal.caller, body.reason)
    except NotAnApproverError:
        raise NotAWaiverApproverError from None
    except DuplicateApprovalError as exc:
        raise DuplicateWaiverApprovalError(str(exc)) from None
    except NotFoundError:
        raise ServiceNotFoundError from None
    except ValidationFailedError:
        raise WaiverReasonRequiredError from None
    _, status = await modes.gate_status(key)
    return JSONResponse(gate_json(status))


def build_assist_gate_waivers(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    redactor: Redactor,
    scrubber: ContentScrubber,
    posting_modes: PostingModeService,
    *,
    clock: Clock | None = None,
) -> AssistGateWaiverService:
    """The waiver service (T150b) over `posting_modes`' gate, which it also gives the stored
    waivers (`StoredAssistGateWaivers`), so the gate accepts SHADOW -> ASSIST under a waiver."""
    limits = waiver_limits(settings)
    posting_modes.gate.use_waivers(StoredAssistGateWaivers(sessions, limits))
    return AssistGateWaiverService(
        sessions,
        AuditEventStore(scrubber),
        clock or SystemClock(),
        redactor,
        posting_modes.gate,
        ApproverGroups(settings.benchmark.waiver.approver_groups),
        limits,
    )


def waiver_limits(settings: Settings) -> WaiverLimits:
    """`roottrail.posting-mode.assist-gate.waiver.*`."""
    waiver = settings.posting_mode.assist_gate.waiver
    return WaiverLimits(
        validity_days=waiver.validity_days, pending_timeout_days=waiver.pending_timeout_days
    )


def build_posting_modes(
    settings: Settings,
    engine: AsyncEngine,
    sessions: async_sessionmaker[AsyncSession],
    scrubber: ContentScrubber,
    *,
    clock: Clock | None = None,
    waivers: AssistGateWaiverLookup | None = None,
) -> PostingModeService:
    """The posting-mode service with the assist gate over the KPI shadow accuracy (T144a) and
    `roottrail.posting-mode.assist-gate.*`; `waivers` defaults to none (T150b wires them).
    Built here like `kpis.build_kpi_endpoint`: the API loads no `wiring`."""
    gate = settings.posting_mode.assist_gate
    storm = settings.kpi.storm
    return PostingModeService(
        sessions,
        AuditEventStore(scrubber),
        AssistGate(
            KpiQueries(
                engine,
                StormDefinition(window=storm.window, min_notifications=storm.min_notifications),
            ),
            AssistGateThresholds(
                min_top1_accuracy=gate.min_top1_accuracy,
                min_graded=gate.min_graded,
                lookback_days=gate.lookback_days,
            ),
            clock or SystemClock(),
            waivers,
        ),
    )


def build_service_catalog(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    scrubber: ContentScrubber,
    clock: Clock | None = None,
) -> ServiceCatalogService:
    """The catalog with the configured connector connections and the default budget reserves."""
    return ServiceCatalogService(
        sessions,
        AuditEventStore(scrubber),
        clock or SystemClock(),
        budget=BudgetSettings(),
        connections={name: c.type for name, c in settings.connectors.connections.items()},
    )
