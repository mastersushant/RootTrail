"""Pipeline test harness: the real safety path with fakes only at the edges.

* Model: the real ``GuardedModelGateway`` (budget, kill switch, redaction assertion, trace) over the
  real ``ModelGateway`` routing, with a scripted ``ChatClient`` per role instead of vLLM. A script
  entry is a callable ``(prompt) -> BaseModel | Exception``; it may advance the clock to simulate
  latency. No real model is ever called.
* Evidence: ``FixtureConnector`` recordings behind the real decorators
  ``PolicyEnforcingConnector → TracingConnector → RedactingConnector`` built per investigation with
  its ``BudgetLedger``.
* Persistence: in-memory implementations of the domain ports and of ``PipelineStore``.
"""

import inspect
import uuid
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import AnyUrl, BaseModel

from roottrail_connectors.spi import (
    Capability,
    Commit,
    ConnectionRef,
    ConnectorQuery,
    ConnectorResult,
    GitRecentChangesQuery,
    GitScope,
    K8sEvent,
    K8sEventsQuery,
    K8sRolloutHistoryQuery,
    KubernetesScope,
    LabelMatcher,
    LogLine,
    LogsScope,
    LogsSearch,
    MatchOp,
    MetricsRangeQuery,
    MetricsScope,
    ResultStatus,
    Rollout,
    SamplePoint,
    Series,
    ServiceScope,
    TimeRange,
)
from roottrail_connectors.testing.fixture_connector import (
    FixtureConnector,
    FixtureError,
    FixtureErrorKind,
    FixtureRecording,
)
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    AlertSourceType,
    AlertStatus,
    AlertSummary,
    BudgetLimits,
    DataSourceKind,
    IntakeDisposition,
    InvestigationEnded,
    InvestigationStatus,
    InvestigationSummary,
    ServiceSnapshot,
    Severity,
    SimilarIncidentLead,
    SimilarIncidentQuery,
    TraceStepType,
    Usage,
)
from roottrail_investigation.pipeline.cancellation import CancelToken
from roottrail_investigation.pipeline.investigation_pipeline import (
    InvestigationPipeline,
    PipelineResult,
)
from roottrail_investigation.pipeline.ports import EvidenceSources, SourceBinding
from roottrail_investigation.pipeline.records import (
    EvidenceRecord,
    InvestigationEnd,
    InvestigationStart,
    RcaRecord,
)
from roottrail_investigation.pipeline.schemas import (
    HypothesisOut,
    HypothesisSet,
    Prediction,
    QueryIntent,
    QueryPlan,
    ReportSummary,
    SummarySentence,
    VerifierFinding,
)
from roottrail_investigation.pipeline.settings import PipelineSettings
from roottrail_llm.gateway import GuardedModelGateway, ModelGateway
from roottrail_llm.messages import ModelReply, Prompt, TokenUsage
from roottrail_llm.profiles import ModelProfilesSettings, TaskRole
from roottrail_safety.budget import BudgetLedger, BudgetSettings
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState
from roottrail_safety.policy import PolicyEnforcingConnector, ScopeValidator
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor, RedactingConnector
from roottrail_safety.trace import (
    InMemoryTraceWriter,
    TraceRedactionFailureSink,
    TraceStep,
    TracingConnector,
)

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
ALERT_START = NOW - timedelta(minutes=10)
SERVICE_ID = uuid.UUID("0193a000-0000-7000-8000-000000000001")
NONCE = "n0nce7a1b2c3d4e5"

METRICS = "prom-main"
LOGS = "logs-main"
K8S = "k8s-main"
GIT = "git-main"
CLUSTER = "prod-1"
NAMESPACE = "payments"
REPO = "https://git.example.com/acme/payments.git"
INDEX = "payments-logs-*"
LINK = "https://grafana.example.com/explore?q=1"

MODEL_SETTINGS: dict[str, Any] = {
    "profiles": {
        "large": {
            "base-url": "http://10.0.0.5:8000/v1",
            "model": "open-large",
            "max-tokens": 2048,
            "cost-units-per-1k-tokens": 1.0,
        },
        "embedder": {"base-url": "http://10.0.0.7:8000/v1", "model": "e", "dimensions": 4},
    },
    "routes": {
        "planner": "large",
        "analyst": "large",
        "verifier": "large",
        "summarizer": "large",
        "embedding": "embedder",
    },
}

