// T117: kill switch, alerts and audit screens; read-only for AUDITOR.
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";
import { alertsPath } from "../../src/features/alerts/api";
import { auditEventsPath } from "../../src/features/audit/api";
import { killSwitchRows, serviceKeyOf } from "../../src/features/killswitch/api";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

type Handler = (url: string, init: RequestInit | undefined) => Response | undefined;

function stubApi(roles: string[], handler: Handler, services: string[] = ["payments"]) {
  const fetchMock = vi.fn((input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url === "/api/v1/me") {
      return Promise.resolve(json(200, { subject: "u1", displayName: "User", roles, services }));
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

const GLOBAL_ACTIVE = {
  scope: "GLOBAL",
  active: true,
  reason: "incident drill",
  changedBy: "alice",
  changedAt: "2026-12-10T08:00:00Z",
};

describe("kill switch screen", () => {
  it("lists the global switch first and the user's services", () => {
    const rows = killSwitchRows([{ scope: "SERVICE:checkout", active: true }], ["payments"]);
    expect(rows.map((row) => row.scope)).toEqual([
      "GLOBAL",
      "SERVICE:checkout",
      "SERVICE:payments",
    ]);
    expect(rows[0]?.active).toBe(false);
    expect(serviceKeyOf("SERVICE:payments")).toBe("payments");
    expect(serviceKeyOf("GLOBAL")).toBeNull();
  });

  it("lets an operator release the global switch with a reason", async () => {
    let active = true;
    const fetchMock = stubApi(["OPERATOR"], (url, init) => {
      if (url === "/api/v1/kill-switch") {
        return json(200, [{ ...GLOBAL_ACTIVE, active }]);
      }
      if (url === "/api/v1/kill-switch/global" && init?.method === "PUT") {
        active = false;
        return json(200, { ...GLOBAL_ACTIVE, active: false });
      }
      return undefined;
    });
    renderAt("/kill-switch");
    const form = await screen.findByRole("form", { name: "Release Global" });
    const button = within(form).getByRole("button", { name: "Release" });
    expect(button).toBeDisabled();
    fireEvent.change(within(form).getByLabelText("Reason"), {
      target: { value: "drill over" },
    });
    fireEvent.click(button);
    await screen.findByRole("form", { name: "Activate Global" });
    const put = fetchMock.mock.calls.find(([url]) => url === "/api/v1/kill-switch/global");
    expect(put).toBeDefined();
    const init = put?.[1];
    expect(init?.method).toBe("PUT");
    expect(typeof init?.body).toBe("string");
    expect(JSON.parse(init?.body as string)).toEqual({ active: false, reason: "drill over" });
  });

  it("activates a service switch through the service path", async () => {
    const fetchMock = stubApi(["OPERATOR"], (url, init) => {
      if (url === "/api/v1/kill-switch") return json(200, []);
      if (url === "/api/v1/services/payments/kill-switch" && init?.method === "PUT") {
        return json(200, { scope: "SERVICE:payments", active: true, reason: "bad deploy" });
      }
      return undefined;
    });
    renderAt("/kill-switch");
    const form = await screen.findByRole("form", { name: "Activate Service payments" });
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "bad deploy" } });
    fireEvent.click(within(form).getByRole("button", { name: "Activate" }));
    await waitFor(() => {
      expect(
        fetchMock.mock.calls.some(([url]) => url === "/api/v1/services/payments/kill-switch"),
      ).toBe(true);
    });
  });

  it("shows a refused change", async () => {
    stubApi(["OPERATOR"], (url, init) => {
      if (url === "/api/v1/kill-switch") return json(200, [GLOBAL_ACTIVE]);
      if (init?.method === "PUT") return json(403, { status: 403, title: "Forbidden" });
      return undefined;
    });
    renderAt("/kill-switch");
    const form = await screen.findByRole("form", { name: "Release Global" });
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "try it" } });
    fireEvent.click(within(form).getByRole("button", { name: "Release" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent("Not allowed");
  });

  it("is read-only for auditors", async () => {
    const fetchMock = stubApi(["AUDITOR"], (url) =>
      url === "/api/v1/kill-switch" ? json(200, [GLOBAL_ACTIVE]) : undefined,
    );
    renderAt("/kill-switch");
    expect(await screen.findByText("incident drill")).toBeInTheDocument();
    expect(screen.getByText(/Read-only/)).toBeInTheDocument();
    expect(screen.queryByRole("form")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Activate|Release/ })).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET")).toBe(true);
  });
});

