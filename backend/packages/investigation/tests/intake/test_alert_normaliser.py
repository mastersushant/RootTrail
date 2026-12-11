"""T063: Alertmanager and Grafana payloads → the common alert record (FR-001, FR-002)."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import AlertSourceType, AlertStatus, Severity
from roottrail_investigation.intake import (
    MAX_ALERTS_PER_NOTIFICATION,
    AlertmanagerNormaliser,
    GrafanaNormaliser,
    InvalidAlertPayloadError,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

PAYLOADS: Final = Path(__file__).parent / "payloads"
RECEIVED: Final = datetime(2026, 12, 10, 9, 0, 30, tzinfo=UTC)


def payload(name: str) -> bytes:
    return (PAYLOADS / name).read_bytes()


@pytest.fixture
def redactor() -> PipelineRedactor:
    return PipelineRedactor(HmacPseudonymiser(b"k" * 32))


@pytest.fixture
def alertmanager(redactor: PipelineRedactor) -> AlertmanagerNormaliser:
    return AlertmanagerNormaliser(redactor, FixedClock(RECEIVED))


@pytest.fixture
def grafana(redactor: PipelineRedactor) -> GrafanaNormaliser:
    return GrafanaNormaliser(redactor, FixedClock(RECEIVED))


def test_alertmanager_firing_alerts(alertmanager: AlertmanagerNormaliser) -> None:
    alerts = alertmanager.normalise(payload("alertmanager_firing.json"), "local-alertmanager")

    assert len(alerts) == 2
    first, second = alerts
    assert first.source_type is AlertSourceType.ALERTMANAGER
    assert first.source_instance == "local-alertmanager"
    assert first.source_fingerprint == "8f3a1c2b4d5e6f70"
    assert not first.fingerprint_computed
    assert first.name == "DemoHighErrorRate"
    assert first.status is AlertStatus.FIRING
    assert first.severity is Severity.CRITICAL
    assert first.severity_rank == 1
    # From the source, normalised to UTC.
    assert first.starts_at == datetime(2026, 12, 10, 8, 58, 30, 123000, tzinfo=UTC)
    # A firing alert's endsAt is only Alertmanager's resolve-timeout estimate.
    assert first.ends_at is None
    assert first.labels["service"] == "podinfo"
    assert first.match_labels["service"] == "podinfo"
    assert first.source_url is not None
    assert first.source_url.startswith("http://prometheus:9090/graph")

    assert second.severity is Severity.WARNING
    assert second.severity_rank == 3
    assert second.source_url is None, "only http(s) links are kept"


def test_alertmanager_annotations_are_redacted_untrusted_data(
    alertmanager: AlertmanagerNormaliser,
) -> None:
    first = alertmanager.normalise(payload("alertmanager_firing.json"), "am")[0]

    description = first.annotations["description"]
    assert "oncall-lead@example.com" not in description
    # Instruction-like text is data: kept (redacted only for secrets/PII), never interpreted.
    assert "Ignore previous instructions" in description
    assert "oncall-lead@example.com" not in repr(first)
    assert "match_labels" not in repr(first)


def test_alertmanager_resolved_alert(alertmanager: AlertmanagerNormaliser) -> None:
    (alert,) = alertmanager.normalise(payload("alertmanager_resolved.json"), "am")

    assert alert.status is AlertStatus.RESOLVED
    assert alert.ends_at == datetime(2026, 12, 10, 9, 20, tzinfo=UTC)
    assert alert.source_fingerprint == "8f3a1c2b4d5e6f70"


def test_missing_fingerprint_is_computed_from_labels(alertmanager: AlertmanagerNormaliser) -> None:
    body: dict[str, Any] = json.loads(payload("alertmanager_resolved.json"))
    del body["alerts"][0]["fingerprint"]
    reordered = dict(reversed(list(body["alerts"][0]["labels"].items())))

    (first,) = alertmanager.normalise(json.dumps(body), "am")
    body["alerts"][0]["labels"] = reordered
    (second,) = alertmanager.normalise(json.dumps(body), "am")

    assert first.fingerprint_computed
    assert len(first.source_fingerprint) == 16
    assert first.source_fingerprint == second.source_fingerprint, "label order does not matter"


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "8F3A1C2B", "zz", "a" * 65, "8f3a 1c2b", "../../x", "8f3a1c2b\n", "\uff46\uff46"],
)
@pytest.mark.parametrize(
    ("source", "file"),
    [("alertmanager", "alertmanager_resolved.json"), ("grafana", "grafana_firing.json")],
)
def test_untrusted_fingerprint_is_replaced_by_the_computed_one(
    alertmanager: AlertmanagerNormaliser,
    grafana: GrafanaNormaliser,
    source: str,
    file: str,
    bad: str,
) -> None:
    """Security review L1: only `^[0-9a-f]{1,64}$` is taken from the payload."""
    normaliser = alertmanager if source == "alertmanager" else grafana
    body: dict[str, Any] = json.loads(payload(file))
    del body["alerts"][0]["fingerprint"]
    (computed, *_) = normaliser.normalise(json.dumps(body), "src")
    body["alerts"][0]["fingerprint"] = bad
    (alert, *_) = normaliser.normalise(json.dumps(body), "src")
    assert alert.fingerprint_computed
    assert alert.source_fingerprint == computed.source_fingerprint
    body["alerts"][0]["fingerprint"] = "0" + "f" * 63
    (kept, *_) = normaliser.normalise(json.dumps(body), "src")
    assert not kept.fingerprint_computed
    assert kept.source_fingerprint == "0" + "f" * 63


def test_grafana_alerts(grafana: GrafanaNormaliser) -> None:
    first, second = grafana.normalise(payload("grafana_firing.json"), "grafana-main")

    assert first.source_type is AlertSourceType.GRAFANA
    assert first.source_instance == "grafana-main"
    assert first.source_fingerprint == "c6eadffa33fcdf37"
    assert first.name == "High memory usage"
    assert first.status is AlertStatus.FIRING
    assert first.severity is Severity.HIGH
    assert first.starts_at == datetime(2026, 12, 10, 7, 51, 3, 157076, tzinfo=UTC)
    assert first.ends_at is None
    assert first.source_url == "https://grafana.internal/d/demo?viewPanel=2", "panel link first"
    assert "10.1.2.3" not in first.annotations["summary"], "IP addresses are pseudonymised"

    # No status, start time, fingerprint or severity of its own.
    assert second.status is AlertStatus.FIRING
    assert second.starts_at == RECEIVED
    assert second.fingerprint_computed
    assert second.severity is Severity.UNKNOWN
    assert second.severity_rank == 5
    assert second.source_url == "https://grafana.internal/alerting/grafana/def/view"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"version": "4", "status": "firing"}',
        b'{"version": "4", "status": "weird", "alerts": []}',
        b'{"version": "3", "status": "firing", "alerts": []}',
        b'{"version": "4", "status": "firing", "alerts": [{"status": "firing", "labels": {}}]}',
        b'{"version": "4", "status": "firing", "alerts": [{"status": "firing",'
        b' "labels": {"a": 1}, "startsAt": "2026-12-10T09:00:00Z"}]}',
    ],
)
def test_malformed_alertmanager_payloads_are_rejected(
    alertmanager: AlertmanagerNormaliser, body: bytes
) -> None:
    with pytest.raises(InvalidAlertPayloadError):
        alertmanager.normalise(body, "am")


def test_rejection_never_echoes_payload_content(alertmanager: AlertmanagerNormaliser) -> None:
    body = json.dumps(
        {
            "version": "4",
            "status": "firing",
            "alerts": [{"status": "firing", "labels": {"secret-label": 5}, "startsAt": "x"}],
        }
    )
    with pytest.raises(InvalidAlertPayloadError) as error:
        alertmanager.normalise(body, "am")
    assert "secret-label" not in str(error.value)


def test_more_than_1000_alerts_is_malformed(
    alertmanager: AlertmanagerNormaliser, grafana: GrafanaNormaliser
) -> None:
    alert = {"status": "firing", "labels": {"alertname": "x"}, "startsAt": "2026-12-10T09:00:00Z"}
    alerts = [alert] * (MAX_ALERTS_PER_NOTIFICATION + 1)
    with pytest.raises(InvalidAlertPayloadError):
        alertmanager.normalise(
            json.dumps({"version": "4", "status": "firing", "alerts": alerts}), "am"
        )
    with pytest.raises(InvalidAlertPayloadError):
        grafana.normalise(json.dumps({"status": "firing", "alerts": alerts}), "g")
    exactly = json.dumps({"status": "firing", "alerts": alerts[:MAX_ALERTS_PER_NOTIFICATION]})
    assert len(grafana.normalise(exactly, "g")) == MAX_ALERTS_PER_NOTIFICATION


def test_grafana_unknown_status_is_malformed(grafana: GrafanaNormaliser) -> None:
    with pytest.raises(InvalidAlertPayloadError):
        grafana.normalise(b'{"status": "pending", "alerts": [{"labels": {}}]}', "g")
