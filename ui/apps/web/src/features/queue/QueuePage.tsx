// Investigation queue (T161; US5, FR-018, the alert-storm edge case): what runs now and what
// waits, in the order the worker claims it (severity, then age), for the caller's services.
// Refreshes every few seconds while open.
import { useQuery } from "@tanstack/react-query";

import { formatTime } from "../../lib/useCurrentUser";
import {
  STATUS_LABELS,
  investigationHref,
  labelOf,
  retryUnlessClientError,
} from "../investigations/api";
import type { InvestigationSummary } from "../investigations/api";
import { QUEUE_REFRESH_MS, fetchQueue } from "./api";

export function QueuePage() {
  const queue = useQuery({
    queryKey: ["queue"],
    queryFn: () => fetchQueue(),
    refetchInterval: QUEUE_REFRESH_MS,
    retry: retryUnlessClientError,
  });
  const running = queue.data?.running ?? [];
  const queued = queue.data?.queued ?? [];
  const limit = queue.data?.concurrencyLimit;

  return (
    <section aria-labelledby="queue-heading">
      <h2 id="queue-heading">Queue</h2>
      {queue.isPending ? (
        <p role="status">Loading the queue…</p>
      ) : queue.isError ? (
        <p role="alert">The queue could not be loaded.</p>
      ) : (
        <>
          <p>
            {String(running.length)} running of your services
            {limit !== undefined && <> (at most {String(limit)} run at once across all services)</>}
            , {String(queued.length)} queued.
          </p>
          <QueueTable
            title="Running"
            items={running}
            empty="Nothing is running."
            showPosition={false}
          />
          <QueueTable title="Queued" items={queued} empty="Nothing is queued." showPosition />
        </>
      )}
    </section>
  );
}

function QueueTable({
  title,
  items,
  empty,
  showPosition,
}: {
  title: string;
  items: InvestigationSummary[];
  empty: string;
  showPosition: boolean;
}) {
  return (
    <section aria-label={title}>
      <h3>{title}</h3>
      {items.length === 0 ? (
        <p>{empty}</p>
      ) : (
        <table>
          <thead>
            <tr>
              {showPosition && <th scope="col">Position</th>}
              <th scope="col">Alert</th>
              <th scope="col">Service</th>
              <th scope="col">Severity</th>
              <th scope="col">Status</th>
              <th scope="col">{showPosition ? "Alert group opened" : "Started"}</th>
            </tr>
          </thead>
          <tbody>
            {items.map((item) => (
              <tr key={item.id}>
                {showPosition && <td>{item.queuePosition ?? "—"}</td>}
                <th scope="row">
                  <a href={investigationHref(item.id)}>{item.primaryAlert ?? item.id}</a>
                  {item.alertCount !== undefined && item.alertCount > 1 && (
                    <span> (+{String(item.alertCount - 1)})</span>
                  )}
                </th>
                <td>{item.service}</td>
                <td>{item.severity ?? "—"}</td>
                <td>{labelOf(STATUS_LABELS, item.status)}</td>
                <td>{formatTime(item.startedAt)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