describe("alerts screen", () => {
  it("builds the disposition filter query", () => {
    expect(alertsPath(undefined, undefined)).toBe("/api/v1/alerts");
    expect(alertsPath("CAPPED", "c1")).toBe("/api/v1/alerts?disposition=CAPPED&cursor=c1");
  });

  it("shows not-investigated alerts with their disposition and filters by it", async () => {
    const fetchMock = stubApi(["VIEWER"], (url) => {
      if (url === "/api/v1/alerts") {
        return json(200, {
          items: [
            {
              id: "a1",
              name: "HighErrorRate",
              service: "payments",
              disposition: "INVESTIGATED",
              investigationId: "i1",
            },
            { id: "a2", name: "DiskFull", service: null, disposition: "NOT_ONBOARDED" },
          ],
          nextCursor: null,
        });
      }
      if (url === "/api/v1/alerts?disposition=CAPPED") {
        return json(200, {
          items: [{ id: "a3", name: "Flood", service: "payments", disposition: "CAPPED" }],
          nextCursor: null,
        });
      }
      return undefined;
    });
    renderAt("/alerts");
    expect(
      await screen.findByRole("cell", { name: "Not investigated (service not onboarded)" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open" })).toHaveAttribute(
      "href",
      "/investigations/i1",
    );
    fireEvent.change(screen.getByLabelText("Disposition"), { target: { value: "CAPPED" } });
    expect(await screen.findByText("Flood")).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "Not investigated (capped)" })).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([url]) => url === "/api/v1/alerts?disposition=CAPPED")).toBe(
      true,
    );
  });

  it("pages with the cursor", async () => {
    stubApi(["AUDITOR"], (url) => {
      if (url === "/api/v1/alerts") {
        return json(200, { items: [{ id: "a1", name: "First" }], nextCursor: "next" });
      }
      if (url === "/api/v1/alerts?cursor=next") {
        return json(200, { items: [{ id: "a2", name: "Second" }], nextCursor: null });
      }
      return undefined;
    });
    renderAt("/alerts");
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Second")).toBeInTheDocument();
    expect(screen.getByText("First")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
    });
  });
});

describe("audit screen", () => {
  it("builds the filter query", () => {
    expect(auditEventsPath({}, undefined)).toBe("/api/v1/audit-events");
    expect(
      auditEventsPath(
        { investigationId: "i1", action: "EXTERNAL_CALL", classification: "WRITE" },
        "c",
      ),
    ).toBe(
      "/api/v1/audit-events?investigationId=i1&action=EXTERNAL_CALL&classification=WRITE&cursor=c",
    );
  });

  it("shows classified external calls read-only and filters them", async () => {
    const fetchMock = stubApi(
      ["AUDITOR"],
      (url) => {
        if (url === "/api/v1/audit-events") {
          return json(200, {
            items: [
              {
                id: "e1",
                occurredAt: "2026-12-10T08:00:00Z",
                actor: "system",
                action: "EXTERNAL_CALL",
                targetType: "connector",
                targetId: "prometheus",
                classification: "WRITE",
                approved: true,
                investigationId: "i1",
              },
            ],
            nextCursor: null,
          });
        }
        if (url === "/api/v1/audit-events?classification=BLOCKED") {
          return json(200, {
            items: [
              {
                id: "e2",
                action: "EXTERNAL_CALL_BLOCKED",
                actor: "system",
                classification: "BLOCKED",
              },
            ],
            nextCursor: null,
          });
        }
        return undefined;
      },
      [],
    );
    renderAt("/audit");
    expect(await screen.findByText("EXTERNAL_CALL")).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "Approved" })).toBeInTheDocument();
    expect(screen.getByText("connector prometheus")).toBeInTheDocument();
    expect(screen.getByText(/Read-only/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Classification"), { target: { value: "BLOCKED" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(await screen.findByText("EXTERNAL_CALL_BLOCKED")).toBeInTheDocument();
    expect(fetchMock.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET")).toBe(true);
  });
});
