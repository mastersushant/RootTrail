"""Runtime: `investigation` and `alert` with their constraints and indexes.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-10

`roottrail_retention` may UPDATE `investigation` (tombstones, `status = 'PURGED'`) and DELETE
`alert` rows (row-wise 1-year purge, R16); investigations themselves are never deleted.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        r"""
        CREATE TABLE roottrail.investigation (
            id uuid PRIMARY KEY,
            service_id uuid NOT NULL REFERENCES roottrail.service (id),
            status text NOT NULL CHECK (status IN (
                'RECEIVED', 'QUEUED', 'RUNNING', 'REPORTING', 'COMPLETED', 'HALTED', 'FAILED',
                'NOT_INVESTIGATED', 'PURGED'
            )),
            outcome text CHECK (outcome IN (
                'RCA', 'INSUFFICIENT_EVIDENCE', 'PARTIAL_BUDGET', 'FAILED'
            )),
            not_investigated_reason text CHECK (not_investigated_reason IN ('STOPPED', 'CAPPED')),
            verification_status text CHECK (verification_status IN (
                'VERIFIED', 'UNVERIFIED_KILL_SWITCH', 'UNVERIFIED_DEADLINE', 'NOT_APPLICABLE'
            )),
            excluded_from_accuracy boolean NOT NULL DEFAULT false,
            severity_rank smallint NOT NULL CHECK (severity_rank BETWEEN 1 AND 5),
            group_opened_at timestamptz NOT NULL,
            first_alert_at timestamptz NOT NULL,
            queued_at timestamptz,
            started_at timestamptz,
            completed_at timestamptz,
            lease_owner text,
            lease_expires_at timestamptz,
            budget_snapshot jsonb CHECK (jsonb_typeof(budget_snapshot) = 'object'),
            usage jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(usage) = 'object'),
            exhausted_limit text CHECK (exhausted_limit IN ('WALL_CLOCK', 'TOKENS', 'TOOL_CALLS')),
            limitations jsonb NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(limitations) = 'array'),
            auto_resolved boolean NOT NULL DEFAULT false,
            follow_up_of uuid REFERENCES roottrail.investigation (id),
            model_routing_version text,
            otel_trace_id text,
            acknowledged_at timestamptz,
            ack_source text CHECK (ack_source IN (
                'ALERTMANAGER_SILENCE', 'MATTERMOST_ACKNOWLEDGE', 'ROOTTRAIL_ACTION'
            )),
            acknowledged_by text,
            human_action_at timestamptz,
            human_action_source text CHECK (human_action_source IN (
                'MATTERMOST_ACKNOWLEDGE', 'ROOTTRAIL_ACTION'
            )),
            human_action_by text,
            resolver text,
            reminder_sent_at timestamptz,
            purged_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT investigation_reason_only_when_not_investigated CHECK (
                (status = 'NOT_INVESTIGATED') = (not_investigated_reason IS NOT NULL)
                OR (status = 'PURGED')
            ),
            CONSTRAINT investigation_excluded_iff_unverified CHECK (
                excluded_from_accuracy = coalesce(
                    verification_status IN ('UNVERIFIED_KILL_SWITCH', 'UNVERIFIED_DEADLINE'), false
                )
            ),
            CONSTRAINT investigation_outcome_only_when_ended CHECK (
                outcome IS NULL OR status IN ('COMPLETED', 'HALTED', 'FAILED', 'PURGED')
            ),
            CONSTRAINT investigation_lease_complete CHECK (
                (lease_owner IS NULL) = (lease_expires_at IS NULL)
            ),
            CONSTRAINT investigation_ack_complete CHECK (
                (acknowledged_at IS NULL) = (ack_source IS NULL)
            ),
            CONSTRAINT investigation_human_action_complete CHECK (
                (human_action_at IS NULL) = (human_action_source IS NULL)
            ),
            CONSTRAINT investigation_purged_marker CHECK (
                (status = 'PURGED') = (purged_at IS NOT NULL)
            ),
            CONSTRAINT investigation_not_own_follow_up CHECK (follow_up_of <> id)
        )
        """
    )
    # Queue order (FR-018, R12) and the list/filter view (FR-024).
    op.execute(
        "CREATE INDEX investigation_queue_idx "
        "ON roottrail.investigation (status, severity_rank, first_alert_at)"
    )
    op.execute(
        "CREATE INDEX investigation_service_started_idx "
        "ON roottrail.investigation (service_id, started_at DESC)"
    )
    # Expired-lease recovery (R12).
    op.execute(
        "CREATE INDEX investigation_lease_idx ON roottrail.investigation (lease_expires_at) "
        "WHERE status IN ('RUNNING', 'REPORTING')"
    )
    op.execute(
        "CREATE INDEX investigation_follow_up_idx ON roottrail.investigation (follow_up_of) "
        "WHERE follow_up_of IS NOT NULL"
    )

    op.execute(
        r"""
        CREATE TABLE roottrail.alert (
            id uuid PRIMARY KEY,
            alert_key char(64) NOT NULL CHECK (alert_key ~ '^[0-9a-f]{64}$'),
            source_type text NOT NULL CHECK (source_type IN ('ALERTMANAGER', 'GRAFANA')),
            source_instance text NOT NULL CHECK (length(source_instance) > 0),
            source_fingerprint text,
            investigation_id uuid REFERENCES roottrail.investigation (id),
            service_id uuid REFERENCES roottrail.service (id),
            name text NOT NULL,
            severity text NOT NULL
                CHECK (severity IN ('CRITICAL', 'HIGH', 'WARNING', 'INFO', 'UNKNOWN')),
            severity_rank smallint NOT NULL CHECK (severity_rank BETWEEN 1 AND 5),
            labels jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(labels) = 'object'),
            annotations jsonb NOT NULL DEFAULT '{}'::jsonb
                CHECK (jsonb_typeof(annotations) = 'object'),
            status text NOT NULL CHECK (status IN ('FIRING', 'RESOLVED')),
            starts_at timestamptz NOT NULL,
            ends_at timestamptz,
            first_received_at timestamptz NOT NULL,
            last_seen_at timestamptz NOT NULL,
            dedup_open boolean NOT NULL DEFAULT true,
            notification_count integer NOT NULL DEFAULT 1 CHECK (notification_count >= 1),
            source_url text,
            membership text CHECK (membership IN ('PRIMARY', 'CORRELATED', 'LATE')),
            intake_disposition text NOT NULL CHECK (intake_disposition IN (
                'INVESTIGATED', 'NOT_ONBOARDED', 'STOPPED', 'CAPPED', 'RATE_LIMITED'
            )),
            silenced_at timestamptz,
            silence_ref text,
            acknowledged_at timestamptz,
            ack_source text CHECK (ack_source IN (
                'ALERTMANAGER_SILENCE', 'MATTERMOST_ACKNOWLEDGE', 'ROOTTRAIL_ACTION'
            )),
            acknowledged_by text,
            CONSTRAINT alert_severity_rank_matches CHECK (
                severity_rank = CASE severity
                    WHEN 'CRITICAL' THEN 1 WHEN 'HIGH' THEN 2 WHEN 'WARNING' THEN 3
                    WHEN 'INFO' THEN 4 ELSE 5 END
            ),
            -- Not onboarded (incl. unrouted) alerts get no investigation, nor do rate-limited ones
            -- (alert-source flood guard, service set); every other disposition belongs to an
            -- investigation of an onboarded service (FR-003).
            CONSTRAINT alert_disposition_matches_investigation CHECK (
                (intake_disposition = 'NOT_ONBOARDED' AND investigation_id IS NULL)
                OR (intake_disposition = 'RATE_LIMITED'
                    AND investigation_id IS NULL AND service_id IS NOT NULL)
                OR (intake_disposition NOT IN ('NOT_ONBOARDED', 'RATE_LIMITED')
                    AND investigation_id IS NOT NULL AND service_id IS NOT NULL)
            ),
            CONSTRAINT alert_membership_with_investigation CHECK (
                (membership IS NULL) = (investigation_id IS NULL)
            ),
            CONSTRAINT alert_ack_complete CHECK ((acknowledged_at IS NULL) = (ack_source IS NULL)),
            CONSTRAINT alert_silence_complete CHECK ((silenced_at IS NULL) = (silence_ref IS NULL)),
            CONSTRAINT alert_seen_order CHECK (last_seen_at >= first_received_at)
        )
        """
    )
    # Canonical dedup scope of alert_key (R4).
    op.execute(
        "CREATE UNIQUE INDEX alert_key_open_uidx ON roottrail.alert (alert_key) WHERE dedup_open"
    )
    op.execute(
        "CREATE INDEX alert_service_received_idx ON roottrail.alert (service_id, first_received_at)"
    )
    # Per-source flood guard: new investigations per rolling hour (security review M3).
    op.execute(
        "CREATE INDEX alert_source_primary_idx "
        "ON roottrail.alert (source_instance, first_received_at) WHERE membership = 'PRIMARY'"
    )
    # Silence poller (R20).
    op.execute(
        "CREATE INDEX alert_unsilenced_idx ON roottrail.alert (source_instance, first_received_at) "
        "WHERE silenced_at IS NULL"
    )
    op.execute(
        "CREATE INDEX alert_investigation_idx ON roottrail.alert (investigation_id) "
        "WHERE investigation_id IS NOT NULL"
    )

    # Retention: tombstones for investigations, row-wise purge of alerts (R16).
    op.execute("GRANT SELECT, UPDATE ON roottrail.investigation TO roottrail_retention")
    op.execute("GRANT SELECT, DELETE ON roottrail.alert TO roottrail_retention")


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
