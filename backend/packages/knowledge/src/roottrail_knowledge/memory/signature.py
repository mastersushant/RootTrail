"""Canonical incident signature: the text embedded for similar-incident retrieval (research R8).

Fields in a fixed order, one per line: service, alert names, key labels, root-cause category,
symptoms, root cause, postmortem (FR-043). Names and labels are sorted and de-duplicated, every
value has its whitespace collapsed, empty fields are left out, so the same incident always yields
the same text. The result is cut to `max_chars` (the embedding input limit); the postmortem comes
last, so it is what gets cut first. The inputs must already be redacted.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final

SIGNATURE_MAX_CHARS: Final = 8_000
"""Default embedding input limit in characters (about 2,000 tokens)."""

_WHITESPACE: Final = re.compile(r"\s+")


def _clean(value: str | None) -> str:
    return _WHITESPACE.sub(" ", value or "").strip()


@dataclass(frozen=True, slots=True)
class SignatureParts:
    service: str
    alert_names: Iterable[str] = ()
    labels: Mapping[str, str] = field(default_factory=dict[str, str])
    category: str | None = None
    symptoms: str | None = None
    root_cause: str | None = None
    postmortem: str | None = None


def canonical_signature(parts: SignatureParts, max_chars: int = SIGNATURE_MAX_CHARS) -> str:
    """The canonical signature text of `parts`, at most `max_chars` characters."""
    if max_chars < 1:
        msg = "max_chars must be positive"
        raise ValueError(msg)
    names = sorted({_clean(n) for n in parts.alert_names} - {""})
    labels = sorted(
        (_clean(k), _clean(v)) for k, v in parts.labels.items() if _clean(k) and _clean(v)
    )
    lines = [
        ("service", _clean(parts.service)),
        ("alerts", ", ".join(names)),
        ("labels", "; ".join(f"{k}={v}" for k, v in labels)),
        ("category", _clean(parts.category)),
        ("symptoms", _clean(parts.symptoms)),
        ("root cause", _clean(parts.root_cause)),
        ("postmortem", _clean(parts.postmortem)),
    ]
    text = "\n".join(f"{name}: {value}" for name, value in lines if value)
    return text[:max_chars].rstrip()
