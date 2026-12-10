# ADR-010: In-namespace CloudNativePG Postgres; migrations only in the Helm hook Job

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: P1, P4; R9; constitution Principle I and Engineering Standards (Data, Deployment)
- **Relations**: Extends ADR-005

## Context

RootTrail needs PostgreSQL with pgvector inside our boundary, highly available and backed up. No
RootTrail role may be a superuser, the runtime role must have no DDL rights, and replicas must not
race to migrate at start-up.

## Decision

- **P1**: PostgreSQL + pgvector is provisioned in-cluster by the **CloudNativePG (CNPG)
  operator** in the RootTrail namespace: HA cluster `roottrail-db` (1 primary + 2 replicas),
  `ScheduledBackup`, pgvector-enabled image. The operator is a cluster prerequisite.
- The cluster bootstrap creates the `vector` extension (`postInitApplicationSQL` on `roottrail`
  and `postInitTemplateSQL` on `template1`, so release-gate scratch databases inherit it).
- DB roles are CNPG managed roles. CNPG does not generate their passwords: the chart creates one
  basic-auth Secret per role (`roottrail-db-<role>`, random alphanumeric password kept across
  upgrades through Helm `lookup`) unless `database.roles.<role>.existingSecret` names one:
  - `roottrail_migrator`: DDL, schema owner, used only by the migration Job;
  - `roottrail_app`: runtime, DML only, no DDL; also used by the eval, release-gate and
    memory-promotion Jobs;
  - `roottrail_retention`: partition drop and purge, only the worker's `TraceRetentionPurger` pool;
  - `roottrail_gate`: `CREATEDB` for release-gate scratch databases only, no rights on `roottrail`;
  - `roottrail_auditor`: `SELECT` only on the sampled content tables, only the content-audit
    CronJob (added with P16, ADR-025).
- **P4**: migrations run only in a Helm `post-install,pre-upgrade` hook Job `roottrail-migrate`
  (backend image running `roottrail-worker job migrate`, i.e. `alembic upgrade head`), never at
  process start. All revisions are in `backend/packages/app/migrations/versions/`.
  `roottrail-api` and `roottrail-worker` only validate the schema version.
- **Hook events** (amended 2026-12-10, Phase 2): `post-install,pre-upgrade`, not `pre-install`.
  A `pre-install` hook runs before the CNPG `Cluster` and the role Secrets of the same release
  exist, so a first install could never migrate. The first install migrates after the release
  resources are created (API and worker stay unready until the schema is at head); every upgrade
  migrates before new pods roll. A first install must not use `helm install --wait`: install,
  then wait for `job/roottrail-migrate` to complete and for the Deployments' rollout.

## Consequences

### Positive

- Database, backups and roles are declared in the chart and stay in our namespace.
- Least privilege per process and Job; no runtime DDL; no start-up migration races.

### Negative

- The CNPG operator is a cluster prerequisite owned outside the RootTrail chart.
- An upgrade blocks on the hook Job; a failed migration fails the Helm release.
- The first install cannot use `helm install --wait`; the API and worker are briefly unready
  until the post-install migration completes.

## Alternatives considered

The plan records no alternatives for P1 and P4 beyond those of ADR-005 (in particular
*`metadata.create_all()` at start-up*: rejected; not versioned and needs DDL rights at runtime).

## References

- [plan.md, P1 and P4](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [research.md R9](../../specs/001-investigate-mvp/research.md#r9-database-migration-tool)
- [research.md R16, R17, R26](../../specs/001-investigate-mvp/research.md#r16-retention-and-purge-fr-026-sc-011)
- [Constitution, Principle I](../../.specify/memory/constitution.md#i-our-cloud-our-data)
- ADR-005, ADR-025
