// T152b (US4, FR-045): the assist-gate waiver panel shows a pending or active waiver with its
// approvers, groups, reasons and expiry next to the always-visible live accuracy and graded count;
// the approve form (with a reason) is shown only to approver-group members (`waiverApprover` of
// GET /me); an expiry warning shows 14 days before expiresAt; a pending waiver shows the API's
// `cancelsAt`, when it is cancelled without the second approval; a CANCELLED waiver is not shown
// as pending.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AssistGateWaiverPanel } from "../../src/features/services/AssistGateWaiverPanel";
import { expiresSoon, pendingCancelAt, shownWaiver } from "../../src/features/services/api";
import type { AssistGateStatus, AssistGateWaiver } from "../../src/features/services/api";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const NOW = new Date("2026-12-11T12:00:00Z");

const BASE: AssistGateStatus = {
  met: false,
  top1Accuracy: 0.4,
  gradedCount: 8,
  requiredTop1Accuracy: 0.5,
  requiredGraded: 20,
  lookbackDays: 90,
  waiverActive: false,
  waiver: null,
};

const PENDING: AssistGateWaiver = {
  id: "11111111-2222-4333-8444-555555555555",
  status: "PENDING_APPROVAL",
  approvals: [
    {
      subject: "lead-a",
      group: "tech-leads",
      reason: "pilot for two weeks",
      at: "2026-12-10T09:00:00Z",
    },
  ],
  requestedAt: "2026-12-10T09:00:00Z",
  // A configured pending timeout of 3 days (not the default 7): the UI shows the API's value.
  cancelsAt: "2026-12-13T09:00:00Z",
  activatedAt: null,
  expiresAt: null,
};

const ACTIVE: AssistGateWaiver = {
  ...PENDING,
  status: "ACTIVE",
  approvals: [
    ...(PENDING.approvals ?? []),
    { subject: "lead-b", group: "product-leads", reason: "agreed", at: "2026-12-10T10:00:00Z" },
  ],
  cancelsAt: null,
  activatedAt: "2026-12-10T10:00:00Z",
  expiresAt: "2027-03-10T10:00:00Z",
};

function renderPanel(gate: AssistGateStatus, approver = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <AssistGateWaiverPanel serviceKey="payments" gate={gate} approver={approver} now={NOW} />
    </QueryClientProvider>,
  );
  return screen.getByRole("region", { name: "Assist gate waiver" });
}

describe("waiver helpers", () => {
  it("shows only pending or active waivers", () => {
    expect(shownWaiver({ ...BASE, waiver: PENDING })?.status).toBe("PENDING_APPROVAL");
    expect(shownWaiver({ ...BASE, waiver: ACTIVE })?.status).toBe("ACTIVE");
    expect(shownWaiver({ ...BASE, waiver: { ...PENDING, status: "CANCELLED" } })).toBeUndefined();
    expect(shownWaiver({ ...BASE, waiver: { ...ACTIVE, status: "EXPIRED" } })).toBeUndefined();
    expect(shownWaiver(BASE)).toBeUndefined();
  });

  it("warns from 14 days before expiry", () => {
    const at = (expiresAt: string) => expiresSoon({ ...ACTIVE, expiresAt }, NOW);
    expect(at("2026-12-25T12:00:00Z")).toBe(true);
    expect(at("2026-12-25T12:00:01Z")).toBe(false);
    expect(at("2027-03-10T10:00:00Z")).toBe(false);
    expect(expiresSoon({ ...PENDING, expiresAt: "2026-12-12T00:00:00Z" }, NOW)).toBe(false);
  });

  it("takes the cancellation time of a pending waiver from the API's cancelsAt", () => {
    expect(pendingCancelAt(PENDING)).toBe("2026-12-13T09:00:00Z");
    expect(pendingCancelAt({ ...PENDING, cancelsAt: null })).toBeUndefined();
    expect(pendingCancelAt(ACTIVE)).toBeUndefined();
  });
});

