"""Worker calls: the API → worker hand-off of `/mcp` tool calls (plan P15, research R18, T052a).

Revision ID: 0006a
Revises: 0006
Create Date: 2026-12-10

`roottrail-api` inserts a `PENDING` row and sends `NOTIFY roottrail_worker_call`; `roottrail-worker`
claims rows with `FOR UPDATE SKIP LOCKED`, stores the redacted, capped result and sends
`NOTIFY roottrail_worker_call_done` with the id (data-model.md "WorkerCall"). Rows are short-lived:
the retention task deletes completed rows older than `roottrail.worker-call.retention-hours`.
`roottrail_app` gets DML through the default privileges of revision 0001; nothing else is granted.
The SQLAlchemy metadata in `roottrail_app.workercall.tables` must match this revision.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006a"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        r"""
        CREATE TABLE roottrail.worker_call (
            id uuid PRIMARY KEY,
            kind text NOT NULL CHECK (kind IN ('MCP_TOOL_CALL')),
            status text NOT NULL DEFAULT 'PENDING'
                CHECK (status IN
                    ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED', 'TIMED_OUT')),
            requested_by text NOT NULL CHECK (length(requested_by) > 0),
            requested_groups text[] NOT NULL DEFAULT '{}'
                CHECK (array_position(requested_groups, NULL) IS NULL),
            service_id uuid REFERENCES roottrail.service (id) ON DELETE CASCADE,
            investigation_id uuid REFERENCES roottrail.investigation (id) ON DELETE CASCADE,
            tool text CHECK (length(tool) > 0),
            request jsonb NOT NULL CHECK (jsonb_typeof(request) = 'object'),
            result jsonb,
            error_code text CHECK (length(error_code) > 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            deadline_at timestamptz NOT NULL,
            started_at timestamptz,
            completed_at timestamptz,
            lease_owner text CHECK (length(lease_owner) > 0),
            CONSTRAINT worker_call_deadline_after_created CHECK (deadline_at > created_at),
            CONSTRAINT worker_call_mcp_fields
                CHECK (kind <> 'MCP_TOOL_CALL' OR (service_id IS NOT NULL AND tool IS NOT NULL)),
            CONSTRAINT worker_call_status_fields CHECK (
                (status = 'PENDING' AND started_at IS NULL AND completed_at IS NULL
                    AND lease_owner IS NULL AND result IS NULL AND error_code IS NULL)
                OR (status = 'RUNNING' AND started_at IS NOT NULL AND completed_at IS NULL
                    AND lease_owner IS NOT NULL AND result IS NULL AND error_code IS NULL)
                OR (status = 'SUCCEEDED' AND completed_at IS NOT NULL AND result IS NOT NULL
                    AND error_code IS NULL)
                OR (status = 'FAILED' AND completed_at IS NOT NULL AND result IS NULL
                    AND error_code IS NOT NULL)
                OR (status IN ('CANCELLED', 'TIMED_OUT') AND completed_at IS NOT NULL
                    AND result IS NULL)
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX worker_call_pending_idx ON roottrail.worker_call (kind, created_at) "
        "WHERE status = 'PENDING'"
    )
    op.execute(
        "CREATE INDEX worker_call_adhoc_budget_idx "
        "ON roottrail.worker_call (requested_by, service_id, created_at) "
        "WHERE kind = 'MCP_TOOL_CALL' AND investigation_id IS NULL"
    )
    op.execute("CREATE INDEX worker_call_completed_idx ON roottrail.worker_call (completed_at)")


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
