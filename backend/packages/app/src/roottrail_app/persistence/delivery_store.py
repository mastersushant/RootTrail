"""`DeliveryAttemptStore` over `delivery_attempt` and `RcaMessageSource` over `rca_report` (0006).

Rendering (research R13, "one renderer for the chat post"): the Mattermost post is rendered by
`roottrail_delivery` (`message_layout`) from an `RcaMessage`, which `SqlRcaMessageSource` builds
from the stored `rca_report.rendered_json` of the version (plus the titles of the cited evidence
items). `rca_report.rendered_markdown` written by the pipeline's `rca_renderer` is the stored/UI
view and is never posted.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

from pydantic import AnyUrl, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_delivery.delivery_service import DeliveryAttemptRecord
from roottrail_delivery.spi import (
    AlertLine,
    EvidenceLink,
    HypothesisLine,
    InteractiveAction,
    RcaMessage,
    SimilarIncidentLine,
)
from roottrail_domain.model import (
    ConfidenceBand,
    DeliveryChannelType,
    DeliveryStatus,
    ExhaustedLimit,
    Outcome,
    PostingMode,
    VerificationStatus,
    VerifierVerdict,
)

__all__ = ["DEFAULT_ACTIONS", "SqlDeliveryAttemptStore", "SqlRcaMessageSource"]

_COLUMNS: Final = (
    "id, investigation_id, rca_version, channel_type, channel_ref, posting_mode_at_delivery, "
    "attempt_no, status, external_post_id, error, next_attempt_at, delivered_at"
)
_INSERT: Final = text(
    "INSERT INTO roottrail.delivery_attempt (id, investigation_id, rca_version, channel_type, "
    "channel_ref, posting_mode_at_delivery, attempt_no, status, external_post_id, error, "
    "next_attempt_at, delivered_at, created_at) VALUES (:id, :investigation_id, :rca_version, "
    ":channel_type, :channel_ref, :posting_mode_at_delivery, :attempt_no, :status, "
    ":external_post_id, :error, :next_attempt_at, :delivered_at, clock_timestamp())"
)
_SAVE: Final = text(
    "UPDATE roottrail.delivery_attempt SET channel_ref = :channel_ref, "
    "posting_mode_at_delivery = :posting_mode_at_delivery, status = :status, "
    "external_post_id = :external_post_id, error = :error, next_attempt_at = :next_attempt_at, "
    "delivered_at = :delivered_at WHERE id = :id"
)
_ORDER: Final = " ORDER BY created_at DESC, rca_version DESC, attempt_no DESC LIMIT 1"
_LATEST: Final = text(
    f"SELECT {_COLUMNS} FROM roottrail.delivery_attempt "  # noqa: S608 - constant columns
    "WHERE investigation_id = :id" + _ORDER
)
_LAST_DELIVERED: Final = text(
    f"SELECT {_COLUMNS} FROM roottrail.delivery_attempt "  # noqa: S608 - constant columns
    "WHERE investigation_id = :id AND status = 'DELIVERED'" + _ORDER
)
_CLAIM_DUE: Final = text(
    "UPDATE roottrail.delivery_attempt SET next_attempt_at = NULL WHERE id IN ("  # noqa: S608 - constant columns
    "SELECT id FROM roottrail.delivery_attempt WHERE status IN ('PENDING', 'FAILED') "
    "AND next_attempt_at <= :now ORDER BY next_attempt_at, created_at "
    f"LIMIT :limit FOR UPDATE SKIP LOCKED) RETURNING {_COLUMNS}, created_at"
)
_REPORT: Final = text(
    "SELECT r.rendered_json, s.key AS service_key FROM roottrail.rca_report r "
    "JOIN roottrail.investigation i ON i.id = r.investigation_id "
    "JOIN roottrail.service s ON s.id = i.service_id "
    "WHERE r.investigation_id = :id AND r.version = :version"
)
_EVIDENCE: Final = text(
    "SELECT label, source_kind, query ->> 'tool' AS tool, source_link "
    "FROM roottrail.evidence_item WHERE investigation_id = :id AND label = ANY(:labels)"
)

DEFAULT_ACTIONS: Final = (
    InteractiveAction.ACKNOWLEDGE,
    InteractiveAction.GRADE_CORRECT,
    InteractiveAction.GRADE_PARTIAL,
    InteractiveAction.GRADE_WRONG,
    InteractiveAction.USEFUL,
    InteractiveAction.NOT_USEFUL,
)
_MAX_TOP: Final = 3
_MAX_KEY_EVIDENCE: Final = 6


def _params(attempt: DeliveryAttemptRecord) -> dict[str, Any]:
    return {
        "id": attempt.id,
        "investigation_id": attempt.investigation_id,
        "rca_version": attempt.rca_version,
        "channel_type": attempt.channel_type.value,
        "channel_ref": attempt.channel_ref,
        "posting_mode_at_delivery": attempt.posting_mode_at_delivery.value,
        "attempt_no": attempt.attempt_no,
        "status": attempt.status.value,
        "external_post_id": attempt.external_post_id,
        "error": attempt.error,
        "next_attempt_at": attempt.next_attempt_at,
        "delivered_at": attempt.delivered_at,
    }


def _record(row: Mapping[Any, Any]) -> DeliveryAttemptRecord:
    return DeliveryAttemptRecord(
        id=row["id"],
        investigation_id=row["investigation_id"],
        rca_version=int(row["rca_version"]),
        channel_type=DeliveryChannelType(row["channel_type"]),
        channel_ref=row["channel_ref"],
        posting_mode_at_delivery=PostingMode(row["posting_mode_at_delivery"]),
        attempt_no=int(row["attempt_no"]),
        status=DeliveryStatus(row["status"]),
        external_post_id=row["external_post_id"],
        error=row["error"],
        next_attempt_at=row["next_attempt_at"],
        delivered_at=row["delivered_at"],
    )


class SqlDeliveryAttemptStore:
    """Each call is its own transaction (role `roottrail_app`)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def add(self, attempt: DeliveryAttemptRecord) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(_INSERT, _params(attempt))

    async def save(self, attempt: DeliveryAttemptRecord) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(_SAVE, _params(attempt))

    async def latest(self, investigation_id: UUID) -> DeliveryAttemptRecord | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_LATEST, {"id": investigation_id})).mappings().first()
        return _record(row) if row is not None else None

    async def last_delivered(self, investigation_id: UUID) -> DeliveryAttemptRecord | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_LAST_DELIVERED, {"id": investigation_id})).mappings().first()
        return _record(row) if row is not None else None

    async def claim_due(self, now: datetime, limit: int) -> Sequence[DeliveryAttemptRecord]:
        async with self._engine.begin() as conn:
            rows = (await conn.execute(_CLAIM_DUE, {"now": now, "limit": limit})).mappings().all()
        ordered = sorted(rows, key=lambda r: (r["created_at"], r["attempt_no"]))
        return [_record(row) for row in ordered]


