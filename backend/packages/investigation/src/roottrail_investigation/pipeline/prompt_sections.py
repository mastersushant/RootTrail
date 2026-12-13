"""User-message sections shared by the model phases.

Trusted framing (service key, windows, the configured data-source allow-list, budget figures)
comes from configuration and code; everything that originates outside RootTrail (alerts,
annotations, evidence, memory leads, executed-query text, model text handed to a later role) is
wrapped in the nonce-delimited data channel by ``PromptEnvelope``.
"""

import json
from collections.abc import Iterable

from roottrail_domain.model import TracePhase
from roottrail_investigation.pipeline.records import EvidenceRecord
from roottrail_investigation.pipeline.run_context import Lead, RunContext

__all__ = ["evidence_blocks", "framing", "lead_blocks"]


def _iso(run: RunContext, which: str) -> str:
    window = run.windows.telemetry if which == "telemetry" else run.windows.changes
    return f"{window.start.isoformat()} .. {window.end.isoformat()}"


def framing(run: RunContext, phase: TracePhase) -> str:
    """Trusted context: service, now, windows, data sources in scope, what is left."""
    scope = run.sources.scope
    lines = [
        f"Service: {run.service.key}",
        f"Now: {run.windows.now.isoformat()}",
        f"Alert group started: {run.windows.alert_start.isoformat()}",
        f"Telemetry window (metrics, logs, Kubernetes events): {_iso(run, 'telemetry')}",
        f"Changes window (rollouts, commits): {_iso(run, 'changes')}",
        "Data sources:",
    ]
    for m in scope.metrics:
        matchers = ", ".join(f'{x.label}{x.op.value}"{x.value}"' for x in m.required_matchers)
        lines.append(f"- metrics dataSource={m.data_source} required matchers: {{{matchers}}}")
    lines.extend(
        f"- logs dataSource={lg.data_source} indexPatterns: {', '.join(lg.index_patterns)}"
        for lg in scope.logs
    )
    lines.extend(
        f"- kubernetes cluster={k.cluster} namespaces: {', '.join(k.namespaces)}"
        for k in scope.kubernetes
    )
    for g in scope.git:
        paths = f" paths: {', '.join(g.paths)}" if g.paths else ""
        lines.append(f"- git repo={g.repo} branches: {', '.join(g.branches)}{paths}")
    lines.append(f"Tool calls left for this phase: {run.ledger.tool_calls_available(phase)}")
    return "\n".join(lines)


def _evidence_text(item: EvidenceRecord) -> str:
    query = dict(item.query)
    args = query.get("args")
    head = f"tool={query.get('tool')}"
    if args is not None:
        head += f" args={json.dumps(args, sort_keys=True)[:600]}"
    if item.time_from and item.time_to:
        head += f" range={item.time_from.isoformat()}..{item.time_to.isoformat()}"
    return f"{head}\n{item.result_summary}"


def evidence_blocks(run: RunContext, items: Iterable[EvidenceRecord] | None = None) -> str:
    chosen = list(run.evidence) if items is None else list(items)
    if not chosen:
        return "Evidence: none gathered yet."
    blocks = [
        run.envelope.evidence(
            item.label, item.source_kind.value.lower(), item.status.value, _evidence_text(item)
        )
        for item in chosen
    ]
    return "Evidence:\n" + "\n".join(blocks)


def _lead_text(lead: Lead, *, with_postmortem: bool) -> str:
    text = (
        f"similarity={lead.similarity:.2f} category="
        f"{lead.category.value if lead.category else '-'}\n{lead.text}"
    )
    if with_postmortem and lead.postmortem_text:
        # The postmortem (FR-043) informs the lead only as data inside its block (R2, FR-008).
        text += f"\nPostmortem (excerpt):\n{lead.postmortem_text}"
    return text


def lead_blocks(run: RunContext, *, with_postmortem: bool = False) -> str:
    """Memory leads as data blocks; ``with_postmortem`` adds each lead's postmortem excerpt
    (HYPOTHESIZE only)."""
    if not run.leads:
        return ""
    blocks = [
        run.envelope.lead(lead.lead_id, _lead_text(lead, with_postmortem=with_postmortem))
        for lead in run.leads
    ]
    return "Similar past incidents (leads, not evidence):\n" + "\n".join(blocks)
