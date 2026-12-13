"""Assist-gate waivers (US4, FR-045, research R24, plan P14, P19, T150b).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-11

`assist_gate_waiver` holds the time-limited, dual-approval exceptions to the SHADOW -> ASSIST
accuracy gate (data-model.md `AssistGateWaiver`). The first approval creates a `PENDING_APPROVAL`
row; the approval of the other approver group, by a different user, makes it `ACTIVE` with
`expires_at` and the gate figures at activation. `roottrail-worker`'s expiry task sets it `EXPIRED`
after `expires_at`, a renewal sets it `SUPERSEDED` (`end_reason` = the renewing waiver's id), and a
half-approved waiver is `CANCELLED` (`PENDING_TIMEOUT`) after the pending timeout.

- At most one `PENDING_APPROVAL` and one `ACTIVE` waiver per service (two partial unique indexes);
  a renewal may be pending while a waiver is active.
- The expiry task finds due waivers through the partial index on `expires_at` of `ACTIVE` rows.
- `approvals` is `[{subject, group, reason, at}]` with one or two entries; reasons are redacted.
- Rows are kept (no DELETE for `roottrail_app`; `roottrail_retention` gets nothing). The app may
  update only the lifecycle columns, and an ended waiver (`EXPIRED`, `SUPERSEDED`, `CANCELLED`)
  is never changed again, not even by the owner.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE roottrail.assist_gate_waiver (
            id uuid PRIMARY KEY,
            service_id uuid NOT NULL REFERENCES roottrail.service (id),
            status text NOT NULL DEFAULT 'PENDING_APPROVAL'
                CONSTRAINT assist_gate_waiver_status_check CHECK (status IN (
                    'PENDING_APPROVAL', 'ACTIVE', 'EXPIRED', 'SUPERSEDED', 'CANCELLED'
                )),
            approvals jsonb NOT NULL
                CHECK (jsonb_typeof(approvals) = 'array'
                       AND jsonb_array_length(approvals) BETWEEN 1 AND 2),
            requested_at timestamptz NOT NULL,
            activated_at timestamptz,
            expires_at timestamptz,
            gate_figures jsonb
                CHECK (gate_figures IS NULL OR jsonb_typeof(gate_figures) = 'object'),
            ended_at timestamptz,
            end_reason text CHECK (length(end_reason) BETWEEN 1 AND 64),
            CONSTRAINT assist_gate_waiver_activation CHECK (
                (status IN ('ACTIVE', 'EXPIRED', 'SUPERSEDED'))
                = (activated_at IS NOT NULL AND expires_at IS NOT NULL
                   AND gate_figures IS NOT NULL AND jsonb_array_length(approvals) = 2)
            ),
            CONSTRAINT assist_gate_waiver_expiry_after_activation
                CHECK (expires_at > activated_at),
            CONSTRAINT assist_gate_waiver_ended CHECK (
                (status IN ('EXPIRED', 'SUPERSEDED', 'CANCELLED'))
                = (ended_at IS NOT NULL AND end_reason IS NOT NULL)
            ),
            CONSTRAINT assist_gate_waiver_end_reason CHECK (
                (status <> 'EXPIRED' OR end_reason = 'EXPIRED')
                AND (status <> 'CANCELLED' OR end_reason = 'PENDING_TIMEOUT')
            )
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX assist_gate_waiver_one_pending_uidx "
        "ON roottrail.assist_gate_waiver (service_id) WHERE status = 'PENDING_APPROVAL'"
    )
    op.execute(
        "CREATE UNIQUE INDEX assist_gate_waiver_one_active_uidx "
        "ON roottrail.assist_gate_waiver (service_id) WHERE status = 'ACTIVE'"
    )
    op.execute(
        "CREATE INDEX assist_gate_waiver_expiry_idx "
        "ON roottrail.assist_gate_waiver (expires_at) WHERE status = 'ACTIVE'"
    )

    # An ended waiver is terminal (P19: a cancelled half-approval never becomes ACTIVE).
    op.execute(
        """
        CREATE FUNCTION roottrail.assist_gate_waiver_not_ended() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status IN ('EXPIRED', 'SUPERSEDED', 'CANCELLED') THEN
                RAISE EXCEPTION 'roottrail.assist_gate_waiver: an ended waiver is not changed';
            END IF;
            IF OLD.status = 'ACTIVE' AND NEW.status = 'PENDING_APPROVAL' THEN
                RAISE EXCEPTION 'roottrail.assist_gate_waiver: ACTIVE -> PENDING_APPROVAL';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER assist_gate_waiver_terminal BEFORE UPDATE ON roottrail.assist_gate_waiver "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.assist_gate_waiver_not_ended()"
    )
    op.execute(
        "CREATE TRIGGER assist_gate_waiver_no_truncate "
        "BEFORE TRUNCATE ON roottrail.assist_gate_waiver "
        "FOR EACH STATEMENT EXECUTE FUNCTION roottrail.reject_mutation()"
    )
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON roottrail.assist_gate_waiver FROM roottrail_app")
    op.execute(
        "GRANT UPDATE (status, approvals, activated_at, expires_at, gate_figures, ended_at, "
        "end_reason) ON roottrail.assist_gate_waiver TO roottrail_app"
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
