// Investigation list (T126; US2-1, FR-024): service, alert, start, status, outcome, top hypothesis,
// confidence and grade, filtered by service, status, outcome, grade and time range, newest first
// with keyset "load more". NOT_INVESTIGATED rows show why; PURGED tombstones stay listed.
import { useInfiniteQuery } from "@tanstack/react-query";
import { useId, useState } from "react";
import type { SubmitEvent } from "react";

import { formatTime, useCurrentUser } from "../../lib/useCurrentUser";
import {
  GRADES,
  GRADE_LABELS,
  NOT_INVESTIGATED_LABELS,
  OUTCOMES,
  OUTCOME_LABELS,
  STATUSES,
  STATUS_LABELS,
  fetchInvestigations,
  formatConfidence,
  investigationHref,
  isOneOf,
  isUnverified,
  labelOf,
  retryUnlessClientError,
} from "./api";
import type { InvestigationFilter, InvestigationSummary } from "./api";

export function InvestigationList() {
  const [filter, setFilter] = useState<InvestigationFilter>({});
  const investigations = useInfiniteQuery({
    queryKey: ["investigations", filter],
    queryFn: ({ pageParam }) => fetchInvestigations(filter, pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.nextCursor ?? undefined,
    retry: retryUnlessClientError,
  });
  const items: InvestigationSummary[] =
    investigations.data?.pages.flatMap((page) => page.items) ?? [];

  return (
    <section aria-labelledby="investigations-heading">
      <h2 id="investigations-heading">Investigations</h2>
      <InvestigationFilterForm onApply={setFilter} />
      {investigations.isPending ? (
        <p role="status">Loading investigations…</p>
      ) : investigations.isError ? (
        <p role="alert">Investigations could not be loaded.</p>
      ) : items.length === 0 ? (
        <p>No investigations match.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th scope="col">Service</th>
              <th scope="col">Alert</th>
              <th scope="col">Started</th>
              <th scope="col">Status</th>
              <th scope="col">Outcome</th>
              <th scope="col">Top hypothesis</th>
              <th scope="col">Confidence</th>
              <th scope="col">Grade</th>
            </tr>
          </thead>
          <tbody>
            {items.map((item) => (
              <InvestigationRow key={item.id} item={item} />
            ))}
          </tbody>
        </table>
      )}
      {investigations.hasNextPage && (
        <button
          type="button"
          disabled={investigations.isFetchingNextPage}
          onClick={() => void investigations.fetchNextPage()}
        >
          Load more
        </button>
      )}
    </section>
  );
}

function statusText(item: InvestigationSummary): string {
  if (item.status === "NOT_INVESTIGATED") {
    const reason = item.notInvestigatedReason;
    return reason
      ? (NOT_INVESTIGATED_LABELS[reason] ?? `Not investigated (${reason})`)
      : STATUS_LABELS.NOT_INVESTIGATED;
  }
  return STATUS_LABELS[item.status];
}

function InvestigationRow({ item }: { item: InvestigationSummary }) {
  const alertName = item.primaryAlert ?? item.id;
  return (
    <tr>
      <td>{item.service}</td>
      <th scope="row">
        <a href={investigationHref(item.id)}>{alertName}</a>
        {item.alertCount !== undefined && item.alertCount > 1 && (
          <span> (+{String(item.alertCount - 1)})</span>
        )}
      </th>
      <td>{formatTime(item.startedAt)}</td>
      <td>
        {statusText(item)}
        {item.status === "PURGED" && item.purgedAt && (
          <span> (purged {formatTime(item.purgedAt)})</span>
        )}
      </td>
      <td>
        {labelOf(OUTCOME_LABELS, item.outcome)}
        {isUnverified(item.verificationStatus) && <strong> UNVERIFIED - partial</strong>}
      </td>
      <td>{item.topHypothesis ?? "—"}</td>
      <td>{formatConfidence(item.confidence, item.confidenceBand)}</td>
      <td>{labelOf(GRADE_LABELS, item.grade)}</td>
    </tr>
  );
}

function toIso(local: string): string | undefined {
  if (local === "") return undefined;
  const date = new Date(local);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

function InvestigationFilterForm({ onApply }: { onApply: (filter: InvestigationFilter) => void }) {
  const user = useCurrentUser();
  const ids = {
    service: useId(),
    status: useId(),
    outcome: useId(),
    grade: useId(),
    from: useId(),
    to: useId(),
  };
  const [service, setService] = useState("");
  const [status, setStatus] = useState("");
  const [outcome, setOutcome] = useState("");
  const [grade, setGrade] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    const filter: InvestigationFilter = {};
    if (service.trim()) filter.service = service.trim();
    if (isOneOf(STATUSES, status)) filter.status = status;
    if (isOneOf(OUTCOMES, outcome)) filter.outcome = outcome;
    if (isOneOf(GRADES, grade)) filter.grade = grade;
    const fromIso = toIso(from);
    const toIsoValue = toIso(to);
    if (fromIso) filter.from = fromIso;
    if (toIsoValue) filter.to = toIsoValue;
    onApply(filter);
  }

  const services = user?.services ?? [];
  return (
    <form onSubmit={submit} aria-label="Filter investigations">
      <label htmlFor={ids.service}>Service</label>
      {services.length > 0 ? (
        <select
          id={ids.service}
          value={service}
          onChange={(event) => {
            setService(event.target.value);
          }}
        >
          <option value="">Any</option>
          {services.map((key) => (
            <option key={key} value={key}>
              {key}
            </option>
          ))}
        </select>
      ) : (
        <input
          id={ids.service}
          value={service}
          onChange={(event) => {
            setService(event.target.value);
          }}
        />
      )}
      <label htmlFor={ids.status}>Status</label>
      <select
        id={ids.status}
        value={status}
        onChange={(event) => {
          setStatus(event.target.value);
        }}
      >
        <option value="">Any</option>
        {STATUSES.map((value) => (
          <option key={value} value={value}>
            {STATUS_LABELS[value]}
          </option>
        ))}
      </select>
      <label htmlFor={ids.outcome}>Outcome</label>
      <select
        id={ids.outcome}
        value={outcome}
        onChange={(event) => {
          setOutcome(event.target.value);
        }}
      >
        <option value="">Any</option>
        {OUTCOMES.map((value) => (
          <option key={value} value={value}>
            {OUTCOME_LABELS[value]}
          </option>
        ))}
      </select>
      <label htmlFor={ids.grade}>Grade</label>
      <select
        id={ids.grade}
        value={grade}
        onChange={(event) => {
          setGrade(event.target.value);
        }}
      >
        <option value="">Any</option>
        {GRADES.map((value) => (
          <option key={value} value={value}>
            {GRADE_LABELS[value]}
          </option>
        ))}
      </select>
      <label htmlFor={ids.from}>From</label>
      <input
        id={ids.from}
        type="datetime-local"
        value={from}
        onChange={(event) => {
          setFrom(event.target.value);
        }}
      />
      <label htmlFor={ids.to}>To</label>
      <input
        id={ids.to}
        type="datetime-local"
        value={to}
        onChange={(event) => {
          setTo(event.target.value);
        }}
      />
      <button type="submit">Apply</button>
    </form>
  );
}
