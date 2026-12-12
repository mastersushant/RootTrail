// Investigation detail (T127; US2-2, US2-3, FR-007, FR-026, FR-037): the current RCA, hypotheses
// with confidence and verifier verdict, [E#] evidence links (`GET .../evidence/{label}`),
// limitations, the UNVERIFIED label, delivery status and the trace. Reached from the list and from
// the Mattermost post links (`/investigations/{id}`). A PURGED tombstone shows only service,
// timestamps, outcome and acknowledgement: its trace, evidence and RCA are gone.
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { ReactNode } from "react";

import { formatTime } from "../../lib/useCurrentUser";
import { GradeForm } from "../grading/GradeForm";
import { TraceTimeline } from "../trace/TraceTimeline";
import {
  ACK_SOURCE_LABELS,
  DELIVERY_LABELS,
  NOT_INVESTIGATED_LABELS,
  OUTCOME_LABELS,
  STATUS_LABELS,
  VERDICT_LABELS,
  citedLabels,
  fetchEvidence,
  fetchInvestigation,
  formatConfidence,
  isGone,
  isNotFound,
  isUnverified,
  labelOf,
  retryUnlessClientError,
} from "./api";
import type { EvidenceItem, Hypothesis, InvestigationDetail as Detail } from "./api";

type Tab = "rca" | "evidence" | "trace" | "grade";
type OpenEvidence = (label: string) => void;

const TABS: readonly { id: Tab; label: string }[] = [
  { id: "rca", label: "RCA" },
  { id: "evidence", label: "Evidence" },
  { id: "trace", label: "Trace" },
  // US3 grading (T146): the grade history is shown to everyone who may see the investigation
  // (auditors included); the form only when the API reports `gradable` (FR-040). A PURGED
  // tombstone has no tabs at all.
  { id: "grade", label: "Grade" },
];

export function InvestigationDetail({ investigationId }: { investigationId: string }) {
  const investigation = useQuery({
    queryKey: ["investigation", investigationId],
    queryFn: () => fetchInvestigation(investigationId),
    retry: retryUnlessClientError,
  });

  if (investigation.isPending) return <p role="status">Loading investigation…</p>;
  if (investigation.isError) {
    return (
      <p role="alert">
        {isNotFound(investigation.error)
          ? "Investigation not found, or it belongs to a service you cannot see."
          : "The investigation could not be loaded."}
      </p>
    );
  }
  const detail = investigation.data;
  return detail.status === "PURGED" ? (
    <PurgedTombstone detail={detail} />
  ) : (
    <InvestigationView detail={detail} />
  );
}

function acknowledgement(detail: Detail): string {
  if (!detail.acknowledgedAt) return "Not acknowledged";
  const source = detail.ackSource ? ` (${labelOf(ACK_SOURCE_LABELS, detail.ackSource)})` : "";
  return `${formatTime(detail.acknowledgedAt)}${source}`;
}

function PurgedTombstone({ detail }: { detail: Detail }) {
  return (
    <section aria-labelledby="investigation-heading">
      <h2 id="investigation-heading">Investigation {detail.id}</h2>
      <p role="note">
        {detail.purgedAt
          ? `This investigation was purged on ${formatTime(detail.purgedAt)} after the 1-year retention.`
          : "This investigation was purged after the 1-year retention."}{" "}
        Its trace, evidence, grades and RCA no longer exist.
      </p>
      <dl>
        <dt>Status</dt>
        <dd>{STATUS_LABELS.PURGED}</dd>
        <dt>Service</dt>
        <dd>{detail.service}</dd>
        <dt>Started</dt>
        <dd>{formatTime(detail.startedAt)}</dd>
        <dt>Completed</dt>
        <dd>{formatTime(detail.completedAt)}</dd>
        <dt>Purged</dt>
        <dd>{formatTime(detail.purgedAt)}</dd>
        <dt>Outcome</dt>
        <dd>{labelOf(OUTCOME_LABELS, detail.outcome)}</dd>
        <dt>Acknowledged</dt>
        <dd>{acknowledgement(detail)}</dd>
      </dl>
    </section>
  );
}

function statusText(detail: Detail): string {
  if (detail.status === "NOT_INVESTIGATED" && detail.notInvestigatedReason) {
    return (
      NOT_INVESTIGATED_LABELS[detail.notInvestigatedReason] ??
      `Not investigated (${detail.notInvestigatedReason})`
    );
  }
  return STATUS_LABELS[detail.status];
}

