// T152, T152a (US4, FR-022, FR-034, FR-040, FR-041, FR-044): the service settings screen shows the
// posting mode, channels, budgets, hourly cap and owning groups; OPERATOR edits through
// `PUT /services/{key}` and sees the API's 403/412/422 answers; the assist gate figures come from
// `GET /services/{key}/assist-gate`; the switch to ASSIST needs a reason and shows the 409 figures;
// the switch back to SHADOW is always enabled. Owners change the channels only; the budgets and
// the hourly cap are platform-operator changes (decided 2026-12-12, the API's 403 decides). The
// waiver approve form shows only for `waiverApprover` users of GET /me.
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";
import { toServiceWrite } from "../../src/features/services/api";
import type { AssistGateStatus, Service } from "../../src/features/services/api";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

type Handler = (url: string, init: RequestInit | undefined) => Response | undefined;

function stubApi(
  roles: string[],
  handler: Handler,
  services: string[] = ["payments"],
  waiverApprover = false,
) {
  const fetchMock = vi.fn((input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url === "/api/v1/me") {
      return Promise.resolve(
        json(200, { subject: "u1", displayName: "User", roles, services, waiverApprover }),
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

const SERVICE: Service = {
  id: "8a0d8a52-4b0e-4e8e-9d55-0c1f6b0a1f11",
  version: 4,
  killSwitchActive: false,
  key: "payments",
  displayName: "Payments",
  postingMode: "SHADOW",
  shadowChannel: "shadow-chan-1",
  incidentChannel: "incident-chan-1",
  dataSources: [
    { kind: "METRICS", connectorType: "prometheus", connectionRef: "prom", scope: {} },
    { kind: "LOGS", connectorType: "elasticsearch", connectionRef: "es", scope: {} },
  ],
  routingRules: [{ priority: 100, matchers: [{ label: "service", op: "=", value: "payments" }] }],
  budget: { wallClockSeconds: 480, maxTokens: 60000, maxToolCalls: 12, maxRounds: 3 },
  owningGroups: ["team-payments"],
  enabled: true,
  correlationWindowSeconds: 600,
  confidenceThreshold: 0.5,
  lookbackTelemetryMinutes: 60,
  lookbackChangesHours: 24,
  maxInvestigationsPerHour: 20,
};

const GATE_NOT_MET: AssistGateStatus = {
  met: false,
  top1Accuracy: 0.4,
  gradedCount: 8,
  requiredTop1Accuracy: 0.5,
  requiredGraded: 20,
  lookbackDays: 90,
  computedAt: "2026-12-11T08:00:00Z",
  waiverActive: false,
  waiver: null,
};

const GATE_MET: AssistGateStatus = {
  ...GATE_NOT_MET,
  met: true,
  top1Accuracy: 0.625,
  gradedCount: 24,
};

function serviceHandler(service: Service, gate: AssistGateStatus, extra?: Handler): Handler {
  return (url, init) => {
    const fromExtra = extra?.(url, init);
    if (fromExtra !== undefined) return fromExtra;
    if (url === "/api/v1/services" && (init?.method ?? "GET") === "GET")
      return json(200, [service]);
    if (url === "/api/v1/services/payments" && (init?.method ?? "GET") === "GET") {
      return json(200, service);
    }
    if (url === "/api/v1/services/payments/assist-gate") return json(200, gate);
    return undefined;
  };
}

function bodyOf(fetchMock: ReturnType<typeof stubApi>, url: string, method: string): unknown {
  const call = fetchMock.mock.calls.find(([u, init]) => u === url && init?.method === method);
  expect(call).toBeDefined();
  return JSON.parse(call?.[1]?.body as string) as unknown;
}

describe("services list", () => {
  it("lists the services with links to their settings", async () => {
    stubApi(["VIEWER"], serviceHandler(SERVICE, GATE_NOT_MET));
    renderAt("/services");
    const link = await screen.findByRole("link", { name: "Payments" });
    expect(link).toHaveAttribute("href", "/services/payments");
    expect(screen.getByRole("navigation", { name: "Main" })).toHaveTextContent("Services");
  });
});

describe("service settings", () => {
  it("shows the configuration read-only to a viewer", async () => {
    stubApi(["VIEWER"], serviceHandler(SERVICE, GATE_NOT_MET));
    renderAt("/services/payments");
    const config = await screen.findByRole("region", { name: "Configuration" });
    expect(config).toHaveTextContent("SHADOW");
    expect(config).toHaveTextContent("shadow-chan-1");
    expect(config).toHaveTextContent("incident-chan-1");
    expect(config).toHaveTextContent("60000");
    expect(config).toHaveTextContent("12");
    expect(config).toHaveTextContent("480");
    expect(config).toHaveTextContent("team-payments");
    expect(config).toHaveTextContent("20 per hour");
    expect(screen.getByText(/Read-only/)).toBeInTheDocument();
    expect(screen.queryByRole("form", { name: "Service configuration" })).not.toBeInTheDocument();
    expect(screen.queryByRole("form", { name: "Switch to ASSIST" })).not.toBeInTheDocument();
  });

  it("keeps an auditor read-only", async () => {
    stubApi(["AUDITOR"], serviceHandler(SERVICE, GATE_NOT_MET));
    renderAt("/services/payments");
    await screen.findByRole("region", { name: "Configuration" });
    expect(screen.queryByRole("form", { name: "Service configuration" })).not.toBeInTheDocument();
  });

  it("lets an operator save channels, budgets and the hourly cap with If-Match", async () => {
    const fetchMock = stubApi(
      ["OPERATOR"],
      serviceHandler(SERVICE, GATE_NOT_MET, (url, init) =>
        url === "/api/v1/services/payments" && init?.method === "PUT"
          ? json(200, { ...SERVICE, version: 5, incidentChannel: "incident-chan-2" })
          : undefined,
      ),
    );
    renderAt("/services/payments");
    const form = await screen.findByRole("form", { name: "Service configuration" });
    expect(form).toHaveTextContent("Owners of this service may change the channels only");
    expect(form).toHaveTextContent(
      "The budgets, the hourly cap and the owning groups need the platform-operator group.",
    );
    fireEvent.change(within(form).getByLabelText("Incident channel"), {
      target: { value: "incident-chan-2" },
    });
    fireEvent.change(within(form).getByLabelText("Max tokens"), { target: { value: "70000" } });
    fireEvent.change(within(form).getByLabelText("Hourly cap"), { target: { value: "30" } });
    fireEvent.change(within(form).getByLabelText("Owning groups"), {
      target: { value: "team-payments, team-sre" },
    });
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    expect(await within(form).findByRole("status")).toHaveTextContent("Saved");
    const put = fetchMock.mock.calls.find(
      ([url, init]) => url === "/api/v1/services/payments" && init?.method === "PUT",
    );
    expect(new Headers(put?.[1]?.headers).get("If-Match")).toBe('"4"');
    expect(bodyOf(fetchMock, "/api/v1/services/payments", "PUT")).toEqual({
      ...toServiceWrite(SERVICE),
      incidentChannel: "incident-chan-2",
      budget: { ...SERVICE.budget, maxTokens: 70000 },
      maxInvestigationsPerHour: 30,
      owningGroups: ["team-payments", "team-sre"],
    });
  });

  it("shows the API's 403 restricted-change message with the fields", async () => {
    stubApi(
      ["OPERATOR"],
      serviceHandler(SERVICE, GATE_NOT_MET, (url, init) =>
        url === "/api/v1/services/payments" && init?.method === "PUT"
          ? json(403, {
              type: "restricted-change",
              title: "Forbidden",
              status: 403,
              detail: "Only the platform-operator group may change routing rules.",
              fields: ["owningGroups"],
            })
          : undefined,
      ),
    );
    renderAt("/services/payments");
    const form = await screen.findByRole("form", { name: "Service configuration" });
    fireEvent.change(within(form).getByLabelText("Owning groups"), {
      target: { value: "team-other" },
    });
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    const alert = await within(form).findByRole("alert");
    expect(alert).toHaveTextContent("Only the platform-operator group may change routing rules.");
    expect(alert).toHaveTextContent("owningGroups");
  });

  it("shows the API's 403 when an owner changes the budget or the hourly cap", async () => {
    stubApi(
      ["OPERATOR"],
      serviceHandler(SERVICE, GATE_NOT_MET, (url, init) =>
        url === "/api/v1/services/payments" && init?.method === "PUT"
          ? json(403, {
              type: "restricted-change",
              title: "Forbidden",
              status: 403,
              detail:
                "Only the platform-operator group may change routing rules, data sources, " +
                "channels, owning groups, the budget or the hourly investigation cap.",
              fields: ["budget", "maxInvestigationsPerHour"],
            })
          : undefined,
      ),
    );
    renderAt("/services/payments");
    const form = await screen.findByRole("form", { name: "Service configuration" });
    fireEvent.change(within(form).getByLabelText("Max tokens"), { target: { value: "90000" } });
    fireEvent.change(within(form).getByLabelText("Hourly cap"), { target: { value: "50" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    const alert = await within(form).findByRole("alert");
    expect(alert).toHaveTextContent("the budget or the hourly investigation cap");
    expect(alert).toHaveTextContent("Fields: budget, maxInvestigationsPerHour.");
  });

  it("shows the API's 422 rule violations", async () => {
    stubApi(
      ["OPERATOR"],
      serviceHandler(SERVICE, GATE_NOT_MET, (url, init) =>
        url === "/api/v1/services/payments" && init?.method === "PUT"
          ? json(422, {
              status: 422,
              detail: "The service definition violates onboarding rules.",
              errors: ["budget.maxTokens: below the reserve"],
            })
          : undefined,
      ),
    );
    renderAt("/services/payments");
    const form = await screen.findByRole("form", { name: "Service configuration" });
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    const alert = await within(form).findByRole("alert");
    expect(alert).toHaveTextContent("violates onboarding rules");
    expect(alert).toHaveTextContent("budget.maxTokens: below the reserve");
  });

  it("shows the gate figures against the thresholds", async () => {
    stubApi(["VIEWER"], serviceHandler(SERVICE, GATE_NOT_MET));
    renderAt("/services/payments");
    const gate = await screen.findByRole("region", { name: "Assist gate" });
    await waitFor(() => {
      expect(gate).toHaveTextContent("40%");
    });
    expect(gate).toHaveTextContent("required 50%");
    expect(gate).toHaveTextContent("8");
    expect(gate).toHaveTextContent("required 20");
    expect(gate).toHaveTextContent("90 days");
    expect(gate).toHaveTextContent("Not met");
  });

  it("switches to ASSIST with a reason when the gate is met", async () => {
    const fetchMock = stubApi(
      ["OPERATOR"],
      serviceHandler(SERVICE, GATE_MET, (url, init) =>
        url === "/api/v1/services/payments/posting-mode" && init?.method === "PUT"
          ? json(200, { ...SERVICE, postingMode: "ASSIST", version: 5 })
          : undefined,
      ),
    );
    renderAt("/services/payments");
    const form = await screen.findByRole("form", { name: "Switch to ASSIST" });
    const button = within(form).getByRole("button", { name: "Switch to ASSIST" });
    expect(button).toBeDisabled();
    fireEvent.change(within(form).getByLabelText("Reason"), {
      target: { value: "gate met, team agreed" },
    });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    await waitFor(() => {
      expect(
        fetchMock.mock.calls.some(
          ([url, init]) =>
            url === "/api/v1/services/payments/posting-mode" && init?.method === "PUT",
        ),
      ).toBe(true);
    });
    expect(bodyOf(fetchMock, "/api/v1/services/payments/posting-mode", "PUT")).toEqual({
      mode: "ASSIST",
      reason: "gate met, team agreed",
    });
  });

  it("shows the 409 gate figures when the switch to ASSIST is refused", async () => {
    stubApi(
      ["OPERATOR"],
      serviceHandler(SERVICE, GATE_NOT_MET, (url, init) =>
        url === "/api/v1/services/payments/posting-mode" && init?.method === "PUT"
          ? json(409, {
              status: 409,
              title: "Conflict",
              detail: "The assist gate is not met.",
              assistGate: { ...GATE_NOT_MET, top1Accuracy: 0.35, gradedCount: 7 },
            })
          : undefined,
      ),
    );
    renderAt("/services/payments");
    const form = await screen.findByRole("form", { name: "Switch to ASSIST" });
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "try it" } });
    fireEvent.click(within(form).getByRole("button", { name: "Switch to ASSIST" }));
    const alert = await within(form).findByRole("alert");
    expect(alert).toHaveTextContent("The assist gate is not met.");
    expect(alert).toHaveTextContent("35%");
    expect(alert).toHaveTextContent("required 50%");
    expect(alert).toHaveTextContent("7 graded");
    expect(alert).toHaveTextContent("required 20");
  });

  it("shows the 422 when ASSIST has no incident channel", async () => {
    stubApi(
      ["OPERATOR"],
      serviceHandler({ ...SERVICE, incidentChannel: null }, GATE_MET, (url, init) =>
        url === "/api/v1/services/payments/posting-mode" && init?.method === "PUT"
          ? json(422, { status: 422, detail: "ASSIST requires an incident channel." })
          : undefined,
      ),
    );
    renderAt("/services/payments");
    const form = await screen.findByRole("form", { name: "Switch to ASSIST" });
    expect(form).toHaveTextContent("no incident channel");
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "try it" } });
    fireEvent.click(within(form).getByRole("button", { name: "Switch to ASSIST" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent(
      "ASSIST requires an incident channel.",
    );
  });

  it("always enables the switch back to SHADOW, even when the gate cannot be read", async () => {
    const fetchMock = stubApi(
      ["OPERATOR"],
      serviceHandler({ ...SERVICE, postingMode: "ASSIST" }, GATE_NOT_MET, (url, init) => {
        if (url === "/api/v1/services/payments/assist-gate") {
          return json(500, { status: 500, detail: "boom" });
        }
        if (url === "/api/v1/services/payments/posting-mode" && init?.method === "PUT") {
          return json(200, { ...SERVICE, postingMode: "SHADOW", version: 5 });
        }
        return undefined;
      }),
    );
    renderAt("/services/payments");
    const form = await screen.findByRole("form", { name: "Switch to SHADOW" });
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "too noisy" } });
    const button = within(form).getByRole("button", { name: "Switch to SHADOW" });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    await waitFor(() => {
      expect(
        fetchMock.mock.calls.some(
          ([url, init]) =>
            url === "/api/v1/services/payments/posting-mode" && init?.method === "PUT",
        ),
      ).toBe(true);
    });
    expect(bodyOf(fetchMock, "/api/v1/services/payments/posting-mode", "PUT")).toEqual({
      mode: "SHADOW",
      reason: "too noisy",
    });
  });

  it("enables the switch to ASSIST while a waiver is active and embeds the waiver panel", async () => {
    stubApi(
      ["OPERATOR"],
      serviceHandler(SERVICE, {
        ...GATE_NOT_MET,
        waiverActive: true,
        waiver: {
          id: "11111111-2222-4333-8444-555555555555",
          status: "ACTIVE",
          approvals: [
            { subject: "lead-a", group: "tech-leads", reason: "pilot", at: "2026-12-01T00:00:00Z" },
            { subject: "lead-b", group: "product-leads", reason: "ok", at: "2026-12-02T00:00:00Z" },
          ],
          requestedAt: "2026-12-01T00:00:00Z",
          cancelsAt: null,
          activatedAt: "2026-12-02T00:00:00Z",
          expiresAt: "2027-03-02T00:00:00Z",
        },
      }),
    );
    renderAt("/services/payments");
    const form = await screen.findByRole("form", { name: "Switch to ASSIST" });
    await waitFor(() => {
      expect(form).toHaveTextContent("active waiver");
    });
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "waiver" } });
    expect(within(form).getByRole("button", { name: "Switch to ASSIST" })).toBeEnabled();
    expect(screen.getByRole("region", { name: "Assist gate waiver" })).toHaveTextContent("lead-a");
    expect(screen.queryByRole("form", { name: "Approve waiver" })).not.toBeInTheDocument();
  });

  it("shows the waiver approve form only to waiver approvers from GET /me", async () => {
    stubApi(["VIEWER"], serviceHandler(SERVICE, GATE_NOT_MET), ["payments"], true);
    renderAt("/services/payments");
    const panel = await screen.findByRole("region", { name: "Assist gate waiver" });
    expect(await within(panel).findByRole("form", { name: "Approve waiver" })).toBeInTheDocument();
    cleanup();

    stubApi(["OPERATOR"], serviceHandler(SERVICE, GATE_NOT_MET), ["payments"], false);
    renderAt("/services/payments");
    await screen.findByRole("region", { name: "Assist gate waiver" });
    await screen.findByRole("form", { name: "Switch to ASSIST" });
    expect(screen.queryByRole("form", { name: "Approve waiver" })).not.toBeInTheDocument();
  });

  it("shows the gate and waiver panel when the service itself is not visible", async () => {
    stubApi(
      ["VIEWER"],
      (url) => {
        if (url === "/api/v1/services/payments/assist-gate") return json(200, GATE_NOT_MET);
        if (url === "/api/v1/services/payments") return json(404, { status: 404 });
        return undefined;
      },
      [],
    );
    renderAt("/services/payments");
    expect(await screen.findByRole("region", { name: "Assist gate" })).toBeInTheDocument();
    expect(await screen.findByText(/configuration is not visible/)).toBeInTheDocument();
  });
});
