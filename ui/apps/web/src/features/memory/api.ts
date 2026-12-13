// Memory promotion batch API (T175c; FR-042, Principle IV, research R22):
// `GET /api/v1/admin/memory-batches`, `GET /admin/memory-batches/{id}` and
// `POST /admin/memory-batches/{id}/waiver-approvals`. The server records the caller's own SSO
// identity and group, refuses non-approvers and AUDITOR (403) and a second approval by the same
// user or group (409), and promotes the batch once both approver groups approved.
import type { components, paths } from "@roottrail/api-client";

import { ApiError, apiFetch, getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type MemoryPromotionBatch = components["schemas"]["MemoryPromotionBatch"];
export type BatchStatus = NonNullable<MemoryPromotionBatch["status"]>;
export type BatchWaiver = NonNullable<MemoryPromotionBatch["waiver"]>;
export type BatchWaiverApproval = NonNullable<BatchWaiver["approvals"]>[number];
export type BatchesPage =
  paths["/api/v1/admin/memory-batches"]["get"]["responses"][200]["content"]["application/json"];
export type BatchWaiverApprovalRequest =
  paths["/api/v1/admin/memory-batches/{id}/waiver-approvals"]["post"]["requestBody"]["content"]["application/json"];

export const BATCH_STATUSES: readonly BatchStatus[] = [
  "OPEN",
  "EVALUATING",
  "PROMOTED",
  "REJECTED",
];

export const MIN_REASON_LENGTH = 3;
export const MAX_WAIVER_REASON_LENGTH = 2000;

/** Report metrics in the order data-model.md lists them; other metrics follow alphabetically. */
const METRIC_ORDER = ["top1", "top3", "citationValidity", "injectionPassRate"];

export interface BatchFilter {
  status?: BatchStatus | undefined;
  cursor?: string | undefined;
}

export function batchesPath({ status, cursor }: BatchFilter): string {
  const query = new URLSearchParams();
  if (status !== undefined) query.set("status", status);
  if (cursor !== undefined) query.set("cursor", cursor);
  const search = query.toString();
  return `/api/v1/admin/memory-batches${search === "" ? "" : `?${search}`}`;
}

export function batchPath(id: string): string {
  return `/api/v1/admin/memory-batches/${encodeURIComponent(id)}`;
}

export const batchesQueryKey = (status: BatchStatus | undefined) =>
  ["memory-batches", "list", status ?? "ALL"] as const;
export const batchQueryKey = (id: string) => ["memory-batches", "detail", id] as const;

export async function fetchBatches(
  filter: BatchFilter,
  fetchImpl?: FetchLike,
): Promise<BatchesPage> {
  return (await getJson(batchesPath(filter), fetchImpl)) as BatchesPage;
}

export async function fetchBatch(id: string, fetchImpl?: FetchLike): Promise<MemoryPromotionBatch> {
  return (await getJson(batchPath(id), fetchImpl)) as MemoryPromotionBatch;
}

export async function approveBatchWaiver(
  id: string,
  request: BatchWaiverApprovalRequest,
  fetchImpl?: FetchLike,
): Promise<MemoryPromotionBatch> {
  const response = await apiFetch(
    `${batchPath(id)}/waiver-approvals`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
    fetchImpl,
  );
  return (await response.json()) as MemoryPromotionBatch;
}

export interface ReportRow {
  metric: string;
  baseline: number | undefined;
  candidate: number | undefined;
  delta: number | undefined;
}

export function reportRows(batch: MemoryPromotionBatch): ReportRow[] {
  const rank = (metric: string) => {
    const index = METRIC_ORDER.indexOf(metric);
    return index < 0 ? METRIC_ORDER.length : index;
  };
  return Object.entries(batch.report ?? {})
    .map(([metric, values]) => ({
      metric,
      baseline: values.baseline,
      candidate: values.candidate,
      delta: values.delta,
    }))
    .sort((a, b) => rank(a.metric) - rank(b.metric) || a.metric.localeCompare(b.metric));
}

function round1(value: number): string {
  return (Math.round(value * 1000) / 10).toString();
}

/** A rate (0-1) as a percentage. */
export function formatRate(value: number | undefined): string {
  return value === undefined ? "—" : `${round1(value)}%`;
}

/** A rate difference in signed percentage points. */
export function formatDelta(value: number | undefined): string {
  if (value === undefined) return "—";
  const text = round1(value);
  return value > 0 ? `+${text} pp` : `${text} pp`;
}

/**
 * The per-approval reason (`Waiver.approvals[].reason`, redacted). Waivers stored before
 * approvals carried their own reason have none; the caller then shows the waiver's `reason`.
 */
export function approvalReason(approval: BatchWaiverApproval): string | undefined {
  return approval.reason === undefined || approval.reason === "" ? undefined : approval.reason;
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    const detail = error.problem?.detail ?? error.problem?.title;
    if (error.status === 403)
      return detail ?? "Not allowed: you are not in a waiver approver group.";
    if (error.status === 409) return detail ?? "Your approver group already approved this batch.";
    if (error.status === 422) return detail ?? "The approval was refused; check the reason.";
    return detail ?? error.message;
  }
  return "The approval failed; try again.";
}
