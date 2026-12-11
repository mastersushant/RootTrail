"""Deterministic error-signature clustering of log lines (research R1 GATHER).

A signature is the message with variable parts (numbers, hex ids, UUIDs, quoted values, IPs and
redaction tokens) replaced by placeholders, so thousands of lines collapse into a few clusters the
model can read within a bounded summary.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from roottrail_connectors.spi import LogLine

__all__ = ["LogSignature", "cluster_log_lines", "signature_of"]

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"<[A-Z_]+:[^<>\s]{1,80}>"), "<TOKEN>"),
    (
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
        "<UUID>",
    ),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<IP>"),
    (re.compile(r"\b(?:0x)?[0-9a-fA-F]{12,}\b"), "<HEX>"),
    (re.compile(r'"[^"]{0,200}"'), '"<STR>"'),
    (re.compile(r"'[^']{0,200}'"), "'<STR>'"),
    (re.compile(r"\b\d+(?:\.\d+)?(?:ms|s|m|h|%|b|kb|mb|gb)?\b", re.IGNORECASE), "<N>"),
    (re.compile(r"\s+"), " "),
)
_MAX_SIGNATURE = 200


def signature_of(message: str) -> str:
    text = message.strip()
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text[:_MAX_SIGNATURE]


@dataclass(frozen=True, slots=True)
class LogSignature:
    signature: str
    count: int
    first_seen: datetime
    last_seen: datetime
    example: str


def cluster_log_lines(lines: Iterable[LogLine], *, limit: int = 10) -> list[LogSignature]:
    """The ``limit`` most frequent signatures, ties broken by first occurrence."""
    clusters: dict[str, list[LogLine]] = {}
    for line in lines:
        clusters.setdefault(signature_of(line.message), []).append(line)
    ordered = sorted(clusters.items(), key=lambda item: -len(item[1]))
    out: list[LogSignature] = []
    for signature, members in ordered[:limit]:
        stamps = [m.timestamp for m in members]
        out.append(
            LogSignature(
                signature=signature,
                count=len(members),
                first_seen=min(stamps),
                last_seen=max(stamps),
                example=members[0].message[:300],
            )
        )
    return out
