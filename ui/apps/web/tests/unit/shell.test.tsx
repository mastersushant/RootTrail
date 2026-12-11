import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";

function json(status: number, body: unknown, contentType = "application/json"): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": contentType },
  });
}

function stubMe(response: () => Response) {
  const fetchMock = vi.fn((input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url === "/api/v1/me") return Promise.resolve(response());
    return Promise.resolve(new Response(null, { status: 404 }));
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

describe("application shell", () => {
  it("offers SSO sign-in that returns to the current page when not signed in", async () => {
    stubMe(() =>
      json(401, { status: 401, title: "Not authenticated" }, "application/problem+json"),
    );
    renderAt("/queue?service=payments");
    const link = await screen.findByRole("link", { name: "Sign in with SSO" });
    expect(link).toHaveAttribute(
      "href",
      `/auth/login?returnTo=${encodeURIComponent("/queue?service=payments")}`,
    );
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
  });

  it("shows the navigation an operator may use", async () => {
    const fetchMock = stubMe(() =>
      json(200, {
        subject: "alice",
        displayName: "Alice",
        roles: ["VIEWER", "OPERATOR"],
        services: ["payments"],
      }),
    );
    renderAt("/");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const labels = within(nav)
      .getAllByRole("link")
      .map((link) => link.textContent);
    expect(labels).toContain("Investigations");
    expect(labels).toContain("Kill switch");
    expect(labels).toContain("Audit");
    expect(screen.getByText("Alice")).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Investigations" })).toBeInTheDocument();
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.credentials).toBe("same-origin");
  });

  it("opens the investigation history as the home page", async () => {
    stubMe(() =>
      json(200, { subject: "vic", displayName: "Vic", roles: ["VIEWER"], services: [] }),
    );
    const history = createMemoryHistory({ initialEntries: ["/"] });
    render(<App history={history} />);
    expect(await screen.findByRole("heading", { name: "Investigations" })).toBeInTheDocument();
    expect(history.location.pathname).toBe("/investigations");
  });

  it("shows the audit screen to auditors", async () => {
    stubMe(() =>
      json(200, { subject: "sam", displayName: "Sam", roles: ["AUDITOR"], services: [] }),
    );
    renderAt("/");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Audit" })).toHaveAttribute("href", "/audit");
  });

  it("explains a missing role instead of showing screens", async () => {
    stubMe(() => json(200, { subject: "bob", displayName: "Bob", roles: [], services: [] }));
    renderAt("/");
    expect(await screen.findByText(/no RootTrail role/)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Investigations" })).not.toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
  });

  it("reports an unavailable API and retries on request", async () => {
    let calls = 0;
    stubMe(() => {
      calls += 1;
      return calls === 1
        ? new Response("<html></html>", { status: 200, headers: { "Content-Type": "text/html" } })
        : json(200, { subject: "alice", displayName: "Alice", roles: ["VIEWER"], services: [] });
    });
    renderAt("/");
    expect(await screen.findByText(/could not load your session/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Investigations" })).toBeInTheDocument();
  });
});
