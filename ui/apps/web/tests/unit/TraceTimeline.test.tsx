// T122 (TraceTimeline part): the redacted, hash-chained investigation trace (FR-025, US2).
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TraceTimeline } from "../../src/features/trace/TraceTimeline";
import { tracePath, traceTotals } from "../../src/features/trace/api";
import type { TraceStep } from "../../src/features/trace/api";

const ID = "7f1c2a9e-0000-4000-8000-000000000001";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

function stubFetch(handler: (url: string) => Response | undefined) {
  const fetchMock = vi.fn((input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    return Promise.resolve(handler(url) ?? new Response(null, { status: 404 }));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function renderTimeline(id: string = ID) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TraceTimeline investigationId={id} />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function step(seq: number, partial: Partial<TraceStep>): TraceStep {
  return {
    seq,
    at: `2026-12-10T08:00:0${String(seq)}Z`,
    phase: "GATHER",
    type: "NOTE",
    actor: "system",
    model: null,
    promptTemplateId: null,
    content: {},
    tokensIn: 0,
    tokensOut: 0,
    toolCalls: 0,
    durationMs: 0,
    evidenceLabel: null,
    hash: `h${String(seq)}`,
    ...partial,
  };
}

const STEPS: TraceStep[] = [
  step(1, {
    phase: "PLAN",
    type: "PROMPT",
    actor: "planner",
    model: "qwen3-32b",
    promptTemplateId: "planner@abc123",
    content: { messages: [{ role: "user", content: "db password is [REDACTED:SECRET]" }] },
    tokensIn: 1200,
    durationMs: 10,
  }),
  step(2, {
    phase: "PLAN",
    type: "MODEL_RESPONSE",
    actor: "planner",
    model: "qwen3-32b",
    content: { plan: ["check error rate for payments"] },
    tokensOut: 300,
    durationMs: 2400,
  }),
  step(3, {
    type: "POLICY_DECISION",
    actor: "policy",
    content: { decision: "deny", ruleId: "PROMQL_RANGE_TOO_WIDE" },
  }),
  step(4, {
    type: "TOOL_CALL",
    actor: "executor",
    content: { tool: "prometheus.query_range", query: "rate(http_requests_total[5m])" },
    toolCalls: 1,
    durationMs: 450,
  }),
  step(5, {
    type: "TOOL_RESULT",
    actor: "executor",
    content: { summary: "error rate 12% since 07:52" },
    evidenceLabel: "E1",
  }),
  step(6, {
    type: "INJECTION_FLAG",
    actor: "system",
    content: { rules: ["ignore-previous-instructions"], subject: "E2" },
  }),
  step(7, {
    phase: "VERIFY",
    type: "VERIFIER_FINDING",
    actor: "verifier",
    content: { hypothesis: "H1", verdict: "SUPPORTED" },
    tokensIn: 500,
    tokensOut: 100,
    durationMs: 1140,
  }),
];

describe("trace api helpers", () => {
  it("builds the trace page path with afterSeq", () => {
    expect(tracePath(ID, undefined)).toBe(`/api/v1/investigations/${ID}/trace`);
    expect(tracePath(ID, 200)).toBe(`/api/v1/investigations/${ID}/trace?afterSeq=200`);
    expect(tracePath("a/b", undefined)).toBe("/api/v1/investigations/a%2Fb/trace");
  });

  it("totals tokens, time and tool calls", () => {
    expect(traceTotals(STEPS)).toEqual({
      tokensIn: 1700,
      tokensOut: 400,
      durationMs: 4000,
      toolCalls: 1,
      steps: 7,
    });
  });
});

describe("TraceTimeline", () => {
  it("renders steps in seq order with every step kind and totals", async () => {
    // Out of order on the wire: the timeline orders by seq.
    stubFetch((url) =>
      url === tracePath(ID, undefined)
        ? json(200, { steps: [...STEPS].reverse(), chainVerified: true, nextAfterSeq: null })
        : undefined,
    );
    renderTimeline();

    const list = await screen.findByRole("list", { name: "Trace steps" });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(7);
    expect(items.map((item) => item.getAttribute("data-seq"))).toEqual([
      "1",
      "2",
      "3",
      "4",
      "5",
      "6",
      "7",
    ]);

    // Prompt is shown as stored (redacted) and labelled so; there is no way to reveal it.
    const prompt = items[0];
    if (prompt === undefined) throw new Error("missing prompt step");
    expect(within(prompt).getByText("Prompt (redacted)")).toBeInTheDocument();
    expect(within(prompt).getByText(/planner@abc123/)).toBeInTheDocument();
    expect(within(prompt).getByText(/\[REDACTED:SECRET\]/)).toBeInTheDocument();
    expect(within(prompt).queryByRole("button", { name: /reveal|unredact|show/i })).toBeNull();

    expect(within(items[1] as HTMLElement).getByText("Model response / plan")).toBeInTheDocument();
    expect(within(items[2] as HTMLElement).getByText("Policy decision")).toBeInTheDocument();
    expect(within(items[2] as HTMLElement).getByText(/PROMQL_RANGE_TOO_WIDE/)).toBeInTheDocument();
    expect(within(items[3] as HTMLElement).getByText("Tool call")).toBeInTheDocument();
    expect(within(items[4] as HTMLElement).getByText("Tool result")).toBeInTheDocument();
    expect(within(items[4] as HTMLElement).getByText("E1")).toBeInTheDocument();
    expect(within(items[5] as HTMLElement).getByText("Injection suspected")).toBeInTheDocument();
    expect(within(items[6] as HTMLElement).getByText("Verifier finding")).toBeInTheDocument();

    // Per-step duration and tokens.
    expect(within(items[1] as HTMLElement).getByText("2.4 s")).toBeInTheDocument();
    expect(within(items[0] as HTMLElement).getByText("1200 in / 0 out")).toBeInTheDocument();

    // Totals.
    const totals = screen.getByRole("region", { name: "Trace totals" });
    expect(within(totals).getByText("1700 in / 400 out")).toBeInTheDocument();
    expect(within(totals).getByText("4.0 s")).toBeInTheDocument();
    expect(within(totals).getByTestId("total-tool-calls")).toHaveTextContent("1");

    expect(screen.getByText("Hash chain verified")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("warns prominently when the hash chain does not verify", async () => {
    stubFetch(() => json(200, { steps: STEPS, chainVerified: false, nextAfterSeq: null }));
    renderTimeline();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/hash chain could not be verified/i);
    expect(screen.queryByText("Hash chain verified")).toBeNull();
  });

  it("loads further pages with afterSeq and keeps the chain warning if any page fails", async () => {
    const fetchMock = stubFetch((url) => {
      if (url === tracePath(ID, undefined)) {
        return json(200, { steps: STEPS.slice(0, 4), chainVerified: true, nextAfterSeq: 4 });
      }
      if (url === tracePath(ID, 4)) {
        return json(200, { steps: STEPS.slice(4), chainVerified: false, nextAfterSeq: null });
      }
      return undefined;
    });
    renderTimeline();
    const more = await screen.findByRole("button", { name: "Load more steps" });
    expect(screen.getAllByRole("listitem")).toHaveLength(4);
    expect(screen.getByText(/more steps not loaded/i)).toBeInTheDocument();
    fireEvent.click(more);
    expect(await screen.findByRole("alert")).toHaveTextContent(/could not be verified/i);
    expect(screen.getAllByRole("listitem")).toHaveLength(7);
    expect(screen.queryByRole("button", { name: "Load more steps" })).toBeNull();
    expect(fetchMock).toHaveBeenCalledWith(tracePath(ID, 4), expect.anything());
  });

  it("shows no trace for a purged investigation (410 Gone)", async () => {
    stubFetch(() =>
      json(410, { title: "Gone", status: 410, detail: "Investigation purged after retention" }),
    );
    renderTimeline();
    expect(await screen.findByText(/trace was purged/i)).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Trace steps" })).toBeNull();
  });

  it("shows not found for an unknown or invisible investigation (404)", async () => {
    stubFetch(() => json(404, { title: "Not Found", status: 404 }));
    renderTimeline();
    expect(await screen.findByText(/no trace is available/i)).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Trace steps" })).toBeNull();
  });

  it("reports other errors", async () => {
    stubFetch(() => json(500, { title: "boom", status: 500 }));
    renderTimeline();
    expect(await screen.findByRole("alert")).toHaveTextContent(/could not be loaded/i);
  });

  it("says so when the trace is empty", async () => {
    stubFetch(() => json(200, { steps: [], chainVerified: true, nextAfterSeq: null }));
    renderTimeline();
    expect(await screen.findByText("No trace steps recorded.")).toBeInTheDocument();
  });
});
