// Audit API (US7-3, SC-005): `GET /api/v1/audit-events`, including every external call classified
// READ / WRITE / BLOCKED. OPERATOR sees its own services, AUDITOR everything; metadata only.
import type { components, paths } from "@roottrail/api-client";

import { getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type AuditEvent = components["schemas"]["AuditEvent"];
type AuditQuery = NonNullable<paths["/api/v1/audit-events"]["get"]["parameters"]["query"]>;
export type Classification = NonNullable<AuditQuery["classification"]>;
export type AuditEventsPage =
  paths["/api/v1/audit-events"]["get"]["responses"][200]["content"]["application/json"];

export const CLASSIFICATIONS: readonly Classification[] = ["READ", "WRITE", "BLOCKED"];

export interface AuditFilter {
  investigationId?: string;
  action?: string;
  classification?: Classification;
}

export function isClassification(value: string): value is Classification {
  return (CLASSIFICATIONS as readonly string[]).includes(value);
}

export function auditEventsPath(filter: AuditFilter, cursor: string | undefined): string {
  const params = new URLSearchParams();
  if (filter.investigationId) params.set("investigationId", filter.investigationId);
  if (filter.action) params.append("action", filter.action);
  if (filter.classification) params.set("classification", filter.classification);
  if (cursor !== undefined) params.set("cursor", cursor);
  const query = params.toString();
  return query === "" ? "/api/v1/audit-events" : `/api/v1/audit-events?${query}`;
}

export async function fetchAuditEvents(
  filter: AuditFilter,
  cursor: string | undefined,
  fetchImpl?: FetchLike,
): Promise<AuditEventsPage> {
  return (await getJson(auditEventsPath(filter, cursor), fetchImpl)) as AuditEventsPage;
}
