# Runbook: point-in-time restore of the RootTrail database

Task T184. Plan P5 (ADR-013), research R16. Requirements FR-026, FR-035 and SC-011.

## What this protects

RootTrail purges investigation content after 365 days. That content covers traces, evidence, RCAs, hypotheses, grades, deliveries, similar-incident links and alerts. Audit events are dropped after `roottrail.retention.audit-days` (default 2557). The daily retention task inside `roottrail-worker` does both.

A restore to an earlier point in time brings back every row that was purged after that point. So the restored database must not serve traffic until the retention task has run on it again. This runbook is the only supported way to restore, and its step 6 is mandatory.

## Backups and the window

- **What is backed up.** The CloudNativePG Cluster `roottrail-db` archives WAL continuously to in-boundary object storage (`database.backup.destinationPath`). The ScheduledBackup `roottrail-db-daily` takes a daily base backup (`scheduled-backup.yaml`).
- **The window is 35 days.** That is `database.backup.retentionPolicy: 35d`, set by the product owner on 2026-12-09. A restore point older than the oldest base backup is impossible. Purged content therefore stays in backups for at most 35 days after its purge.
- **The exact window.** It runs from `status.firstRecoverabilityPoint` of the Cluster to now:

  ```sh
  kubectl -n roottrail get cluster roottrail-db \
    -o jsonpath='{.status.firstRecoverabilityPoint}{"\n"}{.status.lastSuccessfulBackup}{"\n"}'
  ```

## Before you start

- **Decide the target time.** Write down `TARGET` as an RFC 3339 UTC timestamp, for example `2026-12-10T08:00:00Z`. It must lie inside the window above.
- **What is lost.** Everything written after `TARGET`: investigations, grades, memory-promotion decisions, service configuration changes and audit events. Record in the incident log which period was lost. There is no audit action for a restore.
- **Who must agree.** A restore is an operator change to production data. Get the incident commander's approval and note it in the incident log.
- **Do not run `helm upgrade` during the restore.** Helm owns the Cluster object. Steps 3 and 7 say when Helm takes over again.

## Procedure

The commands assume the namespace `roottrail`, the release `roottrail` and the default cluster name `roottrail-db`. Adjust them if your values differ.

### 1. Stop everything that writes

```sh
kubectl -n roottrail scale deployment roottrail-api roottrail-worker --replicas=0
kubectl -n roottrail patch cronjob roottrail-memory-promotion -p '{"spec":{"suspend":true}}'
kubectl -n roottrail patch cronjob roottrail-content-audit -p '{"spec":{"suspend":true}}'
kubectl -n roottrail get pods -l app.kubernetes.io/instance=roottrail
```

Wait until no `roottrail-api` or `roottrail-worker` pod is left. Alertmanager and Grafana keep sending webhooks. They fail while the API is down and are retried by the senders, and alerts sent during the outage are not investigated.

### 2. Keep a copy of the current state

```sh
kubectl -n roottrail get cluster roottrail-db -o yaml > roottrail-db.before-restore.yaml
kubectl cnpg -n roottrail backup roottrail-db --backup-name roottrail-db-before-restore
kubectl -n roottrail wait --for=jsonpath='{.status.phase}'=completed \
  backup/roottrail-db-before-restore --timeout=1h
```

This backup lets you go back if the restore target was wrong. Skip it only when the current cluster cannot take a backup, for example when its storage is lost.

### 3. Recreate the cluster from the backup

The chart renders the Cluster with `bootstrap.initdb` only. A recovery Cluster is therefore applied by hand, under the same name. Keeping the name means the Services (`roottrail-db-rw`), the role Secrets (`roottrail-db-app`, `roottrail-db-retention` and so on) and every database URL stay valid.

The restored cluster must archive its WAL to a new, empty path. CloudNativePG refuses to archive into the old cluster's archive. Use a dated path such as `s3://roottrail-backups/roottrail-db-r20261213`.

1. Delete the current Cluster. Its PVCs go with it. The object-store backups stay.

   ```sh
   kubectl -n roottrail delete cluster roottrail-db
   ```

