// Investigations API (US2, FR-024, FR-007): `GET /api/v1/investigations` (filters, keyset
// pagination), `GET /api/v1/investigations/{id}` and `GET /api/v1/investigations/{id}/evidence/{label}`.
import type { components, paths } from "@roottrail/api-client";

import { ApiError, getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type InvestigationSummary = components["schemas"]["InvestigationSummary"];
export type InvestigationDetail = components["schemas"]["InvestigationDetail"];
export type Hypothesis = components["schemas"]["Hypothesis"];
export type EvidenceItem = components["schemas"]["EvidenceItem"];
export type InvestigationStatus = components["schemas"]["InvestigationStatus"];
export type Outcome = components["schemas"]["Outcome"];
export type GradeFilter = components["schemas"]["GradeFilter"];
export type InvestigationsPage =
  paths["/api/v1/investigations"]["get"]["responses"][200]["content"]["application/json"];

export const STATUS_LABELS: Readonly<Record<InvestigationStatus, string>> = {
  RECEIVED: "Received",
  QUEUED: "Queued",
  RUNNING: "Running",
  REPORTING: "Reporting",
  COMPLETED: "Completed",
  HALTED: "Halted",
  FAILED: "Failed",
  NOT_INVESTIGATED: "Not investigated",
  PURGED: "PURGED",
};

export const OUTCOME_LABELS: Readonly<Record<Outcome, string>> = {
  RCA: "Root cause found",
  INSUFFICIENT_EVIDENCE: "Insufficient evidence",
  PARTIAL_BUDGET: "Partial (budget reached)",
  FAILED: "Failed",
};

export const GRADE_LABELS: Readonly<Record<GradeFilter, string>> = {
  UNGRADED: "Ungraded",
  CORRECT: "Correct",
  PARTIALLY_CORRECT: "Partially correct",
  WRONG: "Wrong",
};

/** Why an alert group was recorded without an investigation (FR-017, FR-038, FR-041). */
export const NOT_INVESTIGATED_LABELS: Readonly<Record<string, string>> = {
  STOPPED: "Not investigated (stopped)",
  CAPPED: "Not investigated (capped)",
  RATE_LIMITED: "Not investigated (rate limited)",
  NOT_ONBOARDED: "Not investigated (service not onboarded)",
};

export const VERDICT_LABELS: Readonly<Record<string, string>> = {
  SUPPORTED: "Supported",
  WEAKENED: "Weakened",
  REFUTED: "Refuted",
  NOT_VERIFIED: "Not verified",
};

export const DELIVERY_LABELS: Readonly<Record<string, string>> = {
  NOT_STARTED: "Not started",
  PENDING: "Pending",
  DELIVERED: "Delivered",
  FAILED: "Failed",
  GAVE_UP: "Gave up",
  SUPPRESSED: "Suppressed",
};

export const ACK_SOURCE_LABELS: Readonly<Record<string, string>> = {
  ALERTMANAGER_SILENCE: "Alertmanager silence",
  MATTERMOST_ACKNOWLEDGE: "Mattermost Acknowledge",
  ROOTTRAIL_ACTION: "RootTrail",
};

export const STATUSES = Object.keys(STATUS_LABELS) as InvestigationStatus[];
export const OUTCOMES = Object.keys(OUTCOME_LABELS) as Outcome[];
export const GRADES = Object.keys(GRADE_LABELS) as GradeFilter[];

export function labelOf(labels: Readonly<Record<string, string>>, value: unknown): string {
  if (typeof value !== "string" || value === "") return "—";
  return labels[value] ?? value;
}

export function isOneOf<T extends string>(values: readonly T[], value: string): value is T {
  return (values as readonly string[]).includes(value);
}

/** UNVERIFIED_* is shown as "UNVERIFIED - partial" (FR-037). */
export function isUnverified(verificationStatus: string | null | undefined): boolean {
  return typeof verificationStatus === "string" && verificationStatus.startsWith("UNVERIFIED");
}

export function formatConfidence(
  confidence: number | null | undefined,
  band: string | null | undefined,
): string {
  if (confidence === null || confidence === undefined) return "—";
  const percent = `${String(Math.round(confidence * 100))}%`;
  return band ? `${percent} (${band})` : percent;
}

export interface InvestigationFilter {
  service?: string;
  status?: InvestigationStatus;
  outcome?: Outcome;
  grade?: GradeFilter;
  /** ISO date-time */
  from?: string;
  /** ISO date-time */
  to?: string;
}

export function investigationsPath(
  filter: InvestigationFilter,
  cursor: string | undefined,
): string {
  const params = new URLSearchParams();
  if (filter.service) params.append("service", filter.service);
  if (filter.status) params.append("status", filter.status);
  if (filter.outcome) params.append("outcome", filter.outcome);
  if (filter.grade) params.append("grade", filter.grade);
  if (filter.from) params.set("from", filter.from);
  if (filter.to) params.set("to", filter.to);
  if (cursor !== undefined) params.set("cursor", cursor);
  const query = params.toString();
  return query === "" ? "/api/v1/investigations" : `/api/v1/investigations?${query}`;
}

export function investigationPath(id: string): string {
  return `/api/v1/investigations/${encodeURIComponent(id)}`;
}

export function evidencePath(id: string, label: string): string {
  return `${investigationPath(id)}/evidence/${encodeURIComponent(label)}`;
}

/** SPA route of an investigation (also the target of the Mattermost post links). */
export function investigationHref(id: string): string {
  return `/investigations/${encodeURIComponent(id)}`;
}

export async function fetchInvestigations(
  filter: InvestigationFilter,
  cursor: string | undefined,
  fetchImpl?: FetchLike,
): Promise<InvestigationsPage> {
  return (await getJson(investigationsPath(filter, cursor), fetchImpl)) as InvestigationsPage;
}

export async function fetchInvestigation(
  id: string,
  fetchImpl?: FetchLike,
): Promise<InvestigationDetail> {
  return (await getJson(investigationPath(id), fetchImpl)) as InvestigationDetail;
}

export async function fetchEvidence(
  id: string,
  label: string,
  fetchImpl?: FetchLike,
): Promise<EvidenceItem> {
  return (await getJson(evidencePath(id, label), fetchImpl)) as EvidenceItem;
}

/** Retry server and network errors once; client errors (403, 404) are final. */
export function retryUnlessClientError(failureCount: number, error: unknown): boolean {
  if (error instanceof ApiError && error.status >= 400 && error.status < 500) return false;
  return failureCount < 1;
}

export function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

/** 410: the investigation was PURGED after the 1-year retention; its trace and evidence are gone. */
export function isGone(error: unknown): boolean {
  return error instanceof ApiError && error.status === 410;
}

/** Evidence labels cited anywhere in the RCA, in order of first appearance. */
export function citedLabels(detail: InvestigationDetail): string[] {
  const labels: string[] = [];
  const add = (label: string | undefined) => {
    if (label && /^E\d+$/.test(label) && !labels.includes(label)) labels.push(label);
  };
  for (const match of (detail.rca?.summary ?? "").matchAll(/\[(E\d+)\]/g)) add(match[1]);
  for (const hypothesis of detail.rca?.hypotheses ?? []) {
    for (const citation of hypothesis.citations) add(citation.evidenceLabel);
  }
  return labels;
}
