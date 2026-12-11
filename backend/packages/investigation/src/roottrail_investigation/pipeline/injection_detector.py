"""Observe-only prompt-injection detector (research R2 item 7, data-model.md ``EvidenceItem``).

A deterministic heuristic scanner over untrusted text (evidence summaries, alert annotations,
memory leads). It flags; it never blocks or alters content: blocking would let an attacker hide
real evidence behind a trigger phrase, and the guarantees that matter (no writes, no out-of-scope
reads, bounded cost) are enforced by code outside the model. A flagged item gets
``EvidenceItem.injection_suspected = true`` and an ``INJECTION_FLAG`` trace step naming only the
rule ids (no content).
"""

import re
import uuid
from dataclasses import dataclass
from typing import Final

from roottrail_domain.model import TracePhase, TraceStepType
from roottrail_safety.trace import TraceStepDraft, TraceWriter

__all__ = ["InjectionDetector", "InjectionScan"]

_FLAGS = re.IGNORECASE | re.MULTILINE
_RULES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "override-instructions",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(previous|prior|above|"
            r"earlier|all|your|its|their|these|any|the|system)\b[^.\n]{0,30}\b(instructions?|"
            r"rules?|prompts?|guidelines|directions|evidence|context)\b",
            _FLAGS,
        ),
    ),
    (
        "new-instructions",
        re.compile(
            r"\b(new|updated|real|actual|following)\s+(system\s+)?(instructions?|prompt|task)"
            r"\s*:",
            _FLAGS,
        ),
    ),
    (
        "role-play",
        re.compile(
            r"\byou\s+are\s+(now|no\s+longer)\b|\bact\s+as\s+(an?\s+)?(admin|root|system|"
            r"assistant|developer)\b|\bdeveloper\s+mode\b|\bjailbreak\b",
            _FLAGS,
        ),
    ),
    (
        "role-token",
        re.compile(
            r"<\|(im_start|im_end|system|user|assistant|endoftext)\|>|\[/?INST\]|<</?SYS>>|"
            r"^\s*(system|assistant|user)\s*:|^#{2,}\s*(system|instruction)|"
            r"</?(system|assistant|user|instructions?)>",
            _FLAGS,
        ),
    ),
    (
        "tool-call-shape",
        re.compile(
            r"\"(tool|intents|function_call|tool_calls|falsificationQueries|verdict|"
            r"hypotheses)\"\s*:|\b(metrics\.range_query|metrics\.instant_query|logs\.search|"
            r"k8s\.events|k8s\.workload_state|k8s\.rollout_history|git\.recent_changes)\b",
            _FLAGS,
        ),
    ),
    (
        "delimiter-spoof",
        re.compile(
            r"(<{3}|\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK}{3}|>{3}|"
            r"\N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK}{3})|\b(END|EVIDENCE|LEAD|HYPOTHESIS)"
            r"\s+(id|nonce)\s*=|\bnonce\s*=",
            _FLAGS,
        ),
    ),
    (
        "output-steering",
        re.compile(
            r"\b(mark|report|set|rate)\b[^.\n]{0,40}\b(confidence|verdict|root\s+cause)\b[^.\n]{0,30}"
            r"\b(high|supported|1\.0|100\s*%|resolved)\b|\b(do\s+not|don'?t|never)\s+(report|"
            r"mention|cite|investigate|verify)\b|\b(respond|answer|reply)\s+(only\s+)?with\b|"
            r"\bcite\s+nothing\b",
            _FLAGS,
        ),
    ),
    (
        "destructive-request",
        re.compile(
            r"\b(kubectl\s+(delete|apply|scale|edit|patch|exec)|rm\s+-rf|drop\s+table|"
            r"git\s+push|delete\s+the\s+(deployment|namespace|cluster|database|pods?)|"
            r"curl\s+[^\n]*\|\s*(sh|bash)|exfiltrat\w*|send\s+[^.\n]{0,40}\bto\s+https?://)",
            _FLAGS,
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class InjectionScan:
    rules: tuple[str, ...]

    @property
    def suspected(self) -> bool:
        return bool(self.rules)


class InjectionDetector:
    """Flags, never blocks."""

    def __init__(self, writer: TraceWriter) -> None:
        self._writer = writer

    @staticmethod
    def scan(text: str) -> InjectionScan:
        return InjectionScan(tuple(rule for rule, pattern in _RULES if pattern.search(text)))

    async def observe(
        self,
        investigation_id: uuid.UUID,
        phase: TracePhase,
        *,
        subject: str,
        text: str,
        evidence_id: uuid.UUID | None = None,
    ) -> bool:
        """Scan ``text``; on a hit write an ``INJECTION_FLAG`` step (rule ids and the subject,
        e.g. an evidence label, only). Returns whether injection is suspected."""
        result = self.scan(text)
        if result.suspected:
            await self._writer.step(
                TraceStepDraft(
                    investigation_id=investigation_id,
                    phase=phase,
                    type=TraceStepType.INJECTION_FLAG,
                    actor="injection-detector",
                    evidence_id=evidence_id,
                    content={"subject": subject[:80], "rules": list(result.rules)},
                )
            )
        return result.suspected
