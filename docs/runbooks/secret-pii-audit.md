# Runbook: sampled secret/PII content audit

Task T186a. Plan P16, research R26. Success criteria SC-007 (traces and memory) and SC-012 (the historical import).

## What it is

The audit checks that redaction worked on what RootTrail stored.

- **Command:** `roottrail-worker job content-audit [--scope all|import]`, run from the backend image (`backend/packages/app/src/roottrail_app/jobs/content_audit.py`).
- **Role:** it connects only as `roottrail_auditor` through `ROOTTRAIL__DB__AUDITOR_URL`. That role has `USAGE` on schema `roottrail` and `SELECT` on seven tables, granted by Alembic revision 0018. It has no write rights anywhere. The job refuses to run (exit 2) if the role it gets can write an audited table, can create objects in the schema, or is a superuser.
- **Transaction:** one `REPEATABLE READ, READ ONLY` transaction, rolled back at the end. Nothing is written to the database.
- **What it reads:**
  - `trace_step` content
  - `evidence_item` query, summary and body
  - `incident_memory_entry` text and JSON fields
  - `historical_incident` fields
  - `grade` actual cause and postmortem text
  - `rca_report` summary, markdown and JSON
  - `alert` name, labels and annotations
- **Sampling:**
  - `--scope all` draws `roottrail.content-audit.sample-size` random rows per table (Helm `settings.contentAudit.sampleSize`, default 200, range 10-10000).
  - `--scope import` reads every `historical_incident` row and every `IMPORTED` memory entry, up to 2,000 per table. Above that it picks a random 2,000.
- **Detectors:** two independent catalogues.
  - The production detectors (`roottrail_safety.redaction`), with ids `prod.*`.
  - A separately written rule set (`jobs/content_audit_rules.py`), with ids `ind.*`. A gap in one catalogue is not hidden by the same catalogue.
  - Replacement tokens such as `<EMAIL:...>` count as redacted.
- **Report:** one JSON line on stdout that contains metadata only:
  - counts per finding type, per table and per detector
  - for each finding: table, row id, column, detector id, type and count
  - never the matched text or any other content
- **Exit codes:**
  - 0: no finding.
  - 1: at least one finding. The Job fails, and the cluster's failed-Job alert fires.
  - 2: the audit could not run (no auditor URL, a role with write rights, or a database error). stderr names only the exception type.

## Where it runs

| CronJob | Scope | Schedule |
|---|---|---|
| `roottrail-content-audit` | `all` | `settings.contentAudit.schedule`, default `0 4 1 * *` (monthly, SC-007) |
| `roottrail-content-audit-import` | `import` | suspended; run by hand only |

Both CronJobs:
- use the ServiceAccount `roottrail-content-audit`, which has no Kubernetes API rights and `automountServiceAccountToken: false`
- mount only the `roottrail-db-auditor` Secret
- have egress to Postgres only (NetworkPolicy `roottrail-db-only-jobs`)
- use the shared Job defaults: non-root, read-only root file system, `activeDeadlineSeconds` 3600, `backoffLimit` 0

Set `contentAuditJob.enabled: false` to remove both.

## Cadence

1. **Before shadow mode (SC-012).** Run it after the historical import has finished and before the first memory promotion is approved:

   ```sh
   kubectl -n roottrail create job --from=cronjob/roottrail-content-audit-import audit-import-$(date +%Y%m%d)
   kubectl -n roottrail wait --for=condition=complete --timeout=1h job/audit-import-$(date +%Y%m%d)
   kubectl -n roottrail logs job/audit-import-$(date +%Y%m%d)
   ```

   Shadow mode starts only once this run exits 0, or once every finding has been reviewed and purged and a re-run exits 0.
2. **Monthly (SC-007).** The scheduled `roottrail-content-audit` run covers traces, evidence, memory, grades, reports and alerts. To run it at any other time:

   ```sh
   kubectl -n roottrail create job --from=cronjob/roottrail-content-audit audit-now
   ```

The reports stay in the log pipeline (Job logs). Keep the Job's name and date with the review record.

## Reviewer and escalation

- **Reviewer:** the RootTrail security reviewer named in the security sign-off (docs/security/review-001.md, section 10). Their deputy is the on-call RootTrail operator.
- **When a run fails with exit 1:** the reviewer looks at it within one working day. If any `SECRET` finding is confirmed as a real credential, it goes the same day to the owning team and to security. Rotate that credential first: purging the copy does not un-leak it.
- **When a run fails with exit 2:** this is an operational problem, not a finding. The most likely cause is the role's grants (`roottrail-worker job migrate` not run up to 0018) or the Secret. Fix it and re-run; never run the audit with another role's URL.

## Handling a finding

The report gives table, row id, column and detector id. It never shows the value. The reviewer:

1. **Look at the row** directly in the database, using a read-only session. The reviewer needs their own read access for this; the audit role's credentials are for the Job only. Decide whether it is a true or a false positive. Look only at the named column.
2. **False positive:** record the detector id and the reason. If one rule keeps misfiring, open a change to that rule set with a test. Production rules: `roottrail_safety/redaction`. Independent rules: `jobs/content_audit_rules.py`.
3. **True positive:**
   1. Engage the kill switch for the affected service if the leak is still being produced.
   2. Find the path that stored the value unredacted (connector, import, grading, intake) and fix it with a regression test.
   3. Purge or correct the stored copies. **No tool purges specific rows.**
      - `roottrail-worker job retention` (T179) purges by age only. It turns investigations that ended more than 365 days ago into tombstones and drops `trace_step`/`evidence_item`/`audit_event` partitions past their retention. It has no per-row or per-investigation option, so it cannot remove a fresh leak.
      - The trace, evidence and audit tables are append-only and hash-chained, and no application role can change them.
      - A targeted purge is therefore a manual change by the migrator/DBA under change control. Expect it to break the hash chain verification of the affected investigation, and record that.
      - Record what was purged, why, and who approved it.
   4. For imported data: correct the source export, re-import the affected incidents, and reject the open memory batch if it holds them.
   5. Re-run the same scope. Close the finding only when that run exits 0.
4. **Escalate** to the security sign-off owner if the leak reached a model prompt, Mattermost, or the backups. The 35-day backups keep a purged value until they expire.

## Known limits

- It is a sample. A clean `--scope all` run bounds the leak rate; it does not prove there is none.
- Both catalogues are pattern-based. Free-text secrets without a recognisable shape (for example "the password is correcthorse") can be missed by both.
- `ORDER BY random()` reads the whole table on each run. This is fine at pilot scale. Revisit it if `trace_step` grows past tens of millions of rows.
