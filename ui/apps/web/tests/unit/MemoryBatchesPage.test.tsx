// T175c UI (FR-042, Principle IV): memory promotion batches with their benchmark deltas and
// regression report, and the waiver panel (approvals, groups, reasons). The approve form needs a
// reason, is shown only to approver-group members (`waiverApprover` of GET /me) for a REJECTED
// batch, and never to AUDITOR, who reads only.
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";
import { batchesPath, formatDelta, reportRows } from "../../src/features/memory/api";
import type { MemoryPromotionBatch } from "../../src/features/memory/api";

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

const REJECTED_ID = "55555555-5555-4555-8555-555555555555";
const PROMOTED_ID = "66666666-6666-4666-8666-666666666666";

const REJECTED: MemoryPromotionBatch = {
  id: REJECTED_ID,
  status: "REJECTED",
  openedAt: "2026-12-01T00:00:00Z",
  closedAt: "2026-12-08T00:00:00Z",
  entryCount: 12,
  benchmarkRunId: "77777777-7777-4777-8777-777777777777",
  baselineRunId: "88888888-8888-4888-8888-888888888888",
  regression: true,
  report: {
    top1: { baseline: 0.6, candidate: 0.55, delta: -0.05 },
    top3: { baseline: 0.8, candidate: 0.82, delta: 0.02 },
  },
  waiver: {
    reason: "known flaky case",
    approvals: [{ subject: "lead-a", group: "tech-leads", at: "2026-12-09T09:00:00Z" }],
  },
  decidedAt: "2026-12-08T00:00:00Z",
  decidedBy: "system",
};

const PROMOTED: MemoryPromotionBatch = {
  ...REJECTED,
  id: PROMOTED_ID,
  status: "PROMOTED",
  regression: false,
  report: { top1: { baseline: 0.6, candidate: 0.62, delta: 0.02 } },
  waiver: null,
};

function handler(url: string, init: RequestInit | undefined): Response | undefined {
  if (url === "/api/v1/admin/memory-batches") {
    return json(200, { items: [REJECTED, PROMOTED], nextCursor: null });
  }
  if (url === `/api/v1/admin/memory-batches/${REJECTED_ID}` && init?.method !== "POST") {
    return json(200, REJECTED);
  }
  if (url === `/api/v1/admin/memory-batches/${PROMOTED_ID}`) return json(200, PROMOTED);
  return undefined;
}

async function openBatch(id: string) {
  const table = await screen.findByRole("table", { name: "Promotion batches" });
  const row = within(table)
    .getAllByRole("row")
    .find((r) => r.textContent.includes(id.slice(0, 8)));
  if (!row) throw new Error(`no row for ${id}`);
  fireEvent.click(within(row).getByRole("button", { name: "View" }));
  return screen.findByRole("region", { name: "Batch details" });
}

describe("memory batch helpers", () => {
  it("builds the list path with filter and cursor", () => {
    expect(batchesPath({})).toBe("/api/v1/admin/memory-batches");
    expect(batchesPath({ status: "REJECTED", cursor: "c 1" })).toBe(
      "/api/v1/admin/memory-batches?status=REJECTED&cursor=c+1",
    );
  });

  it("lists report metrics in a stable order with signed deltas", () => {
    const rows = reportRows({
      ...REJECTED,
      report: {
        injectionPassRate: { baseline: 1, candidate: 1, delta: 0 },
        top1: { baseline: 0.6, candidate: 0.55, delta: -0.05 },
        custom: { baseline: 1, candidate: 2, delta: 1 },
      },
    });
    expect(rows.map((row) => row.metric)).toEqual(["top1", "injectionPassRate", "custom"]);
    expect(formatDelta(-0.05)).toBe("-5 pp");
    expect(formatDelta(0.02)).toBe("+2 pp");
    expect(formatDelta(undefined)).toBe("—");
    expect(reportRows({ ...REJECTED, report: null })).toEqual([]);
  });
});

