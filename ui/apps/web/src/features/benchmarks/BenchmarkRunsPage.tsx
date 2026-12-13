// Release benchmarks (T175d; Principle IV, research R17): every release candidate replays the
// pilot suite against the last accepted baseline before the pilot is upgraded. The screen lists the
// replay-benchmark runs (suite, release, gate status), shows a run's metrics with the baseline,
// candidate and delta of each gated metric, the regression report, and the waiver: the approvals
// with their approvers, groups and reasons. A FAILED PILOT run can be waived by both approver
// groups (tech lead and product lead, two different users); the upgrade then proceeds. The approve
// form needs a reason and is shown only to approver-group members (`waiverApprover` of GET /me);
// AUDITOR reads only. The server enforces every rule.
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import type { SubmitEvent } from "react";

import type { CurrentUser } from "../../lib/auth";
import { formatTime, useCurrentUser } from "../../lib/useCurrentUser";
import {
  MAX_WAIVER_REASON_LENGTH,
  MIN_REASON_LENGTH,
  approvalReason,
  formatDelta,
  formatRate,
} from "../memory/api";
import {
  SUITES,
  approveRunWaiver,
  canApprove,
  errorMessage,
  fetchRun,
  fetchRuns,
  metricRows,
  runQueryKey,
  runsQueryKey,
} from "./api";
import type { BenchmarkRun, BenchmarkSuite, MetricRow } from "./api";

/** AUDITOR without another role only reads (FR-040), whatever its approver groups. */
function isAuditorOnly(user: CurrentUser | undefined): boolean {
  return user !== undefined && user.roles.length > 0 && user.roles.every((r) => r === "AUDITOR");
}

function regressionLabel(regression: boolean | null | undefined): string {
  if (regression === true) return "Regression";
  if (regression === false) return "No regression";
  return "—";
}

function formatValue(row: MetricRow, value: number | undefined): string {
  if (row.rate) return formatRate(value);
  return value === undefined ? "—" : value.toString();
}

