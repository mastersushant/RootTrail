"""Deterministic RCA rendering: ``RcaReport.rendered_json`` (UI) and ``rendered_markdown`` (as
posted). FR-021: alerts, outcome, top hypotheses with confidence, key evidence links, next steps,
similar incidents, limitations and a link to the full investigation.

Only structured data is rendered. Model-written text appears only where it is attached to a cited
hypothesis (claim, mechanism, next steps, verifier notes) or to a summary sentence that references
an existing hypothesis; links in model text are removed (only evidence source links, built by
connectors, are shown) and ``@`` mentions are defused (R2 item 4). Similar past incidents show
their stored source and postmortem links (``http``/``https`` only, never fetched; FR-043), are
labelled "imported" or "graded" and say what current evidence made of them (FR-015, US6-2/4).
An RCA whose verification was skipped carries the "UNVERIFIED - partial" label everywhere (FR-037).
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast
from uuid import UUID

from roottrail_domain.model import AlertSummary, ExhaustedLimit, Outcome, VerificationStatus
from roottrail_investigation.pipeline.rank_calibrator import Presentation, RankedHypothesis
from roottrail_investigation.pipeline.records import (
    EvidenceRecord,
    Limitation,
    SimilarIncidentLinkRecord,
)

__all__ = [
    "UNVERIFIED_LABEL",
    "RenderInput",
    "SummaryLine",
    "clean_model_text",
    "feature_strings",
    "render_json",
    "render_markdown",
    "safe_link",
]

UNVERIFIED_LABEL: Final = "UNVERIFIED - partial"
_URL = re.compile(
    r"(?i)\b(?:https?|ftp|file|data|javascript|vbscript|mailto):[^\s)\]>]*"
    r"|\bwww\.[^\s)\]>]+"
    r"|(?<![\w:/])//[^\s)\]>]+"
    r"|\b(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*[a-z](?::\d+)?/[^\s)\]>]*"
)
"""Scheme URLs, ``www.``, protocol-relative ``//host`` and bare ``host.tld/path``."""
_MD_LINK = re.compile(r"!?\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\s*\((?:[^()]|\([^()]*\))*\)")
"""An inline link or image whose text may hold one level of nested brackets (``[x[1]](...)``)."""
_LINK_TARGET = re.compile(r"\]\s*\((?:[^()]|\([^()]*\))*\)")
_LINK_DEFINITION = re.compile(r"(?m)^[ \t]*\[[^\]\n]*\]:[^\n]*$")
_AUTOLINK = re.compile(r"<([^<>\s]*)>")
_MENTION = re.compile(r"@(?=[A-Za-z0-9_.-])")
_PRESENTATION_TEXT: Final[dict[Presentation, str]] = {
    Presentation.ROOT_CAUSE: "Root cause",
    Presentation.ALTERNATIVE: "Alternative",
    Presentation.ALTERNATIVE_NOT_VERIFIED: "Alternative (not verified)",
    Presentation.UNVERIFIED_LEAD: "Unverified lead",
    Presentation.REFUTED: "Refuted by verification",
}
_OUTCOME_TEXT: Final[dict[Outcome, str]] = {
    Outcome.RCA: "Root cause analysis",
    Outcome.INSUFFICIENT_EVIDENCE: "Insufficient evidence",
    Outcome.PARTIAL_BUDGET: "Partial result (budget limit reached)",
    Outcome.FAILED: "Investigation failed",
}


def clean_model_text(text: str, limit: int = 1200) -> str:
    """Strip links and defuse mentions in model-written text.

    Inline links and images keep their text; link targets left over by deeper bracket nesting,
    reference definitions, ``<...>`` autolinks and URL-like text (also protocol-relative and bare
    ``host.tld/path``) are removed. Display layers escape what remains (Mattermost ``safe_text``).
    """
    text = _LINK_DEFINITION.sub("", text)
    previous = None
    while previous != text:
        previous = text
        text = _MD_LINK.sub(r"\1", text)
    text = _LINK_TARGET.sub("]", text)
    text = text.replace("![", "[")
    text = _AUTOLINK.sub(r"\1", text)
    text = _URL.sub("[link removed]", text)
    text = _MENTION.sub("@\N{ZERO WIDTH SPACE}", text)
    return text.strip()[:limit]


@dataclass(frozen=True, slots=True)
class SummaryLine:
    text: str
    hypothesis_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class RenderInput:
    investigation_id: UUID
    service_key: str
    version: int
    outcome: Outcome
    verification_status: VerificationStatus | None
    ranked: Sequence[RankedHypothesis]
    hypothesis_ids: Mapping[int, UUID]
    """Candidate number → stored ``Hypothesis.id``."""
    evidence: Mapping[str, EvidenceRecord]
    alerts: Sequence[AlertSummary]
    limitations: Sequence[Limitation]
    sources_checked: Sequence[str]
    manual_next_steps: Sequence[str]
    similar: Sequence[SimilarIncidentLinkRecord]
    summary: Sequence[SummaryLine]
    exhausted_limit: ExhaustedLimit | None = None
    auto_resolved: bool = False
    halted: bool = False
    investigation_url: str | None = None

    @property
    def unverified(self) -> bool:
        return self.verification_status in (
            VerificationStatus.UNVERIFIED_KILL_SWITCH,
            VerificationStatus.UNVERIFIED_DEADLINE,
        )


