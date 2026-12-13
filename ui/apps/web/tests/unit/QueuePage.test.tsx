// T161 (US5, FR-018): the queue screen shows the running and the queued investigations of the
// caller's services in the order the API gives (claim order), with the queue position and the
// global concurrency limit.
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";
import { QUEUE_PATH } from "../../src/features/queue/api";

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

function summary(id: string, overrides: Record<string, unknown>) {
  return {
    id,
    service: "payments",
    status: "QUEUED",
    startedAt: "2026-12-12T09:00:00Z",
    alertCount: 1,
    queuePosition: null,
    ...overrides,
  };
}

const RESPONSE = {
  concurrencyLimit: 10,
  running: [
    summary("r1", {
      status: "RUNNING",
      primaryAlert: "PaymentsDown",
      severity: "critical",
      alertCount: 4,
    }),
  ],
  queued: [
    summary("q1", { primaryAlert: "CheckoutErrors", severity: "critical", queuePosition: 1 }),
    summary("q2", { primaryAlert: "SlowQueries", severity: "warning", queuePosition: 3 }),
  ],
};

describe("Queue page", () => {
  it("is in the main navigation and lists running and queued investigations in order", async () => {
    const fetchMock = stubApi((url) => (url === QUEUE_PATH ? json(200, RESPONSE) : undefined));
    renderAt("/queue");

    expect(await screen.findByRole("heading", { name: "Queue" })).toBeInTheDocument();
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Queue" })).toHaveAttribute("href", "/queue");
    expect(fetchMock).toHaveBeenCalledWith(QUEUE_PATH, expect.anything());

    const running = await screen.findByRole("region", { name: "Running" });
    const [runningRow, ...otherRunning] = within(running).getAllByRole("row").slice(1);
    expect(otherRunning).toHaveLength(0);
    if (runningRow === undefined) throw new Error("no running row");
    expect(within(runningRow).getByRole("link", { name: "PaymentsDown" })).toHaveAttribute(
      "href",
      "/investigations/r1",
    );
    expect(runningRow).toHaveTextContent("(+3)");
    expect(runningRow).toHaveTextContent("Running");

    const queued = screen.getByRole("region", { name: "Queued" });
    const queuedRows = within(queued).getAllByRole("row").slice(1);
    expect(queuedRows.map((row) => within(row).getByRole("link").textContent)).toEqual([
      "CheckoutErrors",
      "SlowQueries",
    ]);
    expect(queuedRows.map((row) => within(row).getAllByRole("cell")[0]?.textContent)).toEqual([
      "1",
      "3",
    ]);

    expect(screen.getByText(/at most 10 run at once/)).toBeInTheDocument();
  });

  it("says when nothing runs or waits", async () => {
    stubApi((url) =>
      url === QUEUE_PATH ? json(200, { concurrencyLimit: 10, running: [], queued: [] }) : undefined,
    );
    renderAt("/queue");
    expect(await screen.findByText("Nothing is running.")).toBeInTheDocument();
    expect(screen.getByText("Nothing is queued.")).toBeInTheDocument();
  });

  it("reports a load failure", async () => {
    stubApi((url) =>
      url === QUEUE_PATH ? json(503, { title: "Unavailable", status: 503 }) : undefined,
    );
    renderAt("/queue");
    // A server error is retried once before the page gives up.
    expect(await screen.findByRole("alert", {}, { timeout: 4000 })).toHaveTextContent(
      "The queue could not be loaded.",
    );
  });
});
