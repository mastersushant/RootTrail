"""Append-only, hash-chained ``trace_step`` store (research R10, FR-025, FR-026).

``seq`` is gap-free per investigation: it is allocated as ``max(seq) + 1`` while the investigation
row is locked (``SELECT ... FOR UPDATE``), so concurrent writers on separate connections serialise,
and a rolled-back insert leaves no gap. Only ``roottrail_safety.trace`` writes this table (R21).
"""

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.model import TracePhase, TraceStepType
from roottrail_safety.trace.chain_building import DEFAULT_MAX_CONTENT_BYTES, build_trace_step
from roottrail_safety.trace.models import ContentScrubber, TraceStep, TraceStepDraft

__all__ = ["TraceStepStore", "TraceWriteError"]

_COLUMNS: Final = (
    "investigation_id, seq, created_at, phase, type, actor, model_profile, model_name, "
    "prompt_template_id, content, content_truncated, content_sha256, tokens_in, tokens_out, "
    "tool_calls, duration_ms, cost_units, evidence_id, otel_span_id, prev_hash, hash"
)

_LOCK_INVESTIGATION = text("SELECT id FROM roottrail.investigation WHERE id = :id FOR UPDATE")
_LAST_STEP = text(
    "SELECT seq, hash FROM roottrail.trace_step WHERE investigation_id = :id "
    "ORDER BY seq DESC LIMIT 1"
)
_INSERT = text(
    f"INSERT INTO roottrail.trace_step ({_COLUMNS}) VALUES ("  # noqa: S608 - constant column list
    ":investigation_id, :seq, :created_at, :phase, :type, :actor, :model_profile, :model_name, "
    ":prompt_template_id, CAST(:content AS jsonb), :content_truncated, :content_sha256, "
    ":tokens_in, :tokens_out, :tool_calls, :duration_ms, :cost_units, :evidence_id, "
    ":otel_span_id, :prev_hash, :hash)"
)
_SELECT_CHAIN = text(
    f"SELECT {_COLUMNS} FROM roottrail.trace_step "  # noqa: S608 - constant column list
    "WHERE investigation_id = :id ORDER BY seq"
)
_SELECT_PAGE = text(
    f"SELECT {_COLUMNS} FROM roottrail.trace_step "  # noqa: S608 - constant column list
    "WHERE investigation_id = :id AND seq > :after ORDER BY seq LIMIT :limit"
)
_SELECT_STEP = text(
    f"SELECT {_COLUMNS} FROM roottrail.trace_step "  # noqa: S608 - constant column list
    "WHERE investigation_id = :id AND seq = :seq"
)


class TraceWriteError(Exception):
    """A step could not be appended (unknown investigation, no active transaction)."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TraceStepStore:
    def __init__(
        self,
        scrubber: ContentScrubber,
        *,
        max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._scrubber = scrubber
        self._max_content_bytes = max_content_bytes
        self._now = now

    async def append(self, session: AsyncSession, draft: TraceStepDraft) -> TraceStep:
        """Append ``draft`` inside the caller's open transaction on ``session``."""
        if not session.in_transaction():
            msg = "trace steps are appended inside an explicit transaction"
            raise TraceWriteError(msg)
        locked = await session.execute(_LOCK_INVESTIGATION, {"id": draft.investigation_id})
        if locked.first() is None:
            msg = "unknown investigation"
            raise TraceWriteError(msg)
        last = (await session.execute(_LAST_STEP, {"id": draft.investigation_id})).first()
        step = build_trace_step(
            draft,
            last_seq=int(last[0]) if last is not None else 0,
            last_hash=str(last[1]) if last is not None else None,
            created_at=self._now(),
            scrubber=self._scrubber,
            max_content_bytes=self._max_content_bytes,
        )
        await session.execute(_INSERT, _params(step))
        return step

    @staticmethod
    async def load_chain(session: AsyncSession, investigation_id: uuid.UUID) -> list[TraceStep]:
        rows = (await session.execute(_SELECT_CHAIN, {"id": investigation_id})).mappings()
        return [_from_row(dict(row)) for row in rows]

    @staticmethod
    async def load_page(
        session: AsyncSession, investigation_id: uuid.UUID, *, after_seq: int, limit: int
    ) -> list[TraceStep]:
        """At most ``limit`` steps with ``seq > after_seq``, in ``seq`` order."""
        params = {"id": investigation_id, "after": after_seq, "limit": limit}
        rows = (await session.execute(_SELECT_PAGE, params)).mappings()
        return [_from_row(dict(row)) for row in rows]

    @staticmethod
    async def load_step(
        session: AsyncSession, investigation_id: uuid.UUID, seq: int
    ) -> TraceStep | None:
        result = await session.execute(_SELECT_STEP, {"id": investigation_id, "seq": seq})
        row = result.mappings().first()
        return None if row is None else _from_row(dict(row))


def _params(step: TraceStep) -> dict[str, Any]:
    data = step.model_dump()
    data["phase"] = step.phase.value
    data["type"] = step.type.value
    data["content"] = json.dumps(data["content"], sort_keys=True, ensure_ascii=False)
    return data


def _from_row(row: dict[str, Any]) -> TraceStep:
    row["phase"] = TracePhase(row["phase"])
    row["type"] = TraceStepType(row["type"])
    content = row["content"]
    row["content"] = json.loads(content) if isinstance(content, str) else content
    return TraceStep.model_validate(row)
