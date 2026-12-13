// Helpers for the similar past incidents of an RCA (T176, T170a; US6-1, FR-008, FR-043), shared
// by SimilarIncidents.tsx and its tests.
import type { components } from "@roottrail/api-client";

export type SimilarIncident = components["schemas"]["SimilarIncident"];

export const MAX_SIMILAR_INCIDENTS = 3;

/** The most similar incidents first, at most three (the API's order breaks ties). */
export function topSimilar(
  incidents: readonly SimilarIncident[] | null | undefined,
): SimilarIncident[] {
  return [...(incidents ?? [])]
    .map((incident, index) => ({ incident, index }))
    .sort((a, b) => b.incident.similarity - a.incident.similarity || a.index - b.index)
    .slice(0, MAX_SIMILAR_INCIDENTS)
    .map(({ incident }) => incident);
}

/** The URL when it is an absolute http(s) URL; anything else (e.g. `javascript:`) is not linked. */
export function safeHref(value: string | null | undefined): string | undefined {
  if (value === null || value === undefined || value === "") return undefined;
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : undefined;
  } catch {
    return undefined;
  }
}
