// Service settings API (T152, T152a, T152b; FR-022, FR-034, FR-040, FR-041, FR-044, FR-045):
// `GET/PUT /api/v1/services/{key}`, `PUT /api/v1/services/{key}/posting-mode`,
// `GET /api/v1/services/{key}/assist-gate` and
// `POST /api/v1/services/{key}/assist-gate/waiver-approvals`. The server enforces every right
// (OPERATOR, owner channel allow-list, platform-operator group, approver groups) and audits every
// change; the UI shows its 403/409/412/422 answers.
import type { components, paths } from "@roottrail/api-client";

import { ApiError, apiFetch, getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type Service = components["schemas"]["Service"];
export type ServiceWrite = components["schemas"]["ServiceWrite"];
export type PostingMode = components["schemas"]["PostingMode"];
export type AssistGateStatus = components["schemas"]["AssistGateStatus"];
export type AssistGateWaiver = NonNullable<components["schemas"]["AssistGateWaiver"]>;
export type WaiverApproval = NonNullable<AssistGateWaiver["approvals"]>[number];
export type PostingModeChange =
  paths["/api/v1/services/{key}/posting-mode"]["put"]["requestBody"]["content"]["application/json"];
export type WaiverApprovalRequest =
  paths["/api/v1/services/{key}/assist-gate/waiver-approvals"]["post"]["requestBody"]["content"]["application/json"];

export const MIN_REASON_LENGTH = 3;
export const MAX_WAIVER_REASON_LENGTH = 2000;
/** Days before `expiresAt` from which an active waiver shows the expiry warning (FR-045). */
export const EXPIRY_WARNING_DAYS = 14;

const DAY_MS = 24 * 60 * 60 * 1000;

function servicePath(key: string): string {
  return `/api/v1/services/${encodeURIComponent(key)}`;
}

export function serviceHref(key: string): string {
  return servicePath(key).replace("/api/v1", "");
}

export const servicesQueryKey = ["services"] as const;
export const serviceQueryKey = (key: string) => ["services", key] as const;
export const assistGateQueryKey = (key: string) => ["services", key, "assist-gate"] as const;

export async function fetchServices(fetchImpl?: FetchLike): Promise<Service[]> {
  const body = await getJson("/api/v1/services", fetchImpl);
  return Array.isArray(body) ? (body as Service[]) : [];
}

export async function fetchService(key: string, fetchImpl?: FetchLike): Promise<Service> {
  return (await getJson(servicePath(key), fetchImpl)) as Service;
}

export async function fetchAssistGate(
  key: string,
  fetchImpl?: FetchLike,
): Promise<AssistGateStatus> {
  return (await getJson(`${servicePath(key)}/assist-gate`, fetchImpl)) as AssistGateStatus;
}

/**
 * An `ApiError` that also carries the problem's extension members (`fields` of a 403
 * `restricted-change`, `errors` of a 422, `assistGate` of a posting-mode 409), which the shared
 * problem parser drops.
 */
export class ServiceApiError extends ApiError {
  readonly extensions: Record<string, unknown>;

  constructor(error: ApiError, extensions: Record<string, unknown>) {
    super(error.status, error.problem);
    this.name = "ServiceApiError";
    this.extensions = extensions;
  }

  /** Field names of a 403 `restricted-change`. */
  get fields(): string[] {
    return stringList(this.extensions["fields"]);
  }

  /** Rule violations of a 422. */
  get errors(): string[] {
    return stringList(this.extensions["errors"]);
  }

  /** Gate figures of a refused switch to ASSIST (409). */
  get assistGate(): AssistGateStatus | undefined {
    const gate = this.extensions["assistGate"];
    return isRecord(gate) ? (gate as unknown as AssistGateStatus) : undefined;
  }
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

const defaultFetch: FetchLike = (input, init) => fetch(input, init);

/** `apiFetch` that keeps a copy of an error answer so its extension members can be read. */
async function writeJson(
  path: string,
  method: "PUT" | "POST",
  body: unknown,
  headers: Record<string, string> = {},
  fetchImpl: FetchLike = defaultFetch,
): Promise<unknown> {
  let copy: Response | undefined;
  const capturing: FetchLike = async (input, init) => {
    const response = await fetchImpl(input, init);
    if (!response.ok) copy = response.clone();
    return response;
  };
  try {
    const response = await apiFetch(
      path,
      {
        method,
        headers: { "Content-Type": "application/json", ...headers },
        body: JSON.stringify(body),
      },
      capturing,
    );
    return (await response.json()) as unknown;
  } catch (error) {
    if (error instanceof ApiError && copy !== undefined) {
      throw new ServiceApiError(error, await readExtensions(copy));
    }
    throw error;
  }
}

async function readExtensions(response: Response): Promise<Record<string, unknown>> {
  if (!(response.headers.get("Content-Type") ?? "").includes("json")) return {};
  try {
    const body: unknown = await response.json();
    return isRecord(body) ? body : {};
  } catch {
    return {};
  }
}

/** The writable part of a service, as `PUT /services/{key}` expects it (`ServiceWrite`). */
export function toServiceWrite(service: Service): ServiceWrite {
  const write: Record<string, unknown> = { ...service };
  delete write["id"];
  delete write["version"];
  delete write["killSwitchActive"];
  return write as unknown as ServiceWrite;
}

/** `PUT /services/{key}` with `If-Match` naming the version read. */
export async function updateService(
  service: Service,
  changes: Partial<ServiceWrite>,
  fetchImpl?: FetchLike,
): Promise<Service> {
  const body: ServiceWrite = { ...toServiceWrite(service), ...changes };
  return (await writeJson(
    servicePath(service.key),
    "PUT",
    body,
    { "If-Match": `"${String(service.version ?? 0)}"` },
    fetchImpl,
  )) as Service;
}

export async function changePostingMode(
  key: string,
  change: PostingModeChange,
  fetchImpl?: FetchLike,
): Promise<Service> {
  return (await writeJson(
    `${servicePath(key)}/posting-mode`,
    "PUT",
    change,
    {},
    fetchImpl,
  )) as Service;
}

export async function approveWaiver(
  key: string,
  request: WaiverApprovalRequest,
  fetchImpl?: FetchLike,
): Promise<AssistGateStatus> {
  return (await writeJson(
    `${servicePath(key)}/assist-gate/waiver-approvals`,
    "POST",
    request,
    {},
    fetchImpl,
  )) as AssistGateStatus;
}

/** The waiver to show: only a PENDING_APPROVAL or ACTIVE one (never a CANCELLED one). */
export function shownWaiver(gate: AssistGateStatus | undefined): AssistGateWaiver | undefined {
  const waiver = gate?.waiver;
  if (waiver === null || waiver === undefined) return undefined;
  return waiver.status === "PENDING_APPROVAL" || waiver.status === "ACTIVE" ? waiver : undefined;
}

function parseTime(value: string | null | undefined): number | undefined {
  if (value === null || value === undefined || value === "") return undefined;
  const time = new Date(value).getTime();
  return Number.isNaN(time) ? undefined : time;
}

/** True when an ACTIVE waiver expires within `EXPIRY_WARNING_DAYS` of `now` (or has expired). */
export function expiresSoon(waiver: AssistGateWaiver, now: Date): boolean {
  if (waiver.status !== "ACTIVE") return false;
  const expires = parseTime(waiver.expiresAt);
  if (expires === undefined) return false;
  return expires - now.getTime() <= EXPIRY_WARNING_DAYS * DAY_MS;
}

/** Whole days left until `expiresAt`, never below zero. */
export function daysUntil(value: string | null | undefined, now: Date): number | undefined {
  const time = parseTime(value);
  if (time === undefined) return undefined;
  return Math.max(0, Math.ceil((time - now.getTime()) / DAY_MS));
}

/**
 * When a PENDING_APPROVAL waiver is cancelled if the second approval does not arrive: the API's
 * `cancelsAt` (requestedAt + the configured
 * `roottrail.posting-mode.assist-gate.waiver.pending-timeout-days`).
 */
export function pendingCancelAt(waiver: AssistGateWaiver): string | undefined {
  if (waiver.status !== "PENDING_APPROVAL") return undefined;
  const cancels = parseTime(waiver.cancelsAt);
  return cancels === undefined ? undefined : new Date(cancels).toISOString().replace(".000Z", "Z");
}

/** A share (0-1) as a percentage, `—` when unknown. */
export function formatShare(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `${(Math.round(value * 1000) / 10).toString()}%`;
}

/** A readable message for a failed service call, with the API's own detail. */
export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    const detail = error.problem?.detail ?? error.problem?.title;
    if (error.status === 403) {
      const fields = error instanceof ServiceApiError ? error.fields : [];
      const base = detail ?? "Not allowed: you lack the rights for this change.";
      return fields.length > 0 ? `${base} Fields: ${fields.join(", ")}.` : base;
    }
    if (error.status === 412) {
      return detail ?? "The service changed since it was read; reload it and retry.";
    }
    if (error.status === 422) {
      const errors = error instanceof ServiceApiError ? error.errors : [];
      const base = detail ?? "The change violates the service rules.";
      return errors.length > 0 ? `${base} ${errors.join("; ")}` : base;
    }
    return error.message;
  }
  return "The change failed; try again.";
}
