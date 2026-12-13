"""Mattermost message layout (contracts/chat-delivery-spi.md "Message layout").

One Markdown ``message`` with every section (FR-021) plus one attachment holding the opener
buttons. All text from the RCA is untrusted (alert names, model output over redacted evidence,
evidence titles), and ``safe_text`` makes it inert: ``@`` mentions and ``<!...>`` broadcasts are
neutralised so a post can never notify a channel; Markdown metacharacters are backslash-escaped so
untrusted text can never form a link, an image, emphasis, a heading or a table; URL-like text is
defanged (``https[:]/[/]attacker[.]example/x``) so Mattermost renders no autolink and fetches no
preview. The only links in a post are the ones RootTrail builds itself (evidence links from the
connectors' link templates, postmortem links, the investigation link). The message is capped below
Mattermost's 16,383-character limit.
"""

import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Final

from roottrail_delivery.mattermost.opener_context import OpenerSigner
from roottrail_delivery.spi import InteractiveAction, RcaMessage
from roottrail_domain.model import (
    ExhaustedLimit,
    Outcome,
    PostingMode,
    VerificationStatus,
    VerifierVerdict,
)

__all__ = [
    "ACTION_LABELS",
    "MAX_MESSAGE_CHARS",
    "SHADOW_TAG",
    "UNVERIFIED_LABEL",
    "defang_urls",
    "render_attachments",
    "render_markdown",
    "safe_markdown",
    "safe_text",
]

MAX_MESSAGE_CHARS: Final = 16_000
_TRUNCATED: Final = "\n… (truncated; see the full investigation)"
_ZWSP: Final = "\u200b"
_MENTION: Final = re.compile(r"@(?=[A-Za-z0-9_.-])")
_MD_META: Final = re.compile(r"([\\\[\]()!*_`<>#|~])")
"""Markdown metacharacters escaped in untrusted text (``~``: strike-through)."""
_SCHEME: Final = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]{0,30}):(?=//)"
    r"|\b(mailto|javascript|vbscript|data|file|tel|callto|sms|ftp|https?):"
)
_DOMAIN_DOT: Final = re.compile(r"(?i)(?<=[a-z0-9-])\.(?=[a-z][a-z0-9-]*[a-z])")
"""A dot followed by a host-like label of 2+ characters (``attacker.example``, ``www.x``)."""
_LIMIT_TEXT: Final[Mapping[ExhaustedLimit, str]] = {
    ExhaustedLimit.WALL_CLOCK: "wall clock",
    ExhaustedLimit.TOKENS: "tokens",
    ExhaustedLimit.TOOL_CALLS: "tool calls",
}
_SKIP_REASON: Final[Mapping[VerificationStatus, str]] = {
    VerificationStatus.UNVERIFIED_DEADLINE: "deadline",
    VerificationStatus.UNVERIFIED_KILL_SWITCH: "kill switch",
}
_VERDICT_TEXT: Final[Mapping[VerifierVerdict, str]] = {
    VerifierVerdict.SUPPORTED: "supported",
    VerifierVerdict.WEAKENED: "weakened",
    VerifierVerdict.REFUTED: "refuted",
    VerifierVerdict.NOT_VERIFIED: "not verified",
}
ACTION_LABELS: Final[Mapping[InteractiveAction, str]] = {
    InteractiveAction.ACKNOWLEDGE: "Acknowledge",
    InteractiveAction.GRADE_CORRECT: "Correct",
    InteractiveAction.GRADE_PARTIAL: "Partially correct",
    InteractiveAction.GRADE_WRONG: "Wrong",
    InteractiveAction.USEFUL: "Useful",
    InteractiveAction.NOT_USEFUL: "Not useful",
}
UNVERIFIED_LABEL: Final = "UNVERIFIED - partial"
SHADOW_TAG: Final = "[SHADOW]"


def safe_text(text: str, *, limit: int = 2_000) -> str:
    """One line of untrusted text, inert in Mattermost Markdown: no mentions or broadcasts, no line
    breaks, no link/image/emphasis/heading/table syntax, no autolinkable URL; bounded."""
    flat = " ".join(text.split())
    flat = _MENTION.sub("@" + _ZWSP, flat)
    flat = defang_urls(flat)
    flat = _MD_META.sub(r"\\\1", flat)
    flat = flat.replace("<!", "<" + _ZWSP + "!")
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1]
    if (len(cut) - len(cut.rstrip("\\"))) % 2:  # no lone escape left in front of the ellipsis
        cut = cut[:-1]
    return cut + "…"


_URL_UNSAFE: Final = re.compile(r"[\x00-\x20\x7f()<>\[\]{}\"'`\\|^]")


def _link_target(url: object) -> str | None:
    """A stored link (import record, postmortem; never fetched) as a Markdown link target:
    ``http``/``https`` only, characters that could end the target percent-encoded."""
    if url is None:
        return None
    text = str(url)
    if not text.lower().startswith(("http://", "https://")) or len(text) > 2_048:
        return None
    return _URL_UNSAFE.sub(lambda m: f"%{ord(m.group()):02X}", text)


def defang_urls(text: str) -> str:
    """URL-like text made unlinkable but readable: ``https://a.example/x`` becomes
    ``https[:]/[/]a[.]example/x``; ``//host`` becomes ``/[/]host``; ``www.x.y`` and bare domains
    lose their dots (``x[.]y``). Escaping alone does not stop Mattermost's autolinker."""
    text = _SCHEME.sub(lambda m: f"{m.group(1) or m.group(2)}[:]", text)
    text = text.replace("//", "/[/]")
    return _DOMAIN_DOT.sub("[.]", text)


