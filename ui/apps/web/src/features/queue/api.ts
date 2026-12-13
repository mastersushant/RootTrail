// Queue API (US5, FR-018): `GET /api/v1/queue` answers the running and queued investigations of
// the caller's services, each list in claim order (severity, then age), and the global
// concurrency limit.
import type { paths } from "@roottrail/api-client";

import { getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";

export type QueueResponse =
  paths["/api/v1/queue"]["get"]["responses"][200]["content"]["application/json"];

export const QUEUE_PATH = "/api/v1/queue";

/** How often the queue screen refreshes while it is open. */
export const QUEUE_REFRESH_MS = 10_000;

export async function fetchQueue(fetchImpl?: FetchLike): Promise<QueueResponse> {
  return (await getJson(QUEUE_PATH, fetchImpl)) as QueueResponse;
}
