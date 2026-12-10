# ADR-004: PostgreSQL for the work queue, kill-switch signalling and the append-only trace

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: R12, R11, R10; FR-017, FR-018, FR-025, FR-026, FR-035; constitution Principle VII
  (Full audit, Kill switch)
- **Relations**: Extended by ADR-015 (fail-closed kill switch); related: ADR-024 (`worker_call`
  queue)

## Context

Investigations must be queued by severity then age with a concurrency limit (FR-018), halted
within 10 s by a kill switch without a deployment (FR-017), and recorded in an immutable,
replayable trace (FR-026, Principle VII). PostgreSQL + pgvector is already the system of record;
the constitution asks for new infrastructure to be justified.

## Decision

- **Queue**: the `investigation` table. Workers claim with `SELECT ... WHERE status='QUEUED' AND
  NOT halted ORDER BY severity_rank, first_alert_at FOR UPDATE SKIP LOCKED LIMIT 1`, set
  `RUNNING`, `lease_owner`, `lease_expires_at` (heartbeat every 10 s). Global concurrency
  (default 10) is a counting check under an advisory lock. Expired leases are re-queued once, then
  failed. `NOTIFY` wakes the worker, with a short poll fallback. Only `roottrail-worker` claims and
  runs investigations; `roottrail-api` enqueues inside the intake transaction.
- **Kill-switch signalling**: `kill_switch` table (scope `GLOBAL` or `SERVICE:<id>`). Activation
  writes the row and an `audit_event` and issues `NOTIFY roottrail_kill_switch`; every API and
  worker replica `LISTEN`s on a dedicated psycopg 3 connection with a 2 s polling fallback.
  Enforcement: no dequeue, intake records alerts as `NOT_INVESTIGATED_STOPPED`, a check before
  every model and connector call, and cancellation of running investigations (finalised `HALTED`,
  partial RCA shown only in the UI). The `roottrail-eval` Jobs use the same guard.
- **Trace**: append-only `trace_step` table as the system of record. `roottrail_app` has `INSERT,
  SELECT` only on `trace_step`, `audit_event`, `grade`, `evidence_item`; a `BEFORE UPDATE OR
  DELETE` trigger is a second guard. Rows carry a gap-free `seq` and `hash = sha256(prev_hash ||
  canonical_json(row))`. `trace_step` and `evidence_item` are partitioned weekly, `audit_event`
  monthly. Only `roottrail_safety.trace` writes these tables. OpenTelemetry carries operational
  telemetry only (ids, model, tokens, durations; never content), linked by `otel_trace_id`.

## Consequences

### Positive

- No new broker or coordination component; priority ordering is one `ORDER BY`.
- Kill-switch propagation is sub-second in the normal path; worst case is poll interval plus one
  in-flight call cancellation, well under 10 s.
- Grants, triggers and the hash chain give tamper evidence and replay.

### Negative

- Queue throughput and notification delivery depend on the database; a dropped `LISTEN`
  connection relies on the poll (and on fail-closed behaviour, ADR-015).

## Alternatives considered

- Queue: *Kafka/RabbitMQ* (rejected: new stateful infra, priority ordering is awkward);
  *Celery/RQ/Dramatiq* (rejected: need a broker such as Redis or RabbitMQ, weak priority ordering,
  and their task model fights the lease, deadline and kill-switch semantics); *procrastinate*
  (Postgres-based; acceptable but more than needed and its own schema).
- Kill switch: *Kubernetes ConfigMap + reload* (rejected: propagation can take ~1 min); *scaling
  the deployment to zero* (rejected: needs cluster write rights and loses UI/intake); *Redis
  pub/sub* (rejected: new infra).
- Trace: *OTel spans as the only trace* (rejected: sampling, retention, no immutability);
  *event-sourcing framework (Axon)* (rejected: heavy dependency for an append-only table); *WORM
  object storage* (deferred; can be added as an export target).

## References

- [research.md R12](../../specs/001-investigate-mvp/research.md#r12-work-queue-concurrency-and-ownership)
- [research.md R11](../../specs/001-investigate-mvp/research.md#r11-kill-switch)
- [research.md R10](../../specs/001-investigate-mvp/research.md#r10-immutable-opentelemetry-instrumented-investigation-trace)
- [spec.md FR-017, FR-018, FR-026](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle VII](../../.specify/memory/constitution.md#vii-safe-by-default-non-negotiable)
