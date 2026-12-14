"""`roottrail-worker job content-audit [--scope all|import]`: the sampled secret/PII audit (T186a).

Run by the CronJob `roottrail-content-audit` (plan P16, research R26; SC-007, SC-012), monthly and
by hand before shadow mode (`kubectl create job --from=cronjob/roottrail-content-audit ...`).

- Connects only as `roottrail_auditor` (`ROOTTRAIL__DB__AUDITOR_URL`) and refuses to run when the
  role it got can write any audited table or create objects in the schema, or is a superuser.
- One `REPEATABLE READ, READ ONLY` transaction, rolled back at the end: it writes nothing.
- `--scope all` (default): `roottrail.content-audit.sample-size` random rows per audited table.
  `--scope import`: every imported row (`historical_incident` and the `IMPORTED` memory entries),
  up to 2,000 per table, randomly chosen when there are more.
- Every text value (JSON values walked leaf by leaf, keys included) is scanned with the production
  detectors (`roottrail_safety.redaction`, R3) and with the independent rule set of
  `content_audit_rules`; replacement tokens (`<KIND:...>`) are what redaction is meant to leave.
- Prints one metadata-only JSON report to stdout: counts per finding type and table, and per
  finding the table, row id, column and detector id. Never the matched text or any content.

Exit codes: 0 no finding, 1 at least one finding, 2 the audit could not run (no auditor URL, a role
with write rights, a database error).
"""

import argparse
import asyncio
import json
import secrets
import sys
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, TextIO, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from roottrail_app.config import Settings
from roottrail_app.jobs.base import Job
from roottrail_app.jobs.content_audit_rules import (
    INDEPENDENT_CATALOGUE_VERSION,
    denied_key,
    independent_rules,
    is_token_only,
    strip_tokens,
)
from roottrail_safety.redaction import FIELD_TOKEN, HmacPseudonymiser, PipelineRedactor
from roottrail_safety.redaction.secret_detectors import CATALOGUE_VERSION
from roottrail_safety.redaction.structural_field_rules import StructuralFieldRules

__all__ = [
    "AUDITED_TABLES",
    "CONTENT_AUDIT_JOB",
    "IMPORT_SCOPE_LIMIT",
    "AuditedTable",
    "ContentScanner",
    "Finding",
    "run_audit",
]

IMPORT_SCOPE_LIMIT: Final = 2000
EXIT_CLEAN: Final = 0
EXIT_FINDINGS: Final = 1
EXIT_ERROR: Final = 2
MAX_LISTED_FINDINGS: Final = 2000
"""Findings listed one by one in the report; the counts always cover all of them."""

_JOB = "content-audit"


@dataclass(frozen=True, slots=True)
class AuditedTable:
    name: str
    row_id: str
    """SQL expression of the row id (ids only, never content)."""
    columns: tuple[str, ...]
    import_filter: str | None = None
    """`--scope import`: the WHERE clause of the imported rows; `None` = not in that scope."""


AUDITED_TABLES: Final[tuple[AuditedTable, ...]] = (
    AuditedTable("trace_step", "investigation_id::text || ':' || seq::text", ("content",)),
    AuditedTable("evidence_item", "id::text", ("query", "result_summary", "result_body")),
    AuditedTable(
        "incident_memory_entry",
        "id::text",
        (
            "alert_pattern",
            "symptoms",
            "root_cause",
            "evidence_summary",
            "resolution",
            "source_ref",
            "signature_text",
            "postmortem_text",
            "hypotheses",
        ),
        import_filter="provenance = 'IMPORTED'",
    ),
    AuditedTable(
        "historical_incident",
        "id::text",
        (
            "title",
            "symptoms",
            "root_cause",
            "contributing_factors",
            "resolution",
            "postmortem",
            "alerts",
            "links",
            "evidence_snapshot",
        ),
        import_filter="true",
    ),
    AuditedTable("grade", "id::text", ("actual_root_cause", "postmortem_text")),
    AuditedTable(
        "rca_report",
        "investigation_id::text || '/v' || version::text",
        ("summary", "rendered_markdown", "rendered_json", "manual_next_steps"),
    ),
    AuditedTable("alert", "id::text", ("name", "labels", "annotations")),
)
"""The seven tables `roottrail_auditor` may read (revision 0018) and their content columns."""


