// Kill switch API (FR-017, US7-1): `GET /api/v1/kill-switch`, `PUT /api/v1/kill-switch/global`
// and `PUT /api/v1/services/{key}/kill-switch` (OPERATOR; global also needs the platform-operator
// group). Every change is audited server-side.
import type { components, paths } from "@roottrail/api-client";

import { apiFetch, getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type KillSwitch = components["schemas"]["KillSwitch"];
export type KillSwitchChange =
  paths["/api/v1/kill-switch/global"]["put"]["requestBody"]["content"]["application/json"];

export const GLOBAL_SCOPE = "GLOBAL";
export const SERVICE_SCOPE_PREFIX = "SERVICE:";
export const MIN_REASON_LENGTH = 3;

export const killSwitchQueryKey = ["kill-switch"] as const;

export async function fetchKillSwitches(fetchImpl?: FetchLike): Promise<KillSwitch[]> {
  const body = await getJson("/api/v1/kill-switch", fetchImpl);
  return Array.isArray(body) ? (body as KillSwitch[]) : [];
}

/** `null` for the global switch, else the service key of a `SERVICE:<key>` scope. */
export function serviceKeyOf(scope: string | undefined): string | null {
  if (scope === undefined || scope === GLOBAL_SCOPE) return null;
  return scope.startsWith(SERVICE_SCOPE_PREFIX) ? scope.slice(SERVICE_SCOPE_PREFIX.length) : scope;
}

export async function changeKillSwitch(
  serviceKey: string | null,
  change: KillSwitchChange,
  fetchImpl?: FetchLike,
): Promise<KillSwitch> {
  const path =
    serviceKey === null
      ? "/api/v1/kill-switch/global"
      : `/api/v1/services/${encodeURIComponent(serviceKey)}/kill-switch`;
  const response = await apiFetch(
    path,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(change),
    },
    fetchImpl,
  );
  return (await response.json()) as KillSwitch;
}

/** The global switch first, then every service switch the API returned or the user owns. */
export function killSwitchRows(
  switches: readonly KillSwitch[],
  services: readonly string[],
): KillSwitch[] {
  const byScope = new Map<string, KillSwitch>();
  for (const item of switches) {
    if (item.scope !== undefined) byScope.set(item.scope, item);
  }
  const global = byScope.get(GLOBAL_SCOPE) ?? { scope: GLOBAL_SCOPE, active: false };
  byScope.delete(GLOBAL_SCOPE);
  for (const key of services) {
    const scope = `${SERVICE_SCOPE_PREFIX}${key}`;
    if (!byScope.has(scope)) byScope.set(scope, { scope, active: false });
  }
  const rest = [...byScope.values()].sort((a, b) => (a.scope ?? "").localeCompare(b.scope ?? ""));
  return [global, ...rest];
}