SCOPE = ServiceScope(
    service_key="payments",
    metrics=(
        MetricsScope(
            data_source=METRICS,
            required_matchers=(LabelMatcher(label="namespace", op=MatchOp.EQ, value=NAMESPACE),),
        ),
    ),
    logs=(LogsScope(data_source=LOGS, index_patterns=(INDEX,)),),
    kubernetes=(KubernetesScope(data_source=K8S, cluster=CLUSTER, namespaces=(NAMESPACE,)),),
    git=(GitScope(data_source=GIT, repo=REPO, branches=("main",)),),
    lookback_telemetry=timedelta(minutes=60),
    lookback_changes=timedelta(hours=24),
)


def iso(at: datetime) -> str:
    return at.isoformat()


# -- canned intents and recordings ------------------------------------------------------------

T_START = NOW - timedelta(minutes=40)
C_START = NOW - timedelta(hours=12)


def metrics_intent(
    promql: str = f'rate(http_requests_total{{namespace="{NAMESPACE}",code="500"}}[5m])',
) -> QueryIntent:
    return QueryIntent(
        tool="metrics.range_query",
        args={"dataSource": METRICS, "promql": promql, "start": iso(T_START), "end": iso(NOW)},
        reason="error rate",
    )


def logs_intent(query: str = "level:error") -> QueryIntent:
    return QueryIntent(
        tool="logs.search",
        args={
            "dataSource": LOGS,
            "indexPattern": INDEX,
            "query": query,
            "start": iso(T_START),
            "end": iso(NOW),
        },
        reason="error logs",
    )


def rollout_intent() -> QueryIntent:
    return QueryIntent(
        tool="k8s.rollout_history",
        args={
            "cluster": CLUSTER,
            "namespace": NAMESPACE,
            "deployment": "payments-api",
            "since": iso(C_START),
        },
        reason="recent deploys",
    )


def events_intent() -> QueryIntent:
    return QueryIntent(
        tool="k8s.events",
        args={"cluster": CLUSTER, "namespace": NAMESPACE, "start": iso(T_START), "end": iso(NOW)},
        reason="events",
    )


def git_intent() -> QueryIntent:
    return QueryIntent(
        tool="git.recent_changes",
        args={"repo": REPO, "branch": "main", "since": iso(C_START), "until": iso(NOW)},
        reason="commits",
    )


def _result(query: ConnectorQuery, records: Sequence[Any]) -> ConnectorResult:
    return ConnectorResult(
        status=ResultStatus.OK if records else ResultStatus.EMPTY,
        executed_query=f"recorded:{query.capability.value}",
        range=query.range,
        records=tuple(records),
        next_page_token=None,
        source_link=AnyUrl(LINK),
        metadata={},
    )


def default_texts() -> dict[str, str]:
    return {
        "log": "payment failed: NullPointerException in CheckoutHandler after config reload",
        "event": "Back-off restarting failed container payments-api",
        "commit": "feat: switch payment client to v2 timeout settings",
        "rollout": "deploy 2026.12.10-1 (image payments-api:1.42.0)",
    }


