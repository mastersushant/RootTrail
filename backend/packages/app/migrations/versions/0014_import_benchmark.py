"""Historical import and benchmark tables (US6, FR-033, FR-042, Principle IV, R17, R22, T168).

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-13

- `import_run`: one historical-import run (FR-033). The API stores the uploaded bundle (`bundle`,
  `bundle_sha256`) and creates a queued run (`status=VALIDATING`, `claimed_at` null); the worker
  claims queued runs with `FOR UPDATE SKIP LOCKED` through the partial index on unclaimed rows and
  clears `bundle` when the run ends. `promotion_batch_id` = the batch holding its `PENDING` memory
  entries.
- `historical_incident`: imported incidents, unique by (`source_system`, `source_id`) for the
  idempotent upsert; text columns hold redacted text; `content_sha256` detects changed content on
  a re-run; `evidence_snapshot` is the redacted evidence bundle, referenced as
  `evidence_snapshot_ref` = `historical_incident:<id>`.
- `incident_memory_entry.historical_incident_id` (revision 0009) now references it.
- `benchmark_case`: pilot cases (R17). At most one case per historical incident and one per
  graded investigation (partial unique indexes; the importer and the graded-case builder upsert on
  them). `roottrail_retention` may only clear a graded case's `evidence_fixture` and set it
  `LABEL_ONLY` at the investigation's evidence purge (FR-026, SC-011).
- `benchmark_run` / `benchmark_result`: replay runs and per-case results. `status` is the run's
  own lifecycle (`RUNNING` -> `COMPLETED` or `FAILED`, e.g. a kill switch stops it); `gate_status`
  is the release gate (`PENDING` -> `PASSED`/`FAILED`, `FAILED` -> `WAIVED` with a complete
  waiver); `PASSED` and `WAIVED` are final. `memory_scope` says which memory the replay used
  (`NONE`, `ACTIVE`, or `ACTIVE_PLUS_BATCH` of `memory_promotion_batch_id`). Results are
  append-only.
- `memory_promotion_batch.benchmark_run_id` / `baseline_run_id` (revision 0009) now reference
  `benchmark_run`.

Every table is kept: `roottrail_app` gets no DELETE or TRUNCATE. `roottrail_auditor` gets nothing
here (its SELECT on `historical_incident` comes from revision 0018).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CATEGORIES = (
    "'DEPLOY', 'CONFIG', 'CAPACITY', 'DEPENDENCY', 'INFRASTRUCTURE', 'DATA', 'CODE', 'OTHER'"
)
_SHA256 = "~ '^[0-9a-f]{64}$'"


def upgrade() -> None:
    _import_run()
    _historical_incident()
    _benchmark_case()
    _benchmark_run()
    _benchmark_result()
    for table in (
        "import_run",
        "historical_incident",
        "benchmark_case",
        "benchmark_run",
        "benchmark_result",
    ):
        op.execute(f"REVOKE DELETE, TRUNCATE ON roottrail.{table} FROM roottrail_app")
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON roottrail.{table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION roottrail.reject_mutation()"
        )


def _import_run() -> None:
    op.execute(
        """
        CREATE TABLE roottrail.import_run (
            id uuid PRIMARY KEY,
            started_by text NOT NULL CHECK (length(btrim(started_by)) > 0),
            started_role text CHECK (started_role IN ('VIEWER', 'OPERATOR', 'AUDITOR')),
            started_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            dry_run boolean NOT NULL,
            manifest jsonb CHECK (manifest IS NULL OR jsonb_typeof(manifest) = 'object'),
            status text NOT NULL DEFAULT 'VALIDATING'
                CONSTRAINT import_run_status_check CHECK (status IN (
                    'VALIDATING', 'IMPORTING', 'COMPLETED', 'FAILED'
                )),
            counts jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(counts) = 'object'),
            skipped jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(skipped) = 'array'),
            promotion_batch_id uuid REFERENCES roottrail.memory_promotion_batch (id),
            bundle bytea,
            bundle_sha256 text NOT NULL CHECK (bundle_sha256 """
        + _SHA256
        + """),
            claimed_at timestamptz,
            claimed_by text CHECK (claimed_by IS NULL OR length(btrim(claimed_by)) > 0),
            failure_reason text CHECK (length(failure_reason) BETWEEN 1 AND 1000),
            CONSTRAINT import_run_finished CHECK (
                (status IN ('COMPLETED', 'FAILED')) = (finished_at IS NOT NULL)
            ),
            CONSTRAINT import_run_failure_reason CHECK (
                failure_reason IS NULL OR status = 'FAILED'
            ),
            CONSTRAINT import_run_bundle_cleared CHECK (
                status NOT IN ('COMPLETED', 'FAILED') OR bundle IS NULL
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX import_run_queued_idx ON roottrail.import_run (status) "
        "WHERE claimed_at IS NULL"
    )
    op.execute("CREATE INDEX import_run_started_idx ON roottrail.import_run (started_at DESC)")


