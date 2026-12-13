"""Incident memory (FR-032, FR-042, FR-043): the write path and the memory-embedding task."""

from roottrail_knowledge.memory.entry_builder import MemoryEntryBuilder, superseded_entry_id
from roottrail_knowledge.memory.memory_embedding_task import (
    MEMORY_EMBEDDING_INTERVAL,
    MemoryEmbeddingTask,
)
from roottrail_knowledge.memory.memory_entry import (
    MEMORY_ENTRY_CHANNEL,
    GradedMemoryInput,
    MemoryProvenance,
    NewMemoryEntry,
)
from roottrail_knowledge.memory.memory_store import NoOpenBatchError, SqlMemoryStore
from roottrail_knowledge.memory.memory_writer import MemoryWriter
from roottrail_knowledge.memory.signature import (
    SIGNATURE_MAX_CHARS,
    SignatureParts,
    canonical_signature,
)
from roottrail_knowledge.memory.similar_incident_retriever import (
    ReplayMemoryView,
    SimilarIncidentRetriever,
)

__all__ = [
    "MEMORY_EMBEDDING_INTERVAL",
    "MEMORY_ENTRY_CHANNEL",
    "SIGNATURE_MAX_CHARS",
    "GradedMemoryInput",
    "MemoryEmbeddingTask",
    "MemoryEntryBuilder",
    "MemoryProvenance",
    "MemoryWriter",
    "NewMemoryEntry",
    "NoOpenBatchError",
    "ReplayMemoryView",
    "SignatureParts",
    "SimilarIncidentRetriever",
    "SqlMemoryStore",
    "canonical_signature",
    "superseded_entry_id",
]