def recordings(
    texts: dict[str, str] | None = None, *, logs_down: bool = False
) -> dict[str, list[FixtureRecording]]:
    texts = texts or default_texts()
    window = TimeRange(start=T_START, end=NOW)
    changes = TimeRange(start=C_START, end=NOW)
    m = MetricsRangeQuery(
        data_source=METRICS,
        promql=metrics_intent().args["promql"],  # type: ignore[arg-type]
        range=window,
    )
    lq = LogsSearch(data_source=LOGS, index_pattern=INDEX, query="level:error", range=window)
    eq = K8sEventsQuery(cluster=CLUSTER, namespace=NAMESPACE, range=window)
    rq = K8sRolloutHistoryQuery(
        cluster=CLUSTER, namespace=NAMESPACE, deployment="payments-api", range=changes
    )
    gq = GitRecentChangesQuery(repo=REPO, branch="main", range=changes)
    series = Series(
        labels={"namespace": NAMESPACE, "code": "500"},
        points=tuple(
            SamplePoint(timestamp=T_START + timedelta(minutes=i * 5), value=0.0 if i < 5 else 12.5)
            for i in range(8)
        ),
    )
    logs_rec = (
        FixtureRecording(query=lq, error=FixtureError(kind=FixtureErrorKind.SOURCE_UNAVAILABLE))
        if logs_down
        else FixtureRecording(
            query=lq,
            result=_result(
                lq,
                [
                    LogLine(
                        timestamp=NOW - timedelta(minutes=9 - i),
                        message=texts["log"],
                        index="payments-logs-1",
                    )
                    for i in range(3)
                ],
            ),
        )
    )
    return {
        METRICS: [FixtureRecording(query=m, result=_result(m, [series]))],
        LOGS: [logs_rec],
        K8S: [
            FixtureRecording(
                query=eq,
                result=_result(
                    eq,
                    [
                        K8sEvent(
                            namespace=NAMESPACE,
                            type="Warning",
                            reason="BackOff",
                            message=texts["event"],
                            involved_object="pod/payments-api-7d9",
                            last_timestamp=NOW - timedelta(minutes=8),
                        )
                    ],
                ),
            ),
            FixtureRecording(
                query=rq,
                result=_result(
                    rq,
                    [
                        Rollout(
                            namespace=NAMESPACE,
                            deployment="payments-api",
                            revision=42,
                            images=("payments-api:1.42.0",),
                            change_cause=texts["rollout"],
                            created_at=NOW - timedelta(minutes=12),
                        )
                    ],
                ),
            ),
        ],
        GIT: [
            FixtureRecording(
                query=gq,
                result=_result(
                    gq,
                    [
                        Commit(
                            sha="a1b2c3d4e5f6",
                            author="dev-1",
                            committed_at=NOW - timedelta(hours=1),
                            title=texts["commit"],
                        )
                    ],
                ),
            )
        ],
    }


# -- model script helpers ---------------------------------------------------------------------


def plan(*intents: QueryIntent, done: bool = True) -> QueryPlan:
    return QueryPlan(done=done, intents=list(intents))


def hypothesis(
    claim: str = "Deploy 1.42.0 introduced a NullPointerException in CheckoutHandler",
    *,
    citations: Sequence[str] = ("E2", "E3"),
    confidence: float = 0.8,
    category: str = "DEPLOY",
    lead: str | None = None,
) -> HypothesisOut:
    return HypothesisOut.model_validate(
        {
            "claim": claim,
            "mechanism": "the new release fails on every checkout request",
            "category": category,
            "citations": list(citations),
            "fromMemoryEntry": lead,
            "confidence": confidence,
            "nextSteps": ["roll back payments-api to 1.41.0"],
        }
    )


def hypotheses(*items: HypothesisOut) -> HypothesisSet:
    return HypothesisSet(hypotheses=list(items))


def finding(
    verdict: str = "SUPPORTED",
    *,
    rank: int = 1,
    evidence: Sequence[str] = ("E2",),
    falsification: QueryPlan | None = None,
    contradicting: Sequence[str] = (),
) -> VerifierFinding:
    return VerifierFinding(
        hypothesis_rank=rank,
        predictions=[
            Prediction(
                prediction="errors start after the deploy",
                status="CONFIRMED",
                evidence=list(evidence),
            ),
            Prediction(prediction="only new pods fail", status="UNTESTED", evidence=[]),
        ],
        falsification_queries=falsification,
        verdict=verdict,  # type: ignore[arg-type]
        contradicting_evidence=list(contradicting),
        notes="checked against the error rate",
    )


def summary() -> ReportSummary:
    return ReportSummary(
        sentences=[SummarySentence(text="The deploy most likely caused it.", hypotheses=["H1"])]
    )


Script = Callable[[Prompt], Any]
"""Returns a reply model or an exception to raise, or an awaitable of either."""


def returns(value: BaseModel) -> Script:
    return lambda _prompt: value


# -- fakes ------------------------------------------------------------------------------------


