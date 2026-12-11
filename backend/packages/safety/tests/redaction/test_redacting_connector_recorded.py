"""``RedactingConnector`` over results recorded from the real connectors (T098 regression).

The first live run withheld every Prometheus, Elasticsearch and Kubernetes result
(``REDACTION_FAILED``/``invalid_after_redaction``): the source link was redacted as one string, so
its IP host (``http://127.0.0.1:9090``) became a pseudonym token and the rebuilt ``AnyUrl`` no
longer validated. The fixtures in ``recorded/`` are those connectors' results against the local
stack (trimmed, local paths scrubbed); they must redact to ``OK`` with every typed field intact,
free text still redacted, and a result the trace can hash.
"""

import json
import types
import typing
import uuid
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from pydantic import AnyUrl, BaseModel

from roottrail_connectors.spi import (
    CONNECTOR_QUERY_ADAPTER,
    Capability,
    Commit,
    ConnectionRef,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
    K8sEvent,
    LogLine,
    ResultRecord,
    ResultStatus,
    Rollout,
    Series,
    ServiceScope,
    WorkloadState,
)
from roottrail_domain.model import EvidenceStatus
from roottrail_safety.redaction import (
    FIELD_TOKEN,
    Finding,
    HmacPseudonymiser,
    JsonValue,
    PipelineRedactor,
    Redacted,
    RedactingConnector,
    redaction_counts,
    redaction_status,
)
from roottrail_safety.redaction.redacting_connector import (
    LINK_RECORD_FIELDS,
    STRUCTURAL_RECORD_FIELDS,
)
from roottrail_safety.trace.hash_chain import canonical_json

RECORDED = Path(__file__).parent / "recorded"
FIXTURES = sorted(RECORDED.glob("*.json"))
RECORD_MODELS: tuple[type[BaseModel], ...] = (
    Series,
    LogLine,
    K8sEvent,
    WorkloadState,
    Rollout,
    Commit,
)


class StaticConnector:
    """Returns one recorded result, whatever the query."""

    def __init__(self, result: ConnectorResult) -> None:
        self._result = result

    @property
    def type(self) -> str:
        return "recorded"

    @property
    def capabilities(self) -> frozenset[Capability]:
        return frozenset(Capability)

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        return self._result

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        raise NotImplementedError


class RecordingSink:
    def __init__(self) -> None:
        self.reasons: list[str] = []

    async def redaction_failed(
        self, investigation_id: uuid.UUID, capability: Capability, reason: str
    ) -> None:
        self.reasons.append(reason)


def _context() -> ExecutionContext:
    return ExecutionContext(
        investigation_id=uuid.UUID("01a262d8-d9b3-76a1-9bde-b3baf372e2de"),
        scope=ServiceScope(service_key="podinfo"),
        connection=ConnectionRef(name="recorded", connector_type="recorded"),
        timeout=timedelta(seconds=10),
        max_results=500,
    )


def _load(path: Path) -> tuple[ConnectorQuery, ConnectorResult]:
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    query = CONNECTOR_QUERY_ADAPTER.validate_python(doc["query"])
    return query, ConnectorResult.model_validate(doc["result"])


def _redactor() -> PipelineRedactor:
    return PipelineRedactor(HmacPseudonymiser(b"k" * 32))


async def _redact(
    path: Path, redactor: Any = None
) -> tuple[ConnectorResult, ConnectorResult, RecordingSink]:
    query, raw = _load(path)
    sink = RecordingSink()
    connector = RedactingConnector(StaticConnector(raw), redactor or _redactor(), sink)
    return raw, await connector.execute(query, _context()), sink


def test_every_connector_kind_is_recorded() -> None:
    capabilities = {_load(p)[0].capability for p in FIXTURES}
    assert capabilities >= {
        Capability.METRICS_RANGE_QUERY,
        Capability.LOGS_SEARCH,
        Capability.K8S_WORKLOAD_STATE,
        Capability.K8S_EVENTS,
        Capability.K8S_ROLLOUT_HISTORY,
        Capability.GIT_RECENT_CHANGES,
    }


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
async def test_recorded_result_redacts_to_ok(path: Path) -> None:
    raw, result, sink = await _redact(path)
    assert sink.reasons == []
    assert redaction_status(result) is EvidenceStatus.OK
    assert result.status is raw.status
    assert len(result.records) == len(raw.records)
    # Typed fields survive unchanged.
    for before, after in zip(raw.records, result.records, strict=True):
        assert after.kind == before.kind
        for name in STRUCTURAL_RECORD_FIELDS[before.kind]:
            assert getattr(after, name) == getattr(before, name), name
    # The link keeps the configured scheme, host and port (an IP host must stay a valid URL).
    old, new = urlsplit(str(raw.source_link)), urlsplit(str(result.source_link))
    assert (new.scheme, new.hostname, new.port) == (old.scheme, old.hostname, old.port)
    # The trace can hash the result (TracingConnector's records_sha256).
    canonical_json([r.model_dump(mode="json") for r in result.records])


