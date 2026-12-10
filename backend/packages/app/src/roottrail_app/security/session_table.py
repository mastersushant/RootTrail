"""SQLAlchemy Core metadata of `roottrail.web_session` (revision 0006b_web_session).

The server-side login session of the OIDC BFF (research R14). It is owned by
`roottrail_app.security` and is not a domain entity (data-model.md "Python mapping"). It must match
the revision exactly.

The browser holds only the opaque session id in the session cookie (`__Host-roottrail_session`,
or `roottrail_session` in the local and test profiles); the table stores its SHA-256 (`id_hash`),
so a read of the table yields no usable session. A row is either a started login
(`LOGIN_PENDING`: OIDC `state`, `nonce` and PKCE verifier, bound to the browser by the login
cookie) or an authenticated session (`ACTIVE`: subject, groups, CSRF token hash, ID token for the
end-session `id_token_hint`).
"""

from typing import Final

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Index,
    MetaData,
    Table,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY

SCHEMA: Final = "roottrail"
STATUS_LOGIN_PENDING: Final = "LOGIN_PENDING"
STATUS_ACTIVE: Final = "ACTIVE"

metadata = MetaData(schema=SCHEMA)

web_session = Table(
    "web_session",
    metadata,
    Column("id_hash", Text, primary_key=True),
    Column("status", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("subject", Text, nullable=True),
    Column("display_name", Text, nullable=True),
    Column("groups", ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")),
    Column("csrf_token_hash", Text, nullable=True),
    Column("id_token", Text, nullable=True),
    Column("oidc_state", Text, nullable=True),
    Column("oidc_nonce", Text, nullable=True),
    Column("pkce_verifier", Text, nullable=True),
    Column("return_to", Text, nullable=True),
    CheckConstraint("char_length(id_hash) = 64", name="ck_web_session_id_hash"),
    CheckConstraint("status IN ('LOGIN_PENDING', 'ACTIVE')", name="ck_web_session_status"),
    CheckConstraint(
        "(status = 'ACTIVE' AND subject IS NOT NULL AND csrf_token_hash IS NOT NULL"
        " AND oidc_state IS NULL AND oidc_nonce IS NULL AND pkce_verifier IS NULL)"
        " OR (status = 'LOGIN_PENDING' AND subject IS NULL AND oidc_state IS NOT NULL"
        " AND oidc_nonce IS NOT NULL AND pkce_verifier IS NOT NULL)",
        name="ck_web_session_status_fields",
    ),
    CheckConstraint("expires_at > created_at", name="ck_web_session_expiry"),
    Index("ix_web_session_expires_at", "expires_at"),
)