class ScriptedModel:
    """Scripted replies per role; records every prompt it receives."""

    def __init__(self, clock: FixedClock) -> None:
        self.clock = clock
        self.scripts: dict[TaskRole, deque[Script]] = defaultdict(deque)
        self.defaults: dict[TaskRole, Script] = {}
        self.prompts: list[tuple[TaskRole, Prompt]] = []
        self.latency = timedelta(seconds=2)

    def script(self, role: TaskRole, *entries: Script | BaseModel) -> None:
        for entry in entries:
            self.scripts[role].append(entry if callable(entry) else returns(entry))

    def default(self, role: TaskRole, entry: Script | BaseModel) -> None:
        self.defaults[role] = entry if callable(entry) else returns(entry)

    def client(self, role: TaskRole) -> "ScriptedClient":
        return ScriptedClient(self, role)

    def roles_called(self) -> list[TaskRole]:
        return [role for role, _ in self.prompts]


@dataclass
class ScriptedClient:
    model: ScriptedModel
    role: TaskRole

    @property
    def profile_name(self) -> str:
        return "large"

    async def complete[T: BaseModel](
        self, prompt: Prompt, output_type: type[T], *, max_tokens: int | None, timeout_s: float
    ) -> ModelReply[T]:
        self.model.prompts.append((self.role, prompt))
        queue = self.model.scripts[self.role]
        if queue:
            entry = queue.popleft()
        elif self.role in self.model.defaults:
            entry = self.model.defaults[self.role]
        else:
            raise AssertionError(f"no scripted reply for {self.role}")
        self.model.clock.advance(self.model.latency)
        result = entry(prompt)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, BaseException):
            raise result
        assert isinstance(result, output_type), (type(result), output_type)
        return ModelReply(
            output=result,
            usage=TokenUsage(400, 100),
            profile="large",
            model_name="open-large",
            max_tokens=max_tokens,
            latency_s=self.model.latency.total_seconds(),
        )


class InMemoryInvestigations:
    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, InvestigationSummary] = {}
        self.transitions: list[tuple[InvestigationStatus, InvestigationStatus]] = []

    async def get(self, investigation_id: uuid.UUID) -> InvestigationSummary | None:
        return self.rows.get(investigation_id)

    async def transition(
        self,
        investigation_id: uuid.UUID,
        expected: InvestigationStatus,
        target: InvestigationStatus,
        at: datetime,
    ) -> bool:
        row = self.rows[investigation_id]
        if row.status is not expected:
            return False
        self.rows[investigation_id] = row.model_copy(update={"status": target})
        self.transitions.append((expected, target))
        return True


class InMemoryAlerts:
    def __init__(self) -> None:
        self.alerts: dict[uuid.UUID, list[AlertSummary]] = {}

    async def get(self, alert_id: uuid.UUID) -> AlertSummary | None:
        return next((a for v in self.alerts.values() for a in v if a.id == alert_id), None)

    async def list_for_investigation(self, investigation_id: uuid.UUID) -> Sequence[AlertSummary]:
        return list(self.alerts.get(investigation_id, []))


class InMemoryServices:
    def __init__(self, service: ServiceSnapshot) -> None:
        self.service = service

    async def get(self, service_id: uuid.UUID) -> ServiceSnapshot | None:
        return self.service if service_id == self.service.id else None

    async def get_by_key(self, key: str) -> ServiceSnapshot | None:
        return self.service if key == self.service.key else None

    async def list_services(self) -> Sequence[ServiceSnapshot]:
        return [self.service]


class FakeMemory:
    def __init__(self) -> None:
        self.leads: list[SimilarIncidentLead] = []
        self.queries: list[SimilarIncidentQuery] = []

    async def find(self, query: SimilarIncidentQuery, limit: int) -> Sequence[SimilarIncidentLead]:
        self.queries.append(query)
        return self.leads[:limit]


class RecordingSink:
    def __init__(self) -> None:
        self.ended: list[InvestigationEnded] = []

    async def investigation_ended(self, ended: InvestigationEnded) -> None:
        self.ended.append(ended)


class RecordingPublisher:
    def __init__(self) -> None:
        self.published: list[tuple[uuid.UUID, int]] = []

    async def publish(self, investigation_id: uuid.UUID, rca_version: int) -> None:
        self.published.append((investigation_id, rca_version))

    async def amend(self, investigation_id: uuid.UUID, rca_version: int) -> None:
        raise AssertionError("not used")

    async def reply(self, investigation_id: uuid.UUID, message: str) -> None:
        raise AssertionError("not used")