def _items(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [cast("Mapping[str, Any]", v) for v in cast("list[Any]", value) if isinstance(v, dict)]


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v) for v in cast("list[Any]", value) if isinstance(v, str) and v.strip()]


def _url(value: object) -> AnyUrl | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return AnyUrl(value)
    except ValidationError:
        return None


def _similar(s: Mapping[str, Any]) -> SimilarIncidentLine:
    """A similar past incident of the stored RCA (FR-015, FR-043, US6-1/2/4)."""
    occurred = str(s.get("occurredAt") or "")[:7] or "-"
    entry = str(s.get("memoryEntryId") or "")
    return SimilarIncidentLine(
        reference=str(s.get("reference") or "").strip() or f"memory {entry[:8] or '-'}",
        provenance="imported" if s.get("provenance") == "IMPORTED" else "graded",
        occurred=occurred,
        matched=tuple(_strings(s.get("matchingFeatures"))[:6]),
        postmortem_url=_url(s.get("postmortemLink")),
        url=_url(s.get("link")),
        contradicted=s.get("disposition") == "CONTRADICTED",
    )


def _supports(hypothesis: Mapping[str, Any]) -> list[str]:
    return [
        str(c["evidenceLabel"])
        for c in _items(hypothesis.get("citations"))
        if c.get("role") == "SUPPORTS" and isinstance(c.get("evidenceLabel"), str)
    ]


