"""Append-only `trace_step` and `evidence_item`, weekly range-partitioned on `created_at`.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-10

Append-only (R10): `roottrail_app` has INSERT and SELECT only, and a `BEFORE UPDATE OR DELETE`
trigger (plus `BEFORE TRUNCATE`) raises for every role as a second guard. Rows leave only when the
retention role drops whole partitions (R16) through `roottrail.drop_partitions_before`; future
partitions are created by `roottrail.ensure_partitions`. Both functions are SECURITY DEFINER (owned
by the migrator, which owns the tables) and executable only by `roottrail_retention`; they accept
only the partitioned tables listed in `roottrail.partition_granularity` (weekly here, monthly
`audit_event` from revision 0005). `drop_partitions_before` also enforces each table's
migrator-owned `min_retention` floor (365 days: content retention, FR-026, and for `audit_event`
the minimum configurable audit-days, FR-035): a cutoff later than `now() - min_retention` raises,
so the retention role cannot drop recent data (nor the partition containing `now()`) whatever
cutoff it passes.
Partitions are named `<table>_pYYYYMMDD` (range start, UTC) and grant nothing: all access goes
through the parent, whose privileges are the ones checked.

Partitioned tables need the partition key in every unique constraint, so the primary keys are
`(investigation_id, seq, created_at)` and `(id, created_at)`, and `(investigation_id, label)` is
unique per partition; per-investigation uniqueness of `seq` and `label` across partitions is upheld
by the writers in `roottrail_safety.trace` (row lock per investigation, R10).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INITIAL_WEEKS_BEHIND = 1
INITIAL_WEEKS_AHEAD = 12


def upgrade() -> None:
    _partition_functions()

    op.execute(
        r"""
        CREATE TABLE roottrail.trace_step (
            investigation_id uuid NOT NULL REFERENCES roottrail.investigation (id),
            seq integer NOT NULL CHECK (seq >= 1),
            created_at timestamptz NOT NULL,
            phase text NOT NULL CHECK (phase IN (
                'CONTEXT', 'PLAN', 'GATHER', 'REFINE', 'HYPOTHESIZE', 'VERIFY', 'RANK', 'REPORT',
                'DELIVER', 'CONTROL'
            )),
            type text NOT NULL CHECK (type IN (
                'PROMPT', 'MODEL_RESPONSE', 'TOOL_CALL', 'TOOL_RESULT', 'POLICY_DECISION',
                'VERIFIER_FINDING', 'BUDGET_EVENT', 'KILL_SWITCH', 'INJECTION_FLAG', 'ERROR', 'NOTE'
            )),
            actor text NOT NULL CHECK (length(actor) > 0),
            model_profile text,
            model_name text,
            prompt_template_id text CHECK (prompt_template_id ~ '^[^@\s]+@[^@\s]+$'),
            content jsonb NOT NULL DEFAULT '{}'::jsonb,
            content_truncated boolean NOT NULL DEFAULT false,
            content_sha256 char(64) CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
            tokens_in integer NOT NULL DEFAULT 0 CHECK (tokens_in >= 0),
            tokens_out integer NOT NULL DEFAULT 0 CHECK (tokens_out >= 0),
            tool_calls integer NOT NULL DEFAULT 0 CHECK (tool_calls >= 0),
            duration_ms integer CHECK (duration_ms >= 0),
            cost_units numeric(18, 6) NOT NULL DEFAULT 0 CHECK (cost_units >= 0),
            evidence_id uuid,
            otel_span_id text,
            prev_hash char(64) CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
            hash char(64) NOT NULL CHECK (hash ~ '^[0-9a-f]{64}$'),
            PRIMARY KEY (investigation_id, seq, created_at),
            CONSTRAINT trace_step_truncation_hashed CHECK (
                NOT content_truncated OR content_sha256 IS NOT NULL
            ),
            CONSTRAINT trace_step_prompt_template CHECK (
                type <> 'PROMPT' OR prompt_template_id IS NOT NULL
            ),
            CONSTRAINT trace_step_chain_start CHECK ((seq = 1) OR (prev_hash IS NOT NULL))
        ) PARTITION BY RANGE (created_at)
        """
    )
    op.execute(
        "CREATE INDEX trace_step_evidence_idx ON roottrail.trace_step (evidence_id) "
        "WHERE evidence_id IS NOT NULL"
    )

    op.execute(
        r"""
        CREATE TABLE roottrail.evidence_item (
            id uuid NOT NULL,
            investigation_id uuid NOT NULL REFERENCES roottrail.investigation (id),
            label text NOT NULL CHECK (label ~ '^E[1-9][0-9]{0,5}$'),
            source_kind text NOT NULL CHECK (source_kind IN (
                'METRICS', 'LOGS', 'KUBERNETES', 'GIT', 'DEPLOY', 'ALERT'
            )),
            data_source_id uuid,
            query jsonb NOT NULL,
            time_from timestamptz,
            time_to timestamptz,
            status text NOT NULL CHECK (status IN (
                'OK', 'EMPTY', 'ERROR', 'TIMEOUT', 'REDACTION_FAILED', 'DENIED'
            )),
            -- Database backstops only; the application caps are smaller (connector-spi C8).
            result_summary text CHECK (length(result_summary) <= 16384),
            result_body text CHECK (octet_length(result_body) <= 4194304),
            result_sha256 char(64) CHECK (result_sha256 ~ '^[0-9a-f]{64}$'),
            source_link text,
            redaction_counts jsonb NOT NULL DEFAULT '{}'::jsonb
                CHECK (jsonb_typeof(redaction_counts) = 'object'),
            injection_suspected boolean NOT NULL DEFAULT false,
            created_at timestamptz NOT NULL,
            PRIMARY KEY (id, created_at),
            UNIQUE (investigation_id, label, created_at),
            CONSTRAINT evidence_item_time_order CHECK (
                time_from IS NULL OR time_to IS NULL OR time_from <= time_to
            ),
            CONSTRAINT evidence_item_body_hashed CHECK (
                result_body IS NULL OR result_sha256 IS NOT NULL
            )
        ) PARTITION BY RANGE (created_at)
        """
    )
    op.execute(
        "CREATE INDEX evidence_item_investigation_idx "
        "ON roottrail.evidence_item (investigation_id, label)"
    )

    for table in ("trace_step", "evidence_item"):
        _append_only(table)
        op.execute(
            f"SELECT roottrail.ensure_partitions('{table}', "
            f"now() - interval '{INITIAL_WEEKS_BEHIND} weeks', "
            f"now() + interval '{INITIAL_WEEKS_AHEAD} weeks')"
        )


def _append_only(table: str) -> None:
    op.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON roottrail.{table} FROM roottrail_app")
    op.execute(f"GRANT SELECT ON roottrail.{table} TO roottrail_retention")
    op.execute(
        f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON roottrail.{table} "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.reject_mutation()"
    )
    op.execute(
        f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON roottrail.{table} "
        "FOR EACH STATEMENT EXECUTE FUNCTION roottrail.reject_mutation()"
    )


def _partition_functions() -> None:
    op.execute(
        """
        CREATE TABLE roottrail.partition_granularity (
            table_name text PRIMARY KEY,
            granularity text NOT NULL CHECK (granularity IN ('week', 'month')),
            -- Floor for drop_partitions_before; only the migrator (owner) can change it.
            min_retention interval NOT NULL CHECK (min_retention >= interval '365 days')
        )
        """
    )
    op.execute("REVOKE ALL ON roottrail.partition_granularity FROM roottrail_app")
    op.execute("GRANT SELECT ON roottrail.partition_granularity TO roottrail_retention")
    op.execute(
        "INSERT INTO roottrail.partition_granularity (table_name, granularity, min_retention) "
        "VALUES ('trace_step', 'week', interval '365 days'), "
        "('evidence_item', 'week', interval '365 days')"
    )

    # Creates the missing partitions covering [p_from, p_to); returns how many it created.
    op.execute(
        r"""
        CREATE FUNCTION roottrail.ensure_partitions(
            p_table text, p_from timestamptz, p_to timestamptz
        ) RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            v_unit text;
            v_step interval;
            v_start timestamptz;
            v_end timestamptz;
            v_name text;
            v_created integer := 0;
        BEGIN
            SELECT granularity INTO v_unit
              FROM roottrail.partition_granularity WHERE table_name = p_table;
            IF v_unit IS NULL THEN
                RAISE EXCEPTION 'roottrail.% is not a managed partitioned table', p_table;
            END IF;
            IF p_to <= p_from OR p_to - p_from > interval '3 years' THEN
                RAISE EXCEPTION 'invalid partition range [%, %)', p_from, p_to;
            END IF;
            v_step := CASE v_unit WHEN 'week' THEN interval '1 week' ELSE interval '1 month' END;
            v_start := date_trunc(v_unit, p_from AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
            WHILE v_start < p_to LOOP
                v_end := ((v_start AT TIME ZONE 'UTC') + v_step) AT TIME ZONE 'UTC';
                v_name := format(
                    '%s_p%s', p_table, to_char(v_start AT TIME ZONE 'UTC', 'YYYYMMDD')
                );
                IF to_regclass(format('roottrail.%I', v_name)) IS NULL THEN
                    EXECUTE format(
                        'CREATE TABLE roottrail.%I PARTITION OF roottrail.%I '
                        'FOR VALUES FROM (%L) TO (%L)',
                        v_name, p_table, v_start, v_end
                    );
                    -- Access only through the parent (whose grants are checked).
                    EXECUTE format(
                        'REVOKE ALL ON roottrail.%I FROM roottrail_app, roottrail_retention',
                        v_name
                    );
                    v_created := v_created + 1;
                END IF;
                v_start := v_end;
            END LOOP;
            RETURN v_created;
        END
        $$
        """
    )

    # Drops every partition whose range ends at or before p_cutoff; returns the dropped ranges.
    # Raises when p_cutoff is later than now() - min_retention (the table's migrator-owned floor),
    # so the retention role can never drop recent data, and never the partition containing now().
    # Row counts and the last hash for the RETENTION_PURGE anchor are read by the caller first.
    op.execute(
        r"""
        CREATE FUNCTION roottrail.drop_partitions_before(p_table text, p_cutoff timestamptz)
        RETURNS TABLE (partition_name text, range_start timestamptz, range_end timestamptz)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            v_unit text;
            v_min interval;
            v_step interval;
            v_child record;
        BEGIN
            SELECT granularity, min_retention INTO v_unit, v_min
              FROM roottrail.partition_granularity WHERE table_name = p_table;
            IF v_unit IS NULL THEN
                RAISE EXCEPTION 'roottrail.% is not a managed partitioned table', p_table;
            END IF;
            IF p_cutoff IS NULL OR p_cutoff > now() - v_min THEN
                RAISE EXCEPTION 'cutoff % for roottrail.% violates its minimum retention of %',
                    p_cutoff, p_table, v_min;
            END IF;
            v_step := CASE v_unit WHEN 'week' THEN interval '1 week' ELSE interval '1 month' END;
            FOR v_child IN
                SELECT c.relname
                  FROM pg_inherits i
                  JOIN pg_class c ON c.oid = i.inhrelid
                  JOIN pg_class p ON p.oid = i.inhparent
                  JOIN pg_namespace n ON n.oid = p.relnamespace
                 WHERE n.nspname = 'roottrail' AND p.relname = p_table
                   AND c.relname ~ ('^' || p_table || '_p[0-9]{8}$')
                 ORDER BY c.relname
            LOOP
                range_start := to_date(right(v_child.relname, 8), 'YYYYMMDD')::timestamp
                               AT TIME ZONE 'UTC';
                range_end := ((range_start AT TIME ZONE 'UTC') + v_step) AT TIME ZONE 'UTC';
                IF range_end <= p_cutoff AND range_end <= now() THEN
                    partition_name := v_child.relname;
                    EXECUTE format('DROP TABLE roottrail.%I', v_child.relname);
                    RETURN NEXT;
                END IF;
            END LOOP;
        END
        $$
        """
    )
    for signature in (
        "roottrail.ensure_partitions(text, timestamptz, timestamptz)",
        "roottrail.drop_partitions_before(text, timestamptz)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO roottrail_retention")


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
