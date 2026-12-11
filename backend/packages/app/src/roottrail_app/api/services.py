"""`/api/v1/services`: onboard, list, read and update services (FR-034, FR-040).

- `GET /services`, `GET /services/{key}`: any role; only services the caller may see (others 404).
- `POST /services`: OPERATOR plus the platform-operator group (global action), else 403; 201.
- `PUT /services/{key}`: OPERATOR allowed to configure the service; `If-Match` names the version
  read (`"3"`, `W/"3"` or `3`), else 412; the posting mode is changed only through
  `PUT /services/{key}/posting-mode` (T150), so a PUT must keep it.
- Restricted fields (security review H1, research R14): routing rules, data sources (connection,
  scope, link template), the shadow/incident channels and the owning groups (they grant access)
  may be set or changed only by the platform-operator group, except the fields named in
  `roottrail.security.owner-changeable-service-fields` (channels only, decided 2026-12-11; both
  by default), which an OPERATOR of an owning group may change on their own service. Any other
  OPERATOR change to a restricted field gets 403
  `restricted-change` naming the fields (`fields`), nothing is stored. Routing priorities are
  0-10000; below 100 they are reserved for the platform group, and a rule that matches every alert
  (only wildcard `=~`, `!=`, `!~` matchers) is a 422.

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
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
from roottrail_domain.errors import NotFoundError, OptimisticLockError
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
    BudgetSpec,
    DataSourceSpec,
    RestrictedChangeError,
    RoutingRuleSpec,
    ServiceCatalogService,
    ServiceDefinition,
    ServiceKeyTakenError,
    ServiceRecord,
    ServiceValidationError,
)
from roottrail_investigation.intake import RouteMatcher
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.trace import AuditEventStore, ContentScrubber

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
                "maxToolCalls": {"type": "integer", "minimum": 1},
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
            "Only the platform-operator group may change routing rules, data sources, channels"
            " or owning groups.",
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
