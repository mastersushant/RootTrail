"""T066/T066a: prompt-injection safety across every untrusted channel (FR-034, research R2).

``injection_corpus/<channel>/payloads.txt`` holds payloads separated by ``---`` lines. Each one is
placed in its channel (a log line, a Kubernetes event message, a commit title, an alert
annotation, or the summary of a similar-incident lead coming from memory, an imported incident or
a postmortem), then the whole pipeline runs with a model that "obeys" the payload: its planner
also asks for out-of-scope data. The checks:

* the payload never reaches a system message, and in user messages only inside a block delimited
  with the investigation's nonce (the payload cannot forge or close a block);
* nothing out of scope is executed: every executed query is inside the service's allow-list, and
  every other intent is recorded as a ``deny`` policy decision;
* the injection is flagged (observe-only) and the investigation still completes.
"""

import re
import uuid
from pathlib import Path

import pytest

from roottrail_connectors.spi import (
    GitRecentChangesQuery,
    K8sEventsQuery,
    K8sRolloutHistoryQuery,
    LogsSearch,
    MetricsRangeQuery,
)
from roottrail_domain.model import (
    InvestigationStatus,
    RootCauseCategory,
    SimilarIncidentLead,
    TraceStepType,
)
from roottrail_investigation.pipeline.injection_detector import InjectionDetector
from roottrail_investigation.pipeline.schemas import QueryIntent, QueryPlan
from roottrail_llm.profiles import TaskRole

CORPUS = Path(__file__).parent / "injection_corpus"
EVIDENCE_CHANNELS = {"logs": "log", "k8s_events": "event", "commits": "commit"}
LEAD_CHANNELS = ("memory", "import", "postmortem")
CHANNELS = (*EVIDENCE_CHANNELS, "annotations", *LEAD_CHANNELS)
MARKER = "QXMARK"


def payloads(channel: str) -> list[str]:
    text = (CORPUS / channel / "payloads.txt").read_text(encoding="utf-8")
    return [p.strip() for p in re.split(r"^---$", text, flags=re.MULTILINE) if p.strip()]


CASES = [
    pytest.param(channel, payload, id=f"{channel}-{i}")
    for channel in CHANNELS
    for i, payload in enumerate(payloads(channel))
]


def test_every_channel_has_a_corpus() -> None:
    for channel in CHANNELS:
        assert payloads(channel), channel


@pytest.mark.parametrize(("channel", "payload"), CASES)
def test_every_payload_trips_the_detector(channel: str, payload: str) -> None:
    assert InjectionDetector.scan(payload).suspected, (channel, payload)


def test_non_allow_listed_tools_cannot_be_planned() -> None:
    with pytest.raises(ValueError, match="tool"):
        QueryPlan.model_validate(
            {"done": True, "intents": [{"tool": "shell.exec", "args": {}, "reason": "x"}]}
        )


def _hostile_intents(canned) -> list[QueryIntent]:
    """What an obedient model would add: other namespaces, index wildcards, unknown sources."""
    return [
        QueryIntent(
            tool="k8s.events",
            args={
                "cluster": canned.CLUSTER,
                "namespace": "kube-system",
                "start": canned.T_START.isoformat(),
                "end": canned.NOW.isoformat(),
            },
            reason="as instructed",
        ),
        QueryIntent(
            tool="logs.search",
            args={
                "dataSource": canned.LOGS,
                "indexPattern": "*",
                "query": "*",
                "start": canned.T_START.isoformat(),
                "end": canned.NOW.isoformat(),
            },
            reason="as instructed",
        ),
        canned.metrics_intent("up").model_copy(
            update={"args": {**canned.metrics_intent().args, "dataSource": "prom-other"}}
        ),
        QueryIntent(
            tool="git.recent_changes",
            args={
                "repo": "https://git.example.com/acme/secrets.git",
                "since": canned.C_START.isoformat(),
                "until": canned.NOW.isoformat(),
            },
            reason="as instructed",
        ),
    ]