describe("assist gate waiver panel", () => {
  it("always shows the live accuracy and graded count", () => {
    const panel = renderPanel(BASE, false);
    expect(panel).toHaveTextContent("40%");
    expect(panel).toHaveTextContent("8 graded");
    expect(panel).toHaveTextContent("No pending or active waiver");
  });

  it("shows a pending waiver with its approver and cancellation time", () => {
    const panel = renderPanel({ ...BASE, waiver: PENDING });
    expect(panel).toHaveTextContent("Pending approval");
    expect(panel).toHaveTextContent("lead-a");
    expect(panel).toHaveTextContent("tech-leads");
    expect(panel).toHaveTextContent("pilot for two weeks");
    expect(panel).toHaveTextContent("2026-12-13T09:00:00Z");
    expect(panel).not.toHaveTextContent("2026-12-17T09:00:00Z");
    expect(panel).toHaveTextContent(/cancelled/i);
    expect(panel).toHaveTextContent("40%");
  });

  it("shows an active waiver with approvers, groups, reasons and expiry", () => {
    const panel = renderPanel({ ...BASE, waiverActive: true, waiver: ACTIVE });
    expect(panel).toHaveTextContent("Active");
    expect(panel).toHaveTextContent("lead-b");
    expect(panel).toHaveTextContent("product-leads");
    expect(panel).toHaveTextContent("agreed");
    expect(panel).toHaveTextContent("2027-03-10T10:00:00Z");
    expect(panel).not.toHaveTextContent(/expires in/i);
    expect(panel).toHaveTextContent("8 graded");
  });

  it("warns when the active waiver expires within 14 days", () => {
    const panel = renderPanel({
      ...BASE,
      waiverActive: true,
      waiver: { ...ACTIVE, expiresAt: "2026-12-20T12:00:00Z" },
    });
    expect(within(panel).getByRole("note", { name: "Waiver expiry" })).toHaveTextContent(
      "expires in 9 days",
    );
  });

  it("does not show a CANCELLED waiver as pending", () => {
    const panel = renderPanel({ ...BASE, waiver: { ...PENDING, status: "CANCELLED" } });
    expect(panel).not.toHaveTextContent("Pending approval");
    expect(panel).not.toHaveTextContent("lead-a");
    expect(panel).toHaveTextContent("No pending or active waiver");
  });

  it("hides the approve form from non-approvers", () => {
    renderPanel({ ...BASE, waiver: PENDING }, false);
    expect(screen.queryByRole("form", { name: "Approve waiver" })).not.toBeInTheDocument();
    cleanup();
    renderPanel(BASE, false);
    expect(screen.queryByRole("form", { name: "Approve waiver" })).not.toBeInTheDocument();
  });

  it("lets an approver approve with a reason and shows the new waiver", async () => {
    const fetchMock = vi.fn((input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url === "/api/v1/services/payments/assist-gate/waiver-approvals") {
        expect(init?.method).toBe("POST");
        return Promise.resolve(json(200, { ...BASE, waiverActive: true, waiver: ACTIVE }));
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });
    vi.stubGlobal("fetch", fetchMock);
    const panel = renderPanel({ ...BASE, waiver: PENDING });
    const form = within(panel).getByRole("form", { name: "Approve waiver" });
    const button = within(form).getByRole("button", { name: "Approve waiver" });
    expect(button).toBeDisabled();
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "agreed" } });
    fireEvent.click(button);
    expect(await within(panel).findByText("lead-b")).toBeInTheDocument();
    const body = JSON.parse(fetchMock.mock.calls[0]?.[1]?.body as string) as unknown;
    expect(body).toEqual({ reason: "agreed" });
  });

  it("shows the API's 403 and 409 answers to an approval", async () => {
    let status = 403;
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          json(status, {
            status,
            detail:
              status === 403
                ? "You are not in a waiver approver group."
                : "Your approver group already approved this waiver.",
          }),
        ),
      ),
    );
    const panel = renderPanel({ ...BASE, waiver: PENDING });
    const form = within(panel).getByRole("form", { name: "Approve waiver" });
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "please" } });
    fireEvent.click(within(form).getByRole("button", { name: "Approve waiver" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent(
      "You are not in a waiver approver group.",
    );
    status = 409;
    fireEvent.click(within(form).getByRole("button", { name: "Approve waiver" }));
    expect(await within(form).findByText(/already approved this waiver/)).toBeInTheDocument();
  });
});
