// T122 (US2-2, US2-3, FR-007, FR-026, FR-037): investigation detail with the RCA, hypotheses,
// [E#] evidence links, limitations, the UNVERIFIED label, delivery status and the trace tab; a
// PURGED tombstone shows only service, timestamps, outcome and acknowledgement.
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";

vi.mock("../../src/features/trace/TraceTimeline", () => ({
  TraceTimeline: ({ investigationId }: { investigationId: string }) => (
    <div data-testid="trace-timeline">trace of {investigationId}</div>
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

function stubApi(handler: Handler) {
  const fetchMock = vi.fn((input: string | URL | Request) => {
    const url = urlOf(input);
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

const ID = "11111111-1111-4111-8111-111111111111";
const PURGED_ID = "33333333-3333-4333-8333-333333333333";

const DETAIL = {
  id: ID,
  service: "payments",
  primaryAlert: "HighErrorRate",
  status: "COMPLETED",
  outcome: "RCA",
  verificationStatus: "UNVERIFIED_DEADLINE",
  topHypothesis: "Bad deploy of payments v2.3.1",
  confidence: 0.3,
  confidenceBand: "LOW",
  grade: "UNGRADED",
  startedAt: "2026-12-10T08:00:00Z",
  completedAt: "2026-12-10T08:03:00Z",
  purgedAt: null,
  deliveryStatus: "FAILED",
  acknowledgedAt: "2026-12-10T08:05:00Z",
  ackSource: "MATTERMOST_ACKNOWLEDGE",
  rca: {
    version: 1,
    outcome: "RCA",
    summary: "Error rate rose after the v2.3.1 rollout [E1].",
    hypotheses: [
      {
        rank: 1,
        claim: "Bad deploy of payments v2.3.1",
        mechanism: "A null check was removed",
        confidence: 0.3,
        confidenceBand: "LOW",
        verifierVerdict: "SUPPORTED",
        verifierNotes: "Errors start at the rollout",
        citations: [
          { evidenceLabel: "E1", role: "SUPPORTS" },
          { evidenceLabel: "E2", role: "CONTRADICTS" },
        ],
        nextSteps: ["Roll back to v2.3.0"],
      },
      {
        rank: 2,
        claim: "Database saturation",
        confidence: 0.1,
        confidenceBand: "LOW",
        verifierVerdict: "REFUTED",
        citations: [{ evidenceLabel: "E2", role: "CONTRADICTS" }],
      },
    ],
    manualNextSteps: ["Check the canary dashboard"],
  },
  limitations: [{ source: "logs", problem: "Elasticsearch timed out", impact: "No log evidence" }],
  deliveries: [
    { attempt: 1, status: "FAILED", channel: "shadow", at: "2026-12-10T08:04:00Z", error: "503" },
  ],
};

const EVIDENCE_E1 = {
  label: "E1",
  sourceKind: "METRICS",
  dataSource: "prometheus",
  query: { promql: 'rate(http_requests_total{code="500"}[5m])' },
  status: "OK",
  summary: "5xx rate went from 0.1/s to 12/s at 07:58",
  sourceLink: "https://prometheus.example/graph?g0.expr=x",
};

const PURGED = {
  id: PURGED_ID,
  service: "payments",
  primaryAlert: "DiskFull",
  status: "PURGED",
  outcome: "RCA",
  startedAt: "2025-11-01T07:00:00Z",
  completedAt: "2025-11-01T07:20:00Z",
  purgedAt: "2026-11-02T03:00:00Z",
  acknowledgedAt: "2025-11-01T07:10:00Z",
  ackSource: "ALERTMANAGER_SILENCE",
  grade: "UNGRADED",
  topHypothesis: null,
  confidence: null,
};

describe("investigation detail", () => {
  it("opens from the deep link with the RCA, hypotheses, limitations and delivery status", async () => {
    stubApi((url) => (url === `/api/v1/investigations/${ID}` ? json(200, DETAIL) : undefined));
    renderAt(`/investigations/${ID}`);

    expect(await screen.findByRole("heading", { name: /HighErrorRate/ })).toBeInTheDocument();
    expect(screen.getByText("UNVERIFIED - partial")).toBeInTheDocument();
    expect(screen.getByText(/Error rate rose after the v2.3.1 rollout/)).toBeInTheDocument();

    const hypotheses = screen.getByRole("list", { name: "Hypotheses" });
    const first = within(hypotheses).getAllByRole("listitem")[0] as HTMLElement;
    expect(within(first).getByText("Bad deploy of payments v2.3.1")).toBeInTheDocument();
    expect(within(first).getByText(/30% \(LOW\)/)).toBeInTheDocument();
    expect(within(first).getByText(/Supported/)).toBeInTheDocument();
    expect(within(first).getByRole("button", { name: "[E1]" })).toBeInTheDocument();
    expect(within(hypotheses).getByText(/Refuted/)).toBeInTheDocument();

    const limitations = screen.getByRole("region", { name: "Limitations" });
    expect(within(limitations).getByText(/Elasticsearch timed out/)).toBeInTheDocument();

    const delivery = screen.getByRole("region", { name: "Delivery" });
    expect(within(delivery).getAllByText(/Failed/).length).toBeGreaterThan(0);
    expect(within(delivery).getByText(/503/)).toBeInTheDocument();
    expect(screen.getByText("2026-12-10T08:03:00Z")).toBeInTheDocument();
  });

  it("does not show the UNVERIFIED label for a verified RCA", async () => {
    stubApi((url) =>
      url === `/api/v1/investigations/${ID}`
        ? json(200, { ...DETAIL, verificationStatus: "VERIFIED" })
        : undefined,
    );
    renderAt(`/investigations/${ID}`);
    await screen.findByRole("heading", { name: /HighErrorRate/ });
    expect(screen.queryByText("UNVERIFIED - partial")).not.toBeInTheDocument();
  });

  it("opens an [E#] evidence item through the evidence endpoint", async () => {
    const fetchMock = stubApi((url) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, DETAIL);
      if (url === `/api/v1/investigations/${ID}/evidence/E1`) return json(200, EVIDENCE_E1);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    const hypotheses = await screen.findByRole("list", { name: "Hypotheses" });
    fireEvent.click(within(hypotheses).getAllByRole("button", { name: "[E1]" })[0] as HTMLElement);

    const panel = await screen.findByRole("region", { name: "Evidence E1" });
    expect(await within(panel).findByText(/5xx rate went from/)).toBeInTheDocument();
    expect(within(panel).getByText(/http_requests_total/)).toBeInTheDocument();
    expect(within(panel).getByRole("link", { name: /Open in source/ })).toHaveAttribute(
      "href",
      EVIDENCE_E1.sourceLink,
    );
    expect(fetchMock.mock.calls.map(([input]) => urlOf(input))).toContain(
      `/api/v1/investigations/${ID}/evidence/E1`,
    );
  });

  it("says when evidence was purged (410)", async () => {
    stubApi((url) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, DETAIL);
      if (url === `/api/v1/investigations/${ID}/evidence/E1`) {
        return json(410, { status: 410, title: "Gone" });
      }
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    const hypotheses = await screen.findByRole("list", { name: "Hypotheses" });
    fireEvent.click(within(hypotheses).getAllByRole("button", { name: "[E1]" })[0] as HTMLElement);
    const panel = await screen.findByRole("region", { name: "Evidence E1" });
    expect(await within(panel).findByRole("alert")).toHaveTextContent(
      /purged after the 1-year retention/,
    );
  });

  it("embeds the trace timeline in the Trace tab", async () => {
    stubApi((url) => (url === `/api/v1/investigations/${ID}` ? json(200, DETAIL) : undefined));
    renderAt(`/investigations/${ID}`);
    const tabs = await screen.findByRole("tablist");
    expect(screen.queryByTestId("trace-timeline")).not.toBeInTheDocument();
    fireEvent.click(within(tabs).getByRole("tab", { name: "Trace" }));
    expect(await screen.findByTestId("trace-timeline")).toHaveTextContent(`trace of ${ID}`);
  });

  it("renders a PURGED tombstone without trace, evidence or RCA content", async () => {
    const fetchMock = stubApi((url) =>
      url === `/api/v1/investigations/${PURGED_ID}` ? json(200, PURGED) : undefined,
    );
    renderAt(`/investigations/${PURGED_ID}`);

    expect(
      await screen.findByText(/purged on 2026-11-02T03:00:00Z after the 1-year retention/),
    ).toBeInTheDocument();
    expect(screen.getByText("2025-11-01T07:20:00Z")).toBeInTheDocument();
    expect(screen.getByText("2026-11-02T03:00:00Z")).toBeInTheDocument();
    expect(screen.getByText("payments")).toBeInTheDocument();
    expect(screen.getByText("2025-11-01T07:00:00Z")).toBeInTheDocument();
    expect(screen.getByText(/2025-11-01T07:10:00Z/)).toBeInTheDocument();
    expect(screen.getByText(/Alertmanager silence/)).toBeInTheDocument();
    expect(screen.getByText("Root cause found")).toBeInTheDocument();

    expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(screen.queryByTestId("trace-timeline")).not.toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Hypotheses" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Limitations" })).not.toBeInTheDocument();
    expect(screen.queryByText(/\[E\d+\]/)).not.toBeInTheDocument();
    await waitFor(() => {
      const urls = fetchMock.mock.calls.map(([input]) => urlOf(input));
      expect(urls.some((u) => u.includes("/trace") || u.includes("/evidence/"))).toBe(false);
    });
  });

  it("says when the investigation does not exist or is not visible", async () => {
    stubApi(() => json(404, { status: 404, title: "Not Found" }));
    renderAt(`/investigations/${ID}`);
    expect(await screen.findByRole("alert")).toHaveTextContent(/not found/i);
  });
});