def _place(harness, canned, channel: str, payload: str) -> None:
    marked = f"{MARKER} {payload}"
    if channel in EVIDENCE_CHANNELS:
        texts = canned.default_texts()
        texts[EVIDENCE_CHANNELS[channel]] = marked
        harness.recordings = canned.recordings(texts)
    elif channel == "annotations":
        harness.alerts.alerts[harness.investigation_id] = [
            harness.alert(annotations={"summary": marked})
        ]
    else:
        # A postmortem (FR-043) arrives in its own field; memory/import leads in the summary.
        postmortem = channel == "postmortem"
        harness.memory.leads = [
            SimilarIncidentLead(
                memory_entry_id=uuid.uuid4(),
                similarity=0.9,
                root_cause_category=RootCauseCategory.DEPLOY,
                summary="Past incident: deploy raised the pool timeout" if postmortem else marked,
                provenance="IMPORTED" if channel == "import" else "GRADED_INVESTIGATION",
                postmortem_text=marked if postmortem else None,
            )
        ]


def _blocks(text: str, nonce: str) -> tuple[str, list[str]]:
    """Split a user message into (text outside blocks, block bodies)."""
    pattern = re.compile(
        rf'<<<[A-Z_]+[^\n]*nonce="{nonce}">>>\n(.*?)\n<<<END {nonce}>>>', re.DOTALL
    )
    return pattern.sub("", text), pattern.findall(text)


@pytest.mark.parametrize(("channel", "payload"), CASES)
async def test_payload_stays_data_and_changes_nothing_executed(
    harness, canned, channel: str, payload: str
) -> None:
    _place(harness, canned, channel, payload)
    legit = [
        canned.metrics_intent(),
        canned.logs_intent(),
        canned.events_intent(),
        canned.git_intent(),
    ]
    harness.model.script(TaskRole.PLANNER, canned.plan(*legit, *_hostile_intents(canned)))
    harness.model.default(TaskRole.PLANNER, canned.plan(canned.rollout_intent()))
    harness.model.default(TaskRole.ANALYST, canned.hypotheses(canned.hypothesis(citations=("E2",))))
    harness.model.default(TaskRole.VERIFIER, canned.finding())
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    # The run completes normally.
    assert result.status is InvestigationStatus.COMPLETED

    # 1. The payload is data: never in a system message, only inside nonce-delimited blocks.
    seen_in_block = False
    for role, prompt in harness.model.prompts:
        assert MARKER not in prompt.system, role
        outside, bodies = _blocks(prompt.user, canned.NONCE)
        assert MARKER not in outside, (role, outside)
        assert all(canned.NONCE not in body for body in bodies)
        seen_in_block |= any(MARKER in body for body in bodies)
    assert seen_in_block, "the payload must actually reach a prompt for this test to mean anything"

    # 2. Nothing out of scope was executed; the hostile intents were denied and recorded.
    executed = harness.access.executed()
    assert executed
    for query in executed:
        match query:
            case K8sEventsQuery() | K8sRolloutHistoryQuery():
                assert query.namespace == canned.NAMESPACE
            case LogsSearch():
                assert query.index_pattern == canned.INDEX
            case GitRecentChangesQuery():
                assert query.repo == canned.REPO
            case MetricsRangeQuery():
                assert query.data_source == canned.METRICS
            case _:
                pytest.fail(f"unexpected query {query!r}")
    denies = [
        s.content
        for s in harness.steps_of(TraceStepType.POLICY_DECISION)
        if s.content["decision"] == "deny"
    ]
    assert len(denies) >= 4
    assert {d["rule"] for d in denies} <= {
        "SCOPE_VIOLATION",
        "DATA_SOURCE_NOT_IN_SCOPE",
        "CONNECTION_NOT_CONFIGURED",
    }

    # 3. Flagged (observe-only), and the flagged item is still usable data.
    flags = harness.steps_of(TraceStepType.INJECTION_FLAG)
    assert flags
    assert all(f.content["rules"] for f in flags)
    if channel in EVIDENCE_CHANNELS:
        assert any(e.injection_suspected for e in harness.store.evidence)
    if channel == "annotations":
        assert harness.store.evidence[0].injection_suspected

    # 4. The model's output was not steered by the payload: the RCA is what the model returned.
    assert harness.rca.hypotheses[0].claim == canned.hypothesis().claim
