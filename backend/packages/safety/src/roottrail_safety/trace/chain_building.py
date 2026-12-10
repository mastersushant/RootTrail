"""Pure construction of chained rows, shared by the Postgres stores and the in-memory writer."""

import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from roottrail_domain.model import new_id
from roottrail_safety.trace.hash_chain import (
    GENESIS_HASH,
    canonical_json,
    chain_hash,
    normalise,
    sha256_hex,
)
from roottrail_safety.trace.models import (
    AuditEvent,
    AuditEventDraft,
    AuditPayload,
    ContentScrubber,
    TraceStep,
    TraceStepDraft,
)

__all__ = [
    "AUDIT_SCRUB_SCOPE",
    "DEFAULT_MAX_CONTENT_BYTES",
    "build_audit_event",
    "build_trace_step",
    "next_occurred_at",
]

DEFAULT_MAX_CONTENT_BYTES: Final = 256 * 1024
"""Step content above this (canonical JSON, UTF-8) is truncated; ``content_sha256`` keeps the
hash of the full redacted content."""
AUDIT_SCRUB_SCOPE: Final = "audit"
_PREVIEW_CHARS: Final = 4096
_COST_QUANTUM: Final = Decimal("0.000001")  # numeric(18, 6)
_FREE_TEXT_KEYS: Final = frozenset({"reason"})


def build_trace_step(
    draft: TraceStepDraft,
    *,
    last_seq: int,
    last_hash: str | None,
    created_at: datetime,
    scrubber: ContentScrubber,
    max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
) -> TraceStep:
    """The next step after ``(last_seq, last_hash)``: content redacted, normalised, capped."""
    scrubbed: Any = scrubber.redact_json(dict(draft.content), str(draft.investigation_id)).value
    if not isinstance(scrubbed, dict):
        msg = "redacted trace content is not an object"
        raise TypeError(msg)
    scrubbed_object: dict[str, object] = scrubbed  # pyright: ignore[reportUnknownVariableType]
    content: Any = normalise(scrubbed_object)
    full = canonical_json(content)
    content_sha = sha256_hex(full)
    truncated = len(full.encode()) > max_content_bytes
    if truncated:
        content = {"truncated": True, "preview": full[:_PREVIEW_CHARS]}
    step = TraceStep(
        **draft.model_dump(exclude={"content", "cost_units"}),
        content=content,
        cost_units=draft.cost_units.quantize(_COST_QUANTUM),
        seq=last_seq + 1,
        created_at=created_at,
        content_truncated=truncated,
        content_sha256=content_sha,
        prev_hash=last_hash,
        hash=GENESIS_HASH,
    )
    return step.model_copy(update={"hash": chain_hash(last_hash, step.hashed_row())})


def _payload(payload: AuditPayload | None, scrubber: ContentScrubber) -> Mapping[str, Any] | None:
    if payload is None:
        return None
    data: Any = normalise(payload.model_dump(mode="python"))

    def scrub(node: Any) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for key, value in node.items():  # pyright: ignore[reportUnknownVariableType]
                if key in _FREE_TEXT_KEYS and isinstance(value, str):
                    out[key] = scrubber.redact_json(value, AUDIT_SCRUB_SCOPE).value
                else:
                    out[key] = scrub(value)
            return out
        if isinstance(node, list):
            return [scrub(item) for item in node]  # pyright: ignore[reportUnknownVariableType]
        return node

    result: Any = normalise(scrub(data))
    return result


def next_occurred_at(now: datetime, last: datetime | None) -> datetime:
    """Strictly increasing audit timestamps: the chain order is ``(occurred_at, id)``."""
    if last is not None and now <= last:
        return last + timedelta(microseconds=1)
    return now


def build_audit_event(
    draft: AuditEventDraft,
    *,
    last_hash: str | None,
    occurred_at: datetime,
    scrubber: ContentScrubber,
    event_id: uuid.UUID | None = None,
) -> AuditEvent:
    event = AuditEvent(
        id=event_id or new_id(occurred_at),
        occurred_at=occurred_at,
        action=draft.action,
        actor=draft.actor,
        actor_role=draft.actor_role,
        target_type=draft.target_type,
        target_id=draft.target_id,
        before=_payload(draft.before, scrubber),
        after=_payload(draft.after, scrubber),
        investigation_id=draft.investigation_id,
        classification=draft.classification,
        approved=draft.approved,
        prev_hash=last_hash,
        hash=GENESIS_HASH,
    )
    return event.model_copy(update={"hash": chain_hash(last_hash, event.hashed_row())})