@dataclass(frozen=True, slots=True, order=True)
class Finding:
    table: str
    row_id: str
    column: str
    detector: str
    kind: str
    count: int


class ContentScanner:
    """Production detectors plus the independent rule set; returns detector ids and counts only."""

    def __init__(self) -> None:
        # `find` never pseudonymises, so a throw-away key is enough.
        self._production = PipelineRedactor(HmacPseudonymiser(secrets.token_bytes(32)))
        self._structural = StructuralFieldRules()
        self._independent = independent_rules()

    def scan(self, value: object) -> Counter[tuple[str, str]]:
        """(detector id, type) -> number of hits in a text or JSON value."""
        hits: Counter[tuple[str, str]] = Counter()
        for key, leaf in _leaves(value, None):
            if key is not None:
                self._scan_text(key, hits)
                if isinstance(leaf, str) and leaf and not _redacted_field(leaf):
                    if self._structural.is_denied(key):
                        hits["prod.structural-field", "FIELD"] += 1
                    if denied_key(key):
                        hits["ind.denied-key", "FIELD"] += 1
            if isinstance(leaf, str):
                self._scan_text(leaf, hits)
        return hits

    def _scan_text(self, value: str, hits: Counter[tuple[str, str]]) -> None:
        if not value or is_token_only(value):
            return
        for finding in self._production.find(value):
            hits[f"prod.{finding.rule_id}", finding.kind.value] += 1
        plain = strip_tokens(value)
        for rule in self._independent:
            n = rule.hits(plain)
            if n:
                hits[rule.rule_id, rule.kind] += n


def _redacted_field(value: str) -> bool:
    return value == FIELD_TOKEN or is_token_only(value)


def _leaves(value: object, key: str | None) -> Iterator[tuple[str | None, object]]:
    if isinstance(value, Mapping):
        for k, v in cast("Mapping[object, object]", value).items():
            yield from _leaves(v, str(k))
    elif isinstance(value, list | tuple):
        for item in cast("Sequence[object]", value):
            yield from _leaves(item, key)
    else:
        yield key, value


@dataclass(slots=True)
class _TableResult:
    table: str
    sampled: int = 0
    rows_with_findings: int = 0
    by_type: Counter[str] = field(default_factory=Counter[str])
    by_detector: Counter[str] = field(default_factory=Counter[str])


async def _assert_read_only_role(conn: AsyncConnection) -> str | None:
    """`None` when the role can only read; otherwise why the audit refuses to run."""
    row = (
        await conn.execute(
            text(
                "SELECT r.rolsuper, has_schema_privilege('roottrail', 'CREATE') "
                "FROM pg_roles r WHERE r.rolname = current_user"
            )
        )
    ).one()
    if row[0]:
        return "the audit role is a superuser"
    if row[1]:
        return "the audit role can create objects in schema roottrail"
    for table in AUDITED_TABLES:
        writable = (
            await conn.execute(
                text("SELECT has_table_privilege(:t, 'INSERT, UPDATE, DELETE, TRUNCATE')"),
                {"t": f"roottrail.{table.name}"},
            )
        ).scalar_one()
        if writable:
            return f"the audit role can write roottrail.{table.name}"
    return None


async def _sample(
    conn: AsyncConnection, table: AuditedTable, limit: int, where: str | None
) -> Sequence[Any]:
    columns = ", ".join(table.columns)
    clause = f" WHERE {where}" if where else ""
    statement = text(
        f"SELECT {table.row_id} AS row_id, {columns} FROM roottrail.{table.name}{clause} "  # noqa: S608 - constants only
        "ORDER BY random() LIMIT :limit"
    )
    return (await conn.execute(statement, {"limit": limit})).all()


