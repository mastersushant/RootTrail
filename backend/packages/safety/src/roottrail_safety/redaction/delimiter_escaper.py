"""Escapes prompt data-channel delimiters inside untrusted data (research R2, item 6).

Evidence is wrapped as ``<<<EVIDENCE id="E7" nonce="...">>> ... <<<END ...>>>``; any run of three
or more ``<`` or ``>`` inside data is replaced by the same number of single guillemets (U+2039,
U+203A), so data can never open or close a delimiter. The transformation is idempotent.
"""

import re

__all__ = ["escape_delimiters", "has_delimiter"]

_RUN = re.compile(r"<{3,}|>{3,}")
_LEFT = "\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK}"
_RIGHT = "\N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK}"


def escape_delimiters(text: str) -> str:
    return _RUN.sub(lambda m: (_LEFT if m.group()[0] == "<" else _RIGHT) * len(m.group()), text)


def has_delimiter(text: str) -> bool:
    return _RUN.search(text) is not None
