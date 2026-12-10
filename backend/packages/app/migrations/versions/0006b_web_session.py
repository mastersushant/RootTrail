"""Server-side login sessions of the OIDC BFF (research R14, plan P17, T049).

Revision ID: 0006b
Revises: 0006a
Create Date: 2026-12-10

Owned by `roottrail_app.security`, not a domain entity (data-model.md "Python mapping"). The browser
holds only the opaque session id (`__Host-roottrail_session` cookie, or `roottrail_session` in the
local and test profiles) or pending-login id (`__Host-roottrail_login`); rows are keyed by its
SHA-256, so a read of the table yields no usable session. A row is a started login
(`LOGIN_PENDING`: OIDC state, nonce and PKCE verifier) or an authenticated session (`ACTIVE`).
`roottrail_app` gets DML through the default privileges of revision 0001. The SQLAlchemy metadata
in `roottrail_app.security.session_table` must match this revision.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006b"
down_revision: str | None = "0006a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        r"""
        CREATE TABLE roottrail.web_session (
            id_hash text PRIMARY KEY,
            status text NOT NULL,
            created_at timestamptz NOT NULL,
            last_seen_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            subject text,
            display_name text,
            groups text[] NOT NULL DEFAULT '{}'::text[],
            csrf_token_hash text,
            id_token text,
            oidc_state text,
            oidc_nonce text,
            pkce_verifier text,
            return_to text,
            CONSTRAINT ck_web_session_id_hash CHECK (char_length(id_hash) = 64),
            CONSTRAINT ck_web_session_status CHECK (status IN ('LOGIN_PENDING', 'ACTIVE')),
            CONSTRAINT ck_web_session_status_fields CHECK (
                (status = 'ACTIVE' AND subject IS NOT NULL AND csrf_token_hash IS NOT NULL
                    AND oidc_state IS NULL AND oidc_nonce IS NULL AND pkce_verifier IS NULL)
                OR (status = 'LOGIN_PENDING' AND subject IS NULL AND oidc_state IS NOT NULL
                    AND oidc_nonce IS NOT NULL AND pkce_verifier IS NOT NULL)
            ),
            CONSTRAINT ck_web_session_expiry CHECK (expires_at > created_at)
        )
        """
    )
    op.execute("CREATE INDEX ix_web_session_expires_at ON roottrail.web_session (expires_at)")


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
