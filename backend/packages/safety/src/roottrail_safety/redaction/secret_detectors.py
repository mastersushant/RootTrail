"""Secret detectors: an own regex catalogue derived from the gitleaks rule set and the
detect-secrets plugins, plus a Shannon-entropy check for long opaque tokens next to key-like words
(research R3). The catalogue is versioned data: every rule has corpus tests.

Besides the raw text, the rules also run over a *decoded view* (JSON string escapes such as ``\\"``
and ``\\u0077``, and URL percent-encoding, undone up to three levels deep), and the findings are
mapped back to spans of the raw text: ``{\\"password\\":\\"x\\"}``, ``password%3Dx`` and
``pass\\u0077ord`` are found like ``password=x``.

Known limitation: a PEM private key is recognised by its ``-----BEGIN ... PRIVATE KEY-----``
header (the whole block when the footer is present, otherwise the rest of the header's line). A key
body that reaches us split into per-line fragments with no header (one log record per line) has no
anchor; each line is caught only when the entropy detector sees a key-like word next to it.
"""

import math
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from roottrail_safety.redaction.detection import (
    Finding,
    Replacement,
    SensitiveKind,
    neutralise_tokens,
    regex_findings,
)

__all__ = [
    "CATALOGUE_VERSION",
    "SECRET_RULES",
    "EntropyDetector",
    "SecretDetector",
    "SecretRule",
    "decoded_views",
]

CATALOGUE_VERSION = "2026.12.2"

# A value that is already a replacement token is never re-matched.
_NOT_TOKEN = r"(?!<[A-Z_]+:)"  # noqa: S105 - a regex fragment


@dataclass(frozen=True, slots=True)
class SecretRule:
    rule_id: str
    pattern: re.Pattern[str]
    group: int | str = 0


def _rule(rule_id: str, pattern: str, group: int | str = 0, flags: int = 0) -> SecretRule:
    return SecretRule(rule_id, re.compile(pattern, flags), group)


_KEY_WORDS = (
    r"pass(?:word|wd|phrase)?|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|secret[_-]?key|"
    r"private[_-]?key|client[_-]?secret|auth(?:orization)?|credentials?|session[_-]?id|"
    r"cookie|signature|sig|x-api-key|bearer"
)

# Separator between a key word and its value: optional (escaped) closing quote, then = : or =>.
_SEP = r"\\*[\"']?\s*(?:=|:|=>)\s*"
_PROSE_STOP_WORDS = (
    r"is|was|for|has|had|not|and|the|of|to|in|on|reset|resets|changed?|changes|updated?|expired?|"
    r"expires|incorrect|invalid|required|mismatch|policy|must|should|will|can|cannot|field|hash|"
    r"length|manager|strength|rotation|prompt|attempts?|failed|missing|empty|correct|wrong|too"
)

