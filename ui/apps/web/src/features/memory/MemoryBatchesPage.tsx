// Memory promotion batches (T175c; FR-042, Principle IV, research R22): new incident memory
// (grades with their postmortems, imported incidents) reaches retrieval only through a batch that
// passed the benchmark against the last accepted baseline. The screen lists the batches, shows a
// batch's per-metric baseline, candidate and delta with the regression verdict, and its waiver:
// the approvals with their approvers, groups and reasons. A REJECTED batch can be waived by both
// approver groups (tech lead and product lead, two different users). The approve form needs a
// reason and is shown only to approver-group members (`waiverApprover` of GET /me); AUDITOR reads
// only. The server enforces every rule; the form follows the AssistGateWaiverPanel pattern.
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import type { SubmitEvent } from "react";

import type { CurrentUser } from "../../lib/auth";
import { formatTime, useCurrentUser } from "../../lib/useCurrentUser";
import {
  BATCH_STATUSES,
  MAX_WAIVER_REASON_LENGTH,
  MIN_REASON_LENGTH,
  approvalReason,
  approveBatchWaiver,
  batchQueryKey,
  batchesQueryKey,
  errorMessage,
  fetchBatch,
  fetchBatches,
  formatDelta,
  formatRate,
  reportRows,
} from "./api";
import type { BatchStatus, MemoryPromotionBatch } from "./api";

/** AUDITOR without another role only reads (FR-040), whatever its approver groups. */
function isAuditorOnly(user: CurrentUser | undefined): boolean {
  return user !== undefined && user.roles.length > 0 && user.roles.every((r) => r === "AUDITOR");
}

function regressionLabel(regression: boolean | null | undefined): string {
  if (regression === true) return "Regression";
  if (regression === false) return "No regression";
  return "—";
}

