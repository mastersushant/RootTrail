"""The redaction pipeline (research R3, FR-009): structural field rules → secret detectors → PII
detectors → keyed-HMAC pseudonymisation → delimiter escaping, run to a fixpoint and verified.

It fails closed: anything it cannot finish raises ``RedactionError``, and callers then withhold the
content (``RedactingConnector`` writes a placeholder evidence record).
"""

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from roottrail_safety.redaction.delimiter_escaper import escape_delimiters, has_delimiter
from roottrail_safety.redaction.detection import (
    TOKEN_PATTERN,
    Detector,
    Finding,
    Replacement,
    SensitiveKind,
    neutralise_tokens,
    protected_spans,
)
from roottrail_safety.redaction.hmac_pseudonymiser import HmacPseudonymiser
from roottrail_safety.redaction.pii_detectors import (
    CardDetector,
    EmailDetector,
    IbanDetector,
    IpDetector,
    NationalIdDetector,
    PhoneDetector,
)
from roottrail_safety.redaction.redaction_profile import IpMode, RedactionProfile
from roottrail_safety.redaction.secret_detectors import EntropyDetector, SecretDetector
from roottrail_safety.redaction.structural_field_rules import JsonValue, StructuralFieldRules

__all__ = [
    "MAX_INPUT_CHARS",
    "PipelineRedactor",
    "Redacted",
    "RedactionError",
    "Redactor",
]

MAX_INPUT_CHARS = 4_000_000
"""Strings longer than this are not redacted but refused (fail closed)."""

_MAX_PASSES = 4
# When findings overlap, the merged span takes the kind of the highest priority.
_PRIORITY: tuple[SensitiveKind, ...] = (
    SensitiveKind.SECRET,
    SensitiveKind.FIELD,
    SensitiveKind.NATIONAL_ID,
    SensitiveKind.CARD,
    SensitiveKind.IBAN,
    SensitiveKind.EMAIL,
    SensitiveKind.PHONE,
    SensitiveKind.IP,
)


class RedactionError(Exception):
    """The pipeline could not redact an item; its content must be withheld.

    The message never contains the content being redacted.
    """


@dataclass(frozen=True, slots=True)
class Redacted[T]:
    value: T
    counts: Mapping[SensitiveKind, int] = field(default_factory=dict[SensitiveKind, int])

    @property
    def total(self) -> int:
        return sum(self.counts.values())


class Redactor(Protocol):
    """Redacts text and JSON values within a pseudonymisation scope (an investigation id, an import
    run id): the same value yields the same token within one scope."""

    def redact_text(self, text: str, scope: str) -> Redacted[str]: ...

    def redact_json(self, value: JsonValue, scope: str) -> Redacted[JsonValue]: ...

    def find(self, text: str) -> Sequence[Finding]:
        """Findings outside already-emitted tokens; empty after redaction."""
        ...


@dataclass(slots=True)
class _Span:
    start: int
    end: int
    kind: SensitiveKind
    rule_id: str
    replacement: Replacement


def _merge(findings: Iterable[Finding]) -> list[_Span]:
    ordered = sorted(findings, key=lambda f: (f.start, -f.end))
    merged: list[_Span] = []
    for f in ordered:
        if merged and f.start < merged[-1].end:
            last = merged[-1]
            last.end = max(last.end, f.end)
            if _PRIORITY.index(f.kind) < _PRIORITY.index(last.kind):
                last.kind, last.rule_id = f.kind, f.rule_id
            if f.replacement is Replacement.MASK:
                last.replacement = Replacement.MASK
        else:
            merged.append(_Span(f.start, f.end, f.kind, f.rule_id, f.replacement))
    return merged


def _outside_tokens(
    finding: Finding, protected: list[tuple[int, int]], ends: list[int]
) -> Finding | None:
    """``None`` if ``finding`` lies entirely inside token spans; otherwise the finding widened to
    whole tokens wherever it cuts one. ``protected`` is sorted and disjoint; ``ends`` holds its
    end offsets."""
    start, end = finding.start, finding.end
    cursor = start
    reaches_out = False
    for i in range(bisect_right(ends, start), len(protected)):
        s, e = protected[i]
        if s >= finding.end:
            break
        if s > cursor:
            reaches_out = True
        cursor = max(cursor, e)
        start, end = min(start, s), max(end, e)
    if not reaches_out and cursor >= finding.end:
        return None
    if (start, end) == (finding.start, finding.end):
        return finding
    return Finding(start, end, finding.kind, finding.rule_id, finding.replacement)


_LEFT = "\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK}"
_RIGHT = "\N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK}"


def _guard_token_edges(text: str) -> str:
    """Turn ``<`` directly before and ``>`` directly after a token into guillemets, so data next
    to a token can never form a ``<<<``/``>>>`` delimiter run with the token's own brackets."""
    parts: list[str] = []
    cursor = 0
    for match in TOKEN_PATTERN.finditer(text):
        before = text[cursor : match.start()]
        stripped = before.rstrip("<")
        parts.append(stripped + _LEFT * (len(before) - len(stripped)))
        parts.append(match.group())
        cursor = match.end()
        after = text[cursor:]
        kept = after.lstrip(">")
        n = len(after) - len(kept)
        if n:
            parts.append(_RIGHT * n)
            cursor += n
    parts.append(text[cursor:])
    return "".join(parts)


