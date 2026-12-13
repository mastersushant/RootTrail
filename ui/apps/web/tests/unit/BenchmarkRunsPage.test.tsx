// T175d UI (Principle IV, research R17): replay-benchmark runs per release with their gate status,
// metrics with deltas against the baseline, the regression report and the waiver panel. The
// approve form needs a reason and is shown only to approver-group members (`waiverApprover` of
// GET /me) for a FAILED PILOT run, and never to AUDITOR, who reads only.
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";
import { canApprove, metricRows, runsPath } from "../../src/features/benchmarks/api";
import type { BenchmarkRun } from "../../src/features/benchmarks/api";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

type Handler = (url: string, init: RequestInit | undefined) => Response | undefined;

function stubApi(roles: string[], waiverApprover: boolean, handler: Handler) {
  const fetchMock = vi.fn((input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url === "/api/v1/me") {
      return Promise.resolve(
        json(200, {
          subject: "lead-b",
          displayName: "Lead B",
          roles,
          services: [],
          waiverApprover,
        }),
      );
    }
    return Promise.resolve(handler(url, init) ?? new Response(null, { status: 404 }));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function renderAt(path: string) {
  render(<App history={createMemoryHistory({ initialEntries: [path] })} />);
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const FAILED_ID = "11111111-1111-4111-8111-111111111111";
const PASSED_ID = "22222222-2222-4222-8222-222222222222";
const MEMORY_ID = "33333333-3333-4333-8333-333333333333";
const BASELINE_ID = "44444444-4444-4444-8444-444444444444";

const FAILED: BenchmarkRun = {
  id: FAILED_ID,
  suite: "PILOT",
  releaseVersion: "1.6.0",
  modelRoutingVersion: "mr-abc",
  status: "COMPLETED",
  failureReason: null,
  startedAt: "2026-12-12T03:00:00Z",
  finishedAt: "2026-12-12T04:00:00Z",
  caseCount: 40,
  metrics: { top1: 0.6, top3: 0.7, citationValidity: 0.95, injectionPassRate: 1, cost: 12.5 },
  baselineRunId: BASELINE_ID,
  regression: true,
  gateStatus: "FAILED",
  waiver: {
    reason: "two relabelled cases",
    approvals: [
      {
        subject: "lead-a",
        group: "tech-leads",
        reason: "two relabelled cases",
        at: "2026-12-12T09:00:00Z",
      },
    ],
  },
  publishedAt: "2026-12-12T04:00:00Z",
  report: {
    release: "1.6.0",
    gateStatus: "FAILED",
    baselineRunId: BASELINE_ID,
    baselineRelease: "1.5.0",
    gatedMetrics: {
      top1: { baseline: 0.6, candidate: 0.6, delta: 0 },
      top3: { baseline: 0.8, candidate: 0.7, delta: -0.1 },
    },
    regressed: ["top3"],
    cases: 40,
  },
};

const PASSED: BenchmarkRun = {
  ...FAILED,
  id: PASSED_ID,
  releaseVersion: "1.5.0",
  regression: false,
  gateStatus: "PASSED",
  waiver: null,
  report: { ...FAILED.report, gatedMetrics: {}, regressed: [], gateStatus: "PASSED" },
};

const MEMORY: BenchmarkRun = {
  ...FAILED,
  id: MEMORY_ID,
  suite: "MEMORY_PROMOTION",
  waiver: null,
};

function handler(url: string, init: RequestInit | undefined): Response | undefined {
  if (url === "/api/v1/admin/benchmark-runs") {
    return json(200, { items: [FAILED, PASSED, MEMORY], nextCursor: null });
  }
  if (init?.method === "POST") return undefined;
  if (url === `/api/v1/admin/benchmark-runs/${FAILED_ID}`) return json(200, FAILED);
  if (url === `/api/v1/admin/benchmark-runs/${PASSED_ID}`) return json(200, PASSED);
  if (url === `/api/v1/admin/benchmark-runs/${MEMORY_ID}`) return json(200, MEMORY);
  return undefined;
}

async function openRun(id: string) {
  const table = await screen.findByRole("table", { name: "Benchmark runs" });
  const row = within(table)
    .getAllByRole("row")
    .find((r) => r.textContent.includes(id.slice(0, 8)));
  if (!row) throw new Error(`no row for ${id}`);
  fireEvent.click(within(row).getByRole("button", { name: "View" }));
  return screen.findByRole("region", { name: "Run details" });
}

describe("benchmark run helpers", () => {
  it("builds the list path with filters and cursor", () => {
    expect(runsPath({})).toBe("/api/v1/admin/benchmark-runs");
    expect(runsPath({ suite: "PILOT", releaseVersion: "1.6.0", cursor: "c 1" })).toBe(
      "/api/v1/admin/benchmark-runs?suite=PILOT&releaseVersion=1.6.0&cursor=c+1",
    );
  });

  it("merges gated deltas with the other metrics, gated metrics first", () => {
    const rows = metricRows(FAILED);
    expect(rows.map((r) => r.metric)).toEqual([
      "top1",
      "top3",
      "citationValidity",
      "injectionPassRate",
      "cost",
    ]);
    expect(rows[1]).toMatchObject({ baseline: 0.8, candidate: 0.7, delta: -0.1, regressed: true });
    expect(rows[2]).toMatchObject({ baseline: undefined, candidate: 0.95, delta: undefined });
    expect(rows[4]).toMatchObject({ metric: "cost", candidate: 12.5, rate: false });
    expect(metricRows({ ...FAILED, metrics: {}, report: null })).toEqual([]);
  });

  it("allows approval only of a FAILED PILOT run", () => {
    expect(canApprove(FAILED)).toBe(true);
    expect(canApprove(PASSED)).toBe(false);
    expect(canApprove(MEMORY)).toBe(false);
  });
});

describe("benchmark runs screen", () => {
  it("is in the navigation of operators and auditors", async () => {
    stubApi(["AUDITOR"], false, handler);
    renderAt("/investigations");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Release benchmarks" })).toHaveAttribute(
      "href",
      "/admin/benchmarks",
    );
  });

  it("is in the navigation of a viewer who is a waiver approver, not of other viewers", async () => {
    stubApi(["VIEWER"], true, handler);
    renderAt("/investigations");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Release benchmarks" })).toBeInTheDocument();
    expect(within(nav).getByRole("link", { name: "Memory & benchmarks" })).toBeInTheDocument();
    expect(within(nav).queryByRole("link", { name: "Audit" })).toBeNull();
    cleanup();
    stubApi(["VIEWER"], false, handler);
    renderAt("/investigations");
    const viewerNav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(viewerNav).queryByRole("link", { name: "Release benchmarks" })).toBeNull();
    expect(within(viewerNav).queryByRole("link", { name: "Memory & benchmarks" })).toBeNull();
  });

  it("lists runs with suite, release and gate status", async () => {
    stubApi(["OPERATOR"], false, handler);
    renderAt("/admin/benchmarks");
    const table = await screen.findByRole("table", { name: "Benchmark runs" });
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("PILOT");
    expect(rows[1]).toHaveTextContent("1.6.0");
    expect(rows[1]).toHaveTextContent("FAILED");
    expect(rows[1]).toHaveTextContent("Regression");
    expect(rows[2]).toHaveTextContent("PASSED");
    expect(rows[3]).toHaveTextContent("MEMORY_PROMOTION");
  });

  it("filters by suite and release", async () => {
    const fetchMock = stubApi(["OPERATOR"], false, handler);
    renderAt("/admin/benchmarks");
    await screen.findByRole("table", { name: "Benchmark runs" });
    fireEvent.change(screen.getByLabelText("Suite"), { target: { value: "PILOT" } });
    fireEvent.change(screen.getByLabelText("Release"), { target: { value: "1.6.0" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    await waitFor(() => {
      expect(
        fetchMock.mock.calls.some(
          ([u]) => u === "/api/v1/admin/benchmark-runs?suite=PILOT&releaseVersion=1.6.0",
        ),
      ).toBe(true);
    });
  });

  it("loads the next page", async () => {
    stubApi(["OPERATOR"], false, (url, init) => {
      if (url === "/api/v1/admin/benchmark-runs") {
        return json(200, { items: [FAILED], nextCursor: "next" });
      }
      if (url === "/api/v1/admin/benchmark-runs?cursor=next") {
        return json(200, { items: [PASSED], nextCursor: null });
      }
      return handler(url, init);
    });
    renderAt("/admin/benchmarks");
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    const table = screen.getByRole("table", { name: "Benchmark runs" });
    expect(await within(table).findByText("PASSED")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("shows metrics with deltas, the regression report and the waiver", async () => {
    stubApi(["OPERATOR"], false, handler);
    renderAt("/admin/benchmarks");
    const details = await openRun(FAILED_ID);
    const metrics = await within(details).findByRole("table", { name: "Benchmark metrics" });
    expect(within(metrics).getByRole("row", { name: /top3 80% 70% -10 pp/ })).toBeInTheDocument();
    expect(within(metrics).getByRole("row", { name: /top1 60% 60% 0 pp/ })).toBeInTheDocument();
    expect(within(metrics).getByRole("row", { name: /cost — 12.5 —/ })).toBeInTheDocument();
    expect(details).toHaveTextContent("Regressed: top3");
    expect(details).toHaveTextContent("1.5.0");
    const waiver = within(details).getByRole("region", { name: "Waiver" });
    expect(waiver).toHaveTextContent("lead-a");
    expect(waiver).toHaveTextContent("tech-leads");
    expect(waiver).toHaveTextContent("two relabelled cases");
    expect(within(details).queryByRole("form", { name: "Approve waiver" })).toBeNull();
  });

  it("lets an approver approve a failed pilot run with a reason", async () => {
    const fetchMock = stubApi(["OPERATOR"], true, (url, init) => {
      if (url === `/api/v1/admin/benchmark-runs/${FAILED_ID}/waiver-approvals`) {
        return json(200, {
          ...FAILED,
          gateStatus: "WAIVED",
          waiver: {
            reason: "two relabelled cases",
            approvals: [
              ...(FAILED.waiver?.approvals ?? []),
              { subject: "lead-b", group: "product-leads", reason: "ok", at: "2026-12-12T10:00Z" },
            ],
          },
        });
      }
      return handler(url, init);
    });
    renderAt("/admin/benchmarks");
    const details = await openRun(FAILED_ID);
    const form = await within(details).findByRole("form", { name: "Approve waiver" });
    const button = within(form).getByRole("button", { name: "Approve waiver" });
    expect(button).toBeDisabled();
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "accepted" } });
    fireEvent.click(button);
    expect(await within(details).findByText("product-leads")).toBeInTheDocument();
    expect(within(details).queryByRole("form", { name: "Approve waiver" })).toBeNull();
    const call = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    expect(JSON.parse(call?.[1]?.body as string)).toEqual({ reason: "accepted" });
  });

  it("shows the API's 409 for a second approval by the same group", async () => {
    stubApi(["OPERATOR"], true, (url, init) =>
      init?.method === "POST"
        ? json(409, { status: 409, detail: "Your approver group already approved this run." })
        : handler(url, init),
    );
    renderAt("/admin/benchmarks");
    const details = await openRun(FAILED_ID);
    const form = await within(details).findByRole("form", { name: "Approve waiver" });
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "again" } });
    fireEvent.click(within(form).getByRole("button", { name: "Approve waiver" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent("already approved");
  });

  it("offers no approve form for a passed run or a memory-promotion run", async () => {
    stubApi(["OPERATOR"], true, handler);
    renderAt("/admin/benchmarks");
    let details = await openRun(PASSED_ID);
    await within(details).findByText(/gate PASSED/);
    expect(within(details).queryByRole("form", { name: "Approve waiver" })).toBeNull();
    details = await openRun(MEMORY_ID);
    await within(details).findByText(/MEMORY_PROMOTION/);
    expect(within(details).queryByRole("form", { name: "Approve waiver" })).toBeNull();
  });

  it("is read-only for auditors, even approver-group members", async () => {
    stubApi(["AUDITOR"], true, handler);
    renderAt("/admin/benchmarks");
    expect(await screen.findByText(/read-only/i)).toBeInTheDocument();
    const details = await openRun(FAILED_ID);
    await within(details).findByRole("table", { name: "Benchmark metrics" });
    expect(within(details).queryByRole("form", { name: "Approve waiver" })).toBeNull();
  });
});
