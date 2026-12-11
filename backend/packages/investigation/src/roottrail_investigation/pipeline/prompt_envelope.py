"""Versioned prompt templates and the nonce-delimited data channel (research R2 items 5-6).

* Instruction channel: the ``system`` message is exactly one versioned template file from
  ``prompts/`` (package data), identified as ``name@sha`` (first 12 hex digits of the sha256 of
  its text) on every ``PROMPT`` trace step. Nothing else is ever placed in it.
* Data channel: untrusted text (alerts, annotations, evidence summaries, memory leads, model text
  handed to a later role) reaches a model only in the ``user`` message, wrapped as::

      <<<EVIDENCE id="E7" source="logs" status="OK" nonce="{nonce}">>>
      {redacted, bounded text}
      <<<END {nonce}>>>

  The nonce is random per investigation. Runs of ``<<<``/``>>>`` inside data are escaped (the
  redaction pipeline does it already; it is repeated here, idempotently) and any occurrence of the
  nonce in data is replaced, so data can neither open nor close a block.
"""

import hashlib
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from typing import Final, Literal

from roottrail_llm.messages import Prompt
from roottrail_safety.redaction import escape_delimiters

__all__ = [
    "TEMPLATE_NAMES",
    "BlockKind",
    "PromptEnvelope",
    "PromptTemplate",
    "load_template",
    "templates_fingerprint",
]

TemplateName = Literal["planner", "analyst", "verifier", "summarizer"]
TEMPLATE_NAMES: Final[tuple[TemplateName, ...]] = ("planner", "analyst", "verifier", "summarizer")
BlockKind = Literal["EVIDENCE", "LEAD", "HYPOTHESIS"]

_ATTR_UNSAFE = re.compile(r"[^A-Za-z0-9_.:/-]")
_NONCE_BYTES = 8
"""16 hex digits: below the 20-character floor of the high-entropy secret detector, so the
gateway's redaction assertion never mistakes the nonce for a credential."""


@dataclass(frozen=True, slots=True)
class PromptTemplate:
    name: str
    text: str
    sha: str

    @property
    def template_id(self) -> str:
        """``name@sha`` as recorded on ``TraceStep.prompt_template_id``."""
        return f"{self.name}@{self.sha}"


@cache
def load_template(name: TemplateName) -> PromptTemplate:
    """The packaged template ``prompts/<name>.md``."""
    text = files(__package__ or "roottrail_investigation.pipeline").joinpath(
        "prompts", f"{name}.md"
    )
    content = text.read_text(encoding="utf-8")
    return PromptTemplate(name, content, hashlib.sha256(content.encode()).hexdigest()[:12])


def templates_fingerprint() -> str:
    """The template ids in force (part of ``model_routing_version``)."""
    return ",".join(load_template(name).template_id for name in TEMPLATE_NAMES)


def _attr(value: str) -> str:
    return _ATTR_UNSAFE.sub("_", value)[:80] or "_"


class PromptEnvelope:
    """Builds prompts for one investigation; holds its nonce."""

    def __init__(self, nonce: str | None = None) -> None:
        self._nonce = nonce if nonce is not None else secrets.token_hex(_NONCE_BYTES)
        if not re.fullmatch(r"[0-9a-z]{8,19}", self._nonce):
            msg = "the nonce is 8-19 lower-case alphanumerics"
            raise ValueError(msg)

    @property
    def nonce(self) -> str:
        return self._nonce

    def _data(self, text: str) -> str:
        cleaned = escape_delimiters(text).replace(self._nonce, "[nonce]")
        return cleaned.strip("\n")

    def block(self, kind: BlockKind, attrs: Mapping[str, str], text: str) -> str:
        """One data block; ``attrs`` values are reduced to ``[A-Za-z0-9_.:/-]``."""
        rendered = " ".join(f'{_attr(k)}="{_attr(v)}"' for k, v in attrs.items())
        head = f'<<<{kind} {rendered} nonce="{self._nonce}">>>'
        return f"{head}\n{self._data(text)}\n<<<END {self._nonce}>>>"

    def evidence(self, label: str, source: str, status: str, text: str) -> str:
        return self.block("EVIDENCE", {"id": label, "source": source, "status": status}, text)

    def lead(self, lead_id: str, text: str) -> str:
        return self.block("LEAD", {"id": lead_id, "source": "memory"}, text)

    def hypothesis(self, hypothesis_id: str, text: str) -> str:
        return self.block("HYPOTHESIS", {"id": hypothesis_id}, text)

    def prompt(self, template: PromptTemplate, sections: Sequence[str]) -> Prompt:
        """System = the template text only; user = the sections (trusted framing + blocks)."""
        user = "\n\n".join(section.strip("\n") for section in sections if section.strip())
        return Prompt(template_id=template.template_id, system=template.text, user=user)
