"""What the pipeline needs from the rest of the system, as Protocols.

``roottrail_app.wiring`` binds them: ``ChatGateway`` = ``roottrail_llm.GuardedModelGateway``;
``EvidenceAccess`` = the service's ``ServiceDataSource`` rows plus connectors decorated
``PolicyEnforcingConnector → TracingConnector → RedactingConnector → implementation`` with the
investigation's own ``BudgetLedger`` (the policy decorator is per investigation because it spends
that ledger); ``PipelineStore`` = the SQL writes of the run fields, ``evidence_item`` (through
``roottrail_safety.trace``, the only writer of that table), ``hypothesis``,
``hypothesis_citation``, ``similar_incident_link`` and ``rca_report``.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import BaseModel

from roottrail_connectors.spi import ConnectionRef, Connector, ServiceScope
from roottrail_domain.model import DataSourceKind, ServiceSnapshot, Usage
from roottrail_investigation.pipeline.records import (
    EvidenceRecord,
    InvestigationEnd,
    InvestigationStart,
    RcaRecord,
)
from roottrail_llm.gateway import ModelCallContext
from roottrail_llm.messages import ModelReply, Prompt
from roottrail_llm.profiles import TaskRole
from roottrail_safety.budget import BudgetLedger

__all__ = [
    "ChatGateway",
    "EvidenceAccess",
    "EvidenceSources",
    "PipelineStore",
    "SourceBinding",
]


class ChatGateway(Protocol):
    """The guarded model path (``GuardedModelGateway.chat``)."""

    async def chat[T: BaseModel](
        self,
        ctx: ModelCallContext,
        role: TaskRole,
        prompt: Prompt,
        output_type: type[T],
    ) -> ModelReply[T]: ...


@dataclass(frozen=True, slots=True)
class SourceBinding:
    """One configured data source of the service, with its decorated connector."""

    ref: ConnectionRef
    connector: Connector
    kind: DataSourceKind
    data_source_id: uuid.UUID | None = None
    link_template: str | None = None


@dataclass(frozen=True, slots=True)
class EvidenceSources:
    """The service scope (allow-list + look-back caps) and its connections by name."""

    scope: ServiceScope
    bindings: Mapping[str, SourceBinding] = field(default_factory=dict[str, SourceBinding])


class EvidenceAccess(Protocol):
    async def open(
        self, service: ServiceSnapshot, investigation_id: uuid.UUID, ledger: BudgetLedger
    ) -> EvidenceSources:
        """The service's data sources, each connector decorated for this investigation (its
        policy decorator spends ``ledger`` and checks the service's kill switch)."""
        ...


class PipelineStore(Protocol):
    """Persistence of a run. Every method is its own unit of work."""

    async def record_start(self, start: InvestigationStart) -> None: ...

    async def checkpoint_usage(self, investigation_id: uuid.UUID, usage: Usage) -> None: ...

    async def add_evidence(self, item: EvidenceRecord) -> None: ...

    async def save_rca(self, rca: RcaRecord) -> None:
        """Insert one RCA version (report, hypotheses + citations, similar links) atomically."""
        ...

    async def latest_rca_version(self, investigation_id: uuid.UUID) -> int:
        """The highest stored ``RcaReport.version`` (0 when none)."""
        ...

    async def record_end(self, end: InvestigationEnd) -> None:
        """Store the end-state fields. ``end.limitations`` are APPENDED to
        ``investigation.limitations`` (intake may have written some); never overwrite them."""
        ...