2. Write `roottrail-db.recovery.yaml`:

   - Start from `roottrail-db.before-restore.yaml`.
   - Keep `metadata.name`, the Helm labels and annotations (`app.kubernetes.io/managed-by: Helm`, `meta.helm.sh/release-name`, `meta.helm.sh/release-namespace`) and the whole `spec`.
   - Remove `status`, `metadata.uid`, `metadata.resourceVersion`, `metadata.creationTimestamp` and `metadata.generation`.
   - Replace `spec.bootstrap` and add `spec.externalClusters`:

     ```yaml
     spec:
       bootstrap:
         recovery:
           source: roottrail-db-archive
           database: roottrail
           owner: roottrail_migrator
           secret:
             name: roottrail-db-migrator
           recoveryTarget:
             targetTime: "TARGET"          # e.g. 2026-12-10T08:00:00Z
       externalClusters:
         - name: roottrail-db-archive
           barmanObjectStore:
             destinationPath: s3://roottrail-backups/roottrail-db   # the OLD archive
             serverName: roottrail-db
             endpointURL: https://objectstore.internal              # as in the values
             s3Credentials:
               accessKeyId:
                 name: <database.backup.s3CredentialsSecret>
                 key: ACCESS_KEY_ID
               secretAccessKey:
                 name: <database.backup.s3CredentialsSecret>
                 key: ACCESS_SECRET_KEY
             wal:
               maxParallel: 4
       backup:
         barmanObjectStore:
           destinationPath: s3://roottrail-backups/roottrail-db-r20261213  # NEW, empty
           # keep the rest of spec.backup as it was
     ```

   - Keep `spec.managed.roles` unchanged. CloudNativePG resets the role passwords from the existing Secrets, so the URLs in the pods keep working.

3. Apply it and wait for the cluster to be healthy:

   ```sh
   kubectl -n roottrail apply -f roottrail-db.recovery.yaml
   kubectl -n roottrail wait --for=condition=Ready cluster/roottrail-db --timeout=2h
   kubectl cnpg -n roottrail status roottrail-db
   ```

### 4. Point the chart at the new archive

Set `database.backup.destinationPath` in the environment's values file to the new path from step 3. For the pilot that file is `values-pilot.yaml`. Commit the change.

Do not run `helm upgrade` yet. It also starts the migration hook and scales the Deployments back up, and the restored database is not purged yet. Step 7 runs it.

### 5. Bring the schema to the packaged head

The restored database has the schema it had at `TARGET`. `roottrail-worker` refuses to start unless the schema is at the head packaged in its image (T025). So when a migration ran after `TARGET`, apply it first. The migration Job is a Helm hook, so run the same command from the backend image:

```sh
kubectl -n roottrail get deployment roottrail-worker -o json \
  | jq '{apiVersion: "batch/v1", kind: "Job",
         metadata: {name: "roottrail-migrate-restore", namespace: "roottrail"},
         spec: {backoffLimit: 0, template: {
           metadata: {labels: .spec.template.metadata.labels},
           spec: (.spec.template.spec
                  | .restartPolicy = "Never"
                  | .containers[0].args = ["job", "migrate"]
                  | .containers[0].env += [{"name": "ROOTTRAIL__DB__MIGRATOR_URL",
                      "value": "postgresql+psycopg://roottrail_migrator:$(ROOTTRAIL_DB_MIGRATOR_PASSWORD)@roottrail-db-rw:5432/roottrail"}]
                  | .containers[0].env = [{"name": "ROOTTRAIL_DB_MIGRATOR_PASSWORD",
                      "valueFrom": {"secretKeyRef": {"name": "roottrail-db-migrator", "key": "password"}}}]
                      + .containers[0].env
                  | del(.containers[0].startupProbe, .containers[0].livenessProbe,
                        .containers[0].readinessProbe))}}}' \
  | kubectl apply -f -
kubectl -n roottrail wait --for=condition=complete job/roottrail-migrate-restore --timeout=30m
kubectl -n roottrail logs job/roottrail-migrate-restore
kubectl -n roottrail delete job roottrail-migrate-restore
```

If no migration ran after `TARGET`, the job reports that the schema is already at head.

### 6. Run the retention purge before serving traffic (mandatory)

This step removes again everything that was purged after `TARGET`.

- Run `roottrail-worker job retention` once, as a Job built from the worker's pod template. That template has the `roottrail_retention` Secret, the redaction HMAC key and the worker's NetworkPolicy labels.
- The Job keeps the worker's pod labels so the NetworkPolicy lets it reach Postgres. The Job owns its pod, so the scaled-down Deployment does not adopt it.