SECRET_RULES: tuple[SecretRule, ...] = (
    # PEM private keys (whole block, also when the newlines were escaped in a JSON string).
    _rule(
        "private-key",
        r"-----BEGIN[ A-Z0-9]{0,40}PRIVATE KEY(?: BLOCK)?-----[\s\S]{0,16384}?"
        r"-----END[ A-Z0-9]{0,40}PRIVATE KEY(?: BLOCK)?-----",
    ),
    _rule(
        "private-key-header", r"-----BEGIN[ A-Z0-9]{0,40}PRIVATE KEY(?: BLOCK)?-----[^\n]{0,4096}"
    ),
    # Cloud and SaaS keys.
    _rule("aws-access-key-id", r"\b(?:A3T[A-Z0-9]|AKIA|ASIA|ABIA|ACCA)[A-Z2-7]{16}\b"),
    _rule(
        "aws-secret-access-key",
        r"(?i)aws.{0,20}?(?:secret|key).{0,20}?[\"'\s:=]+([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+])",
        1,
    ),
    _rule("github-token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,255}\b"),
    _rule("github-fine-grained-pat", r"\bgithub_pat_[A-Za-z0-9_]{22,255}\b"),
    _rule("gitlab-token", r"\bgl(?:pat|dt|ptt|rt|soat|cbt|imt|ft)-[A-Za-z0-9_-]{20,64}\b"),
    _rule("slack-token", r"\b(?:xox[abposre]|xapp)-[A-Za-z0-9-]{10,255}\b"),
    _rule(
        "slack-webhook", r"https://hooks\.slack\.com/(?:services|workflows)/[A-Za-z0-9+/_-]{20,}"
    ),
    _rule("google-api-key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
    _rule("stripe-key", r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,247}\b"),
    _rule("openai-style-key", r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}\b"),
    _rule("npm-token", r"\bnpm_[A-Za-z0-9]{36}\b"),
    _rule("pypi-token", r"\bpypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,}"),
    _rule("sendgrid-key", r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b"),
    _rule("azure-storage-key", r"(?i)AccountKey=([A-Za-z0-9+/=]{40,})", 1),
    _rule("azure-sas-signature", r"(?i)[?&]sig=([A-Za-z0-9%+/=]{20,})", 1),
    # Tokens in protocols and headers.
    _rule("jwt", r"\beyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{0,1024}"),
    # ``Authorization: <scheme> <credential>`` for every scheme (Token, Digest, AWS4-HMAC-...):
    # the scheme and the credential are masked together. Unquoted header lines are masked to the
    # end of the line (Digest parameters carry quotes); a quoted value stops at its closing quote.
    _rule(
        "authorization-header",
        r"(?im)\b(?:proxy-)?authori[sz]ation[ \t]*:[ \t]*"
        + _NOT_TOKEN
        + r"([A-Za-z][^\r\n]{0,4095})",
        1,
    ),
    _rule(
        "authorization-header",
        r"(?i)\b(?:proxy-)?authori[sz]ation\\*[\"']\s*(?:=|:|=>)\s*\\*[\"']"
        + _NOT_TOKEN
        + r"([A-Za-z][\w.-]{0,40}[ \t]+[^\"'\\\r\n]{1,4096})",
        1,
    ),
    _rule("bearer-token", r"(?i)\bbearer\s+" + _NOT_TOKEN + r"([A-Za-z0-9._~+/-]{8,}=*)", 1),
    _rule("basic-auth-header", r"(?i)\bbasic\s+" + _NOT_TOKEN + r"([A-Za-z0-9+/]{8,}={0,2})", 1),
    _rule(
        "url-credentials",
        r"(?i)\b[a-z][a-z0-9+.-]{1,20}://[^\s:/@\"'<>]{0,256}:"
        + _NOT_TOKEN
        + r"([^\s/?#\\\"'<>]{1,256})@",  # greedy: a password may itself contain '@',
        1,
    ),
    _rule(
        "dsn-password",
        r"(?i)(?:^|[\s;\"'])(?:password|pwd)\s*=\s*" + _NOT_TOKEN + r"([^\s;\"']{1,256})",
        1,
    ),
    # Generic key = value / key: value / "key": "value" assignments, also with escaped quotes
    # (``\"key\":\"value\"``); a quoted value is masked whole, spaces included (passphrases).
    _rule(
        "keyword-assignment",
        r"(?i)(?:"
        + _KEY_WORDS
        + r")"
        + _SEP
        + r"(\\*[\"'])"
        + _NOT_TOKEN
        # Lazy: up to the first closing quote matching the opening one.
        + r"((?:(?!\1)[^\r\n]){4,512}?)\1",
        2,
    ),
    _rule(
        "keyword-assignment",
        r"(?i)(?:"
        + _KEY_WORDS
        + r")"
        + _SEP
        + r"\\*[\"']?"
        + _NOT_TOKEN
        + r"([^\s\\\"',;&<>{}\[\]]{4,512})",
        1,
    ),
    # Prose: "password hunter2", "the password is hunter2". The value must not be an ordinary word
    # (it needs a digit or a symbol) and common status words are skipped, to keep false
    # positives down; "password is correcthorse" is a known miss.
    _rule(
        "keyword-assignment",
        r"(?i)\b(?:pass(?:word|wd|phrase)|pwd)(?:\s+(?:is|was|=|:))?\s+"
        + _NOT_TOKEN
        + r"(?!(?:"
        + _PROSE_STOP_WORDS
        + r")\b)"
        + r"(?=[^\s\"',;<>{}\[\]\\]*[0-9!#$%&*+=?@^_~])"
        + r"([^\s\"',;<>{}\[\]\\]{4,512})",
        1,
    ),
)


_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})|\\([\"\\/'bfnrt])|%([0-9a-fA-F]{2})")
_SIMPLE_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_MAX_DECODE_DEPTH = 3


def _decoded_char(match: re.Match[str]) -> str:
    if match.group(1) is not None:
        return chr(int(match.group(1), 16))
    if match.group(2) is not None:
        return _SIMPLE_ESCAPES.get(match.group(2), match.group(2))
    return chr(int(match.group(3), 16))


def _decode_once(text: str) -> tuple[str, Callable[[int], int]] | None:
    """One level of JSON-string and percent decoding, with a map from decoded to raw offsets.

    ``None`` when the text holds no escape sequence. The offset map sends the start of every
    decoded character to the start of its raw source, and ``len(decoded)`` to ``len(text)``, so a
    decoded span ``[s, e)`` maps to the raw span ``[m(s), m(e))``.
    """
    parts: list[str] = []
    # Runs of the decoded text: where each starts (decoded and raw), and the raw length of the
    # escape sequence it decodes, or 0 for a verbatim run.
    anchors: list[int] = []
    raw_starts: list[int] = []
    escape_len: list[int] = []
    cursor = 0
    decoded_len = 0
    for match in _ESCAPE.finditer(text):
        if match.start() > cursor:
            anchors.append(decoded_len)
            raw_starts.append(cursor)
            escape_len.append(0)
            parts.append(text[cursor : match.start()])
            decoded_len += match.start() - cursor
        anchors.append(decoded_len)
        raw_starts.append(match.start())
        escape_len.append(match.end() - match.start())
        parts.append(_decoded_char(match))
        decoded_len += 1
        cursor = match.end()
    if not anchors:
        return None
    if cursor < len(text):
        anchors.append(decoded_len)
        raw_starts.append(cursor)
        escape_len.append(0)
        parts.append(text[cursor:])
        decoded_len += len(text) - cursor
    raw_len = len(text)

    def to_raw(offset: int) -> int:
        if offset >= decoded_len:
            return raw_len
        i = bisect_right(anchors, offset) - 1
        if escape_len[i]:
            return raw_starts[i]
        return raw_starts[i] + (offset - anchors[i])

    return "".join(parts), to_raw


def decoded_views(text: str) -> Iterator[tuple[str, Callable[[int], int]]]:
    """Successively decoded views of ``text`` (at most three levels), each with an offset map
    back to ``text``. Tokens that only appear after decoding are neutralised, so an encoded
    token-shaped literal can never shield the value next to it."""
    maps: list[Callable[[int], int]] = []
    current = text
    for _ in range(_MAX_DECODE_DEPTH):
        if "\\" not in current and "%" not in current:
            return
        step = _decode_once(current)
        if step is None:
            return
        current, to_prev = step
        maps.append(to_prev)
        chain = tuple(reversed(maps))

        def to_raw(offset: int, chain: tuple[Callable[[int], int], ...] = chain) -> int:
            for step_map in chain:
                offset = step_map(offset)
            return offset

        yield neutralise_tokens(current), to_raw


class SecretDetector:
    """Runs the regex catalogue over the text and over its decoded views."""

    def __init__(self, rules: Iterable[SecretRule] = SECRET_RULES) -> None:
        self._rules = tuple(rules)

    def _find_raw(self, text: str) -> Iterator[Finding]:
        for rule in self._rules:
            yield from regex_findings(
                rule.pattern,
                text,
                kind=SensitiveKind.SECRET,
                rule_id=rule.rule_id,
                replacement=Replacement.MASK,
                group=rule.group,
            )

    def find(self, text: str) -> Iterator[Finding]:
        yield from self._find_raw(text)
        for view, to_raw in decoded_views(text):
            for finding in self._find_raw(view):
                start, end = to_raw(finding.start), to_raw(finding.end)
                if start < end:
                    yield Finding(start, end, finding.kind, finding.rule_id, finding.replacement)


def shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = Counter(value)
    total = len(value)
    return -sum((n / total) * math.log2(n / total) for n in counts.values())


_OPAQUE = re.compile(r"(?<![A-Za-z0-9+/_=-])([A-Za-z0-9+/_=-]{20,512})(?![A-Za-z0-9+/_=-])")
_KEY_CONTEXT = re.compile(r"(?i)(?:" + _KEY_WORDS + r"|key|hmac|private)")
_HEX = re.compile(r"^[0-9a-fA-F]+$")


class EntropyDetector:
    """Long, high-entropy opaque strings within ``window`` characters after a key-like word."""

    def __init__(
        self, *, base64_threshold: float = 4.0, hex_threshold: float = 3.0, window: int = 40
    ) -> None:
        self._b64 = base64_threshold
        self._hex = hex_threshold
        self._window = window

    def find(self, text: str) -> Iterator[Finding]:
        for match in _OPAQUE.finditer(text):
            candidate = match.group(1)
            start = match.start(1)
            if not _KEY_CONTEXT.search(text, max(0, start - self._window), start):
                continue
            threshold = self._hex if _HEX.fullmatch(candidate) else self._b64
            if shannon_entropy(candidate) >= threshold:
                yield Finding(
                    start, match.end(1), SensitiveKind.SECRET, "high-entropy", Replacement.MASK
                )