export function MemoryBatchesPage() {
  const user = useCurrentUser();
  const auditorOnly = isAuditorOnly(user);
  const approver = user?.waiverApprover === true && !auditorOnly;
  const statusId = useId();
  const [status, setStatus] = useState<BatchStatus>();
  const [selected, setSelected] = useState<string>();
  const batches = useInfiniteQuery({
    queryKey: batchesQueryKey(status),
    queryFn: ({ pageParam }) => fetchBatches({ status, cursor: pageParam }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) => page.nextCursor ?? undefined,
  });
  const items = batches.data?.pages.flatMap((page) => page.items ?? []) ?? [];

  return (
    <section aria-labelledby="memory-heading">
      <h2 id="memory-heading">Memory promotion batches</h2>
      <p>
        New incident memory is used for similar-incident leads only after its batch passes the
        benchmark without regression, or both approver groups waive the regression.
      </p>
      {auditorOnly && <p role="note">Read-only: auditors cannot approve waivers.</p>}
      <p>
        <label htmlFor={statusId}>Status</label>{" "}
        <select
          id={statusId}
          value={status ?? ""}
          onChange={(event) => {
            const value = event.target.value;
            setStatus(BATCH_STATUSES.find((s) => s === value));
          }}
        >
          <option value="">All</option>
          {BATCH_STATUSES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </p>
      {batches.isPending ? (
        <p role="status">Loading batches…</p>
      ) : batches.isError ? (
        <p role="alert">{errorMessage(batches.error)}</p>
      ) : items.length === 0 ? (
        <p>No batches.</p>
      ) : (
        <table aria-label="Promotion batches">
          <thead>
            <tr>
              <th scope="col">Batch</th>
              <th scope="col">Status</th>
              <th scope="col">Entries</th>
              <th scope="col">Benchmark</th>
              <th scope="col">Opened</th>
              <th scope="col">Decided</th>
              <th scope="col">Details</th>
            </tr>
          </thead>
          <tbody>
            {items.map((batch, index) => (
              <tr key={batch.id ?? index}>
                <td title={batch.id}>{batch.id?.slice(0, 8) ?? "—"}</td>
                <td>{batch.status ?? "—"}</td>
                <td>{batch.entryCount ?? "—"}</td>
                <td>{regressionLabel(batch.regression)}</td>
                <td>{formatTime(batch.openedAt)}</td>
                <td>{formatTime(batch.decidedAt)}</td>
                <td>
                  {batch.id !== undefined && (
                    <button
                      type="button"
                      aria-pressed={selected === batch.id}
                      onClick={() => {
                        setSelected(batch.id);
                      }}
                    >
                      View
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {batches.hasNextPage && (
        <button
          type="button"
          disabled={batches.isFetchingNextPage}
          onClick={() => {
            void batches.fetchNextPage();
          }}
        >
          Load more
        </button>
      )}
      {selected !== undefined && <BatchDetails id={selected} approver={approver} />}
    </section>
  );
}

function BatchDetails({ id, approver }: { id: string; approver: boolean }) {
  const batch = useQuery({ queryKey: batchQueryKey(id), queryFn: () => fetchBatch(id) });
  return (
    <section aria-label="Batch details">
      <h3>Batch {id}</h3>
      {batch.isPending ? (
        <p role="status">Loading batch…</p>
      ) : batch.isError ? (
        <p role="alert">{errorMessage(batch.error)}</p>
      ) : (
        <BatchReport batch={batch.data} approver={approver} />
      )}
    </section>
  );
}

function BatchReport({ batch, approver }: { batch: MemoryPromotionBatch; approver: boolean }) {
  const rows = reportRows(batch);
  return (
    <>
      <p>
        <strong>{batch.status ?? "—"}</strong> · {batch.entryCount ?? 0} entries · opened{" "}
        {formatTime(batch.openedAt)}, closed {formatTime(batch.closedAt)}
        {batch.decidedAt && (
          <>
            {" "}
            · decided {formatTime(batch.decidedAt)} by {batch.decidedBy ?? "—"}
          </>
        )}
      </p>
      <p>
        Benchmark run {batch.benchmarkRunId ?? "—"} against baseline {batch.baselineRunId ?? "—"}
        {": "}
        {batch.regression === true ? (
          <strong>regression against the baseline</strong>
        ) : batch.regression === false ? (
          "no regression against the baseline"
        ) : (
          "not evaluated yet"
        )}
        .
      </p>
      {rows.length > 0 ? (
        <table aria-label="Benchmark deltas">
          <thead>
            <tr>
              <th scope="col">Metric</th>
              <th scope="col">Baseline</th>
              <th scope="col">Candidate</th>
              <th scope="col">Delta</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.metric}>
                <th scope="row">{row.metric}</th>
                <td>{formatRate(row.baseline)}</td>
                <td>{formatRate(row.candidate)}</td>
                <td>
                  {row.delta !== undefined && row.delta < 0 ? (
                    <strong>{formatDelta(row.delta)}</strong>
                  ) : (
                    formatDelta(row.delta)
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p>No benchmark report yet.</p>
      )}
      <WaiverPanel batch={batch} approver={approver} />
    </>
  );
}

function WaiverPanel({ batch, approver }: { batch: MemoryPromotionBatch; approver: boolean }) {
  const headingId = useId();
  const waiver = batch.waiver ?? undefined;
  const approvals = waiver?.approvals ?? [];
  return (
    <section aria-labelledby={headingId}>
      <h4 id={headingId}>Waiver</h4>
      {waiver === undefined || approvals.length === 0 ? (
        <p>No waiver approvals.</p>
      ) : (
        <>
          {waiver.reason && <p>Reason: {waiver.reason}</p>}
          <table>
            <caption>Approvals</caption>
            <thead>
              <tr>
                <th scope="col">Approver</th>
                <th scope="col">Group</th>
                <th scope="col">Reason</th>
                <th scope="col">Approved at</th>
              </tr>
            </thead>
            <tbody>
              {approvals.map((approval) => (
                <tr key={`${approval.group ?? ""}:${approval.subject ?? ""}`}>
                  <td>{approval.subject ?? "—"}</td>
                  <td>{approval.group ?? "—"}</td>
                  <td>{approvalReason(approval) ?? waiver.reason ?? "—"}</td>
                  <td>{formatTime(approval.at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      {approver && batch.status === "REJECTED" && batch.id !== undefined && (
        <ApproveForm batchId={batch.id} />
      )}
    </section>
  );
}

function ApproveForm({ batchId }: { batchId: string }) {
  const queryClient = useQueryClient();
  const reasonId = useId();
  const [reason, setReason] = useState("");
  const approve = useMutation({
    mutationFn: () => approveBatchWaiver(batchId, { reason: reason.trim() }),
    onSuccess: async (batch) => {
      setReason("");
      queryClient.setQueryData(batchQueryKey(batchId), batch);
      await queryClient.invalidateQueries({ queryKey: ["memory-batches", "list"] });
    },
  });
  const tooShort = reason.trim().length < MIN_REASON_LENGTH;

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!tooShort) approve.mutate();
  }

  return (
    <form onSubmit={submit} aria-label="Approve waiver">
      <p>
        Your approval counts for your own approver group. The batch is promoted once the tech-lead
        and the product-lead groups have both approved, by two different people.
      </p>
      <label htmlFor={reasonId}>Reason</label>
      <textarea
        id={reasonId}
        value={reason}
        minLength={MIN_REASON_LENGTH}
        maxLength={MAX_WAIVER_REASON_LENGTH}
        required
        onChange={(event) => {
          setReason(event.target.value);
        }}
      />
      <button type="submit" disabled={tooShort || approve.isPending}>
        Approve waiver
      </button>
      {approve.isError && <p role="alert">{errorMessage(approve.error)}</p>}
    </form>
  );
}
