"""The independent secret/PII rule set of the sampled content audit (T186a, research R26).

The audit checks that redaction worked, so it must not rely only on the detectors that did the
redacting: a gap in the production catalogue (`roottrail_safety.redaction`, R3) would hide itself.
This is a second, separately written catalogue. It shares no regular expression and no code with
the production detectors; it only knows the shape of the replacement tokens (`<KIND:...>`) so that
it does not report what the pipeline already replaced.

Rules report a rule id and a type, never the matched text.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass

__all__ = [
    "INDEPENDENT_CATALOGUE_VERSION",
    "IndependentRule",
    "denied_key",
    "independent_rules",
    "is_token_only",
    "strip_tokens",
]

INDEPENDENT_CATALOGUE_VERSION = "2026.12.1"

# Replacement tokens of the pipeline (`<SECRET:x>`, `<EMAIL:1a2b...>`, `<FIELD:masked>`).
_TOKEN = re.compile(r"<[A-Z][A-Z_]{1,20}:[a-z0-9_.-]{1,40}>")


@dataclass(frozen=True, slots=True)
class IndependentRule:
    rule_id: str
    kind: str
    pattern: re.Pattern[str]
    check: Callable[[str], bool] | None = None
    """An extra validation of the match (checksums), `None` = the match is enough."""

    def hits(self, text: str) -> int:
        """How many times the rule matches (the matches themselves are never kept)."""
        return sum(
            1
            for match in self.pattern.finditer(text)
            if self.check is None or self.check(match.group(0))
        )


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def _luhn_ok(value: str) -> bool:
    digits = _digits(value)
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for index, ch in enumerate(reversed(digits)):
        n = int(ch)
        if index % 2 == 1:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def _iban_ok(value: str) -> bool:
    compact = value.replace(" ", "").upper()
    if not 15 <= len(compact) <= 34:
        return False
    rearranged = compact[4:] + compact[:4]
    numeric = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(numeric) % 97 == 1


def _public_ipv4(value: str) -> bool:
    octets = [int(p) for p in value.split(".")]
    if any(o > 255 for o in octets):
        return False
    # Unspecified, loopback and broadcast addresses identify nobody.
    return octets[0] not in (0, 127) and octets != [255, 255, 255, 255]


_RULES: tuple[IndependentRule, ...] = (
    IndependentRule("ind.pem-private-key", "SECRET", re.compile(r"PRIVATE KEY-{5}")),
    IndependentRule("ind.aws-key-id", "SECRET", re.compile(r"(?<![A-Z0-9])AKIA[0-9A-Z]{16}")),
    IndependentRule(
        "ind.github-token", "SECRET", re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[0-9A-Za-z]{30,}")
    ),
    IndependentRule(
        "ind.slack-token", "SECRET", re.compile(r"xox[a-z]-[0-9A-Za-z][0-9A-Za-z-]{8,}")
    ),
    IndependentRule(
        "ind.jwt",
        "SECRET",
        re.compile(r"eyJ[0-9A-Za-z_-]{8,}\.[0-9A-Za-z_-]{8,}\.[0-9A-Za-z_-]{8,}"),
    ),
    IndependentRule(
        "ind.bearer", "SECRET", re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr][ \t]+[0-9A-Za-z._~+/-]{16,}")
    ),
    IndependentRule(
        "ind.url-userinfo", "SECRET", re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@<>]+:[^/\s@<>]+@")
    ),
    IndependentRule(
        "ind.key-value-secret",
        "SECRET",
        re.compile(
            r"(?i)(?:password|passwd|secret|api_?key|access_?token|refresh_?token|private_?key)"
            r"[\"']?[ \t]*[:=][ \t]*[\"']?[^\s\"'<>,;}{\[\]]{6,}"
        ),
    ),
    IndependentRule(
        "ind.email",
        "EMAIL",
        re.compile(
            r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*\.[A-Za-z]{2,}"
        ),
    ),
    IndependentRule(
        "ind.card-luhn", "CARD", re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)"), _luhn_ok
    ),
    IndependentRule(
        "ind.iban-mod97",
        "IBAN",
        re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}(?![A-Za-z0-9])"),
        _iban_ok,
    ),
    IndependentRule(
        "ind.ipv4",
        "IP",
        re.compile(r"(?<![\d.])\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(?![\d.])"),
        _public_ipv4,
    ),
    IndependentRule(
        "ind.phone-e164", "PHONE", re.compile(r"(?<![\w+])\+\d{1,3}[ -]?\d{6,14}(?!\d)")
    ),
)


def independent_rules() -> tuple[IndependentRule, ...]:
    return _RULES


_DENIED_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:password|passwd|secret|client[_-]?secret|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|auth[_-]?token|private[_-]?key|credentials?)$"
)


def denied_key(key: str) -> bool:
    """A JSON key whose string value must be a replacement token (independent of R3's list)."""
    return _DENIED_KEY.search(key) is not None


def strip_tokens(text: str) -> str:
    """`text` with every replacement token blanked (same length, so nothing joins across)."""
    return _TOKEN.sub(lambda m: " " * len(m.group(0)), text)


def is_token_only(text: str) -> bool:
    return strip_tokens(text).strip() == ""