def _citations(
    item: RankedHypothesis, evidence: Mapping[str, EvidenceRecord]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for role, labels in (("SUPPORTS", item.citations), ("CONTRADICTS", item.contradicting)):
        for label in labels:
            record = evidence.get(label)
            out.append(
                {
                    "evidenceLabel": label,
                    "role": role,
                    "sourceLink": record.source_link if record else None,
                }
            )
    return out


def render_json(data: RenderInput) -> dict[str, Any]:
    hypotheses = [
        {
            "id": str(data.hypothesis_ids[h.candidate.number]),
            "rank": h.rank,
            "presentation": h.presentation.value,
            "claim": clean_model_text(h.candidate.hypothesis.claim, 400),
            "mechanism": clean_model_text(h.candidate.hypothesis.mechanism),
            "category": h.candidate.hypothesis.category.value,
            "confidence": float(h.score_adjusted),
            "confidenceRaw": float(h.score_raw),
            "confidenceBand": h.band.value,
            "showBand": h.shows_band,
            "verifierVerdict": h.verdict.value,
            "verifierNotes": clean_model_text(h.verifier_notes or ""),
            "citations": _citations(h, data.evidence),
            "nextSteps": [clean_model_text(s, 300) for s in h.candidate.hypothesis.next_steps],
            "fromMemoryEntryId": (
                str(h.candidate.from_memory_entry_id) if h.candidate.from_memory_entry_id else None
            ),
        }
        for h in data.ranked
    ]
    return {
        "version": data.version,
        "service": data.service_key,
        "outcome": data.outcome.value,
        "verificationStatus": data.verification_status.value if data.verification_status else None,
        "label": UNVERIFIED_LABEL if data.unverified else None,
        "excludedFromAccuracy": data.unverified,
        "halted": data.halted,
        "summary": " ".join(line.text for line in data.summary),
        "summarySentences": [
            {"text": line.text, "hypothesisIds": [str(i) for i in line.hypothesis_ids]}
            for line in data.summary
        ],
        "alerts": [
            {
                "id": str(a.id),
                "name": a.name,
                "severity": a.severity.value,
                "status": a.status.value,
                "startsAt": a.starts_at.isoformat(),
            }
            for a in data.alerts
        ],
        "hypotheses": hypotheses,
        "similarIncidents": [_similar_json(s) for s in data.similar],
        "limitations": [lim.model_dump(mode="json") for lim in data.limitations],
        "sourcesChecked": list(data.sources_checked),
        "manualNextSteps": list(data.manual_next_steps),
        "exhaustedLimit": data.exhausted_limit.value if data.exhausted_limit else None,
        "autoResolved": data.auto_resolved,
        "investigationUrl": data.investigation_url,
    }


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|")


def render_markdown(data: RenderInput) -> str:
    lines: list[str] = []
    title = _OUTCOME_TEXT[data.outcome]
    if data.unverified:
        title = f"[{UNVERIFIED_LABEL}] {title}"
    lines.append(f"### RootTrail: {title} for `{data.service_key}`")
    if data.alerts:
        names = ", ".join(dict.fromkeys(a.name for a in data.alerts))
        lines.append(f"**Alerts:** {_md_escape(clean_model_text(names, 400))} ({len(data.alerts)})")
    if data.unverified:
        reason = (
            "the kill switch stopped the investigation"
            if data.verification_status is VerificationStatus.UNVERIFIED_KILL_SWITCH
            else "the time budget ran out"
        )
        lines.append(
            f"> **{UNVERIFIED_LABEL}**: the adversarial verification did not run ({reason});"
            " confidence is capped and this result is excluded from accuracy figures."
        )
    if data.summary:
        lines.append("")
        lines.append(" ".join(line.text for line in data.summary))
    if data.ranked:
        lines.append("")
        lines.append("**Hypotheses**")
        for h in data.ranked:
            label = _PRESENTATION_TEXT[h.presentation]
            confidence = (
                f" - confidence {h.band.value.lower()} ({float(h.score_adjusted):.2f})"
                if h.shows_band and h.presentation is not Presentation.REFUTED
                else ""
            )
            claim = _md_escape(clean_model_text(h.candidate.hypothesis.claim, 400))
            cites = ", ".join(_cite_md(label_, data.evidence) for label_ in h.citations)
            lines.append(f"{h.rank}. **{label}**{confidence}: {claim}")
            lines.append(f"   - Evidence: {cites}")
            if h.verdict.value != "NOT_VERIFIED":
                lines.append(f"   - Verifier: {h.verdict.value.lower()}")
            lines.extend(
                f"   - Next step: {_md_escape(clean_model_text(step, 300))}"
                for step in h.candidate.hypothesis.next_steps[:3]
            )
    if data.manual_next_steps:
        lines.append("")
        lines.append("**Suggested next steps**")
        lines.extend(f"- {_md_escape(step)}" for step in data.manual_next_steps)
    if data.similar:
        lines.append("")
        lines.append("**Similar past incidents**")
        lines.extend(_similar_md(s) for s in data.similar)
    if data.limitations:
        lines.append("")
        lines.append("**Limitations**")
        lines.extend(
            f"- {_md_escape(lim.source)}: {lim.problem.value.lower().replace('_', ' ')}"
            f" - {_md_escape(lim.impact)}"
            for lim in data.limitations
        )
    if data.sources_checked:
        lines.append("")
        lines.append(
            "**Sources checked:** " + "; ".join(_md_escape(s) for s in data.sources_checked)
        )
    if data.exhausted_limit is not None:
        lines.append(f"**Budget limit reached:** {data.exhausted_limit.value}")
    if data.auto_resolved:
        lines.append("_The alert group resolved while the investigation ran._")
    if data.investigation_url:
        lines.append(f"[Full investigation]({data.investigation_url})")
    return "\n".join(lines).strip() + "\n"


def _cite_md(label: str, evidence: Mapping[str, EvidenceRecord]) -> str:
    record = evidence.get(label)
    if record is None or not record.source_link:
        return label
    return f"[{label}]({record.source_link})"


# -- similar past incidents (FR-015, FR-043, US6-1/2/4/6) ------------------------------------

_DISPOSITION_TEXT: Final[dict[str, str]] = {
    "SUPPORTED_BY_EVIDENCE": "supported by current evidence",
    "CONTRADICTED": "contradicted by current evidence",
    "NOT_ASSESSED": "not assessed",
}
_URL_UNSAFE: Final = re.compile(r"[\x00-\x20\x7f()<>\[\]{}\"'`\\|^]")


def safe_link(url: str | None) -> str | None:
    """A stored link (import record, postmortem) fit for a Markdown link target, or ``None``.

    Only ``http``/``https``; characters that could end or break the target are percent-encoded.
    The link is shown, never fetched by RootTrail (FR-043).
    """
    if not url or not url.lower().startswith(("http://", "https://")) or len(url) > 2_048:
        return None
    return _URL_UNSAFE.sub(lambda m: f"%{ord(m.group()):02X}", url)


def feature_strings(features: Mapping[str, Any]) -> list[str]:
    """Matching features as ``name=value`` strings (API ``matchingFeatures``, chat ``matched``)."""
    out: list[str] = []
    names = features.get("alertNames")
    if isinstance(names, list):
        out.extend(f"alertname={n}" for n in cast("list[object]", names) if isinstance(n, str))
    category = features.get("category")
    if isinstance(category, str) and category:
        out.append(f"category={category}")
    labels = features.get("labels")
    if isinstance(labels, dict):
        for key, value in sorted(cast("dict[object, object]", labels).items(), key=str):
            if isinstance(key, str) and isinstance(value, str):
                out.append(f"{key}={value}")
    # the `alertname` key label repeats a shared alert name: list each feature once
    return list(dict.fromkeys(out))


def _similar_json(s: SimilarIncidentLinkRecord) -> dict[str, Any]:
    return {
        "memoryEntryId": str(s.memory_entry_id),
        "provenance": s.provenance,
        "reference": clean_model_text(s.reference, 120),
        "title": clean_model_text(s.title, 300),
        "occurredAt": s.occurred_at.isoformat() if s.occurred_at else None,
        "rootCause": clean_model_text(s.root_cause or "", 800) or None,
        "link": safe_link(s.source_link),
        "similarity": s.similarity,
        "rerankScore": s.rerank_score,
        "matchingFeatures": feature_strings(s.matching_features),
        "disposition": s.disposition.value,
        "postmortemLink": safe_link(s.postmortem_url),
        "hasPostmortemText": s.has_postmortem_text,
    }


def _similar_md(s: SimilarIncidentLinkRecord) -> str:
    reference = _md_escape(clean_model_text(s.reference, 120)) or f"memory {s.memory_entry_id}"
    reference = reference.replace("[", "(").replace("]", ")")
    link = safe_link(s.source_link)
    head = f"[{reference}]({link})" if link else reference
    kind = "imported" if s.provenance == "IMPORTED" else "graded"
    when = f", {s.occurred_at.strftime('%Y-%m')}" if s.occurred_at else ""
    parts = [f"- {head} ({kind}{when})"]
    title = _md_escape(clean_model_text(s.title, 200))
    if title:
        parts[0] += f": {title}"
    parts.append(f"similarity {s.similarity:.2f}")
    matched = feature_strings(s.matching_features)
    if matched:
        parts.append("matched: " + _md_escape(clean_model_text(", ".join(matched), 400)))
    parts.append(_DISPOSITION_TEXT[s.disposition.value])
    postmortem = safe_link(s.postmortem_url)
    if postmortem:
        parts.append(f"[postmortem]({postmortem})")
    return " - ".join(parts)
