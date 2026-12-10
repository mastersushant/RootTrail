// API client wiring (T058): same-origin calls to roottrail-api with the session cookie, the CSRF
// double-submit header on state-changing requests, and RFC 9457 problem details as errors.
// Types come from @roottrail/api-client, generated from contracts/openapi.yaml.
import type { paths } from "@roottrail/api-client";

export type { paths };

/**
 * CSRF cookie names, in order of preference: `__Host-roottrail_csrf` outside the local and test
 * profiles, plain `roottrail_csrf` for local development over http (research R14).
 */
export const CSRF_COOKIES = ["__Host-roottrail_csrf", "roottrail_csrf"] as const;
export const CSRF_HEADER = "X-CSRF-Token";

const UNSAFE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

/** The contract's `Problem` schema (RFC 9457). */
export interface Problem {
  type?: string;
  title?: string;
  status?: number;
  detail?: string;
  instance?: string;
}

export class ApiError extends Error {
  readonly status: number;
  readonly problem: Problem | undefined;

  constructor(status: number, problem?: Problem) {
    super(problem?.detail ?? problem?.title ?? `Request failed with status ${String(status)}`);
    this.name = "ApiError";
    this.status = status;
    this.problem = problem;
  }
}

/** Value of a cookie readable by scripts (only the CSRF cookie is; the session cookie is HttpOnly). */
export function readCookie(name: string, cookies: string = document.cookie): string | undefined {
  for (const part of cookies.split(";")) {
    const separator = part.indexOf("=");
    if (separator < 0) continue;
    if (part.slice(0, separator).trim() === name) {
      return decodeURIComponent(part.slice(separator + 1).trim());
    }
  }
  return undefined;
}

/** The CSRF token from whichever CSRF cookie the API set. */
export function readCsrfToken(cookies: string = document.cookie): string | undefined {
  for (const name of CSRF_COOKIES) {
    const value = readCookie(name, cookies);
    if (value !== undefined) return value;
  }
  return undefined;
}

function assertSameOriginPath(path: string): void {
  if (!path.startsWith("/") || path.startsWith("//") || path.startsWith("/\\")) {
    throw new Error(`API paths must be same-origin absolute paths: ${path}`);
  }
}

export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

/**
 * `fetch` for roottrail-api: same-origin only, cookies included, CSRF header on unsafe methods.
 * Non-2xx responses (other than a manual redirect) throw `ApiError` with the parsed problem.
 */
export async function apiFetch(
  path: string,
  init: RequestInit = {},
  fetchImpl: FetchLike = (input, requestInit) => fetch(input, requestInit),
): Promise<Response> {
  assertSameOriginPath(path);
  const method = (init.method ?? "GET").toUpperCase();
  const headers = new Headers(init.headers);
  if (!headers.has("Accept")) {
    headers.set("Accept", "application/json, application/problem+json");
  }
  if (UNSAFE_METHODS.has(method)) {
    const token = readCsrfToken();
    if (token !== undefined) headers.set(CSRF_HEADER, token);
  }
  const response = await fetchImpl(path, {
    ...init,
    method,
    headers,
    credentials: "same-origin",
  });
  if (response.type === "opaqueredirect" || response.ok) return response;
  throw new ApiError(response.status, await readProblem(response));
}

async function readProblem(response: Response): Promise<Problem | undefined> {
  const type = response.headers.get("Content-Type") ?? "";
  if (!type.includes("json")) return undefined;
  try {
    const body: unknown = await response.json();
    return isRecord(body) ? toProblem(body) : undefined;
  } catch {
    return undefined;
  }
}

function toProblem(body: Record<string, unknown>): Problem {
  const problem: Problem = {};
  const { type, title, status, detail, instance } = body;
  if (typeof type === "string") problem.type = type;
  if (typeof title === "string") problem.title = title;
  if (typeof status === "number") problem.status = status;
  if (typeof detail === "string") problem.detail = detail;
  if (typeof instance === "string") problem.instance = instance;
  return problem;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** GET a JSON document; a non-JSON answer (e.g. an HTML fallback page) is an error. */
export async function getJson(path: string, fetchImpl?: FetchLike): Promise<unknown> {
  const response = await apiFetch(path, {}, fetchImpl);
  const type = response.headers.get("Content-Type") ?? "";
  if (!type.includes("application/json")) {
    throw new ApiError(response.status);
  }
  const body: unknown = await response.json();
  return body;
}