async def test_free_text_is_still_redacted_in_recorded_logs() -> None:
    raw, result, _ = await _redact(RECORDED / "elasticsearch_logs.json")
    assert "172.18.0.5" in raw.model_dump_json()
    assert "172.18.0.5" not in result.model_dump_json()
    assert redaction_counts(result).get("IP", 0) >= len(raw.records)
    line = result.records[0]
    assert isinstance(line, LogLine)
    assert "<IP:" in line.fields["remote"]


async def test_free_text_is_still_redacted_in_recorded_events() -> None:
    raw, result, _ = await _redact(RECORDED / "kubernetes_events.json")
    assert "10.244.0.11" in raw.model_dump_json()
    assert "10.244.0.11" not in result.model_dump_json()


class MaskEverything:
    """A maximally aggressive redactor: every string becomes a token, every int a string."""

    def redact_text(self, text: str, scope: str) -> Redacted[str]:
        return Redacted(FIELD_TOKEN)

    def redact_json(self, value: JsonValue, scope: str) -> Redacted[JsonValue]:
        return Redacted(self._walk(value))

    def _walk(self, value: JsonValue) -> JsonValue:
        if isinstance(value, dict):
            return {k: self._walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._walk(v) for v in value]
        if isinstance(value, bool) or value is None:
            return value
        return FIELD_TOKEN

    def find(self, text: str) -> Sequence[Finding]:
        return ()


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
async def test_typed_fields_never_pass_through_the_redactor(path: Path) -> None:
    """Even a redactor that turns every value into a token leaves a valid result: timestamps,
    numbers and the commit sha are not text, and the link's host is not source content."""
    raw, result, sink = await _redact(path, MaskEverything())
    assert sink.reasons == []
    assert redaction_status(result) is EvidenceStatus.OK
    assert len(result.records) == len(raw.records)


def _is_text(annotation: object) -> bool:
    """``str``, or any container/optional/union holding ``str``."""
    if annotation is str:
        return True
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        # A nested model is text only if all of its fields are (WorkloadCondition).
        return all(_is_text(f.annotation) for f in annotation.model_fields.values())
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return _is_text(typing.get_args(annotation)[0])
    if origin in (typing.Union, types.UnionType, tuple, list, dict):
        return any(_is_text(arg) for arg in typing.get_args(annotation))
    return False


@pytest.mark.parametrize("model", RECORD_MODELS, ids=[m.__name__ for m in RECORD_MODELS])
def test_structural_table_covers_every_typed_field(model: type[BaseModel]) -> None:
    """A new non-text record field must be listed in ``STRUCTURAL_RECORD_FIELDS`` (or it would be
    redacted as text and could break re-validation, as in T098)."""
    kind = model.model_fields["kind"].default
    assert kind in STRUCTURAL_RECORD_FIELDS
    listed = STRUCTURAL_RECORD_FIELDS[kind] | LINK_RECORD_FIELDS.get(kind, frozenset())
    for name, info in model.model_fields.items():
        if not _is_text(info.annotation):
            assert name in listed, f"{model.__name__}.{name}"
    assert listed <= model.model_fields.keys()
    # Text fields other than the hex sha are redacted.
    assert not (STRUCTURAL_RECORD_FIELDS[kind] - {"kind", "sha"}) & {
        n for n, i in model.model_fields.items() if i.annotation is str
    }


async def test_link_parts_are_redacted_decoded_and_user_info_dropped() -> None:
    _, raw = _load(RECORDED / "git_commits.json")
    first = raw.records[0]
    assert isinstance(first, Commit)
    commit = first.model_copy(
        update={"link": "https://git.example/demo/commit/abc?by=jane.canary%40example.com"}
    )
    raw = raw.model_copy(
        update={
            "records": (commit,),
            "source_link": AnyUrl(
                "https://bob:hunter2hunter2@10.1.2.3:8443/u/jane.canary%40example.com/log"
                "?author=jane.canary%40example.com#jane.canary@example.com"
            ),
        }
    )
    sink = RecordingSink()
    result = await RedactingConnector(StaticConnector(raw), _redactor(), sink).execute(
        CONNECTOR_QUERY_ADAPTER.validate_python(
            json.loads((RECORDED / "git_commits.json").read_text(encoding="utf-8"))["query"]
        ),
        _context(),
    )
    assert sink.reasons == []
    dumped = result.model_dump_json()
    assert "jane.canary" not in dumped
    assert "hunter2" not in dumped
    assert "bob" not in str(result.source_link)
    link = urlsplit(str(result.source_link))
    assert (link.hostname, link.port) == ("10.1.2.3", 8443)
    assert redaction_counts(result)["EMAIL"] == 4
    record = result.records[0]
    assert isinstance(record, Commit)
    assert record.link is not None
    assert record.link.startswith("https://git.example/demo/commit/abc?by=")
    assert record.sha == commit.sha


def test_recorded_records_are_result_records() -> None:
    """The fixtures are valid SPI results (guards against stale recordings)."""
    for path in FIXTURES:
        _, result = _load(path)
        assert result.status in (ResultStatus.OK, ResultStatus.PARTIAL)
        assert all(
            isinstance(r, typing.get_args(typing.get_args(ResultRecord)[0])) for r in result.records
        )
