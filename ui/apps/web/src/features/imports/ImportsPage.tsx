// Historical import screen (T176; FR-033, US6-3, research R8): an operator uploads a bundle (zip
// with manifest.json, incidents.jsonl and attachments/, historical-incident-import.v1) with a
// dry-run toggle, on by default, and follows the run to its report: imported, updated and skipped
// records with their reasons, benchmark counts and redaction counts. A real run puts the imported
// incidents into a memory promotion batch; they reach retrieval only once it is promoted (FR-042).
//
// Imports need OPERATOR plus the platform-operator group (`platformOperator` of GET /me): the form
// is offered only to them; the API still refuses everyone else (403, shown if it happens).
import { useMutation, useQuery } from "@tanstack/react-query";
import { useId, useState } from "react";
import type { SubmitEvent } from "react";

import { hasAnyRole } from "../../lib/auth";
import { formatTime, useCurrentUser } from "../../lib/useCurrentUser";
import {
  IMPORT_POLL_MS,
  IMPORT_STATUS_LABELS,
  errorMessage,
  fetchImportRun,
  importRunQueryKey,
  isFinished,
  redactionRows,
  startImport,
} from "./api";
import type { ImportRun } from "./api";

export function ImportsPage({ pollMs = IMPORT_POLL_MS }: { pollMs?: number }) {
  const user = useCurrentUser();
  const [started, setStarted] = useState<ImportRun>();
  if (user === undefined) return <p role="status">Checking your session…</p>;
  const operator = hasAnyRole(user, ["OPERATOR"]) && user.platformOperator;
  return (
    <section aria-labelledby="imports-heading">
      <h2 id="imports-heading">Historical import</h2>
      <p>
        One-time import of past incidents into incident memory. Imported incidents become leads only
        after their memory promotion batch passes the benchmark gate.
      </p>
      {operator ? (
        <>
          <ImportForm onStarted={setStarted} />
          {started !== undefined && <ImportRunView initial={started} pollMs={pollMs} />}
        </>
      ) : (
        <p role="note">
          Imports are run by operators in the platform-operator group. Your role cannot run them.
        </p>
      )}
    </section>
  );
}

function ImportForm({ onStarted }: { onStarted: (run: ImportRun) => void }) {
  const bundleId = useId();
  const dryRunId = useId();
  const [bundle, setBundle] = useState<File>();
  const [dryRun, setDryRun] = useState(true);
  const upload = useMutation({
    mutationFn: (file: File) => startImport(file, dryRun),
    onSuccess: onStarted,
  });

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (bundle !== undefined) upload.mutate(bundle);
  }

  return (
    <form onSubmit={submit} aria-label="Start import">
      <p>
        <label htmlFor={bundleId}>Bundle (zip)</label>{" "}
        <input
          id={bundleId}
          type="file"
          accept=".zip,application/zip"
          onChange={(event) => {
            setBundle(event.target.files?.[0]);
          }}
        />
      </p>
      <p>
        <input
          id={dryRunId}
          type="checkbox"
          checked={dryRun}
          onChange={(event) => {
            setDryRun(event.target.checked);
          }}
        />{" "}
        <label htmlFor={dryRunId}>Dry run (validate and report only; nothing is stored)</label>
      </p>
      <button type="submit" disabled={bundle === undefined || upload.isPending}>
        Start import
      </button>
      {upload.isError && <p role="alert">{errorMessage(upload.error)}</p>}
    </form>
  );
}

function ImportRunView({ initial, pollMs }: { initial: ImportRun; pollMs: number }) {
  const id = initial.id;
  const polled = useQuery({
    queryKey: importRunQueryKey(id ?? ""),
    queryFn: () => fetchImportRun(id ?? ""),
    enabled: id !== undefined && !isFinished(initial),
    refetchInterval: (query) => {
      const data = query.state.data;
      return data !== undefined && isFinished(data) ? false : pollMs;
    },
  });
  const run = polled.data ?? initial;
  const status = run.status ?? "VALIDATING";
  const counts = run.counts ?? {};
  const skipped = run.skipped ?? [];
  const redactions = redactionRows(run);
  return (
    <section aria-label="Import run">
      <h3>Import run {run.id ?? ""}</h3>
      <p>
        <strong>{IMPORT_STATUS_LABELS[status]}</strong>
        {run.dryRun === true && <> · Dry run, nothing was stored</>}
        {" · "}started by {run.startedBy ?? "—"} at {formatTime(run.startedAt)}
        {run.finishedAt && <>, finished {formatTime(run.finishedAt)}</>}
      </p>
      {!isFinished(run) && <p role="status">The run is in progress; this report updates itself.</p>}
      {polled.isError && <p role="alert">{errorMessage(polled.error)}</p>}
      {run.promotionBatchId && (
        <p>
          Imported incidents wait in memory promotion batch{" "}
          <a href="/admin/memory">{run.promotionBatchId}</a> until it is promoted.
        </p>
      )}
      <table>
        <caption>Records</caption>
        <tbody>
          <CountRow label="Total" value={counts.total} />
          <CountRow label="Imported" value={counts.imported} />
          <CountRow label="Updated" value={counts.updated} />
          <CountRow label="Skipped" value={counts.skipped} />
          <CountRow label="Benchmark replayable" value={counts.benchmarkReplayable} />
          <CountRow label="Benchmark label only" value={counts.benchmarkLabelOnly} />
        </tbody>
      </table>
      {skipped.length > 0 && (
        <table>
          <caption>Skipped records</caption>
          <thead>
            <tr>
              <th scope="col">Line</th>
              <th scope="col">Source id</th>
              <th scope="col">Reason</th>
            </tr>
          </thead>
          <tbody>
            {skipped.map((record, index) => (
              <tr key={`${String(record.line ?? index)}:${record.sourceId ?? ""}`}>
                <td>{record.line ?? "—"}</td>
                <td>{record.sourceId ?? "—"}</td>
                <td>{record.reason ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <table>
        <caption>Redactions</caption>
        <tbody>
          {redactions.length === 0 ? (
            <tr>
              <td>No redactions.</td>
            </tr>
          ) : (
            redactions.map((row) => <CountRow key={row.kind} label={row.kind} value={row.count} />)
          )}
        </tbody>
      </table>
    </section>
  );
}

function CountRow({ label, value }: { label: string; value: number | undefined }) {
  return (
    <tr>
      <th scope="row">{label}</th>
      <td>{value ?? "—"}</td>
    </tr>
  );
}
