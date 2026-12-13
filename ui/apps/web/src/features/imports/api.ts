// Historical import API (T176; FR-033, US6-3): `POST /api/v1/admin/imports?dryRun=` with the bundle
// as multipart/form-data, and `GET /api/v1/admin/imports/{id}` to poll the run. The server enforces
// OPERATOR plus the platform-operator group (403 otherwise) and validates the bundle (422).
import type { components } from "@roottrail/api-client";

import { ApiError, apiFetch, getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type ImportRun = components["schemas"]["ImportRun"];
export type ImportStatus = NonNullable<ImportRun["status"]>;
export type SkippedRecord = NonNullable<ImportRun["skipped"]>[number];

export const IMPORT_STATUS_LABELS: Readonly<Record<ImportStatus, string>> = {
  VALIDATING: "Validating",
  IMPORTING: "Importing",
  COMPLETED: "Completed",
  FAILED: "Failed",
};

/** How often an unfinished run is polled. */
export const IMPORT_POLL_MS = 2000;

export function importsPath(dryRun: boolean): string {
  return `/api/v1/admin/imports?dryRun=${dryRun ? "true" : "false"}`;
}

export function importRunPath(id: string): string {
  return `/api/v1/admin/imports/${encodeURIComponent(id)}`;
}

export const importRunQueryKey = (id: string) => ["imports", id] as const;

export function isFinished(run: Pick<ImportRun, "status">): boolean {
  return run.status === "COMPLETED" || run.status === "FAILED";
}

/**
 * Upload a bundle. The browser sets the multipart Content-Type with its boundary, so none is set
 * here; `apiFetch` adds the CSRF header.
 */
export async function startImport(
  bundle: File,
  dryRun: boolean,
  fetchImpl?: FetchLike,
): Promise<ImportRun> {
  const form = new FormData();
  form.append("bundle", bundle, bundle.name);
  const response = await apiFetch(importsPath(dryRun), { method: "POST", body: form }, fetchImpl);
  return (await response.json()) as ImportRun;
}

export async function fetchImportRun(id: string, fetchImpl?: FetchLike): Promise<ImportRun> {
  return (await getJson(importRunPath(id), fetchImpl)) as ImportRun;
}

/** Redaction counts by kind, largest first. */
export function redactionRows(run: ImportRun): { kind: string; count: number }[] {
  return Object.entries(run.counts?.redactions ?? {})
    .map(([kind, count]) => ({ kind, count }))
    .sort((a, b) => b.count - a.count || a.kind.localeCompare(b.kind));
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    const detail = error.problem?.detail ?? error.problem?.title;
    if (error.status === 403) {
      return detail ?? "Not allowed: imports need OPERATOR and the platform-operator group.";
    }
    if (error.status === 422) return detail ?? "The bundle is not valid.";
    return detail ?? error.message;
  }
  return "The import failed; try again.";
}
