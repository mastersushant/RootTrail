// Replay-benchmark runs and release-gate waivers (T175d; Principle IV, research R17):
// `GET /api/v1/admin/benchmark-runs`, `GET /admin/benchmark-runs/{id}` and
// `POST /admin/benchmark-runs/{id}/waiver-approvals`. The server records the caller's own SSO
// identity and group, refuses non-approvers and AUDITOR (403), a second approval by the same user
// or group (409) and a run that is not a FAILED PILOT run (422), and sets the gate WAIVED once
// both approver groups approved.
import type { components, paths } from "@roottrail/api-client";

import { ApiError, apiFetch, getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type BenchmarkRun = components["schemas"]["BenchmarkRun"];
export type BenchmarkSuite = NonNullable<BenchmarkRun["suite"]>;
export type RunsPage =
  paths["/api/v1/admin/benchmark-runs"]["get"]["responses"][200]["content"]["application/json"];
export type RunWaiverApprovalRequest =
  paths["/api/v1/admin/benchmark-runs/{id}/waiver-approvals"]["post"]["requestBody"]["content"]["application/json"];

export const SUITES: readonly BenchmarkSuite[] = ["PILOT", "MEMORY_PROMOTION", "SYNTHETIC"];

/** Gated metrics first, in the order data-model.md lists them; the other metrics follow. */
const METRIC_ORDER = [
  "top1",
  "top3",
  "citationValidity",
  "injectionPassRate",
  "insufficientRate",
  "verifierFlipRate",
];
/** Metrics that are rates (0-1), shown as percentages; cost and latency are shown as numbers. */
const RATE_METRICS = new Set(METRIC_ORDER);

export interface RunFilter {
  suite?: BenchmarkSuite | undefined;
  releaseVersion?: string | undefined;
  cursor?: string | undefined;
}

export function runsPath({ suite, releaseVersion, cursor }: RunFilter): string {
  const query = new URLSearchParams();
  if (suite !== undefined) query.set("suite", suite);
  if (releaseVersion !== undefined && releaseVersion !== "") {
    query.set("releaseVersion", releaseVersion);
  }
  if (cursor !== undefined) query.set("cursor", cursor);
  const search = query.toString();
  return `/api/v1/admin/benchmark-runs${search === "" ? "" : `?${search}`}`;
}

export function runPath(id: string): string {
  return `/api/v1/admin/benchmark-runs/${encodeURIComponent(id)}`;
}

export const runsQueryKey = (filter: Omit<RunFilter, "cursor">) =>
  ["benchmark-runs", "list", filter.suite ?? "ALL", filter.releaseVersion ?? ""] as const;
export const runQueryKey = (id: string) => ["benchmark-runs", "detail", id] as const;

export async function fetchRuns(filter: RunFilter, fetchImpl?: FetchLike): Promise<RunsPage> {
  return (await getJson(runsPath(filter), fetchImpl)) as RunsPage;
}

export async function fetchRun(id: string, fetchImpl?: FetchLike): Promise<BenchmarkRun> {
  return (await getJson(runPath(id), fetchImpl)) as BenchmarkRun;
}

export async function approveRunWaiver(
  id: string,
  request: RunWaiverApprovalRequest,
  fetchImpl?: FetchLike,
): Promise<BenchmarkRun> {
  const response = await apiFetch(
    `${runPath(id)}/waiver-approvals`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
    fetchImpl,
  );
  return (await response.json()) as BenchmarkRun;
}

/** Only a PILOT run whose release gate FAILED can be waived (the server checks it too). */
export function canApprove(run: BenchmarkRun): boolean {
  return run.suite === "PILOT" && run.gateStatus === "FAILED";
}

export interface MetricRow {
  metric: string;
  baseline: number | undefined;
  candidate: number | undefined;
  delta: number | undefined;
  regressed: boolean;
  rate: boolean;
}

function num(value: number | null | undefined): number | undefined {
  return value ?? undefined;
}

/** The run's metrics with the gated baseline, candidate and delta of the published report. */
export function metricRows(run: BenchmarkRun): MetricRow[] {
  const gated = run.report?.gatedMetrics ?? {};
  const regressed = new Set(run.report?.regressed ?? []);
  const metrics = run.metrics ?? {};
  const names = new Set([...Object.keys(gated), ...Object.keys(metrics)]);
  const rank = (metric: string) => {
    const index = METRIC_ORDER.indexOf(metric);
    return index < 0 ? METRIC_ORDER.length : index;
  };
  return [...names]
    .map((metric) => {
      const values = gated[metric];
      return {
        metric,
        baseline: num(values?.baseline),
        candidate: num(values?.candidate ?? metrics[metric]),
        delta: num(values?.delta),
        regressed: regressed.has(metric),
        rate: RATE_METRICS.has(metric),
      };
    })
    .sort((a, b) => rank(a.metric) - rank(b.metric) || a.metric.localeCompare(b.metric));
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    const detail = error.problem?.detail ?? error.problem?.title;
    if (error.status === 403)
      return detail ?? "Not allowed: you are not in a waiver approver group.";
    if (error.status === 409) return detail ?? "Your approver group already approved this run.";
    if (error.status === 422) return detail ?? "The approval was refused; check the reason.";
    return detail ?? error.message;
  }
  return "The request failed; try again.";
}
