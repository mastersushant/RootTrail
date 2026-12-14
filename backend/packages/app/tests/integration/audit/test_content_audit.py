"""T186a: the sampled secret/PII content audit (`roottrail-worker job content-audit`). Needs Docker.

A fresh, migrated database of its own (the shared session database holds whatever other tests
wrote). Canary values are built by concatenation so that no literal secret sits in the source.
"""

import argparse
import hashlib
import io
import json
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.types.json import Jsonb

from roottrail_app.config import Settings
from roottrail_app.jobs import JOBS
from roottrail_app.jobs.content_audit import (
    AUDITED_TABLES,
    EXIT_CLEAN,
    EXIT_ERROR,
    EXIT_FINDINGS,
    audit,
)
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 13, tzinfo=UTC)
SHA = hashlib.sha256(b"bundle").hexdigest()

# Canaries (concatenated, so push protection and the repo's own scanners never see a literal).
AWS_KEY = "AKIA" + "Z7QW" + "LMNO" + "PQRS" + "TUVX"
GH_TOKEN = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0" + "k1L2m3N4o5P6q7R8s9T0"
EMAIL = "jane.doe" + "@" + "example-corp" + ".com"
CARD = "4111" + " 1111" + " 1111" + " 1111"
PASSWORD = "hunter" + "2-Sw0rdf1sh!"
CANARIES = (AWS_KEY, GH_TOKEN, EMAIL, CARD, PASSWORD, "4111111111111111")


@pytest.fixture(scope="module")
def audit_db() -> Iterator[RoottrailPostgres]:
    with RoottrailPostgres() as database:
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(database.migrate).result()
        yield database


def _settings(monkeypatch: pytest.MonkeyPatch, url: str) -> Settings:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    monkeypatch.setenv("ROOTTRAIL__DB__AUDITOR_URL", url)
    monkeypatch.setenv("ROOTTRAIL__CONTENT_AUDIT__SAMPLE_SIZE", "50")
    return Settings()  # pyright: ignore[reportCallIssue] - fields come from the environment


def _run(settings: Settings, scope: str = "all") -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = audit(settings, scope, out, err)
    return code, out.getvalue(), err.getvalue()


def _service(conn: psycopg.Connection[Any]) -> uuid.UUID:
    service_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
        "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Audit', 'chan', 30000, 10)",
        (service_id, f"audit-{service_id.hex[:12]}"),
    )
    return service_id


def _alert(conn: psycopg.Connection[Any], annotations: dict[str, str]) -> uuid.UUID:
    alert_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, name, "
        "severity, severity_rank, labels, annotations, status, starts_at, first_received_at, "
        "last_seen_at, intake_disposition) VALUES (%s, %s, 'ALERTMANAGER', 'am', 'HighLatency', "
        "'HIGH', 2, %s, %s, 'FIRING', %s, %s, %s, 'NOT_ONBOARDED')",
        (
            alert_id,
            uuid.uuid4().hex * 2,
            Jsonb({"alertname": "HighLatency", "instance": "<IP:0a1b2c3d4e>"}),
            Jsonb(annotations),
            NOW,
            NOW,
            NOW,
        ),
    )
    return alert_id


def _historical(conn: psycopg.Connection[Any], service_id: uuid.UUID, postmortem: str) -> uuid.UUID:
    run_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.import_run (id, started_by, started_role, dry_run, bundle, "
        "bundle_sha256) VALUES (%s, 'olga', 'OPERATOR', false, %s, %s)",
        (run_id, b"zip", SHA),
    )
    incident_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.historical_incident (id, import_run_id, source_system, source_id, "
        "service_id, title, started_at, root_cause_category, postmortem, content_sha256) "
        "VALUES (%s, %s, 'jira', %s, %s, 'Checkout down', %s, 'DEPLOY', %s, %s)",
        (incident_id, run_id, f"INC-{incident_id.hex[:8]}", service_id, NOW, postmortem, SHA),
    )
    return incident_id


def _truncate(db: RoottrailPostgres) -> None:
    with db.connect() as conn:  # superuser: skip the append-only triggers of this scratch DB
        conn.execute("SET session_replication_role = replica")
        conn.execute(
            "TRUNCATE roottrail.alert, roottrail.historical_incident, roottrail.import_run CASCADE"
        )


