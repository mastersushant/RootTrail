// T147 (US3-3, FR-031, FR-036, FR-037, FR-041, SC-002, SC-003, SC-008, SC-009, SC-010): the KPI
// dashboard shows the figures per service and overall for a chosen period.
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";
import { formatDuration, formatRate, kpisPath, periodRange } from "../../src/features/kpis/api";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

function stubApi(handler: (url: string) => Response | undefined) {
  const fetchMock = vi.fn((input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url === "/api/v1/me") {
      return Promise.resolve(
        json(200, {
          subject: "u1",
          displayName: "User",
          roles: ["VIEWER"],
          services: ["payments"],
        }),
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

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const OVERALL = {
  alerts: 120,
  investigations: 80,
  timeToRcaP50Seconds: 240,
  timeToRcaP90Seconds: 425,
  autoTriageRate: 0.55,
  firstAckBySource: {
    ALERTMANAGER_SILENCE: 10,
    MATTERMOST_ACKNOWLEDGE: 30,
    ROOTTRAIL_ACTION: 5,
    UNACKNOWLEDGED: 75,
  },
  top1Accuracy: 0.625,
  unverifiedCount: 4,
  cappedAlerts: 7,
  gradedCount: 16,
  usefulnessRate: 0.75,
  costPerInvestigation: 0.4321,
  unapprovedActions: 0,
  blockedAttempts: 3,
  gradingRateWithin7Days: 0.8,
  stormWindows: 2,
  stormInvestigationRatio: 0.25,
};

const CHECKOUT = {
  ...OVERALL,
  alerts: 20,
  investigations: 9,
  timeToRcaP50Seconds: 60,
  top1Accuracy: null,
  gradedCount: 0,
  unapprovedActions: 2,
  stormInvestigationRatio: null,
};

const RESPONSE = { overall: OVERALL, perService: { payments: OVERALL, checkout: CHECKOUT } };

describe("KPI helpers", () => {
  it("computes the period as whole UTC days ending today", () => {
    const now = new Date("2026-12-11T15:30:00Z");
    expect(periodRange(30, now)).toEqual({ from: "2026-11-12", to: "2026-12-11" });
    expect(periodRange(7, now)).toEqual({ from: "2026-12-05", to: "2026-12-11" });
  });

  it("builds the kpis path", () => {
    expect(kpisPath({ from: "2026-11-12", to: "2026-12-11" })).toBe(
      "/api/v1/kpis?from=2026-11-12&to=2026-12-11",
    );
  });

  it("formats durations and rates, with a dash for missing values", () => {
    expect(formatDuration(240)).toBe("4m 0s");
    expect(formatDuration(42)).toBe("42s");
    expect(formatDuration(3_725)).toBe("1h 2m");
    expect(formatDuration(null)).toBe("—");
    expect(formatRate(0.625)).toBe("62.5%");
    expect(formatRate(0.5)).toBe("50%");
    expect(formatRate(null)).toBe("—");
  });
});

describe("KPI dashboard", () => {
  it("is in the main navigation and loads the last 30 days by default", async () => {
    const fetchMock = stubApi((url) =>
      url.startsWith("/api/v1/kpis?") ? json(200, RESPONSE) : undefined,
    );
    renderAt("/kpis");
    expect(await screen.findByRole("heading", { name: "KPIs" })).toBeInTheDocument();
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "KPIs" })).toHaveAttribute("href", "/kpis");
    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(kpisPath(periodRange(30)), expect.anything());
    });
  });

  it("shows the overall figures as tiles", async () => {
    stubApi((url) => (url.startsWith("/api/v1/kpis?") ? json(200, RESPONSE) : undefined));
    renderAt("/kpis");
    const tiles = await screen.findByRole("region", { name: "Figures: All services" });
    const tile = (name: string) => within(tiles).getByRole("group", { name });
    expect(tile("Time to RCA")).toHaveTextContent("p50 4m 0s");
    expect(tile("Time to RCA")).toHaveTextContent("p90 7m 5s");
    expect(tile("Top-1 accuracy")).toHaveTextContent("62.5%");
    expect(tile("Top-1 accuracy")).toHaveTextContent("16 graded");
    expect(tile("Top-1 accuracy")).toHaveTextContent("4 UNVERIFIED - partial excluded");
    expect(tile("Capped alerts")).toHaveTextContent("7");
    expect(tile("Auto-triage rate")).toHaveTextContent("55%");
    expect(tile("Usefulness rate")).toHaveTextContent("75%");
    expect(tile("Cost per investigation")).toHaveTextContent("0.43");
    expect(tile("Unapproved actions")).toHaveTextContent("0");
    expect(tile("Unapproved actions")).toHaveTextContent("OK: target 0");
    expect(tile("Unapproved actions")).toHaveTextContent("3 blocked attempts");
    expect(tile("Graded within 7 days")).toHaveTextContent("80%");
    expect(tile("Alert storms")).toHaveTextContent("2 storm windows");
    expect(tile("Alert storms")).toHaveTextContent("ratio 0.25");

    const acks = screen.getByRole("table", { name: "First acknowledgement by source" });
    expect(within(acks).getByRole("row", { name: /Mattermost Acknowledge/ })).toHaveTextContent(
      "30",
    );
    expect(within(acks).getByRole("row", { name: /Not acknowledged/ })).toHaveTextContent("75");
  });

  it("lists every service and focuses the tiles on one", async () => {
    stubApi((url) => (url.startsWith("/api/v1/kpis?") ? json(200, RESPONSE) : undefined));
    renderAt("/kpis");
    const table = await screen.findByRole("table", { name: "KPIs per service" });
    const checkout = within(table).getByRole("row", { name: /checkout/ });
    expect(checkout).toHaveTextContent("1m 0s");
    expect(checkout).toHaveTextContent("—");
    expect(within(table).getByRole("row", { name: /payments/ })).toHaveTextContent("62.5%");

    fireEvent.change(screen.getByLabelText("Service"), { target: { value: "checkout" } });
    const tiles = await screen.findByRole("region", { name: "Figures: checkout" });
    const unapproved = within(tiles).getByRole("group", { name: "Unapproved actions" });
    expect(unapproved).toHaveTextContent("2");
    expect(unapproved).toHaveTextContent("Attention: target 0");
    expect(within(tiles).getByRole("group", { name: "Top-1 accuracy" })).toHaveTextContent(
      "No graded RCAs",
    );
  });

  it("reloads for another period, including a custom range", async () => {
    const fetchMock = stubApi((url) =>
      url.startsWith("/api/v1/kpis?") ? json(200, RESPONSE) : undefined,
    );
    renderAt("/kpis");
    await screen.findByRole("region", { name: "Figures: All services" });

    fireEvent.change(screen.getByLabelText("Period"), { target: { value: "7" } });
    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(kpisPath(periodRange(7)), expect.anything());
    });

    fireEvent.change(screen.getByLabelText("Period"), { target: { value: "custom" } });
    fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-10-01" } });
    fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-10-31" } });
    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/kpis?from=2026-10-01&to=2026-10-31",
        expect.anything(),
      );
    });

    fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-11-15" } });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The start date must not be after the end date.",
    );
  });

  it("reports a failed load", async () => {
    stubApi((url) => (url.startsWith("/api/v1/kpis?") ? json(500, { title: "boom" }) : undefined));
    renderAt("/kpis");
    expect(await screen.findByRole("alert", undefined, { timeout: 3000 })).toHaveTextContent(
      "KPIs could not be loaded.",
    );
  });
});
