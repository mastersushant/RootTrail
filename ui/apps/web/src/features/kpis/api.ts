// KPI API (US3-3, FR-031): `GET /api/v1/kpis?from=&to=` answers one KpiSet overall and one per
// visible service for the chosen period (whole days).
import type { components, paths } from "@roottrail/api-client";

import { getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";
import { ACK_SOURCE_LABELS } from "../investigations/api";

export type KpiSet = components["schemas"]["KpiSet"];
export type KpiResponse =
  paths["/api/v1/kpis"]["get"]["responses"][200]["content"]["application/json"];

export interface Period {
  /** ISO date (YYYY-MM-DD), inclusive */
  from: string;
  /** ISO date (YYYY-MM-DD), inclusive */
  to: string;
}

export const PERIOD_PRESETS = [
  { value: "7", label: "Last 7 days", days: 7 },
  { value: "30", label: "Last 30 days", days: 30 },
  { value: "90", label: "Last 90 days", days: 90 },
] as const;

export const DEFAULT_PERIOD_DAYS = 30;

/** First-acknowledgement sources (FR-036) plus the alerts nobody acknowledged. */
export const FIRST_ACK_LABELS: Readonly<Record<string, string>> = {
  ...ACK_SOURCE_LABELS,
  UNACKNOWLEDGED: "Not acknowledged",
};

const DAY_MS = 86_400_000;

function isoDate(date: Date): string {
  return date.toISOString().slice(0, 10);
}

/** The last `days` whole UTC days, today included. */
export function periodRange(days: number, now: Date = new Date()): Period {
  const today = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate());
  return { from: isoDate(new Date(today - (days - 1) * DAY_MS)), to: isoDate(new Date(today)) };
}

export function isIsoDate(value: string): boolean {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) && !Number.isNaN(Date.parse(value));
}

export function kpisPath(period: Period): string {
  const params = new URLSearchParams({ from: period.from, to: period.to });
  return `/api/v1/kpis?${params.toString()}`;
}

export async function fetchKpis(period: Period, fetchImpl?: FetchLike): Promise<KpiResponse> {
  return (await getJson(kpisPath(period), fetchImpl)) as KpiResponse;
}

const DASH = "—";
const percent = new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 1 });
const count = new Intl.NumberFormat("en-US");
const ratio = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });
const smallAmount = new Intl.NumberFormat("en-US", { maximumSignificantDigits: 3 });
const amount = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });

function isNumber(value: number | null | undefined): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

/** Seconds as "42s", "4m 0s" or "1h 2m". */
export function formatDuration(seconds: number | null | undefined): string {
  if (!isNumber(seconds)) return DASH;
  const total = Math.round(seconds);
  if (total < 60) return `${String(total)}s`;
  if (total < 3600) return `${String(Math.floor(total / 60))}m ${String(total % 60)}s`;
  return `${String(Math.floor(total / 3600))}h ${String(Math.floor((total % 3600) / 60))}m`;
}

/** A 0..1 share as a percentage. */
export function formatRate(value: number | null | undefined): string {
  return isNumber(value) ? percent.format(value) : DASH;
}

export function formatCount(value: number | null | undefined): string {
  return isNumber(value) ? count.format(value) : DASH;
}

export function formatRatio(value: number | null | undefined): string {
  return isNumber(value) ? ratio.format(value) : DASH;
}

/** Cost in the configured cost units (tokens × per-model unit cost, research R5, R20). */
export function formatCost(value: number | null | undefined): string {
  if (!isNumber(value)) return DASH;
  return Math.abs(value) < 1 ? smallAmount.format(value) : amount.format(value);
}

/** First-ack counts in a stable order: the known sources, then any others, then unacknowledged. */
export function firstAckRows(counts: KpiSet["firstAckBySource"]): [string, number][] {
  const entries = Object.entries(counts ?? {});
  const order = Object.keys(FIRST_ACK_LABELS);
  const rank = (key: string) => {
    if (key === "UNACKNOWLEDGED") return Number.MAX_SAFE_INTEGER;
    const index = order.indexOf(key);
    return index < 0 ? order.length : index;
  };
  return entries.sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b));
}
