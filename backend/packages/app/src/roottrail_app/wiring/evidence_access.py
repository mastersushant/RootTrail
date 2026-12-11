"""`EvidenceAccess` of the pipeline: the service's data sources with per-run decorated connectors.

`open` loads the service's configuration in force (`ServiceCatalogService.find`), builds its
connector `ServiceScope` from the same function onboarding validated it with
(`roottrail_investigation.catalog.service_scope`), and binds one `SourceBinding` per configured data
source whose `connection_ref` names a configured connection. Each connector is
`PolicyEnforcingConnector → TracingConnector → RedactingConnector → implementation`, its policy
decorator bound to this run's `BudgetLedger` and the service's kill switch. A data source whose
connection is not configured gets no binding (the executor then denies queries to it with
`CONNECTION_NOT_CONFIGURED`).
"""

import logging
import uuid
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.wiring.connector_wiring import ConnectorRegistry, RunBinding
from roottrail_domain.model import ServiceSnapshot
from roottrail_investigation.catalog import ServiceCatalogService, service_scope
from roottrail_investigation.pipeline.ports import EvidenceSources, SourceBinding
from roottrail_safety.budget import BudgetLedger

__all__ = ["RegistryEvidenceAccess"]

_log = logging.getLogger(__name__)
_SOURCE_IDS: Final = text(
    "SELECT connection_ref, id FROM roottrail.service_data_source WHERE service_id = :id "
    "ORDER BY created_at, id"
)


class ServiceNotConfiguredError(LookupError):
    """The service of the investigation has no stored configuration."""


class RegistryEvidenceAccess:
    def __init__(
        self, catalog: ServiceCatalogService, registry: ConnectorRegistry, engine: AsyncEngine
    ) -> None:
        self._catalog = catalog
        self._registry = registry
        self._engine = engine

    async def open(
        self, service: ServiceSnapshot, investigation_id: uuid.UUID, ledger: BudgetLedger
    ) -> EvidenceSources:
        record = await self._catalog.find(service.key)
        if record is None or record.id != service.id:
            msg = f"service {service.key!r} has no stored configuration"
            raise ServiceNotConfiguredError(msg)
        async with self._engine.connect() as conn:
            rows = (await conn.execute(_SOURCE_IDS, {"id": service.id})).all()
        source_ids: dict[str, uuid.UUID] = {}
        for connection_ref, source_id in rows:
            source_ids.setdefault(str(connection_ref), source_id)
        binding = RunBinding(service_id=service.id, ledger=ledger)
        bindings: dict[str, SourceBinding] = {}
        for source in record.definition.data_sources:
            name = source.connection_ref
            if name in bindings:
                continue
            if name not in self._registry:
                _log.warning(
                    "data source connection not configured",
                    extra={"investigation_id": str(investigation_id), "connection": name},
                )
                continue
            bindings[name] = SourceBinding(
                ref=self._registry.ref(name),
                connector=self._registry.for_run(name, binding),
                kind=source.kind,
                data_source_id=source_ids.get(name),
                link_template=source.link_template,
            )
        return EvidenceSources(scope=service_scope(record), bindings=bindings)