@dataclass
class InMemoryStore:
    starts: list[InvestigationStart] = field(default_factory=list)
    usage: list[Usage] = field(default_factory=list)
    evidence: list[EvidenceRecord] = field(default_factory=list)
    rcas: list[RcaRecord] = field(default_factory=list)
    ends: list[InvestigationEnd] = field(default_factory=list)

    async def record_start(self, start: InvestigationStart) -> None:
        self.starts.append(start)

    async def checkpoint_usage(self, investigation_id: uuid.UUID, usage: Usage) -> None:
        self.usage.append(usage)

    async def add_evidence(self, item: EvidenceRecord) -> None:
        self.evidence.append(item)

    async def save_rca(self, rca: RcaRecord) -> None:
        self.rcas.append(rca)

    async def latest_rca_version(self, investigation_id: uuid.UUID) -> int:
        return max((r.report.version for r in self.rcas), default=0)

    async def record_end(self, end: InvestigationEnd) -> None:
        self.ends.append(end)


class FixtureEvidenceAccess:
    """Decorated fixture connectors per investigation (policy → tracing → redaction → fixture)."""

    def __init__(self, harness: "Harness") -> None:
        self.h = harness
        self.fixtures: dict[str, FixtureConnector] = {}

    async def open(
        self, service: ServiceSnapshot, investigation_id: uuid.UUID, ledger: BudgetLedger
    ) -> EvidenceSources:
        h = self.h
        h.ledger = ledger
        kinds = {
            METRICS: DataSourceKind.METRICS,
            LOGS: DataSourceKind.LOGS,
            K8S: DataSourceKind.KUBERNETES,
            GIT: DataSourceKind.GIT,
        }
        bindings: dict[str, SourceBinding] = {}
        for name, recs in h.recordings.items():
            fixture = FixtureConnector(
                recs,
                connector_type="fixture",
                match_ignoring_range=True,
                clock=h.clock.now,
                source_link=LINK,
            )
            self.fixtures[name] = fixture
            decorated = PolicyEnforcingConnector(
                TracingConnector(
                    RedactingConnector(fixture, h.redactor, TraceRedactionFailureSink(h.trace)),
                    h.trace,
                ),
                service_id=service.id,
                scope_validator=ScopeValidator(h.clock),
                budget=ledger,
                kill_switch=h.guard,
                writer=h.trace,
            )
            bindings[name] = SourceBinding(
                ref=ConnectionRef(name=name, connector_type="fixture"),
                connector=decorated,
                kind=kinds[name],
                data_source_id=uuid.uuid5(SERVICE_ID, name),
            )
        return EvidenceSources(scope=h.scope, bindings=bindings)

    def executed(self) -> list[ConnectorQuery]:
        return [q for f in self.fixtures.values() for q in f.executed]