class PipelineRedactor:
    """The default ``Redactor``."""

    def __init__(
        self,
        pseudonymiser: HmacPseudonymiser,
        profile: RedactionProfile | None = None,
    ) -> None:
        self._profile = profile or RedactionProfile()
        self._pseudonymiser = pseudonymiser
        self._structural = StructuralFieldRules(
            self._profile.extra_denied_keys, self._profile.env_allow_list
        )
        detectors: list[Detector] = [
            SecretDetector(),
            EntropyDetector(),
            EmailDetector(),
            CardDetector(),
            IbanDetector(),
            PhoneDetector(),
            IpDetector(),
        ]
        if self._profile.national_id_rules:
            detectors.append(NationalIdDetector(self._profile.national_id_rules))
        self._detectors: tuple[Detector, ...] = tuple(detectors)

    @property
    def profile(self) -> RedactionProfile:
        return self._profile

    def find(self, text: str) -> list[Finding]:
        """Findings that reach outside token-shaped spans.

        Detectors run over a view in which every token-shaped literal is neutralised, so a token
        never shields the characters next to it: a token literal planted in the input (say a
        ``<SECRET:x>`` glued to a password, or an ``<IP:..>`` inside a PEM block) does not hide the
        secret around it. A finding lying entirely inside tokens is dropped (that is what keeps
        redaction idempotent); one that reaches outside them is widened to whole tokens, so the
        replacement swallows the token literal together with the secret.
        """
        protected = protected_spans(text)
        if not protected:
            return [f for detector in self._detectors for f in detector.find(text)]
        view = neutralise_tokens(text)
        ends = [e for _, e in protected]
        found: list[Finding] = []
        for detector in self._detectors:
            for finding in detector.find(view):
                widened = _outside_tokens(finding, protected, ends)
                if widened is not None:
                    found.append(widened)
        return found

    def redact_text(self, text: str, scope: str) -> Redacted[str]:
        counts: dict[SensitiveKind, int] = {}
        return Redacted(self._redact_string(text, scope, counts), counts)

    def redact_json(self, value: JsonValue, scope: str) -> Redacted[JsonValue]:
        counts: dict[SensitiveKind, int] = {}
        structural = self._structural.apply(value, counts)
        return Redacted(self._walk(structural, scope, counts), counts)

    def _walk(self, value: JsonValue, scope: str, counts: dict[SensitiveKind, int]) -> JsonValue:
        if isinstance(value, str):
            return self._redact_string(value, scope, counts)
        if isinstance(value, bool) or value is None or isinstance(value, float):
            return value
        if isinstance(value, int):
            as_text = str(value)
            redacted = self._redact_string(as_text, scope, counts)
            return value if redacted == as_text else redacted
        if isinstance(value, list):
            return [self._walk(item, scope, counts) for item in value]
        out: dict[str, JsonValue] = {}
        for key, item in value.items():
            new_key = self._redact_string(key, scope, counts)
            if new_key in out:
                # Two distinct keys collapsed to one token: keep both values, never drop data
                # silently and never re-expose the original key.
                new_key = f"{new_key}#{len(out)}"
            out[new_key] = self._walk(item, scope, counts)
        return out

    def _redact_string(self, text: str, scope: str, counts: dict[SensitiveKind, int]) -> str:
        if len(text) > MAX_INPUT_CHARS:
            msg = "input exceeds the redaction size limit"
            raise RedactionError(msg)
        # Each pass: detect, replace, then neutralise delimiter runs (also those a token's own
        # brackets could form with adjacent data) and detect again, to a fixpoint.
        current = escape_delimiters(_guard_token_edges(text))
        for _ in range(_MAX_PASSES):
            spans = _merge(self.find(current))
            if not spans:
                break
            replaced = self._replace(current, spans, scope, counts)
            current = escape_delimiters(_guard_token_edges(replaced))
        if self.find(current) or has_delimiter(current):
            msg = "redaction did not converge"
            raise RedactionError(msg)
        return current

    def _replace(
        self, text: str, spans: list[_Span], scope: str, counts: dict[SensitiveKind, int]
    ) -> str:
        parts: list[str] = []
        cursor = 0
        for span in spans:
            parts.append(text[cursor : span.start])
            parts.append(self._token(span, text[span.start : span.end], scope))
            counts[span.kind] = counts.get(span.kind, 0) + 1
            cursor = span.end
        parts.append(text[cursor:])
        return "".join(parts)

    def _token(self, span: _Span, value: str, scope: str) -> str:
        if span.replacement is Replacement.MASK:
            return f"<{span.kind.value}:{span.rule_id}>"
        if span.kind is SensitiveKind.IP and self._profile.ip_mode is IpMode.MASK:
            return "<IP:masked>"
        return self._pseudonymiser.token(span.kind, value, scope)
