"""SQLAlchemy Core metadata of `roottrail.worker_call` (revision 0006a_worker_call).

Must match the revision; only the columns and the keys the queries need are declared here (the
CHECK constraints and partial indexes live in the revision).
"""

from typing import Final

from sqlalchemy import Column, DateTime, MetaData, Table, Text, Uuid
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

SCHEMA: Final = "roottrail"
WORKER_CALL_CHANNEL: Final = "roottrail_worker_call"
WORKER_CALL_DONE_CHANNEL: Final = "roottrail_worker_call_done"

metadata = MetaData(schema=SCHEMA)

worker_call = Table(
    "worker_call",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("kind", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("requested_by", Text, nullable=False),
    Column("requested_groups", ARRAY(Text), nullable=False),
    Column("service_id", Uuid, nullable=True),
    Column("investigation_id", Uuid, nullable=True),
    Column("tool", Text, nullable=True),
    Column("request", JSONB, nullable=False),
    Column("result", JSONB(none_as_null=True), nullable=True),
    Column("error_code", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("deadline_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    Column("lease_owner", Text, nullable=True),
)
