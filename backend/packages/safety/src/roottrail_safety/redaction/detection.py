"""Shared detector types: a ``Finding`` is one span of sensitive text and how to replace it."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

__all__ = [
    "TOKEN_PATTERN",
    "Detector",
    "Finding",
    "Replacement",
    "SensitiveKind",
    "neutralise_tokens",
    "protected_spans",
    "regex_findings",
]


class SensitiveKind(StrEnum):
    """Redaction types; keys of ``EvidenceItem.redaction_counts`` (counts only, never values)."""

    SECRET = "SECRET"  # noqa: S105 - a redaction type name, not a credential
    FIELD = "FIELD"
    EMAIL = "EMAIL"
    PHONE = "PHONE"
    CARD = "CARD"
    IBAN = "IBAN"
    IP = "IP"
    NATIONAL_ID = "NATIONAL_ID"


class Replacement(StrEnum):
    """``PSEUDONYMISE`` = keyed-HMAC token per value; ``MASK`` = fixed token naming the rule."""

    PSEUDONYMISE = "PSEUDONYMISE"
    MASK = "MASK"


@dataclass(frozen=True, slots=True)
class Finding:
    start: int
    end: int
    kind: SensitiveKind
    rule_id: str
    replacement: Replacement

    @property
    def length(self) -> int:
        return self.end - self.start


class Detector(Protocol):
    """Finds sensitive spans in a string."""

    def find(self, text: str) -> Iterable[Finding]: ...


TOKEN_PATTERN = re.compile(
    r"<(?:SECRET|FIELD|EMAIL|PHONE|CARD|IBAN|IP|NATIONAL_ID):[a-z0-9_.-]{1,40}>"
)
"""Replacement tokens the pipeline emits; detectors never match inside them (idempotence)."""


_LEFT = "\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK}"
_RIGHT = "\N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK}"


def protected_spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in TOKEN_PATTERN.finditer(text)]


_FILL = "\N{BULLET}"


def neutralise_tokens(text: str) -> str:
    """A same-length copy of ``text`` in which token-shaped literals no longer read as tokens, so
    detectors see straight through them and a token never shields the characters next to it.

    Brackets become guillemets and the body becomes bullets: inert filler that no detector starts
    a match on (no key word such as ``SECRET`` survives), yet that a value pattern can run through.
    Offsets are unchanged."""
    return TOKEN_PATTERN.sub(lambda m: _LEFT + _FILL * (len(m.group()) - 2) + _RIGHT, text)


def regex_findings(
    pattern: re.Pattern[str],
    text: str,
    *,
    kind: SensitiveKind,
    rule_id: str,
    replacement: Replacement,
    group: int | str = 0,
) -> Iterator[Finding]:
    for match in pattern.finditer(text):
        start, end = match.span(group)
        if start < 0 or start == end:
            continue
        yield Finding(start, end, kind, rule_id, replacement)
