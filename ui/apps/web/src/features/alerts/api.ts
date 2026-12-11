// Alerts API (FR-003, US7-2): `GET /api/v1/alerts`, including alerts that were not investigated
// (stopped by the kill switch, capped, service not onboarded, rate limited).
import type { components, paths } from "@roottrail/api-client";

import { getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type Alert = components["schemas"]["Alert"];
type AlertsQuery = NonNullable<paths["/api/v1/alerts"]["get"]["parameters"]["query"]>;
export type Disposition = NonNullable<AlertsQuery["disposition"]>;
export type AlertsPage =
  paths["/api/v1/alerts"]["get"]["responses"][200]["content"]["application/json"];

export const DISPOSITION_LABELS: Readonly<Record<Disposition, string>> = {
  INVESTIGATED: "Investigated",
  STOPPED: "Not investigated (stopped)",
  CAPPED: "Not investigated (capped)",
  NOT_ONBOARDED: "Not investigated (service not onboarded)",
  RATE_LIMITED: "Not investigated (rate limited)",
};

export const DISPOSITIONS = Object.keys(DISPOSITION_LABELS) as Disposition[];

export function isDisposition(value: string): value is Disposition {
  return (DISPOSITIONS as readonly string[]).includes(value);
}

export function dispositionLabel(value: string | undefined): string {
  return value !== undefined && isDisposition(value) ? DISPOSITION_LABELS[value] : (value ?? "—");
}

export function alertsPath(
  disposition: Disposition | undefined,
  cursor: string | undefined,
): string {
  const params = new URLSearchParams();
  if (disposition !== undefined) params.set("disposition", disposition);
  if (cursor !== undefined) params.set("cursor", cursor);
  const query = params.toString();
  return query === "" ? "/api/v1/alerts" : `/api/v1/alerts?${query}`;
}

export async function fetchAlerts(
  disposition: Disposition | undefined,
  cursor: string | undefined,
  fetchImpl?: FetchLike,
): Promise<AlertsPage> {
  return (await getJson(alertsPath(disposition, cursor), fetchImpl)) as AlertsPage;
}