```sh
kubectl -n roottrail get deployment roottrail-worker -o json \
  | jq '{apiVersion: "batch/v1", kind: "Job",
         metadata: {name: "roottrail-retention-restore", namespace: "roottrail"},
         spec: {backoffLimit: 0, activeDeadlineSeconds: 7200, template: {
           metadata: {labels: .spec.template.metadata.labels},
           spec: (.spec.template.spec
                  | .restartPolicy = "Never"
                  | .containers[0].args = ["job", "retention"]
                  | del(.containers[0].startupProbe, .containers[0].livenessProbe,
                        .containers[0].readinessProbe))}}}' \
  | kubectl apply -f -
kubectl -n roottrail wait --for=condition=complete job/roottrail-retention-restore --timeout=2h
kubectl -n roottrail logs job/roottrail-retention-restore
```

The last log line summarises the run, for example:

```text
roottrail-worker job retention: 42 tombstoned; rows: alert 97, grade 40, ...; partitions dropped: trace_step 1 (8812 rows), evidence_item 1 (2210 rows); kpi snapshots: 1
```

- **`skipped: another replica is running the retention task`.** A worker pod is still running. Go back to step 1, then delete the Job and create it again.
- **Exit code 1 with `roottrail.retention.audit-days`.** The configured audit retention is below 365 days. Fix the value. The job refuses to run with it, and so does the worker.
- **Any other failure.** Do not continue. The purge runs in transactions, so rerunning the Job is safe.

What one run does:

- It writes the KPI snapshots that are due before it purges, so KPIs of restored months survive.
- It turns investigations that ended more than 365 days ago into `PURGED` tombstones and deletes their RCAs, hypotheses, citations, deliveries, grades, similar-incident links and alerts.
- It clears the evidence fixtures of graded benchmark cases whose investigation was purged. Those cases become `LABEL_ONLY`.
- It deletes expired callback nonces and completed worker calls.
- It drops the trace and evidence partitions older than 365 days, and the audit partitions older than audit-days, with their `RETENTION_PURGE` anchor.
- It creates the missing future partitions.

Every purge is recorded as a `RETENTION_PURGE` audit event.

Check the result:

```sh
kubectl cnpg -n roottrail psql roottrail-db -- -d roottrail -c \
  "SELECT count(*) FROM roottrail.investigation
    WHERE status IN ('COMPLETED','HALTED','FAILED')
      AND coalesce(completed_at, created_at) < now() - interval '365 days'"
```

The count must be 0. Then delete the Job:

```sh
kubectl -n roottrail delete job roottrail-retention-restore
```

### 7. Serve traffic again

```sh
helm -n roottrail upgrade roottrail deploy/charts/roottrail -f <environment values> --wait
kubectl -n roottrail patch cronjob roottrail-memory-promotion -p '{"spec":{"suspend":false}}'
kubectl -n roottrail patch cronjob roottrail-content-audit -p '{"spec":{"suspend":false}}'
```

`helm upgrade` restores the replica counts and the new backup path, and runs the migration hook, which has nothing to do. Then check:

- `kubectl -n roottrail get cluster roottrail-db` shows `Cluster in healthy state`. `helm upgrade` must not have changed the bootstrap section. If it reports a conflict on `spec.bootstrap`, keep the live Cluster as it is and raise it with the platform team.
- A new base backup in the new path:

  ```sh
  kubectl cnpg -n roottrail backup roottrail-db --backup-name roottrail-db-after-restore
  ```

- `/health/ready` of `roottrail-api` and `roottrail-worker` is `ok`, including `schema` and `kill_switch`.
- The worker's own daily retention run starts at start-up. Its first run finds nothing left to purge.
- The kill-switch state is the one that was in force at `TARGET`. Check it on the Services page and set it again if needed.

### 8. Close out

Record the following in the incident log:

- `TARGET` and the period that was lost
- the retention Job's summary line
- the names of the before-restore and after-restore backups
- the new archive path

The old archive path ages out with its 35-day retention policy. Purged content in it is gone at the latest 35 days after its purge.

## Rehearsal

Rehearse this runbook in staging before the pilot and after every CloudNativePG operator upgrade:

- Restore to a point at least one day back.
- Run step 6 with an extra old investigation seeded.
- Confirm it is tombstoned.

`backend/packages/app/tests/integration/retention/test_retention.py` (T178) tests the purge logic itself. It uses `--clock-offset`, which is accepted only with `ROOTTRAIL_PROFILE` `local` or `test`, never in the pilot.
