// Trace API (FR-025, US2): `GET /api/v1/investigations/{id}/trace`, paged by `afterSeq`, with the
// hash-chain verification result for the returned range (research R10).
import type { components, paths } from "@roottrail/api-client";

import { getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type TraceStep = components["schemas"]["TraceStep"];
export type TraceStepType = NonNullable<TraceStep["type"]>;
export type TracePage =
  paths["/api/v1/investigations/{id}/trace"]["get"]["responses"][200]["content"]["application/json"];

export function tracePath(investigationId: string, afterSeq: number | undefined): string {
  const base = `/api/v1/investigations/${encodeURIComponent(investigationId)}/trace`;
  return afterSeq === undefined ? base : `${base}?afterSeq=${String(afterSeq)}`;
}

export async function fetchTracePage(
  investigationId: string,
  afterSeq: number | undefined,
  fetchImpl?: FetchLike,
): Promise<TracePage> {
  return (await getJson(tracePath(investigationId, afterSeq), fetchImpl)) as TracePage;
}

export interface TraceTotals {
  tokensIn: number;
  tokensOut: number;
  durationMs: number;
  toolCalls: number;
  steps: number;
}

export function traceTotals(steps: readonly TraceStep[]): TraceTotals {
  const totals: TraceTotals = { tokensIn: 0, tokensOut: 0, durationMs: 0, toolCalls: 0, steps: 0 };
  for (const step of steps) {
    totals.tokensIn += step.tokensIn ?? 0;
    totals.tokensOut += step.tokensOut ?? 0;
    totals.durationMs += step.durationMs ?? 0;
    totals.toolCalls += step.toolCalls ?? 0;
    totals.steps += 1;
  }
  return totals;
}

/** Steps of all loaded pages in `seq` order, without duplicates. */
export function orderedSteps(pages: readonly TracePage[]): TraceStep[] {
  const bySeq = new Map<number, TraceStep>();
  const unsequenced: TraceStep[] = [];
  for (const page of pages) {
    for (const step of page.steps) {
      if (step.seq === undefined) unsequenced.push(step);
      else bySeq.set(step.seq, step);
    }
  }
  return [...[...bySeq.values()].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0)), ...unsequenced];
}

export const STEP_LABELS: Record<TraceStepType, string> = {
  PROMPT: "Prompt (redacted)",
  MODEL_RESPONSE: "Model response / plan",
  TOOL_CALL: "Tool call",
  TOOL_RESULT: "Tool result",
  POLICY_DECISION: "Policy decision",
  VERIFIER_FINDING: "Verifier finding",
  BUDGET_EVENT: "Budget event",
  KILL_SWITCH: "Kill switch",
  INJECTION_FLAG: "Injection suspected",
  ERROR: "Error",
  NOTE: "Note",
};

export function formatDuration(ms: number): string {
  if (ms < 1000) return `${String(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  const minutes = Math.floor(ms / 60_000);
  const seconds = Math.round((ms % 60_000) / 1000);
  return `${String(minutes)} min ${String(seconds)} s`;
}

/** The step's stored (already redacted) payload as text; never re-expanded or un-masked. */
export function contentText(content: unknown): string {
  if (content === undefined || content === null) return "";
  if (typeof content === "string") return content;
  return JSON.stringify(content, null, 2);
}
