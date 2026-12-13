// Session check and role-aware navigation (T058, research R14). The browser never holds tokens: the
// session lives server-side behind the HttpOnly `__Host-roottrail_session` cookie; the UI asks
// `GET /api/v1/me` who is signed in and signs in/out through the BFF endpoints under `/auth`.
import { ApiError, apiFetch, getJson } from "./api";
import type { FetchLike, paths } from "./api";

export type MeResponse =
  paths["/api/v1/me"]["get"]["responses"][200]["content"]["application/json"];
export type Role = NonNullable<MeResponse["roles"]>[number];

export const ALL_ROLES: readonly Role[] = ["VIEWER", "OPERATOR", "AUDITOR"];

export interface CurrentUser {
  subject: string;
  displayName: string;
  roles: readonly Role[];
  services: readonly string[];
  /** Member of a `roottrail.benchmark.waiver.approver-groups` group (may approve waivers). */
  waiverApprover: boolean;
  /** OPERATOR in `roottrail.security.platform-operator-group` (global kill switch, imports). */
  platformOperator: boolean;
}

export type SessionState = { status: "authenticated"; user: CurrentUser } | { status: "anonymous" };

export const sessionQueryKey = ["session"] as const;

function isRole(value: unknown): value is Role {
  return typeof value === "string" && (ALL_ROLES as readonly string[]).includes(value);
}

function toCurrentUser(body: unknown): CurrentUser {
  if (typeof body !== "object" || body === null) {
    throw new Error("unexpected /api/v1/me response");
  }
  const me = body as Record<string, unknown>;
  if (typeof me["subject"] !== "string" || me["subject"] === "") {
    throw new Error("unexpected /api/v1/me response");
  }
  const roles = Array.isArray(me["roles"]) ? me["roles"].filter(isRole) : [];
  const services = Array.isArray(me["services"])
    ? me["services"].filter((s): s is string => typeof s === "string")
    : [];
  const displayName =
    typeof me["displayName"] === "string" && me["displayName"] !== ""
      ? me["displayName"]
      : me["subject"];
  const waiverApprover = me["waiverApprover"] === true;
  const platformOperator = me["platformOperator"] === true;
  return { subject: me["subject"], displayName, roles, services, waiverApprover, platformOperator };
}

/** Who is signed in: `anonymous` on 401, otherwise the user from `/api/v1/me`. */
export async function fetchSession(fetchImpl?: FetchLike): Promise<SessionState> {
  try {
    const body = await getJson("/api/v1/me", fetchImpl);
    return { status: "authenticated", user: toCurrentUser(body) };
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return { status: "anonymous" };
    throw error;
  }
}

/** Same-origin path to come back to after login; anything else falls back to `/`. */
export function safeReturnTo(path: string): string {
  if (!path.startsWith("/") || path.startsWith("//") || path.startsWith("/\\")) return "/";
  if (path.startsWith("/auth/")) return "/";
  // eslint-disable-next-line no-control-regex -- rejecting control characters is the point
  if (/[\u0000-\u001f\\]/.test(path)) return "/";
  return path;
}

/** The BFF login URL (`GET /auth/login`), returning to `returnTo` afterwards. */
export function loginHref(returnTo: string): string {
  const target = safeReturnTo(returnTo);
  return target === "/" ? "/auth/login" : `/auth/login?returnTo=${encodeURIComponent(target)}`;
}

/**
 * `POST /auth/logout` with the CSRF header. The BFF deletes the server-side session and answers
 * with a redirect to the IdP end-session endpoint, which a script cannot follow cross-origin; the
 * UI therefore leaves for `/` once the session is gone.
 */
export async function logout(
  navigate: (url: string) => void = (url) => {
    window.location.assign(url);
  },
  fetchImpl?: FetchLike,
): Promise<void> {
  await apiFetch("/auth/logout", { method: "POST", redirect: "manual" }, fetchImpl);
  navigate("/");
}

export function hasAnyRole(user: CurrentUser, roles: readonly Role[]): boolean {
  return user.roles.some((role) => roles.includes(role));
}

export interface NavItem {
  label: string;
  href: string;
  roles: readonly Role[];
  /** Shown only to platform operators (`platformOperator` of GET /me). */
  platformOperatorOnly?: boolean;
  /** Also shown to waiver approvers (`waiverApprover` of GET /me), whatever their role. */
  waiverApprovers?: boolean;
}

/**
 * Main navigation (screens arrive with the user-story tasks). AUDITOR reads everything but has
 * no change rights; the kill switch and the admin screens are for operators and auditors.
 */
export const NAV_ITEMS: readonly NavItem[] = [
  { label: "Investigations", href: "/investigations", roles: ALL_ROLES },
  { label: "Queue", href: "/queue", roles: ALL_ROLES },
  { label: "Alerts", href: "/alerts", roles: ALL_ROLES },
  { label: "KPIs", href: "/kpis", roles: ALL_ROLES },
  { label: "Services", href: "/services", roles: ALL_ROLES },
  { label: "Kill switch", href: "/kill-switch", roles: ["OPERATOR", "AUDITOR"] },
  // Imports need OPERATOR plus the platform-operator group (`platformOperator` of GET /me, T176).
  { label: "Imports", href: "/admin/imports", roles: ["OPERATOR"], platformOperatorOnly: true },
  // Waiver approvers (e.g. a VIEWER tech lead) must see what they approve (T175c, T175d).
  {
    label: "Memory & benchmarks",
    href: "/admin/memory",
    roles: ["OPERATOR", "AUDITOR"],
    waiverApprovers: true,
  },
  {
    label: "Release benchmarks",
    href: "/admin/benchmarks",
    roles: ["OPERATOR", "AUDITOR"],
    waiverApprovers: true,
  },
  // OPERATOR sees the audit events of its own services, AUDITOR all of them (T116).
  { label: "Audit", href: "/audit", roles: ["OPERATOR", "AUDITOR"] },
];

export function navigationFor(user: CurrentUser): NavItem[] {
  return NAV_ITEMS.filter(
    (item) =>
      (hasAnyRole(user, item.roles) || (item.waiverApprovers === true && user.waiverApprover)) &&
      (item.platformOperatorOnly !== true || user.platformOperator),
  );
}
