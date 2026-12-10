"""Ports between the investigation pipeline and incident memory (`roottrail_knowledge`)."""

from collections.abc import Sequence
from typing import Protocol

from roottrail_domain.model import InvestigationEnded, SimilarIncidentLead, SimilarIncidentQuery


class SimilarIncidentFinder(Protocol):
    """Retrieves similar past incidents (`ACTIVE` entries with a known cause; FR-015, FR-042)."""

    async def find(self, query: SimilarIncidentQuery, limit: int) -> Sequence[SimilarIncidentLead]:
        """At most `limit` leads, best first."""
        ...


class NoOpSimilarIncidentFinder:
    """Default until incident memory exists (US6): never returns a lead."""

    async def find(self, query: SimilarIncidentQuery, limit: int) -> Sequence[SimilarIncidentLead]:
        del query, limit
        return ()


class InvestigationOutcomeSink(Protocol):
    """Called by the pipeline when an investigation ends in any state (FR-032).

    Implemented by `roottrail_knowledge.memory.memory_writer.MemoryWriter` (T141).
    """

    async def investigation_ended(self, ended: InvestigationEnded) -> None: ...


class NoOpInvestigationOutcomeSink:
    """Default until `MemoryWriter` is wired: records nothing."""

    async def investigation_ended(self, ended: InvestigationEnded) -> None:
        del ended
