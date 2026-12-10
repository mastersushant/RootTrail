# ADR-005: Alembic versioned migrations with plain SQL

- **Status**: Accepted
- **Date**: 2026-12-09 (tool choice updated to Alembic with the Python switch, 2026-12-10)
- **Deciders**: Product owner
- **Covers**: R9; constitution Engineering Standards (Data: versioned migrations)
- **Relations**: Extended by ADR-010; technology part superseded by ADR-022 (the Java plan used
  Flyway)

## Context

The constitution requires every schema change to go through versioned migrations. The schema
depends on PostgreSQL-specific DDL: the `vector` extension, HNSW indexes, declarative
partitioning, triggers, `REVOKE` and roles. The runtime role must not hold DDL rights.

## Decision

- **Alembic**, revisions written as explicit SQL (`op.execute(...)` with hand-written DDL);
  autogenerate only as a local drafting aid checked by a reviewer, never in CI.
- All revisions live in `backend/packages/app/migrations` (`env.py` + `versions/`, packaged in the
  `roottrail-app` wheel as `roottrail_app/migrations`; `script_location` in the root
  `pyproject.toml` `[tool.alembic]`). One linear revision chain; CI fails on multiple heads. Other
  packages own no migrations.
- `env.py` imports only Alembic and SQLAlchemy, never `roottrail_app` modules, so the release-gate
  harness can run the packaged revisions without application code.
- Migrations run only in the Helm hook Job (ADR-010) as `roottrail_migrator`; at start-up
  `roottrail-api` and `roottrail-worker` only check that `alembic current` equals the head shipped
  in their image and refuse to start otherwise. The runtime role `roottrail_app` has DML only and no
  `UPDATE`/`DELETE` on the append-only trace and audit tables; migrations grant those privileges.
- Revision 0001 keeps `CREATE EXTENSION IF NOT EXISTS vector` only as a no-op check; the extension
  is created by the cluster bootstrap because no RootTrail role is a superuser.

## Consequences

### Positive

- Same Python image and toolchain as the app; no second runtime.
- Plain SQL per revision keeps PostgreSQL features explicit; testcontainers tests run the same
  `alembic upgrade head` against a real Postgres.

### Negative

- Hand-written DDL needs careful review; no autogenerate safety net in CI.

## Alternatives considered

- *Flyway via a JVM sidecar or separate migration image*: rejected; it would bring a JVM back into
  the build and image set only for migrations, and Alembic covers the same plain-SQL versioning.
- *yoyo-migrations*: rejected; smaller community, no SQLAlchemy integration, weaker tooling for
  heads/branches and current-revision checks.
- *Raw SQL scripts with a hand-rolled runner*: rejected; we would re-implement version tracking,
  locking and the `current == head` check.
- *Liquibase*: rejected; changelogs abstract away the Postgres-specific features we need.
- *`metadata.create_all()` at start-up*: rejected; not versioned (violates the constitution) and
  needs DDL rights at runtime.

## References

- [research.md R9](../../specs/001-investigate-mvp/research.md#r9-database-migration-tool)
- [plan.md, P4](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [Constitution, Engineering Standards](../../.specify/memory/constitution.md#engineering-standards)
- ADR-010, ADR-022