async def run_audit(url: str, scope: str, sample_size: int) -> dict[str, Any]:
    """Sample, scan and return the metadata-only report; raises `PermissionError` on a role
    with write rights."""
    scanner = ContentScanner()
    started = datetime.now(UTC)
    engine = create_async_engine(url, poolclass=NullPool)
    findings: list[Finding] = []
    results: list[_TableResult] = []
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            refusal = await _assert_read_only_role(conn)
            if refusal is not None:
                raise PermissionError(refusal)
            for table in AUDITED_TABLES:
                if scope == "import":
                    if table.import_filter is None:
                        continue
                    rows = await _sample(conn, table, IMPORT_SCOPE_LIMIT, table.import_filter)
                else:
                    rows = await _sample(conn, table, sample_size, None)
                results.append(_scan_rows(scanner, table, rows, findings))
            await conn.rollback()
    finally:
        await engine.dispose()
    return _report(scope, sample_size, started, results, findings)


def _scan_rows(
    scanner: ContentScanner, table: AuditedTable, rows: Sequence[Any], findings: list[Finding]
) -> _TableResult:
    result = _TableResult(table.name)
    for row in rows:
        result.sampled += 1
        row_id = str(row[0])
        flagged = False
        for column, value in zip(table.columns, row[1:], strict=True):
            for (detector, kind), count in sorted(scanner.scan(value).items()):
                flagged = True
                result.by_type[kind] += count
                result.by_detector[detector] += count
                findings.append(Finding(table.name, row_id, column, detector, kind, count))
        if flagged:
            result.rows_with_findings += 1
    return result


def _report(
    scope: str,
    sample_size: int,
    started: datetime,
    results: list[_TableResult],
    findings: list[Finding],
) -> dict[str, Any]:
    by_type: Counter[str] = Counter()
    for r in results:
        by_type.update(r.by_type)
    listed = sorted(findings)[:MAX_LISTED_FINDINGS]
    return {
        "job": _JOB,
        "scope": scope,
        "sample_size": IMPORT_SCOPE_LIMIT if scope == "import" else sample_size,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "detectors": {
            "production_catalogue": CATALOGUE_VERSION,
            "independent_catalogue": INDEPENDENT_CATALOGUE_VERSION,
        },
        "result": "FINDINGS" if findings else "CLEAN",
        "finding_count": sum(f.count for f in findings),
        "findings_by_type": dict(sorted(by_type.items())),
        "tables": [
            {
                "table": r.table,
                "rows_sampled": r.sampled,
                "rows_with_findings": r.rows_with_findings,
                "findings_by_type": dict(sorted(r.by_type.items())),
                "findings_by_detector": dict(sorted(r.by_detector.items())),
            }
            for r in results
        ],
        "findings": [
            {
                "table": f.table,
                "row_id": f.row_id,
                "column": f.column,
                "detector": f.detector,
                "type": f.kind,
                "count": f.count,
            }
            for f in listed
        ],
        "findings_listed": len(listed),
        "findings_truncated": len(findings) > len(listed),
    }


def audit(settings: Settings, scope: str, out: TextIO, err: TextIO) -> int:
    """Run the audit and print the report; returns the exit code."""
    if settings.db.auditor_url is None:
        err.write(f"roottrail-worker job {_JOB}: ROOTTRAIL__DB__AUDITOR_URL is not set\n")
        return EXIT_ERROR
    url = settings.db.auditor_url.get_secret_value()
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    try:
        report = asyncio.run(
            run_audit(url, scope, settings.content_audit.sample_size), loop_factory=loop_factory
        )
    except PermissionError as refusal:
        err.write(f"roottrail-worker job {_JOB}: refusing to run: {refusal}\n")
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 - never print driver messages (they may quote data)
        err.write(f"roottrail-worker job {_JOB}: failed ({type(exc).__name__})\n")
        return EXIT_ERROR
    out.write(json.dumps(report, separators=(",", ":")) + "\n")
    return EXIT_FINDINGS if report["finding_count"] else EXIT_CLEAN


def _configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--scope",
        choices=("all", "import"),
        default="all",
        help="all: sample every audited table; import: every imported row (up to 2,000)",
    )


def _run(settings: Settings, args: argparse.Namespace) -> int:
    return audit(settings, str(args.scope), sys.stdout, sys.stderr)


CONTENT_AUDIT_JOB = Job(
    name=_JOB,
    help="sampled secret/PII audit as roottrail_auditor; metadata-only report; exit 1 on a finding",
    run=_run,
    configure=_configure,
)
