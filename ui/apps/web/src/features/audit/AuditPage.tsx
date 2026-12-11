// Audit screen (T117; US7-3, SC-005): the audit record, filtered by investigation, action and
// call classification. Always read-only (audit events are append-only); AUDITOR sees every
// service, OPERATOR its own (enforced by the API).
import { useInfiniteQuery } from "@tanstack/react-query";
import { useId, useState } from "react";
import type { SubmitEvent } from "react";

import { formatTime } from "../../lib/useCurrentUser";
import { CLASSIFICATIONS, fetchAuditEvents, isClassification } from "./api";
import type { AuditEvent, AuditFilter } from "./api";

export function AuditPage() {
  const [filter, setFilter] = useState<AuditFilter>({});
  const events = useInfiniteQuery({
    queryKey: ["audit-events", filter],
    queryFn: ({ pageParam }) => fetchAuditEvents(filter, pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.nextCursor ?? undefined,
  });
  const items: AuditEvent[] = events.data?.pages.flatMap((page) => page.items ?? []) ?? [];

  return (
    <section aria-labelledby="audit-heading">
      <h2 id="audit-heading">Audit</h2>
      <p role="note">Read-only: the audit record cannot be changed.</p>
      <AuditFilterForm onApply={setFilter} />
      {events.isPending ? (
        <p role="status">Loading audit events…</p>
      ) : events.isError ? (
        <p role="alert">Audit events could not be loaded.</p>
      ) : items.length === 0 ? (
        <p>No audit events.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th scope="col">Time</th>
              <th scope="col">Actor</th>
              <th scope="col">Action</th>
              <th scope="col">Target</th>
              <th scope="col">Classification</th>
              <th scope="col">Approved</th>
              <th scope="col">Investigation</th>
            </tr>
          </thead>
          <tbody>
            {items.map((event) => (
              <AuditRow key={event.id} event={event} />
            ))}
          </tbody>
        </table>
      )}
      {events.hasNextPage && (
        <button
          type="button"
          disabled={events.isFetchingNextPage}
          onClick={() => void events.fetchNextPage()}
        >
          Load more
        </button>
      )}
    </section>
  );
}

function AuditFilterForm({ onApply }: { onApply: (filter: AuditFilter) => void }) {
  const ids = { investigation: useId(), action: useId(), classification: useId() };
  const [investigationId, setInvestigationId] = useState("");
  const [action, setAction] = useState("");
  const [classification, setClassification] = useState("");

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    const filter: AuditFilter = {};
    if (investigationId.trim()) filter.investigationId = investigationId.trim();
    if (action.trim()) filter.action = action.trim().toUpperCase();
    if (isClassification(classification)) filter.classification = classification;
    onApply(filter);
  }

  return (
    <form onSubmit={submit} aria-label="Filter audit events">
      <label htmlFor={ids.investigation}>Investigation id</label>
      <input
        id={ids.investigation}
        value={investigationId}
        onChange={(event) => {
          setInvestigationId(event.target.value);
        }}
      />
      <label htmlFor={ids.action}>Action</label>
      <input
        id={ids.action}
        value={action}
        placeholder="e.g. KILL_SWITCH_ACTIVATED"
        onChange={(event) => {
          setAction(event.target.value);
        }}
      />
      <label htmlFor={ids.classification}>Classification</label>
      <select
        id={ids.classification}
        value={classification}
        onChange={(event) => {
          setClassification(event.target.value);
        }}
      >
        <option value="">Any</option>
        {CLASSIFICATIONS.map((value) => (
          <option key={value} value={value}>
            {value}
          </option>
        ))}
      </select>
      <button type="submit">Apply</button>
    </form>
  );
}

function approvedLabel(event: AuditEvent): string {
  if (event.classification !== "WRITE") return "—";
  if (event.approved === true) return "Approved";
  if (event.approved === false) return "Unapproved";
  return "—";
}

function AuditRow({ event }: { event: AuditEvent }) {
  const target = [event.targetType, event.targetId].filter(Boolean).join(" ");
  return (
    <tr>
      <td>{formatTime(event.occurredAt)}</td>
      <td>{event.actor ?? "—"}</td>
      <th scope="row">{event.action ?? "—"}</th>
      <td>{target || "—"}</td>
      <td>{event.classification ?? "—"}</td>
      <td>{approvedLabel(event)}</td>
      <td>
        {event.investigationId ? (
          <a href={`/investigations/${encodeURIComponent(event.investigationId)}`}>
            {event.investigationId}
          </a>
        ) : (
          "—"
        )}
      </td>
    </tr>
  );
}
