"""T174: the sample import bundle and the benchmark fixtures the importer builds from it (T171).

- `package_bundle` injects the canary (never committed literally) and yields a zip the reader and
  the validator accept: 3 importable lines (plus 1 for a service that is not onboarded, skipped
  by the worker), 1 malformed line, 1 schema-invalid line and 1 duplicate;
- every redacted incident and fixture is free of the canary and of the e-mail address;
- the fixtures have the shape of the graded-case builder (`roottrail.evidence-fixture.v1`) and
  B1's pilot parser (`PilotCase`) reads them; every evidence item's tool arguments validate
  against the tool's input model and its `resultBody` parses as connector `ResultRecord`s.
"""

import json
import uuid
from pathlib import Path
from typing import Any, Final

from pydantic import TypeAdapter

from roottrail_connectors.spi.records import ResultRecord
from roottrail_domain.model import BenchmarkCaseOrigin, Replayability
from roottrail_eval.package_bundle import (
    CANARY_PLACEHOLDER,
    DEFAULT_SOURCE,
    canary_secret,
    package_bundle,
)
from roottrail_eval.pilot_cases import PilotCase
from roottrail_investigation.pipeline.tool_definitions import TOOLS
from roottrail_knowledge.importer import (
    ImportValidator,
    IncidentRedactor,
    SkipReason,
    read_bundle,
)
from roottrail_knowledge.importer.case_fixture import alert_fixture, evidence_fixture
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

REDACTOR: Final = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
EMAIL: Final = "jane.doe@example.com"
RECORDS: Final = TypeAdapter(list[ResultRecord])


def _validated() -> Any:
    bundle = read_bundle(package_bundle())
    validator = ImportValidator()
    manifest = validator.manifest(bundle.manifest)
    return validator.incidents(bundle.incidents, manifest, bundle.attachments)


def test_the_repository_holds_only_the_placeholder() -> None:
    canary = canary_secret()
    for path in DEFAULT_SOURCE.rglob("*"):
        if path.is_file():
            assert canary not in path.read_text("utf-8")
    assert CANARY_PLACEHOLDER in (DEFAULT_SOURCE / "incidents.jsonl").read_text("utf-8")


def test_packaging_injects_the_canary_and_is_reproducible(tmp_path: Path) -> None:
    out = tmp_path / "bundle.zip"
    data = package_bundle(out=out)
    assert out.read_bytes() == data == package_bundle()
    bundle = read_bundle(data)
    assert canary_secret().encode() in bundle.incidents
    assert CANARY_PLACEHOLDER.encode() not in bundle.incidents
    assert canary_secret().encode() in bundle.attachments["attachments/postmortems/pm-2002.md"]


def test_the_sample_bundle_validates_with_skips() -> None:
    result = _validated()
    assert result.total == 7
    assert [r.record.source_key for r in result.records] == [
        "jira:INC-1001",
        "confluence:PM-2002",
        "jira:INC-1003",
        "jira:INC-1006",
    ]
    assert [(s.line, s.reason) for s in result.skipped] == [
        (4, SkipReason.MALFORMED_JSON),
        (5, SkipReason.SCHEMA_INVALID),
        (6, SkipReason.DUPLICATE),
    ]


def test_fixtures_have_the_pilot_shape_and_parse() -> None:
    records = {r.record.source_id: r.record for r in _validated().records}
    redactor = IncidentRedactor(REDACTOR)
    canary = canary_secret()
    kinds: dict[str, Replayability] = {}
    for source_id, record in records.items():
        incident = redactor.redact(record)
        incident_id = uuid.uuid4()
        replayability, fixture = evidence_fixture(incident, incident_id)
        alerts = alert_fixture(incident)
        kinds[source_id] = replayability
        dumped = json.dumps([incident.persisted_fields(), alerts, fixture], default=str)
        assert canary not in dumped
        assert EMAIL not in dumped
        case = PilotCase(
            id=uuid.uuid4(),
            origin=BenchmarkCaseOrigin.IMPORTED,
            replayability=replayability,
            service_key=incident.service,
            historical_incident_id=incident_id,
            alert_fixture=alerts,
            evidence_fixture=fixture,
            label_root_cause=incident.root_cause,
            label_category=incident.root_cause_category,
        )
        assert case.clock == record.started_at
        assert [a["name"] for a in case.alerts] == [a.name for a in record.alerts]
        if replayability is Replayability.LABEL_ONLY:
            assert fixture is None
            continue
        assert fixture is not None
        assert fixture["format"] == "roottrail.evidence-fixture.v1"
        assert fixture["historicalIncidentId"] == str(incident_id)
        items = case.evidence_items
        assert [i["label"] for i in items] == [f"E{n}" for n in range(1, len(items) + 1)]
        for item in items:
            query = item["query"]
            TOOLS[query["tool"]].parse_args(query["args"])
            parsed = RECORDS.validate_json(item["resultBody"])
            assert (item["status"] == "OK") == bool(parsed)
    assert kinds == {
        "INC-1001": Replayability.REPLAYABLE,
        "PM-2002": Replayability.LABEL_ONLY,
        "INC-1003": Replayability.LABEL_ONLY,
        "INC-1006": Replayability.LABEL_ONLY,
    }


def test_the_replayable_incident_maps_every_mappable_source() -> None:
    record = next(r.record for r in _validated().records if r.record.source_id == "INC-1001")
    _, fixture = evidence_fixture(IncidentRedactor(REDACTOR).redact(record), uuid.uuid4())
    assert fixture is not None
    tools = [i["query"]["tool"] for i in fixture["items"]]
    assert tools == ["metrics.range_query", "logs.search", "k8s.events", "git.recent_changes"]