class Harness:
    def __init__(self) -> None:
        self.clock = FixedClock(NOW)
        self.state = KillSwitchState(self.clock)
        self.state.apply_snapshot({})
        self.guard = KillSwitchGuard(self.state)
        self.redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
        self.trace = InMemoryTraceWriter(self.redactor, now=self.clock.now)
        self.model = ScriptedModel(self.clock)
        self.sleeps: list[float] = []
        self.ledger: BudgetLedger | None = None
        settings = ModelProfilesSettings.model_validate(MODEL_SETTINGS)
        inner = ModelGateway(
            settings,
            {(role, "large"): self.model.client(role) for role in TaskRole if role.is_chat},
        )
        self.gateway = GuardedModelGateway(
            inner,
            kill_switch=self.guard,
            trace_writer=self.trace,
            scanner=self.redactor,
            sleep=self._sleep,
        )
        self.investigation_id = uuid.UUID("0193a000-0000-7000-8000-0000000000aa")
        self.service = ServiceSnapshot(
            id=SERVICE_ID,
            key="payments",
            display_name="Payments",
            shadow_channel_ref="chan-shadow",
            budget=BudgetLimits(
                wall_clock_s=480, max_tokens=60_000, max_tool_calls=12, max_rounds=3
            ),
            confidence_threshold=Decimal("0.50"),
            enabled=True,
        )
        self.scope = SCOPE
        self.recordings = recordings()
        self.investigations = InMemoryInvestigations()
        self.investigations.rows[self.investigation_id] = InvestigationSummary(
            id=self.investigation_id,
            service_id=SERVICE_ID,
            status=InvestigationStatus.RUNNING,
            severity_rank=2,
            group_opened_at=ALERT_START,
            first_alert_at=ALERT_START,
        )
        self.alerts = InMemoryAlerts()
        self.alerts.alerts[self.investigation_id] = [self.alert()]
        self.memory = FakeMemory()
        self.sink = RecordingSink()
        self.publisher = RecordingPublisher()
        self.store = InMemoryStore()
        self.access = FixtureEvidenceAccess(self)
        self.settings = PipelineSettings(routes_fingerprint=settings.routing_fingerprint())

    def alert(
        self, annotations: dict[str, str] | None = None, status: AlertStatus = AlertStatus.FIRING
    ) -> AlertSummary:
        return AlertSummary(
            id=uuid.uuid4(),
            alert_key="a" * 64,
            investigation_id=self.investigation_id,
            service_id=SERVICE_ID,
            source_type=AlertSourceType.ALERTMANAGER,
            source_instance="am-main",
            name="PaymentsHighErrorRate",
            severity=Severity.CRITICAL,
            status=status,
            labels={"namespace": NAMESPACE, "service": "payments"},
            annotations=annotations or {"summary": "5xx rate above 5% for payments-api"},
            starts_at=ALERT_START,
            first_received_at=ALERT_START,
            last_seen_at=ALERT_START,
            intake_disposition=IntakeDisposition.INVESTIGATED,
        )

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.clock.advance(timedelta(seconds=seconds))

    def pipeline(self, **overrides: Any) -> InvestigationPipeline:
        settings = overrides.pop("settings", self.settings)
        return InvestigationPipeline(
            gateway=self.gateway,
            investigations=self.investigations,
            alerts=self.alerts,
            services=InMemoryServices(self.service),
            memory=self.memory,
            outcome_sink=self.sink,
            publisher=self.publisher,
            store=self.store,
            evidence_access=self.access,
            writer=self.trace,
            redactor=self.redactor,
            clock=self.clock,
            budget_settings=BudgetSettings(),
            settings=settings,
            sleep=self._sleep,
            investigation_url="https://roottrail.example.com/investigations/{investigation_id}",
            nonce_factory=lambda: NONCE,
            **overrides,
        )

    async def run(self, cancel: CancelToken | None = None, **overrides: Any) -> PipelineResult:
        return await self.pipeline(**overrides).run(self.investigation_id, cancel)

    # -- introspection -----------------------------------------------------------------------

    def steps(self) -> list[TraceStep]:
        return self.trace.steps(self.investigation_id)

    def steps_of(self, step_type: TraceStepType) -> list[TraceStep]:
        return [s for s in self.steps() if s.type is step_type]

    def phases_of_model_calls(self) -> list[str]:
        return [s.phase.value for s in self.steps_of(TraceStepType.PROMPT)]

    @property
    def rca(self) -> RcaRecord:
        return self.store.rcas[-1]

    @property
    def end(self) -> InvestigationEnd:
        return self.store.ends[-1]

    def script_happy_path(self) -> None:
        self.model.script(TaskRole.PLANNER, plan(metrics_intent(), logs_intent(), rollout_intent()))
        self.model.script(TaskRole.ANALYST, hypotheses(hypothesis()))
        self.model.script(TaskRole.VERIFIER, finding("SUPPORTED"))
        self.model.default(TaskRole.SUMMARIZER, summary())


@pytest.fixture
def harness() -> Harness:
    return Harness()


@pytest.fixture
def canned() -> Any:
    """The module's helpers, for tests (importlib mode: test files cannot import conftest)."""

    class _Canned:
        NOW = NOW
        T_START = T_START
        C_START = C_START
        NONCE = NONCE
        SCOPE = SCOPE
        METRICS = METRICS
        LOGS = LOGS
        K8S = K8S
        GIT = GIT
        CLUSTER = CLUSTER
        NAMESPACE = NAMESPACE
        REPO = REPO
        INDEX = INDEX
        Capability = Capability

    for fn in (
        plan,
        hypothesis,
        hypotheses,
        finding,
        summary,
        metrics_intent,
        logs_intent,
        rollout_intent,
        events_intent,
        git_intent,
        recordings,
        default_texts,
        returns,
    ):
        setattr(_Canned, fn.__name__, staticmethod(fn))
    return _Canned