function InvestigationView({ detail }: { detail: Detail }) {
  const [tab, setTab] = useState<Tab>("rca");
  const [evidenceLabel, setEvidenceLabel] = useState<string | undefined>(undefined);
  const openEvidence: OpenEvidence = (label) => {
    setEvidenceLabel(label);
    setTab("evidence");
  };

  return (
    <section aria-labelledby="investigation-heading">
      <h2 id="investigation-heading">
        {detail.primaryAlert ?? "Investigation"} on {detail.service}
      </h2>
      {isUnverified(detail.verificationStatus) && (
        <p>
          <strong>UNVERIFIED - partial</strong>: the verifier did not finish, so confidence is
          capped.
        </p>
      )}
      <dl>
        <dt>Service</dt>
        <dd>{detail.service}</dd>
        <dt>Status</dt>
        <dd>{statusText(detail)}</dd>
        <dt>Outcome</dt>
        <dd>{labelOf(OUTCOME_LABELS, detail.outcome)}</dd>
        <dt>Started</dt>
        <dd>{formatTime(detail.startedAt)}</dd>
        <dt>Completed</dt>
        <dd>{formatTime(detail.completedAt)}</dd>
        <dt>Acknowledged</dt>
        <dd>{acknowledgement(detail)}</dd>
        {detail.postingMode && (
          <>
            <dt>Posting mode</dt>
            <dd>{detail.postingMode}</dd>
          </>
        )}
      </dl>
      <DeliverySection detail={detail} />

      <div role="tablist" aria-label="Investigation sections">
        {TABS.map((item) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            id={`tab-${item.id}`}
            aria-selected={tab === item.id}
            aria-controls={`panel-${item.id}`}
            onClick={() => {
              setTab(item.id);
            }}
          >
            {item.label}
          </button>
        ))}
      </div>
      <div role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`}>
        {tab === "rca" && <RcaPanel detail={detail} openEvidence={openEvidence} />}
        {tab === "evidence" && (
          <EvidenceTab
            investigationId={detail.id}
            labels={citedLabels(detail)}
            selected={evidenceLabel}
            openEvidence={openEvidence}
          />
        )}
        {tab === "trace" && <TraceTimeline investigationId={detail.id} />}
        {tab === "grade" && (
          <GradeForm investigationId={detail.id} gradable={detail.gradable === true} />
        )}
      </div>
    </section>
  );
}

function DeliverySection({ detail }: { detail: Detail }) {
  const deliveries = detail.deliveries ?? [];
  return (
    <section aria-label="Delivery">
      <h3>Delivery</h3>
      <p>Status: {labelOf(DELIVERY_LABELS, detail.deliveryStatus)}</p>
      {deliveries.length > 0 && (
        <table>
          <thead>
            <tr>
              <th scope="col">Attempt</th>
              <th scope="col">Status</th>
              <th scope="col">Channel</th>
              <th scope="col">At</th>
              <th scope="col">Error</th>
            </tr>
          </thead>
          <tbody>
            {deliveries.map((delivery, index) => (
              <tr key={`${String(delivery.attempt ?? index)}-${delivery.at ?? ""}`}>
                <td>{delivery.attempt ?? "—"}</td>
                <td>{labelOf(DELIVERY_LABELS, delivery.status)}</td>
                <td>{delivery.channel ?? "—"}</td>
                <td>{formatTime(delivery.at)}</td>
                <td>{delivery.error ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

function EvidenceLink({ label, openEvidence }: { label: string; openEvidence: OpenEvidence }) {
  return (
    <button
      type="button"
      onClick={() => {
        openEvidence(label);
      }}
    >
      [{label}]
    </button>
  );
}

/** Text with its `[E#]` citations turned into evidence links. */
function withEvidenceLinks(text: string, openEvidence: OpenEvidence): ReactNode[] {
  return text.split(/(\[E\d+\])/).map((part, index) => {
    const match = /^\[(E\d+)\]$/.exec(part);
    return match?.[1] ? (
      <EvidenceLink key={index} label={match[1]} openEvidence={openEvidence} />
    ) : (
      part
    );
  });
}

function RcaPanel({ detail, openEvidence }: { detail: Detail; openEvidence: OpenEvidence }) {
  const rca = detail.rca;
  const limitations = detail.limitations ?? [];
  return (
    <>
      {rca ? (
        <section aria-label="Root cause analysis">
          <h3>Root cause analysis{rca.version ? ` (version ${String(rca.version)})` : ""}</h3>
          {rca.summary && <p>{withEvidenceLinks(rca.summary, openEvidence)}</p>}
          <ol aria-label="Hypotheses">
            {(rca.hypotheses ?? []).map((hypothesis) => (
              <HypothesisItem
                key={hypothesis.rank}
                hypothesis={hypothesis}
                openEvidence={openEvidence}
              />
            ))}
          </ol>
          {rca.manualNextSteps && rca.manualNextSteps.length > 0 && (
            <>
              <h4>Manual next steps</h4>
              <ul>
                {rca.manualNextSteps.map((step) => (
                  <li key={step}>{step}</li>
                ))}
              </ul>
            </>
          )}
          {rca.similarIncidents && rca.similarIncidents.length > 0 && (
            <>
              <h4>Similar past incidents</h4>
              <ul>
                {rca.similarIncidents.map((incident, index) => (
                  <li key={incident.memoryEntryId ?? index}>
                    {incident.title ?? "Untitled"}
                    {incident.provenance === "IMPORTED" ? " (imported)" : ""}
                    {incident.rootCause ? `: ${incident.rootCause}` : ""}
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>
      ) : (
        <p>No RCA yet.</p>
      )}
      {limitations.length > 0 && (
        <section aria-label="Limitations">
          <h3>Limitations</h3>
          <ul>
            {limitations.map((limitation, index) => (
              <li key={index}>
                {[limitation.source, limitation.problem, limitation.impact]
                  .filter((part) => part)
                  .join(": ")}
              </li>
            ))}
          </ul>
        </section>
      )}
    </>
  );
}

function HypothesisItem({
  hypothesis,
  openEvidence,
}: {
  hypothesis: Hypothesis;
  openEvidence: OpenEvidence;
}) {
  return (
    <li>
      <p>
        <strong>{hypothesis.claim}</strong>
      </p>
      <p>
        Confidence {formatConfidence(hypothesis.confidence, hypothesis.confidenceBand)} · Verifier:{" "}
        {labelOf(VERDICT_LABELS, hypothesis.verifierVerdict ?? "NOT_VERIFIED")}
        {hypothesis.verifierNotes ? ` (${hypothesis.verifierNotes})` : ""}
      </p>
      {hypothesis.mechanism && <p>{hypothesis.mechanism}</p>}
      <p>
        Evidence:{" "}
        {hypothesis.citations.map((citation, index) =>
          citation.evidenceLabel ? (
            <span key={`${citation.evidenceLabel}-${String(index)}`}>
              <EvidenceLink label={citation.evidenceLabel} openEvidence={openEvidence} />
              {citation.role === "CONTRADICTS" ? " contradicts " : " "}
            </span>
          ) : null,
        )}
      </p>
      {hypothesis.nextSteps && hypothesis.nextSteps.length > 0 && (
        <ul aria-label="Next steps">
          {hypothesis.nextSteps.map((step) => (
            <li key={step}>{step}</li>
          ))}
        </ul>
      )}
    </li>
  );
}

function EvidenceTab({
  investigationId,
  labels,
  selected,
  openEvidence,
}: {
  investigationId: string;
  labels: string[];
  selected: string | undefined;
  openEvidence: OpenEvidence;
}) {
  return (
    <>
      {labels.length === 0 ? (
        <p>The RCA cites no evidence.</p>
      ) : (
        <p>
          Cited evidence:{" "}
          {labels.map((label) => (
            <EvidenceLink key={label} label={label} openEvidence={openEvidence} />
          ))}
        </p>
      )}
      {selected && <EvidencePanel investigationId={investigationId} label={selected} />}
    </>
  );
}

function isHttpUrl(value: string | undefined): value is string {
  return value !== undefined && /^https?:\/\//i.test(value);
}

function asText(value: unknown): string {
  if (value === undefined || value === null) return "—";
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

function EvidencePanel({ investigationId, label }: { investigationId: string; label: string }) {
  const evidence = useQuery({
    queryKey: ["evidence", investigationId, label],
    queryFn: () => fetchEvidence(investigationId, label),
    retry: retryUnlessClientError,
  });
  return (
    <section aria-label={`Evidence ${label}`}>
      <h3>Evidence {label}</h3>
      {evidence.isPending ? (
        <p role="status">Loading evidence…</p>
      ) : evidence.isError ? (
        <p role="alert">
          {isNotFound(evidence.error)
            ? `Evidence ${label} was not found.`
            : isGone(evidence.error)
              ? `Evidence ${label} was purged after the 1-year retention.`
              : `Evidence ${label} could not be loaded.`}
        </p>
      ) : (
        <EvidenceBody item={evidence.data} />
      )}
    </section>
  );
}

function EvidenceBody({ item }: { item: EvidenceItem }) {
  return (
    <>
      {item.injectionSuspected && (
        <p role="note">
          <strong>Possible prompt injection</strong> was detected in this result; it was treated as
          data only.
        </p>
      )}
      <dl>
        <dt>Source</dt>
        <dd>
          {item.sourceKind ?? "—"}
          {item.dataSource ? ` (${item.dataSource})` : ""}
        </dd>
        <dt>Status</dt>
        <dd>{item.status ?? "—"}</dd>
        <dt>Time range</dt>
        <dd>
          {formatTime(item.timeFrom)} – {formatTime(item.timeTo)}
        </dd>
        <dt>Summary</dt>
        <dd>{item.summary ?? "—"}</dd>
      </dl>
      <h4>Exact query</h4>
      <pre>{asText(item.query)}</pre>
      {isHttpUrl(item.sourceLink) && (
        <p>
          <a href={item.sourceLink} target="_blank" rel="noopener noreferrer">
            Open in source
          </a>
        </p>
      )}
      <h4>Result (redacted{item.truncated ? ", truncated" : ""})</h4>
      <pre>{asText(item.body)}</pre>
    </>
  );
}
