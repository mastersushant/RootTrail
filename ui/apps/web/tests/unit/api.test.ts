import { afterEach, describe, expect, it, vi } from "vitest";

import {
  ApiError,
  CSRF_HEADER,
  apiFetch,
  getJson,
  readCookie,
  readCsrfToken,
} from "../../src/lib/api";
import { fetchSession, loginHref, logout, navigationFor, safeReturnTo } from "../../src/lib/auth";
import type { CurrentUser } from "../../src/lib/auth";

type Call = [string, RequestInit];

function recorder(response: Response) {
  const calls: Call[] = [];
  const fetchImpl = (input: string, init?: RequestInit) => {
    calls.push([input, init ?? {}]);
    return Promise.resolve(response);
  };
  return { calls, fetchImpl };
}

afterEach(() => {
  document.cookie = "roottrail_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
  vi.restoreAllMocks();
});

describe("apiFetch", () => {
  it("sends the CSRF cookie value as header on state-changing requests only", async () => {
    document.cookie = "roottrail_csrf=tok%2Den; path=/";
    const { calls, fetchImpl } = recorder(new Response(null, { status: 204 }));
    await apiFetch("/api/v1/kill-switch/global", { method: "put" }, fetchImpl);
    await apiFetch("/api/v1/me", {}, fetchImpl);
    const [, put] = calls[0] as Call;
    const [, get] = calls[1] as Call;
    expect(put.method).toBe("PUT");
    expect(new Headers(put.headers).get(CSRF_HEADER)).toBe("tok-en");
    expect(new Headers(get.headers).has(CSRF_HEADER)).toBe(false);
    expect(put.credentials).toBe("same-origin");
  });

  it("reads the __Host- CSRF cookie used outside the local profile", async () => {
    // jsdom (http) refuses to store a `__Host-` cookie, which needs Secure; stub what it reads.
    vi.spyOn(document, "cookie", "get").mockReturnValue("__Host-roottrail_csrf=host-tok");
    const { calls, fetchImpl } = recorder(new Response(null, { status: 204 }));
    await apiFetch("/api/v1/kill-switch/global", { method: "PUT" }, fetchImpl);
    const [, put] = calls[0] as Call;
    expect(new Headers(put.headers).get(CSRF_HEADER)).toBe("host-tok");
  });

  it("prefers the __Host- CSRF cookie when both names are present", () => {
    expect(readCsrfToken("roottrail_csrf=plain; __Host-roottrail_csrf=host")).toBe("host");
    expect(readCsrfToken("roottrail_csrf=plain")).toBe("plain");
    expect(readCsrfToken("other=x")).toBeUndefined();
  });

  it("refuses cross-origin targets", async () => {
    const { fetchImpl } = recorder(new Response(null));
    await expect(apiFetch("https://evil.test/x", {}, fetchImpl)).rejects.toThrow(/same-origin/);
    await expect(apiFetch("//evil.test/x", {}, fetchImpl)).rejects.toThrow(/same-origin/);
  });

  it("turns problem details into ApiError", async () => {
    const problem = { type: "urn:roottrail:problem:forbidden", title: "Forbidden", status: 403 };
    const { fetchImpl } = recorder(
      new Response(JSON.stringify(problem), {
        status: 403,
        headers: { "Content-Type": "application/problem+json" },
      }),
    );
    const error: unknown = await apiFetch("/api/v1/x", {}, fetchImpl).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(403);
    expect((error as ApiError).problem).toEqual(problem);
  });

  it("rejects a non-JSON body for JSON requests", async () => {
    const { fetchImpl } = recorder(
      new Response("<html/>", { status: 200, headers: { "Content-Type": "text/html" } }),
    );
    await expect(getJson("/api/v1/me", fetchImpl)).rejects.toBeInstanceOf(ApiError);
  });

  it("reads cookies by exact name", () => {
    expect(readCookie("a", "ab=1; a=2")).toBe("2");
    expect(readCookie("c", "ab=1; a=2")).toBeUndefined();
  });
});

describe("session", () => {
  it("is anonymous on 401", async () => {
    const { fetchImpl } = recorder(new Response(null, { status: 401 }));
    await expect(fetchSession(fetchImpl)).resolves.toEqual({ status: "anonymous" });
  });

  it("maps /api/v1/me and drops unknown roles", async () => {
    const { fetchImpl } = recorder(
      new Response(
        JSON.stringify({
          subject: "a",
          roles: ["VIEWER", "ROOT"],
          services: ["s", 1],
          waiverApprover: true,
          platformOperator: true,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    await expect(fetchSession(fetchImpl)).resolves.toEqual({
      status: "authenticated",
      user: {
        subject: "a",
        displayName: "a",
        roles: ["VIEWER"],
        services: ["s"],
        waiverApprover: true,
        platformOperator: true,
      },
    });
  });

  it("logs out with POST and the CSRF header, then leaves for /", async () => {
    document.cookie = "roottrail_csrf=tok; path=/";
    const { calls, fetchImpl } = recorder(new Response(null, { status: 302 }));
    const navigate = vi.fn();
    // A real browser reports the manual redirect as type "opaqueredirect" with status 0.
    vi.spyOn(Response.prototype, "type", "get").mockReturnValue("opaqueredirect");
    await logout(navigate, fetchImpl);
    const [path, init] = calls[0] as Call;
    expect(path).toBe("/auth/logout");
    expect(init.method).toBe("POST");
    expect(init.redirect).toBe("manual");
    expect(new Headers(init.headers).get(CSRF_HEADER)).toBe("tok");
    expect(navigate).toHaveBeenCalledWith("/");
  });
});

describe("login and navigation", () => {
  it.each([
    ["/queue", "/queue"],
    ["https://evil.test/", "/"],
    ["//evil.test", "/"],
    ["/\\evil.test", "/"],
    ["/auth/logout", "/"],
    ["/a\nb", "/"],
  ])("returnTo %s becomes %s", (input, expected) => {
    expect(safeReturnTo(input)).toBe(expected);
  });

  it("builds the BFF login URL", () => {
    expect(loginHref("/")).toBe("/auth/login");
    expect(loginHref("/investigations/1?tab=trace")).toBe(
      "/auth/login?returnTo=%2Finvestigations%2F1%3Ftab%3Dtrace",
    );
  });

  it("filters navigation by role", () => {
    const user = (roles: CurrentUser["roles"]): CurrentUser => ({
      subject: "s",
      displayName: "s",
      roles,
      services: [],
      waiverApprover: false,
      platformOperator: false,
    });
    const labels = (roles: CurrentUser["roles"]) =>
      navigationFor(user(roles)).map((item) => item.label);
    expect(labels(["VIEWER"])).toEqual(["Investigations", "Queue", "Alerts", "KPIs", "Services"]);
    expect(labels(["OPERATOR"])).toContain("Kill switch");
    expect(labels(["VIEWER"])).not.toContain("Audit");
    expect(labels(["OPERATOR"])).toContain("Audit");
    expect(labels(["AUDITOR"])).toContain("Audit");
    expect(labels([])).toEqual([]);
  });
});
