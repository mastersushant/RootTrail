"""The ``Connector`` Protocol, execution context and result (Connector SPI v1)."""

import uuid
from collections.abc import Mapping
from datetime import timedelta
from enum import StrEnum
from typing import Annotated, Protocol, Self

from pydantic import AnyUrl, Field, model_validator

from roottrail_connectors.spi.models import (
    ConnectionRef,
    FrozenModel,
    HealthStatus,
    ServiceScope,
    TimeRange,
)
from roottrail_connectors.spi.queries import Capability, ConnectorQuery
from roottrail_connectors.spi.records import ResultRecord

__all__ = ["SPI_VERSION", "Connector", "ConnectorResult", "ExecutionContext", "ResultStatus"]

SPI_VERSION = "1.0"


class ResultStatus(StrEnum):
    OK = "OK"
    EMPTY = "EMPTY"
    PARTIAL = "PARTIAL"


class ExecutionContext(FrozenModel):
    """Per-call context; cancellation (kill switch) is asyncio task cancellation, no token."""

    investigation_id: uuid.UUID
    scope: ServiceScope
    connection: ConnectionRef
    timeout: timedelta  # enforced by the caller with asyncio.timeout(...)
    max_results: Annotated[int, Field(ge=1, le=10_000)]
    page_token: Annotated[str, Field(min_length=1, max_length=2048)] | None = None

    @model_validator(mode="after")
    def _positive_timeout(self) -> Self:
        if self.timeout <= timedelta(0):
            msg = "timeout must be positive"
            raise ValueError(msg)
        return self


class ConnectorResult(FrozenModel):
    status: ResultStatus
    executed_query: str  # exact query/request as executed (FR-007)
    range: TimeRange
    records: tuple[ResultRecord, ...]
    next_page_token: str | None  # None when no more pages
    source_link: AnyUrl  # reproducible link (SC-006)
    metadata: Mapping[str, str]

    @model_validator(mode="after")
    def _status_matches_records(self) -> Self:
        if self.status is ResultStatus.EMPTY and self.records:
            msg = "an EMPTY result carries no records"
            raise ValueError(msg)
        if self.status is not ResultStatus.EMPTY and not self.records:
            msg = "a result without records must be EMPTY"
            raise ValueError(msg)
        return self


class Connector(Protocol):
    """A read-only evidence source. ``execute`` raises ``ConnectorError`` subclasses only."""

    @property
    def type(self) -> str:
        """The connector type, e.g. ``prometheus``, ``elasticsearch``, ``kubernetes``, ``git``."""
        ...

    @property
    def capabilities(self) -> frozenset[Capability]:
        """What query kinds this connector serves."""
        ...

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        """Run ``query`` within ``ctx``; never shields the network call from cancellation."""
        ...

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        """Onboarding and readiness details for one configured connection."""
        ...