def test_auditor_cannot_write_any_audited_table(audit_db: RoottrailPostgres) -> None:
    for table in AUDITED_TABLES:
        ident = sql.Identifier("roottrail", table.name)
        for statement in (
            sql.SQL("INSERT INTO {t} DEFAULT VALUES").format(t=ident),
            sql.SQL("UPDATE {t} SET {c} = {c}").format(t=ident, c=sql.Identifier(table.columns[0])),
            sql.SQL("DELETE FROM {t}").format(t=ident),
        ):
            with (
                audit_db.connect(DbRole.AUDITOR) as conn,
                pytest.raises(errors.InsufficientPrivilege),
            ):
                conn.execute(statement)


def test_clean_sample_passes(audit_db: RoottrailPostgres, monkeypatch: pytest.MonkeyPatch) -> None:
    _truncate(audit_db)
    with audit_db.connect() as conn:
        service_id = _service(conn)
        _alert(conn, {"summary": "p99 latency above 2s for <EMAIL:5f3a9c0d1e>"})
        _historical(conn, service_id, "Rolled back the deploy; the token was <SECRET:masked>.")

    code, out, err = _run(_settings(monkeypatch, audit_db.url(DbRole.AUDITOR)))

    assert (code, err) == (EXIT_CLEAN, "")
    report = json.loads(out)
    assert report["result"] == "CLEAN"
    assert report["finding_count"] == 0
    sampled = {t["table"]: t["rows_sampled"] for t in report["tables"]}
    assert sampled["alert"] == 1
    assert sampled["historical_incident"] == 1
    assert set(sampled) == {t.name for t in AUDITED_TABLES}


def test_seeded_canaries_are_found_and_never_reported(
    audit_db: RoottrailPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    _truncate(audit_db)
    with audit_db.connect() as conn:
        service_id = _service(conn)
        alert_id = _alert(conn, {"description": f"key {AWS_KEY} leaked by {EMAIL}"})
        incident_id = _historical(
            conn, service_id, f"card {CARD}; password: {PASSWORD}; pushed {GH_TOKEN}"
        )

    code, out, err = _run(_settings(monkeypatch, audit_db.url(DbRole.AUDITOR)))

    assert (code, err) == (EXIT_FINDINGS, "")
    for canary in CANARIES:
        assert canary not in out
    assert "hunter" not in out
    report = json.loads(out)
    assert report["result"] == "FINDINGS"
    rows = {(f["table"], f["row_id"], f["column"]) for f in report["findings"]}
    assert ("alert", str(alert_id), "annotations") in rows
    assert ("historical_incident", str(incident_id), "postmortem") in rows
    detectors = {f["detector"] for f in report["findings"]}
    # Both catalogues see the seeded values on their own.
    assert {"prod.aws-access-key-id", "ind.aws-key-id", "ind.email", "ind.card-luhn"} <= detectors
    assert {"SECRET", "EMAIL", "CARD"} <= set(report["findings_by_type"])


def test_import_scope_reads_only_imported_rows(
    audit_db: RoottrailPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    _truncate(audit_db)
    with audit_db.connect() as conn:
        service_id = _service(conn)
        _alert(conn, {"description": f"mail {EMAIL}"})  # not in the import scope
        _historical(conn, service_id, "clean")

    code, out, _ = _run(_settings(monkeypatch, audit_db.url(DbRole.AUDITOR)), "import")

    assert code == EXIT_CLEAN
    report = json.loads(out)
    assert report["scope"] == "import"
    assert report["sample_size"] == 2000
    assert {t["table"] for t in report["tables"]} == {
        "historical_incident",
        "incident_memory_entry",
    }


def test_refuses_a_role_that_can_write(
    audit_db: RoottrailPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, out, err = _run(_settings(monkeypatch, audit_db.url(DbRole.APP)))
    assert code == EXIT_ERROR
    assert out == ""
    assert "refusing to run" in err
    assert "can write roottrail." in err


def test_job_is_registered_and_needs_the_auditor_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    monkeypatch.delenv("ROOTTRAIL__DB__AUDITOR_URL", raising=False)
    job = JOBS["content-audit"]
    settings = Settings()  # pyright: ignore[reportCallIssue] - fields come from the environment
    assert job.run(settings, argparse.Namespace(scope="all")) == EXIT_ERROR
    assert "ROOTTRAIL__DB__AUDITOR_URL" in capsys.readouterr().err