def _outcome_line(message: RcaMessage) -> str:
    match message.outcome:
        case Outcome.RCA:
            if message.top_hypotheses:
                top = message.top_hypotheses[0]
                text = f"Likely root cause ({top.confidence_band.value} {top.score:.2f})"
            else:
                text = "Likely root cause"
        case Outcome.INSUFFICIENT_EVIDENCE:
            text = "Insufficient evidence"
        case Outcome.PARTIAL_BUDGET:
            limit = message.exhausted_limit
            text = f"Partial (budget: {_LIMIT_TEXT[limit]})" if limit else "Partial (budget)"
        case Outcome.FAILED:
            text = "Investigation failed"
    reason = _SKIP_REASON.get(message.verification)
    if reason is not None:
        text += (
            f" | :warning: {UNVERIFIED_LABEL} (verification skipped: {reason}) - confidence capped"
        )
    return f"**Outcome:** {text}"


def render_markdown(message: RcaMessage) -> str:
    first = message.alerts[0]
    title = (
        f"#### :mag: RootTrail RCA - {safe_text(message.service_key, limit=100)} - "
        f"{safe_text(first.name, limit=200)} ({safe_text(first.severity, limit=40)})"
    )
    if message.mode is PostingMode.SHADOW:
        title += f"   {SHADOW_TAG}"
    lines = [title, _outcome_line(message)]
    if len(message.alerts) > 1:
        alerts = ", ".join(
            f"{safe_text(a.name, limit=200)} ({safe_text(a.severity, limit=40)})"
            for a in message.alerts
        )
        lines.append(f"**Alerts:** {safe_text(alerts, limit=1_000)}")
    if message.top_hypotheses:
        header = (
            "**Unverified leads:**"
            if message.outcome is Outcome.INSUFFICIENT_EVIDENCE
            else "**Top hypotheses:**"
        )
        lines.append(header)
        for h in message.top_hypotheses:
            cites = " ".join(f"[{safe_text(label, limit=10)}]" for label in h.evidence_labels)
            lines.append(
                f"{h.rank}. {safe_text(h.claim, limit=600)} - {h.confidence_band.value} "
                f"{h.score:.2f} - verifier: {_VERDICT_TEXT[h.verifier_verdict]}  {cites}".rstrip()
            )
    if message.key_evidence:
        links: list[str] = []
        for e in message.key_evidence:
            # The URL is RootTrail's own (a connector link template); only the text is untrusted.
            text = f"{safe_text(e.label, limit=10)} {safe_text(e.title, limit=120)}"
            links.append(f"[{text}]({e.url})" if e.url is not None else text)
        lines.append("**Key evidence:** " + " · ".join(links))
    if message.next_steps:
        lines.append("**Next steps:**")
        lines.extend(f"- {safe_text(step, limit=400)}" for step in message.next_steps)
    if message.similar:
        parts: list[str] = []
        for s in message.similar:
            reference = safe_text(s.reference, limit=60)
            url = _link_target(s.url)
            part = f"[{reference}]({url})" if url else reference
            part += f" ({safe_text(s.provenance, limit=20)}, {safe_text(s.occurred, limit=20)})"
            if s.matched:
                part += " - matched: " + ", ".join(safe_text(m, limit=80) for m in s.matched)
            if s.contradicted:
                part += " - contradicted by current evidence"
            postmortem = _link_target(s.postmortem_url)
            if postmortem:
                part += f" - [postmortem]({postmortem})"
            parts.append(part)
        lines.append("**Similar incidents:** " + "; ".join(parts))
    if message.limitations:
        lines.append(
            "**Limits:** " + "; ".join(safe_text(x, limit=300) for x in message.limitations)
        )
    lines.append(f"[Open full investigation]({message.investigation_url})")
    text = "\n".join(lines)
    if len(text) > MAX_MESSAGE_CHARS:
        link = f"\n[Open full investigation]({message.investigation_url})"
        text = text[: MAX_MESSAGE_CHARS - len(_TRUNCATED) - len(link)] + _TRUNCATED + link
    return text


def render_attachments(
    message: RcaMessage,
    *,
    actions_url: str,
    signer: OpenerSigner,
    exp: int,
) -> list[dict[str, Any]]:
    """One attachment with an opener button per action (opener context only: D6, FR-039)."""
    if not message.actions:
        return []
    return [
        {
            "fallback": "RootTrail RCA actions",
            "actions": [
                _button(message.investigation_id, action, actions_url, signer, exp)
                for action in _unique(message.actions)
            ],
        }
    ]


def _unique(actions: Sequence[InteractiveAction]) -> list[InteractiveAction]:
    return list(dict.fromkeys(actions))


def _button(
    investigation_id: uuid.UUID,
    action: InteractiveAction,
    actions_url: str,
    signer: OpenerSigner,
    exp: int,
) -> dict[str, Any]:
    return {
        # Mattermost action ids must be alphanumeric.
        "id": action.value.replace("_", "").lower(),
        "name": ACTION_LABELS[action],
        "type": "button",
        "integration": {
            "url": actions_url,
            "context": {
                "investigationId": str(investigation_id),
                "action": action.value,
                "exp": exp,
                "sig": signer.sign(investigation_id, action, exp),
            },
        },
    }


def safe_markdown(text: str, *, limit: int = MAX_MESSAGE_CHARS) -> str:
    """Multi-line untrusted Markdown (replies, reminders): mentions neutralised, bounded."""
    out = text.replace("<!", "<" + _ZWSP + "!")
    out = _MENTION.sub("@" + _ZWSP, out)
    return out if len(out) <= limit else out[: limit - len(_TRUNCATED)] + _TRUNCATED
