"""Configuration: `service`, `service_data_source`, `alert_routing_rule`, `kill_switch`.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10

Enum columns are `text` + `CHECK` (values from data-model.md; the domain StrEnums must match, which
`tests/integration/db/test_schema_enums.py` checks). Rules that depend on configurable settings
(budget minimums derived from the reserves, at least one METRICS and one LOGS source to enable a
service) are validated by the application; the constraints here are the fixed ones.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        r"""
        CREATE TABLE roottrail.service (
            id uuid PRIMARY KEY,
            key text NOT NULL UNIQUE CHECK (key ~ '^[a-z0-9-]{2,63}$'),
            display_name text NOT NULL CHECK (length(btrim(display_name)) > 0),
            posting_mode text NOT NULL DEFAULT 'SHADOW'
                CHECK (posting_mode IN ('SHADOW', 'ASSIST')),
            shadow_channel_ref text NOT NULL CHECK (length(shadow_channel_ref) > 0),
            incident_channel_ref text CHECK (length(incident_channel_ref) > 0),
            budget_wall_clock_s integer NOT NULL DEFAULT 480
                CHECK (budget_wall_clock_s BETWEEN 180 AND 900),
            budget_max_tokens integer NOT NULL CHECK (budget_max_tokens > 0),
            budget_max_tool_calls integer NOT NULL CHECK (budget_max_tool_calls >= 4),
            budget_max_rounds integer NOT NULL DEFAULT 3 CHECK (budget_max_rounds BETWEEN 1 AND 5),
            correlation_window_s integer NOT NULL DEFAULT 600 CHECK (correlation_window_s > 0),
            confidence_threshold numeric(3, 2) NOT NULL DEFAULT 0.50
                CHECK (confidence_threshold BETWEEN 0.10 AND 0.95),
            lookback_telemetry_min integer NOT NULL DEFAULT 60 CHECK (lookback_telemetry_min > 0),
            lookback_changes_h integer NOT NULL DEFAULT 24 CHECK (lookback_changes_h > 0),
            redaction_profile jsonb NOT NULL DEFAULT '{}'::jsonb
                CHECK (jsonb_typeof(redaction_profile) = 'object'),
            owning_groups text[] NOT NULL DEFAULT '{}'
                CHECK (array_position(owning_groups, NULL) IS NULL),
            max_investigations_per_hour integer NOT NULL DEFAULT 20
                CHECK (max_investigations_per_hour BETWEEN 1 AND 200),
            enabled boolean NOT NULL DEFAULT false,
            version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT service_assist_needs_incident_channel
                CHECK (posting_mode <> 'ASSIST' OR incident_channel_ref IS NOT NULL),
            CONSTRAINT service_enabled_needs_owning_group
                CHECK (NOT enabled OR cardinality(owning_groups) >= 1)
        )
        """
    )

    op.execute(
        r"""
        CREATE TABLE roottrail.service_data_source (
            id uuid PRIMARY KEY,
            service_id uuid NOT NULL REFERENCES roottrail.service (id) ON DELETE CASCADE,
            kind text NOT NULL CHECK (kind IN ('METRICS', 'LOGS', 'KUBERNETES', 'GIT')),
            connector_type text NOT NULL
                CHECK (connector_type IN
                    ('prometheus', 'elasticsearch', 'opensearch', 'kubernetes', 'git')),
            -- The name of a connection defined in Helm values; credentials are never stored here,
            -- so no URL, user info or secret syntax is accepted.
            connection_ref text NOT NULL
                CHECK (connection_ref ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$'),
            scope jsonb NOT NULL CHECK (jsonb_typeof(scope) = 'object'),
            link_template text,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT service_data_source_kind_matches_connector CHECK (
                (kind = 'METRICS' AND connector_type = 'prometheus')
                OR (kind = 'LOGS' AND connector_type IN ('elasticsearch', 'opensearch'))
                OR (kind = 'KUBERNETES' AND connector_type = 'kubernetes')
                OR (kind = 'GIT' AND connector_type = 'git')
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX service_data_source_service_idx ON roottrail.service_data_source (service_id)"
    )

    op.execute(
        """
        CREATE TABLE roottrail.alert_routing_rule (
            id uuid PRIMARY KEY,
            service_id uuid NOT NULL REFERENCES roottrail.service (id) ON DELETE CASCADE,
            priority integer NOT NULL CHECK (priority BETWEEN 0 AND 10000),
            source_type text CHECK (source_type IN ('ALERTMANAGER', 'GRAFANA')),
            matchers jsonb NOT NULL CHECK (jsonb_typeof(matchers) = 'array'),
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX alert_routing_rule_priority_idx "
        "ON roottrail.alert_routing_rule (priority, service_id)"
    )

    op.execute(
        r"""
        CREATE TABLE roottrail.kill_switch (
            scope text PRIMARY KEY CHECK (
                scope = 'GLOBAL'
                OR scope ~ '^SERVICE:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
            ),
            active boolean NOT NULL DEFAULT false,
            reason text,
            changed_by text NOT NULL,
            changed_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    # The global switch always has a row, so "no row" never has to be interpreted (R11, FR-038).
    op.execute(
        "INSERT INTO roottrail.kill_switch (scope, active, reason, changed_by) "
        "VALUES ('GLOBAL', false, NULL, 'system')"
    )
    # The global row is never deleted (only toggled).
    op.execute(
        """
        CREATE FUNCTION roottrail.keep_global_kill_switch() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.scope = 'GLOBAL' THEN
                RAISE EXCEPTION 'the GLOBAL kill switch row cannot be deleted';
            END IF;
            RETURN OLD;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER kill_switch_keep_global BEFORE DELETE ON roottrail.kill_switch "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.keep_global_kill_switch()"
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
