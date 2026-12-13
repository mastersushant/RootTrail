"""T171: every text field and attachment of an imported incident is redacted before persistence.

The pseudonymisation scope is the record's source key, so a re-run of the same record yields the
same redacted content and the same content hash (an unchanged record writes nothing).
"""

import json
from typing import Any, Final

from roottrail_knowledge.importer import IncidentRecord, IncidentRedactor, import_scope
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

# AWS access key id shape, built by concatenation so no scanner sees a literal key.
CANARY: Final = "AKIA" + "IOSFODNN7" + "CANARYQ"
EMAIL: Final = "jane.doe@example.com"
REDACTOR: Final = PipelineRedactor(HmacPseudonymiser(b"k" * 32))


def record(**overrides: Any) -> IncidentRecord:
    raw: dict[str, Any] = {
        "sourceSystem": "jira",
        "sourceId": "INC-1",
        "service": "demo",
        "title": f"Outage reported by {EMAIL}",
        "startedAt": "2026-10-01T10:00:00Z",
        "resolvedAt": "2026-10-01T11:00:00Z",
        "severity": "critical",
        "alerts": [{"name": "HighErrorRate", "labels": {"token": CANARY, "namespace": "shop"}}],
        "symptoms": f"errors; key={CANARY}",
        "rootCause": f"Deploy leaked aws_access_key_id={CANARY} into config",
        "rootCauseCategory": "CONFIG",
        "contributingFactors": [f"contact {EMAIL}"],
        "resolution": f"rotated {CANARY}",
        "postmortem": {"markdown": f"# PM\nkey {CANARY}"},
        "links": [{"label": "pm", "url": f"https://wiki.local/pm?token={CANARY}"}],
        "evidenceSnapshot": {
            "logs": [{"query": "q", "lines": [{"message": f"auth with {CANARY}"}]}],
        },
    }
    raw.update(overrides)
    return IncidentRecord.from_json(raw, attachments={})


def test_every_field_is_redacted() -> None:
    redacted = IncidentRedactor(REDACTOR).redact(record())
    dumped = json.dumps(redacted.persisted_fields(), default=str)
    assert CANARY not in dumped
    assert EMAIL not in dumped
    assert redacted.redactions["SECRET"] >= 1
    assert redacted.redactions["EMAIL"] >= 1
    assert redacted.root_cause.startswith("Deploy leaked")
    assert redacted.alerts[0]["name"] == "HighErrorRate"
    assert redacted.evidence_snapshot is not None
    assert redacted.postmortem is not None
    assert CANARY not in redacted.signature_text
    assert EMAIL not in redacted.signature_text


def test_postmortem_attachment_is_redacted() -> None:
    raw = IncidentRecord.from_json(
        {
            "sourceSystem": "jira",
            "sourceId": "INC-2",
            "service": "demo",
            "title": "t",
            "startedAt": "2026-10-01T10:00:00Z",
            "resolvedAt": "2026-10-01T11:00:00Z",
            "rootCause": "a long enough root cause",
            "rootCauseCategory": "OTHER",
            "postmortem": {"attachment": "attachments/pm.md"},
        },
        attachments={"attachments/pm.md": f"secret {CANARY}".encode()},
    )
    redacted = IncidentRedactor(REDACTOR).redact(raw)
    assert redacted.postmortem is not None
    assert CANARY not in redacted.postmortem


def test_redaction_is_stable_across_runs() -> None:
    first = IncidentRedactor(REDACTOR).redact(record())
    second = IncidentRedactor(PipelineRedactor(HmacPseudonymiser(b"k" * 32))).redact(record())
    assert first.content_sha256 == second.content_sha256
    changed = IncidentRedactor(REDACTOR).redact(record(resolution="restarted pods"))
    assert changed.content_sha256 != first.content_sha256


def test_scope_is_the_source_key() -> None:
    assert import_scope("jira", "INC-1") == "import:jira:INC-1"


def test_source_id_is_redacted_for_the_report() -> None:
    redacted = IncidentRedactor(REDACTOR).redact(record(sourceId=f"INC-{CANARY}"))
    assert CANARY not in redacted.source_id_display


def test_postmortem_url_is_the_link_labelled_postmortem() -> None:
    links = [
        {"label": "ticket", "url": "https://jira.local/INC-1"},
        {"label": "Postmortem", "url": f"https://wiki.local/pm/1?token={CANARY}"},
    ]
    redacted = IncidentRedactor(REDACTOR).redact(record(links=links))
    assert redacted.postmortem_url is not None
    assert redacted.postmortem_url.startswith("https://wiki.local/pm/1")
    assert CANARY not in redacted.postmortem_url
    unlabelled = IncidentRedactor(REDACTOR).redact(record(links=links[:1]))
    assert unlabelled.postmortem_url is None


def test_alert_pattern_has_the_retrieval_shape() -> None:
    redacted = IncidentRedactor(REDACTOR).redact(record())
    assert set(redacted.alert_pattern) == {"alert_names", "labels"}
    assert redacted.alert_pattern["alert_names"] == ["HighErrorRate"]
    assert redacted.alert_pattern["labels"] == {"namespace": "shop"}
