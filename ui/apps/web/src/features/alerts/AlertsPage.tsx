// Alerts screen (T117; FR-003, FR-041, US7-2): every received alert with its intake disposition,
// so alerts that were not investigated (stopped, capped, service not onboarded, rate limited)
// stay visible. Read-only for every role.
import { useInfiniteQuery } from "@tanstack/react-query";
import { useId, useState } from "react";

import { formatTime } from "../../lib/useCurrentUser";
import {
  DISPOSITIONS,
  DISPOSITION_LABELS,
  dispositionLabel,
  fetchAlerts,
  isDisposition,
} from "./api";
import type { Alert, Disposition } from "./api";

export function AlertsPage() {
  const filterId = useId();
  const [disposition, setDisposition] = useState<Disposition | undefined>(undefined);
  const alerts = useInfiniteQuery({
    queryKey: ["alerts", disposition ?? "ALL"],
    queryFn: ({ pageParam }) => fetchAlerts(disposition, pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.nextCursor ?? undefined,
  });
  const items: Alert[] = alerts.data?.pages.flatMap((page) => page.items ?? []) ?? [];

  return (
    <section aria-labelledby="alerts-heading">
      <h2 id="alerts-heading">Alerts</h2>
      <label htmlFor={filterId}>Disposition</label>
      <select
        id={filterId}
        value={disposition ?? ""}
        onChange={(event) => {
          const value = event.target.value;
          setDisposition(isDisposition(value) ? value : undefined);
        }}
      >
        <option value="">All</option>
        {DISPOSITIONS.map((value) => (
          <option key={value} value={value}>
            {DISPOSITION_LABELS[value]}
          </option>
        ))}
      </select>
      {alerts.isPending ? (
        <p role="status">Loading alerts…</p>
      ) : alerts.isError ? (
        <p role="alert">Alerts could not be loaded.</p>
      ) : items.length === 0 ? (
        <p>No alerts.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th scope="col">Alert</th>
              <th scope="col">Service</th>
              <th scope="col">Severity</th>
              <th scope="col">Status</th>
              <th scope="col">Started</th>
              <th scope="col">Disposition</th>
              <th scope="col">Investigation</th>
              <th scope="col">Acknowledged</th>
            </tr>
          </thead>
          <tbody>
            {items.map((alert) => (
              <AlertRow key={alert.id} alert={alert} />
            ))}
          </tbody>
        </table>
      )}
      {alerts.hasNextPage && (
        <button
          type="button"
          disabled={alerts.isFetchingNextPage}
          onClick={() => void alerts.fetchNextPage()}
        >
          Load more
        </button>
      )}
    </section>
  );
}

function AlertRow({ alert }: { alert: Alert }) {
  return (
    <tr>
      <th scope="row">{alert.name ?? "—"}</th>
      <td>{alert.service ?? "—"}</td>
      <td>{alert.severity ?? "—"}</td>
      <td>{alert.status ?? "—"}</td>
      <td>{formatTime(alert.startsAt)}</td>
      <td>{dispositionLabel(alert.disposition)}</td>
      <td>
        {alert.investigationId ? (
          <a href={`/investigations/${encodeURIComponent(alert.investigationId)}`}>Open</a>
        ) : (
          "—"
        )}
      </td>
      <td>
        {alert.acknowledgedAt
          ? `${formatTime(alert.acknowledgedAt)}${alert.ackSource ? ` (${alert.ackSource})` : ""}`
          : "—"}
      </td>
    </tr>
  );
}
