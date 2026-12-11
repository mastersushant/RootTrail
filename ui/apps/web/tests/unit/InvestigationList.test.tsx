// T122 (US2, FR-024): investigation list with filters, keyset "load more" and the
// not-investigated reason; PURGED tombstones are listed with status PURGED.
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";
import { investigationsPath } from "../../src/features/investigations/api";

vi.mock("../../src/features/trace/TraceTimeline", () => ({
  TraceTimeline: ({ investigationId }: { investigationId: string }) => (
    <div data-testid="trace-timeline">{investigationId}</div>
  ),
}));

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

function urlOf(input: string | URL | Request): string {
  return typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
}

type Handler = (url: string) => Response | undefined;

function stubApi(handler: Handler, roles: string[] = ["VIEWER"]) {
  const fetchMock = vi.fn((input: string | URL | Request) => {
    const url = urlOf(input);
    if (url === "/api/v1/me") {
      return Promise.resolve(
        json(200, { subject: "u1", displayName: "User", roles, services: ["payments", "orders"] }),
      );
    }
    return Promise.resolve(handler(url) ?? new Response(null, { status: 404 }));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function renderAt(path: string) {
  render(<App history={createMemoryHistory({ initialEntries: [path] })} />);
}

function requestedUrls(fetchMock: ReturnType<typeof stubApi>): string[] {
  return fetchMock.mock.calls.map(([input]) => urlOf(input));
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const COMPLETED = {
  id: "11111111-1111-4111-8111-111111111111",
  service: "payments",
  primaryAlert: "HighErrorRate",
  status: "COMPLETED",
  outcome: "RCA",
  topHypothesis: "Bad deploy of payments v2.3.1",
  confidence: 0.82,
  confidenceBand: "HIGH",
  grade: "CORRECT",
  startedAt: "2026-12-10T08:00:00Z",
  deliveryStatus: "DELIVERED",
};

const CAPPED = {
  id: "22222222-2222-4222-8222-222222222222",
  service: "orders",
  primaryAlert: "LatencyHigh",
  status: "NOT_INVESTIGATED",
  notInvestigatedReason: "CAPPED",
  outcome: null,
  topHypothesis: null,
  confidence: null,
  grade: "UNGRADED",
  startedAt: "2026-12-10T07:00:00Z",
};

const PURGED = {
  id: "33333333-3333-4333-8333-333333333333",
  service: "payments",
  primaryAlert: "DiskFull",
  status: "PURGED",
  outcome: "RCA",
  startedAt: "2025-11-01T07:00:00Z",
  completedAt: "2025-11-01T07:20:00Z",
  purgedAt: "2026-11-02T03:00:00Z",
  grade: "UNGRADED",
};

describe("investigationsPath", () => {
  it("builds the filter query with repeated parameters and the cursor", () => {
    expect(investigationsPath({}, undefined)).toBe("/api/v1/investigations");
    expect(
      investigationsPath(
        {
          service: "payments",
          status: "COMPLETED",
          outcome: "RCA",
          grade: "WRONG",
          from: "2026-12-01T00:00:00.000Z",
          to: "2026-12-02T00:00:00.000Z",
        },
        "c1",
      ),
    ).toBe(
      "/api/v1/investigations?service=payments&status=COMPLETED&outcome=RCA&grade=WRONG" +
        "&from=2026-12-01T00%3A00%3A00.000Z&to=2026-12-02T00%3A00%3A00.000Z&cursor=c1",
    );
  });
});

describe("investigation list", () => {
  it("is in the main navigation", async () => {
    stubApi((url) => (url === "/api/v1/investigations" ? json(200, { items: [] }) : undefined));
    renderAt("/investigations");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Investigations" })).toHaveAttribute(
      "href",
      "/investigations",
    );
  });

  it("shows the columns, the not-investigated reason and purged rows", async () => {
    stubApi((url) =>
      url === "/api/v1/investigations"
        ? json(200, { items: [COMPLETED, CAPPED, PURGED], nextCursor: null })
        : undefined,
    );
    renderAt("/investigations");
    const table = await screen.findByRole("table");
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent);
    expect(headers).toEqual([
      "Service",
      "Alert",
      "Started",
      "Status",
      "Outcome",
      "Top hypothesis",
      "Confidence",
      "Grade",
    ]);

    const completed = within(table).getByText("HighErrorRate").closest("tr");
    expect(completed).not.toBeNull();
    const row = within(completed as HTMLElement);
    expect(row.getByText("payments")).toBeInTheDocument();
    expect(row.getByText("Bad deploy of payments v2.3.1")).toBeInTheDocument();
    expect(row.getByText("82% (HIGH)")).toBeInTheDocument();
    expect(row.getByText("Correct")).toBeInTheDocument();
    expect(row.getByRole("link", { name: "HighErrorRate" })).toHaveAttribute(
      "href",
      `/investigations/${COMPLETED.id}`,
    );

    const capped = within(table).getByText("LatencyHigh").closest("tr");
    expect(
      within(capped as HTMLElement).getByText("Not investigated (capped)"),
    ).toBeInTheDocument();

    const purged = within(table).getByText("DiskFull").closest("tr");
    expect(within(purged as HTMLElement).getByText(/^PURGED/)).toBeInTheDocument();
    expect(
      within(purged as HTMLElement).getByText("(purged 2026-11-02T03:00:00Z)"),
    ).toBeInTheDocument();
  });

  it("filters by status and outcome and loads more with the cursor", async () => {
    const fetchMock = stubApi((url) => {
      if (url === "/api/v1/investigations") {
        return json(200, { items: [COMPLETED], nextCursor: "next-1" });
      }
      if (url === "/api/v1/investigations?cursor=next-1") {
        return json(200, { items: [CAPPED], nextCursor: null });
      }
      if (url === "/api/v1/investigations?service=orders&status=NOT_INVESTIGATED") {
        return json(200, { items: [CAPPED], nextCursor: null });
      }
      return undefined;
    });
    renderAt("/investigations");
    await screen.findByText("HighErrorRate");

    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("LatencyHigh")).toBeInTheDocument();
    expect(screen.getByText("HighErrorRate")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();

    const form = screen.getByRole("form", { name: "Filter investigations" });
    fireEvent.change(within(form).getByLabelText("Service"), { target: { value: "orders" } });
    fireEvent.change(within(form).getByLabelText("Status"), {
      target: { value: "NOT_INVESTIGATED" },
    });
    fireEvent.click(within(form).getByRole("button", { name: "Apply" }));
    await waitFor(() => {
      expect(requestedUrls(fetchMock)).toContain(
        "/api/v1/investigations?service=orders&status=NOT_INVESTIGATED",
      );
    });
    await waitFor(() => {
      expect(screen.queryByText("HighErrorRate")).not.toBeInTheDocument();
    });
  });

  it("sends the time range as ISO date-times", async () => {
    const fetchMock = stubApi((url) =>
      url.startsWith("/api/v1/investigations") ? json(200, { items: [] }) : undefined,
    );
    renderAt("/investigations");
    const form = await screen.findByRole("form", { name: "Filter investigations" });
    fireEvent.change(within(form).getByLabelText("Grade"), { target: { value: "UNGRADED" } });
    fireEvent.change(within(form).getByLabelText("Outcome"), {
      target: { value: "PARTIAL_BUDGET" },
    });
    fireEvent.change(within(form).getByLabelText("From"), {
      target: { value: "2026-12-01T00:00" },
    });
    fireEvent.click(within(form).getByRole("button", { name: "Apply" }));
    await waitFor(() => {
      const url = requestedUrls(fetchMock).find((u) => u.includes("grade=UNGRADED"));
      expect(url).toBeDefined();
      const params = new URL(url ?? "", "http://x").searchParams;
      expect(params.get("outcome")).toBe("PARTIAL_BUDGET");
      expect(params.get("from")).toBe(new Date("2026-12-01T00:00").toISOString());
    });
  });

  it("reports a failed load", async () => {
    stubApi((url) =>
      url === "/api/v1/investigations" ? json(403, { status: 403, title: "Forbidden" }) : undefined,
    );
    renderAt("/investigations");
    expect(await screen.findByRole("alert")).toHaveTextContent("could not be loaded");
  });
});
