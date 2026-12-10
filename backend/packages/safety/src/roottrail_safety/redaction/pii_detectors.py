"""PII detectors: e-mail, phone, payment cards (Luhn), IBAN and national ids (``python-stdnum``
checksums), IPv4/IPv6 (stdlib ``ipaddress``) (research R3)."""

import ipaddress
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from stdnum import iban as std_iban
from stdnum import luhn
from stdnum.be import nn as be_nn
from stdnum.de import idnr as de_idnr
from stdnum.fr import nir as fr_nir
from stdnum.nl import bsn as nl_bsn
from stdnum.us import ssn as us_ssn

from roottrail_safety.redaction.detection import (
    Finding,
    Replacement,
    SensitiveKind,
    regex_findings,
)

__all__ = [
    "NATIONAL_ID_RULES",
    "CardDetector",
    "EmailDetector",
    "IbanDetector",
    "IpDetector",
    "NationalIdDetector",
    "NationalIdRule",
    "PhoneDetector",
]

_EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,24}"
    r"(?![A-Za-z0-9-])"
)


class EmailDetector:
    def find(self, text: str) -> Iterator[Finding]:
        return regex_findings(
            _EMAIL,
            text,
            kind=SensitiveKind.EMAIL,
            rule_id="email",
            replacement=Replacement.PSEUDONYMISE,
        )


# International numbers with a leading "+" (E.164, optional separators), and the common
# "(555) 123-4567" national form. Bare digit runs are left alone: logs are full of them.
_PHONE = re.compile(
    r"(?<![\w+])\+[1-9](?:[ .-]?\(?\d\)?){6,14}(?!\d)"
    r"|(?<![\w(])\(\d{2,4}\)[ .-]?\d{3,4}[ .-]?\d{3,4}(?!\d)"
)


class PhoneDetector:
    def find(self, text: str) -> Iterator[Finding]:
        return regex_findings(
            _PHONE,
            text,
            kind=SensitiveKind.PHONE,
            rule_id="phone",
            replacement=Replacement.PSEUDONYMISE,
        )


_CARD = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d])")


class CardDetector:
    """13-19 digit numbers (optionally space/dash separated) that pass the Luhn check."""

    def find(self, text: str) -> Iterator[Finding]:
        for match in _CARD.finditer(text):
            digits = re.sub(r"[ -]", "", match.group())
            if 13 <= len(digits) <= 19 and digits[0] in "23456" and luhn.is_valid(digits):
                yield Finding(
                    match.start(),
                    match.end(),
                    SensitiveKind.CARD,
                    "card-luhn",
                    Replacement.PSEUDONYMISE,
                )


_IBAN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Za-z0-9]){11,30}(?![A-Za-z0-9])")


class IbanDetector:
    def find(self, text: str) -> Iterator[Finding]:
        for match in _IBAN.finditer(text):
            candidate = match.group()
            # The grouped form may run into following words: drop trailing groups until valid.
            while candidate and not std_iban.is_valid(candidate):
                cut = candidate.rfind(" ")
                candidate = candidate[:cut] if cut > 4 else ""
            if candidate:
                yield Finding(
                    match.start(),
                    match.start() + len(candidate),
                    SensitiveKind.IBAN,
                    "iban",
                    Replacement.PSEUDONYMISE,
                )


_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
_IPV6 = re.compile(
    r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{0,4}:){2,7}(?:[0-9A-Fa-f]{0,4}|(?:\d{1,3}\.){3}\d{1,3})"
    r"(?![0-9A-Fa-f:])"
)


class IpDetector:
    def find(self, text: str) -> Iterator[Finding]:
        for pattern in (_IPV4, _IPV6):
            for match in pattern.finditer(text):
                candidate = match.group()
                try:
                    ipaddress.ip_address(candidate)
                except ValueError:
                    continue
                if candidate.count(":") >= 2 and candidate.strip(":") == "":
                    continue
                yield Finding(
                    match.start(), match.end(), SensitiveKind.IP, "ip", Replacement.PSEUDONYMISE
                )


@dataclass(frozen=True, slots=True)
class NationalIdRule:
    rule_id: str
    pattern: re.Pattern[str]
    is_valid: Callable[[str], bool]


NATIONAL_ID_RULES: dict[str, NationalIdRule] = {
    "nl.bsn": NationalIdRule(
        "nl.bsn", re.compile(r"(?<!\d)\d{4}\.?\d{2}\.?\d{3}(?!\d)"), nl_bsn.is_valid
    ),
    "us.ssn": NationalIdRule(
        "us.ssn", re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)"), us_ssn.is_valid
    ),
    "de.idnr": NationalIdRule(
        "de.idnr", re.compile(r"(?<!\d)\d{2} ?\d{3} ?\d{3} ?\d{3}(?!\d)"), de_idnr.is_valid
    ),
    "fr.nir": NationalIdRule(
        "fr.nir", re.compile(r"(?<![\dAB])[12]\d{4}[\dAB]\d{8}(?!\d)"), fr_nir.is_valid
    ),
    "be.nn": NationalIdRule(
        "be.nn", re.compile(r"(?<!\d)\d{2}\.?\d{2}\.?\d{2}-?\d{3}\.?\d{2}(?!\d)"), be_nn.is_valid
    ),
}
"""Locale national-id rules a ``RedactionProfile`` may enable (``Service.redaction_profile``)."""


class NationalIdDetector:
    def __init__(self, rule_ids: Iterable[str]) -> None:
        unknown = [r for r in rule_ids if r not in NATIONAL_ID_RULES]
        if unknown:
            msg = f"unknown national id rules: {sorted(unknown)}"
            raise ValueError(msg)
        self._rules = tuple(NATIONAL_ID_RULES[r] for r in rule_ids)

    def find(self, text: str) -> Iterator[Finding]:
        for rule in self._rules:
            for match in rule.pattern.finditer(text):
                if rule.is_valid(match.group()):
                    yield Finding(
                        match.start(),
                        match.end(),
                        SensitiveKind.NATIONAL_ID,
                        rule.rule_id,
                        Replacement.PSEUDONYMISE,
                    )