describe("memory batches screen", () => {
  it("is in the navigation of operators and auditors", async () => {
    stubApi(["AUDITOR"], false, handler);
    renderAt("/investigations");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Memory & benchmarks" })).toHaveAttribute(
      "href",
      "/admin/memory",
    );
  });

  it("lists batches with status, entries and regression", async () => {
    stubApi(["OPERATOR"], false, handler);
    renderAt("/admin/memory");
    const table = await screen.findByRole("table", { name: "Promotion batches" });
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("REJECTED");
    expect(rows[1]).toHaveTextContent("12");
    expect(rows[1]).toHaveTextContent("Regression");
    expect(rows[2]).toHaveTextContent("PROMOTED");
  });

  it("filters by status", async () => {
    const fetchMock = stubApi(["OPERATOR"], false, (url, init) =>
      url === "/api/v1/admin/memory-batches?status=REJECTED"
        ? json(200, { items: [REJECTED], nextCursor: null })
        : handler(url, init),
    );
    renderAt("/admin/memory");
    await screen.findByRole("table", { name: "Promotion batches" });
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "REJECTED" } });
    await waitFor(() => {
      expect(
        fetchMock.mock.calls.some(([u]) => u === "/api/v1/admin/memory-batches?status=REJECTED"),
      ).toBe(true);
    });
  });

  it("loads the next page", async () => {
    stubApi(["OPERATOR"], false, (url, init) => {
      if (url === "/api/v1/admin/memory-batches") {
        return json(200, { items: [REJECTED], nextCursor: "next" });
      }
      if (url === "/api/v1/admin/memory-batches?cursor=next") {
        return json(200, { items: [PROMOTED], nextCursor: null });
      }
      return handler(url, init);
    });
    renderAt("/admin/memory");
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    const table = screen.getByRole("table", { name: "Promotion batches" });
    expect(await within(table).findByText("PROMOTED")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("shows the regression report and the waiver with approvals, groups and reason", async () => {
    stubApi(["OPERATOR"], false, handler);
    renderAt("/admin/memory");
    const details = await openBatch(REJECTED_ID);
    expect(
      await within(details).findByText(/regression against the baseline/i),
    ).toBeInTheDocument();
    const report = within(details).getByRole("table", { name: "Benchmark deltas" });
    expect(within(report).getByRole("row", { name: /top1 60% 55% -5 pp/ })).toBeInTheDocument();
    expect(within(report).getByRole("row", { name: /top3 80% 82% \+2 pp/ })).toBeInTheDocument();
    const waiver = within(details).getByRole("region", { name: "Waiver" });
    expect(waiver).toHaveTextContent("known flaky case");
    expect(waiver).toHaveTextContent("lead-a");
    expect(waiver).toHaveTextContent("tech-leads");
    expect(within(details).queryByRole("form", { name: "Approve waiver" })).toBeNull();
  });

  it("lets an approver approve a rejected batch with a reason", async () => {
    const fetchMock = stubApi(["OPERATOR"], true, (url, init) => {
      if (url === `/api/v1/admin/memory-batches/${REJECTED_ID}/waiver-approvals`) {
        return json(200, {
          ...REJECTED,
          status: "PROMOTED",
          waiver: {
            reason: "known flaky case",
            approvals: [
              ...(REJECTED.waiver?.approvals ?? []),
              { subject: "lead-b", group: "product-leads", at: "2026-12-10T09:00:00Z" },
            ],
          },
        });
      }
      return handler(url, init);
    });
    renderAt("/admin/memory");
    const details = await openBatch(REJECTED_ID);
    const form = await within(details).findByRole("form", { name: "Approve waiver" });
    const button = within(form).getByRole("button", { name: "Approve waiver" });
    expect(button).toBeDisabled();
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "accepted" } });
    fireEvent.click(button);
    expect(await within(details).findByText("product-leads")).toBeInTheDocument();
    const call = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    expect(JSON.parse(call?.[1]?.body as string)).toEqual({ reason: "accepted" });
  });

  it("shows the API's 409 for a second approval by the same group", async () => {
    stubApi(["OPERATOR"], true, (url, init) =>
      init?.method === "POST"
        ? json(409, { status: 409, detail: "Your approver group already approved this batch." })
        : handler(url, init),
    );
    renderAt("/admin/memory");
    const details = await openBatch(REJECTED_ID);
    const form = await within(details).findByRole("form", { name: "Approve waiver" });
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "again" } });
    fireEvent.click(within(form).getByRole("button", { name: "Approve waiver" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent("already approved");
  });

  it("offers no approve form for a batch that is not rejected", async () => {
    stubApi(["OPERATOR"], true, handler);
    renderAt("/admin/memory");
    const details = await openBatch(PROMOTED_ID);
    await within(details).findByRole("table", { name: "Benchmark deltas" });
    expect(within(details).queryByRole("form", { name: "Approve waiver" })).toBeNull();
  });

  it("is read-only for auditors, even approver-group members", async () => {
    stubApi(["AUDITOR"], true, handler);
    renderAt("/admin/memory");
    expect(await screen.findByText(/read-only/i)).toBeInTheDocument();
    const details = await openBatch(REJECTED_ID);
    await within(details).findByRole("table", { name: "Benchmark deltas" });
    expect(within(details).queryByRole("form", { name: "Approve waiver" })).toBeNull();
  });
});