def _historical_incident() -> None:
    op.execute(
        f"""
        CREATE TABLE roottrail.historical_incident (
            id uuid PRIMARY KEY,
            import_run_id uuid NOT NULL REFERENCES roottrail.import_run (id),
            source_system text NOT NULL CHECK (length(btrim(source_system)) > 0),
            source_id text NOT NULL CHECK (length(btrim(source_id)) > 0),
            service_id uuid NOT NULL REFERENCES roottrail.service (id),
            title text NOT NULL,
            started_at timestamptz NOT NULL,
            resolved_at timestamptz,
            severity text,
            alerts jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(alerts) = 'array'),
            symptoms text,
            root_cause text,
            root_cause_category text CHECK (root_cause_category IN ({_CATEGORIES})),
            contributing_factors text,
            resolution text,
            postmortem text,
            links jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(links) = 'array'),
            evidence_snapshot jsonb,
            evidence_snapshot_ref text CHECK (evidence_snapshot_ref ~ '^historical_incident:'),
            content_sha256 text NOT NULL CHECK (content_sha256 {_SHA256}),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT historical_incident_source_uidx UNIQUE (source_system, source_id),
            CONSTRAINT historical_incident_snapshot_ref CHECK (
                (evidence_snapshot IS NULL) = (evidence_snapshot_ref IS NULL)
            ),
            CONSTRAINT historical_incident_resolved_after_start CHECK (
                resolved_at IS NULL OR resolved_at >= started_at
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX historical_incident_service_idx "
        "ON roottrail.historical_incident (service_id, started_at DESC)"
    )
    op.execute(
        "ALTER TABLE roottrail.incident_memory_entry "
        "ADD CONSTRAINT incident_memory_entry_historical_incident_fk "
        "FOREIGN KEY (historical_incident_id) REFERENCES roottrail.historical_incident (id)"
    )
    op.execute(
        "CREATE INDEX incident_memory_entry_historical_idx "
        "ON roottrail.incident_memory_entry (historical_incident_id, created_at DESC) "
        "WHERE historical_incident_id IS NOT NULL"
    )


def _benchmark_case() -> None:
    op.execute(
        f"""
        CREATE TABLE roottrail.benchmark_case (
            id uuid PRIMARY KEY,
            origin text NOT NULL
                CONSTRAINT benchmark_case_origin_check CHECK (origin IN (
                    'IMPORTED', 'GRADED_INVESTIGATION', 'SYNTHETIC'
                )),
            historical_incident_id uuid REFERENCES roottrail.historical_incident (id),
            investigation_id uuid REFERENCES roottrail.investigation (id),
            service_key text NOT NULL CHECK (length(btrim(service_key)) > 0),
            alert_fixture jsonb NOT NULL DEFAULT '{{}}'::jsonb
                CHECK (jsonb_typeof(alert_fixture) = 'object'),
            evidence_fixture jsonb
                CHECK (evidence_fixture IS NULL OR jsonb_typeof(evidence_fixture) = 'object'),
            replayability text NOT NULL
                CONSTRAINT benchmark_case_replayability_check CHECK (replayability IN (
                    'REPLAYABLE', 'LABEL_ONLY'
                )),
            label_root_cause text,
            label_category text CHECK (label_category IN ({_CATEGORIES})),
            active boolean NOT NULL DEFAULT true,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT benchmark_case_source CHECK (
                (origin <> 'IMPORTED' OR historical_incident_id IS NOT NULL)
                AND (origin <> 'GRADED_INVESTIGATION' OR investigation_id IS NOT NULL)
            ),
            CONSTRAINT benchmark_case_replayable_has_fixture CHECK (
                replayability <> 'REPLAYABLE' OR evidence_fixture IS NOT NULL
            )
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX benchmark_case_historical_uidx "
        "ON roottrail.benchmark_case (historical_incident_id) "
        "WHERE historical_incident_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX benchmark_case_investigation_uidx "
        "ON roottrail.benchmark_case (investigation_id) WHERE investigation_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX benchmark_case_active_idx ON roottrail.benchmark_case (created_at) "
        "WHERE active"
    )
    # The evidence purge (T179) clears a graded case's fixture and makes it LABEL_ONLY.
    op.execute("GRANT SELECT ON roottrail.benchmark_case TO roottrail_retention")
    op.execute(
        "GRANT UPDATE (evidence_fixture, replayability, updated_at) "
        "ON roottrail.benchmark_case TO roottrail_retention"
    )


def _benchmark_run() -> None:
    op.execute(
        """
        CREATE TABLE roottrail.benchmark_run (
            id uuid PRIMARY KEY,
            suite text NOT NULL
                CONSTRAINT benchmark_run_suite_check CHECK (suite IN (
                    'SYNTHETIC', 'PILOT', 'MEMORY_PROMOTION'
                )),
            release_version text NOT NULL CHECK (length(btrim(release_version)) > 0),
            model_routing_version text NOT NULL CHECK (length(btrim(model_routing_version)) > 0),
            prompt_set_sha text,
            memory_scope text NOT NULL DEFAULT 'ACTIVE'
                CHECK (memory_scope IN ('NONE', 'ACTIVE', 'ACTIVE_PLUS_BATCH')),
            memory_promotion_batch_id uuid REFERENCES roottrail.memory_promotion_batch (id),
            status text NOT NULL DEFAULT 'RUNNING'
                CONSTRAINT benchmark_run_status_check CHECK (status IN (
                    'RUNNING', 'COMPLETED', 'FAILED'
                )),
            failure_reason text CHECK (length(failure_reason) BETWEEN 1 AND 1000),
            started_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            metrics jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metrics) = 'object'),
            case_count integer NOT NULL DEFAULT 0 CHECK (case_count >= 0),
            baseline_run_id uuid REFERENCES roottrail.benchmark_run (id),
            regression boolean,
            waiver jsonb CHECK (waiver IS NULL OR jsonb_typeof(waiver) = 'object'),
            gate_status text NOT NULL DEFAULT 'PENDING'
                CONSTRAINT benchmark_run_gate_status_check CHECK (gate_status IN (
                    'PENDING', 'PASSED', 'FAILED', 'WAIVED'
                )),
            report jsonb CHECK (report IS NULL OR jsonb_typeof(report) = 'object'),
            report_markdown text,
            published_at timestamptz,
            CONSTRAINT benchmark_run_batch CHECK (
                (suite = 'MEMORY_PROMOTION') = (memory_promotion_batch_id IS NOT NULL)
            ),
            CONSTRAINT benchmark_run_batch_scope CHECK (
                (memory_scope = 'ACTIVE_PLUS_BATCH') <= (memory_promotion_batch_id IS NOT NULL)
            ),
            CONSTRAINT benchmark_run_finished CHECK (
                (status = 'RUNNING') = (finished_at IS NULL)
            ),
            CONSTRAINT benchmark_run_failure_reason CHECK (
                failure_reason IS NULL OR status = 'FAILED'
            ),
            CONSTRAINT benchmark_run_gate_needs_completed_run CHECK (
                gate_status NOT IN ('PASSED', 'WAIVED') OR status = 'COMPLETED'
            ),
            CONSTRAINT benchmark_run_waived_has_waiver CHECK (
                gate_status <> 'WAIVED' OR waiver IS NOT NULL
            ),
            CONSTRAINT benchmark_run_not_own_baseline CHECK (
                baseline_run_id IS NULL OR baseline_run_id <> id
            ),
            CONSTRAINT benchmark_run_published_report CHECK (
                published_at IS NULL OR report IS NOT NULL
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX benchmark_run_suite_idx ON roottrail.benchmark_run (suite, started_at DESC)"
    )
    op.execute(
        "CREATE INDEX benchmark_run_release_idx "
        "ON roottrail.benchmark_run (release_version, started_at DESC)"
    )
    op.execute(
        "CREATE INDEX benchmark_run_batch_idx ON roottrail.benchmark_run "
        "(memory_promotion_batch_id) WHERE memory_promotion_batch_id IS NOT NULL"
    )
    # PASSED and WAIVED are final; FAILED may only become WAIVED (Principle IV).
    op.execute(
        """
        CREATE FUNCTION roottrail.benchmark_run_gate_transition() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.gate_status IS DISTINCT FROM OLD.gate_status AND (
                OLD.gate_status IN ('PASSED', 'WAIVED')
                OR (OLD.gate_status = 'FAILED' AND NEW.gate_status <> 'WAIVED')
            ) THEN
                RAISE EXCEPTION 'roottrail.benchmark_run: gate_status % -> % is not allowed',
                    OLD.gate_status, NEW.gate_status;
            END IF;
            IF OLD.status <> 'RUNNING' AND NEW.status IS DISTINCT FROM OLD.status THEN
                RAISE EXCEPTION 'roottrail.benchmark_run: a finished run is not reopened';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER benchmark_run_gate BEFORE UPDATE ON roottrail.benchmark_run "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.benchmark_run_gate_transition()"
    )
    # Identity columns are fixed; the app updates the lifecycle, results and gate only.
    op.execute("REVOKE UPDATE ON roottrail.benchmark_run FROM roottrail_app")
    op.execute(
        "GRANT UPDATE (status, failure_reason, finished_at, metrics, case_count, "
        "baseline_run_id, regression, waiver, gate_status, report, report_markdown, "
        "published_at) ON roottrail.benchmark_run TO roottrail_app"
    )
    op.execute(
        "ALTER TABLE roottrail.memory_promotion_batch "
        "ADD CONSTRAINT memory_promotion_batch_benchmark_run_fk "
        "FOREIGN KEY (benchmark_run_id) REFERENCES roottrail.benchmark_run (id)"
    )
    op.execute(
        "ALTER TABLE roottrail.memory_promotion_batch "
        "ADD CONSTRAINT memory_promotion_batch_baseline_run_fk "
        "FOREIGN KEY (baseline_run_id) REFERENCES roottrail.benchmark_run (id)"
    )


def _benchmark_result() -> None:
    op.execute(
        """
        CREATE TABLE roottrail.benchmark_result (
            run_id uuid NOT NULL REFERENCES roottrail.benchmark_run (id),
            case_id uuid NOT NULL REFERENCES roottrail.benchmark_case (id),
            top1_match boolean,
            top3_match boolean,
            outcome text NOT NULL CHECK (length(btrim(outcome)) > 0),
            scoring jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(scoring) = 'object'),
            usage jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(usage) = 'object'),
            trace_ref text,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, case_id)
        )
        """
    )
    op.execute("CREATE INDEX benchmark_result_case_idx ON roottrail.benchmark_result (case_id)")
    op.execute("REVOKE UPDATE ON roottrail.benchmark_result FROM roottrail_app")
    op.execute(
        "CREATE TRIGGER benchmark_result_append_only BEFORE UPDATE "
        "ON roottrail.benchmark_result "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.reject_mutation()"
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