export function BenchmarkRunsPage() {
  const user = useCurrentUser();
  const auditorOnly = isAuditorOnly(user);
  const approver = user?.waiverApprover === true && !auditorOnly;
  const suiteId = useId();
  const releaseId = useId();
  const [suite, setSuite] = useState<BenchmarkSuite>();
  const [release, setRelease] = useState("");
  const [releaseVersion, setReleaseVersion] = useState<string>();
  const [selected, setSelected] = useState<string>();
  const runs = useInfiniteQuery({
    queryKey: runsQueryKey({ suite, releaseVersion }),
    queryFn: ({ pageParam }) => fetchRuns({ suite, releaseVersion, cursor: pageParam }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) => page.nextCursor ?? undefined,
  });
  const items = runs.data?.pages.flatMap((page) => page.items ?? []) ?? [];

  function applyRelease(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = release.trim();
    setReleaseVersion(value === "" ? undefined : value);
  }

  return (
    <section aria-labelledby="benchmarks-heading">
      <h2 id="benchmarks-heading">Release benchmarks</h2>
      <p>
        Each release candidate replays the pilot suite against the last accepted baseline. A
        regression blocks the upgrade unless both approver groups waive it.
      </p>
      {auditorOnly && <p role="note">Read-only: auditors cannot approve waivers.</p>}
      <form onSubmit={applyRelease} aria-label="Filter runs">
        <label htmlFor={suiteId}>Suite</label>{" "}
        <select
          id={suiteId}
          value={suite ?? ""}
          onChange={(event) => {
            const value = event.target.value;
            setSuite(SUITES.find((s) => s === value));
          }}
        >
          <option value="">All</option>
          {SUITES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>{" "}
        <label htmlFor={releaseId}>Release</label>{" "}
        <input
          id={releaseId}
          value={release}
          maxLength={200}
          onChange={(event) => {
            setRelease(event.target.value);
          }}
        />{" "}
        <button type="submit">Apply</button>
      </form>
      {runs.isPending ? (
        <p role="status">Loading runs…</p>
      ) : runs.isError ? (
        <p role="alert">{errorMessage(runs.error)}</p>
      ) : items.length === 0 ? (
        <p>No benchmark runs.</p>
      ) : (
        <table aria-label="Benchmark runs">
          <thead>
            <tr>
              <th scope="col">Run</th>
              <th scope="col">Suite</th>
              <th scope="col">Release</th>
              <th scope="col">Run status</th>
              <th scope="col">Gate</th>
              <th scope="col">Benchmark</th>
              <th scope="col">Started</th>
              <th scope="col">Details</th>
            </tr>
          </thead>
          <tbody>
            {items.map((run, index) => (
              <tr key={run.id ?? index}>
                <td title={run.id}>{run.id?.slice(0, 8) ?? "—"}</td>
                <td>{run.suite ?? "—"}</td>
                <td>{run.releaseVersion ?? "—"}</td>
                <td>{run.status ?? "—"}</td>
                <td>{run.gateStatus ?? "—"}</td>
                <td>{regressionLabel(run.regression)}</td>
                <td>{formatTime(run.startedAt)}</td>
                <td>
                  {run.id !== undefined && (
                    <button
                      type="button"
                      aria-pressed={selected === run.id}
                      onClick={() => {
                        setSelected(run.id);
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
      {runs.hasNextPage && (
        <button
          type="button"
          disabled={runs.isFetchingNextPage}
          onClick={() => {
            void runs.fetchNextPage();
          }}
        >
          Load more
        </button>
      )}
      {selected !== undefined && <RunDetails id={selected} approver={approver} />}
    </section>
  );
}

function RunDetails({ id, approver }: { id: string; approver: boolean }) {
  const run = useQuery({ queryKey: runQueryKey(id), queryFn: () => fetchRun(id) });
  return (
    <section aria-label="Run details">
      <h3>Run {id}</h3>
      {run.isPending ? (
        <p role="status">Loading run…</p>
      ) : run.isError ? (
        <p role="alert">{errorMessage(run.error)}</p>
      ) : (
        <RunReport run={run.data} approver={approver} />
      )}
    </section>
  );
}

function RunReport({ run, approver }: { run: BenchmarkRun; approver: boolean }) {
  const rows = metricRows(run);
  const report = run.report ?? undefined;
  const regressed = report?.regressed ?? [];
  return (
    <>
      <p>
        {run.suite ?? "—"} run for release {run.releaseVersion ?? "—"} · gate{" "}
        {run.gateStatus ?? "—"}
      </p>
      <p>
        {run.status ?? "—"} · {run.caseCount ?? 0} cases · routing {run.modelRoutingVersion ?? "—"}{" "}
        · started {formatTime(run.startedAt)}, finished {formatTime(run.finishedAt)}
        {run.publishedAt && <> · report published {formatTime(run.publishedAt)}</>}
      </p>
      {run.failureReason && <p>Failure: {run.failureReason}</p>}
      <p>
        Baseline {report?.baselineRelease ? `release ${report.baselineRelease}` : ""} (run{" "}
        {run.baselineRunId ?? "none"}):{" "}
        {run.regression === true ? (
          <strong>regression against the baseline</strong>
        ) : run.regression === false ? (
          "no regression against the baseline"
        ) : (
          "not compared"
        )}
        .
      </p>
      {regressed.length > 0 && <p>Regressed: {regressed.join(", ")}</p>}
      {rows.length > 0 ? (
        <table aria-label="Benchmark metrics">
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
                <td>{formatValue(row, row.baseline)}</td>
                <td>{formatValue(row, row.candidate)}</td>
                <td>
                  {row.regressed ? (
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
        <p>No metrics yet.</p>
      )}
      <WaiverPanel run={run} approver={approver} />
    </>
  );
}

function WaiverPanel({ run, approver }: { run: BenchmarkRun; approver: boolean }) {
  const headingId = useId();
  const waiver = run.waiver ?? undefined;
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
      {approver && canApprove(run) && run.id !== undefined && <ApproveForm runId={run.id} />}
    </section>
  );
}

function ApproveForm({ runId }: { runId: string }) {
  const queryClient = useQueryClient();
  const reasonId = useId();
  const [reason, setReason] = useState("");
  const approve = useMutation({
    mutationFn: () => approveRunWaiver(runId, { reason: reason.trim() }),
    onSuccess: async (run) => {
      setReason("");
      queryClient.setQueryData(runQueryKey(runId), run);
      await queryClient.invalidateQueries({ queryKey: ["benchmark-runs", "list"] });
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
        Your approval counts for your own approver group. The release gate is waived once the
        tech-lead and the product-lead groups have both approved, by two different people; re-run
        the upgrade afterwards.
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