class SqlRcaMessageSource:
    """Builds the channel-agnostic `RcaMessage` of a stored RCA version (see module docstring)."""

    def __init__(
        self,
        engine: AsyncEngine,
        investigation_url_template: str,
        *,
        actions: Sequence[InteractiveAction] = DEFAULT_ACTIONS,
    ) -> None:
        """`investigation_url_template`: `str.format` template with `investigation_id`, used
        when the stored report carries no investigation URL."""
        self._engine = engine
        self._url_template = investigation_url_template
        self._actions = tuple(actions)

    async def load(self, investigation_id: UUID, rca_version: int, mode: PostingMode) -> RcaMessage:
        async with self._engine.connect() as conn:
            row = (
                (await conn.execute(_REPORT, {"id": investigation_id, "version": rca_version}))
                .mappings()
                .first()
            )
            if row is None:
                msg = f"RCA version {rca_version} of investigation {investigation_id} not found"
                raise LookupError(msg)
            report = cast("Mapping[str, Any]", row["rendered_json"])
            top = sorted(_items(report.get("hypotheses")), key=lambda h: int(h.get("rank", 99)))
            top = [h for h in top if h.get("verifierVerdict") != "REFUTED"][:_MAX_TOP]
            labels = list(dict.fromkeys(label for h in top for label in _supports(h)))
            by_label: dict[str, Mapping[Any, Any]] = {}
            if labels:
                result = await conn.execute(_EVIDENCE, {"id": investigation_id, "labels": labels})
                for e in result.mappings().all():
                    by_label[str(e["label"])] = e
        return RcaMessage(
            investigation_id=investigation_id,
            service_key=str(row["service_key"]),
            mode=mode,
            alerts=self._alerts(report),
            outcome=Outcome(str(report.get("outcome", Outcome.FAILED.value))),
            top_hypotheses=tuple(self._hypothesis(h) for h in top),
            key_evidence=tuple(
                EvidenceLink(
                    label=label,
                    title=self._evidence_title(by_label[label]),
                    url=_url(by_label[label]["source_link"]),
                )
                for label in labels[:_MAX_KEY_EVIDENCE]
                if label in by_label
            ),
            next_steps=tuple(_strings(report.get("manualNextSteps"))[:8]),
            similar=tuple(_similar(s) for s in _items(report.get("similarIncidents"))[:3]),
            limitations=tuple(
                f"{lim.get('source', '-')}: {lim.get('impact', lim.get('problem', ''))}"
                for lim in _items(report.get("limitations"))
            ),
            verification=VerificationStatus(
                str(report.get("verificationStatus") or VerificationStatus.NOT_APPLICABLE.value)
            ),
            investigation_url=_url(report.get("investigationUrl"))
            or AnyUrl(self._url_template.format(investigation_id=investigation_id)),
            actions=self._actions,
            exhausted_limit=(
                ExhaustedLimit(str(report["exhaustedLimit"]))
                if report.get("exhaustedLimit")
                else None
            ),
        )

    @staticmethod
    def _alerts(report: Mapping[str, Any]) -> tuple[AlertLine, ...]:
        alerts = tuple(
            AlertLine(name=str(a.get("name") or "alert"), severity=str(a.get("severity") or "-"))
            for a in _items(report.get("alerts"))
        )
        return alerts or (AlertLine(name="(no alert)", severity="UNKNOWN"),)

    @staticmethod
    def _hypothesis(h: Mapping[str, Any]) -> HypothesisLine:
        score = float(h.get("confidence") or 0.0)
        return HypothesisLine(
            rank=int(h["rank"]),
            claim=str(h.get("claim") or "(no claim)"),
            confidence_band=ConfidenceBand(str(h.get("confidenceBand", ConfidenceBand.LOW.value))),
            score=min(max(score, 0.0), 1.0),
            verifier_verdict=VerifierVerdict(
                str(h.get("verifierVerdict", VerifierVerdict.NOT_VERIFIED.value))
            ),
            evidence_labels=tuple(_supports(h)),
        )

    @staticmethod
    def _evidence_title(row: Mapping[Any, Any]) -> str:
        tool = row["tool"]
        kind = str(row["source_kind"]).lower()
        return f"{kind} ({tool})" if tool else kind
