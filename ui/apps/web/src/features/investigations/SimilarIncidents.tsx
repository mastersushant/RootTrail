// Similar past incidents of an RCA (T176, T170a; US6-1, US6-6, FR-008, FR-043, research R2): the
// top three leads with why they match (the matching features) and how the current evidence judges
// them. A CONTRADICTED lead stands out so nobody mistakes it for support. Imported incidents are
// labelled "imported" and link to their source system. The postmortem link is shown (RootTrail
// never fetches it), and a note says when a redacted postmortem text informed the lead. Leads are
// leads, never evidence: only cited [E#] evidence supports a hypothesis.

import { formatTime } from "../../lib/useCurrentUser";
import { safeHref, topSimilar } from "./similar";
import type { SimilarIncident } from "./similar";

export type { SimilarIncident };
type Disposition = NonNullable<SimilarIncident["disposition"]>;

const DISPOSITION_LABELS: Readonly<Record<Disposition, string>> = {
  SUPPORTED_BY_EVIDENCE: "Supported by current evidence",
  CONTRADICTED: "CONTRADICTED by current evidence",
  NOT_ASSESSED: "Not assessed against current evidence",
};

function formatSimilarity(value: number | undefined): string | undefined {
  if (value === undefined) return undefined;
  return `${(Math.round(value * 1000) / 10).toString()}%`;
}

export function SimilarIncidents({
  incidents,
}: {
  incidents: readonly SimilarIncident[] | null | undefined;
}) {
  const shown = topSimilar(incidents);
  if (shown.length === 0) return null;
  return (
    <section aria-label="Similar past incidents">
      <h4>Similar past incidents</h4>
      <p>Leads from incident memory, not evidence for this investigation.</p>
      <ol>
        {shown.map((incident) => (
          <SimilarIncidentItem key={incident.memoryEntryId} incident={incident} />
        ))}
      </ol>
    </section>
  );
}

function SimilarIncidentItem({ incident }: { incident: SimilarIncident }) {
  const imported = incident.provenance === "IMPORTED";
  const source = safeHref(incident.link);
  const postmortem = safeHref(incident.postmortemLink);
  const similarity = formatSimilarity(incident.similarity);
  const features = incident.matchingFeatures;
  const disposition = incident.disposition;
  return (
    <li>
      <strong>{incident.title ?? "Untitled incident"}</strong>
      {imported && (
        <>
          {" "}
          <span>imported</span>
        </>
      )}
      {incident.occurredAt && <span> ({formatTime(incident.occurredAt)})</span>}
      {incident.rootCause && <p>Root cause then: {incident.rootCause}</p>}
      <p>
        {similarity !== undefined && <>Similarity {similarity}. </>}
        Matches on: {features.length > 0 ? features.join(", ") : "—"}
      </p>
      {disposition === "CONTRADICTED" ? (
        <p role="note" aria-label="Contradicted">
          <strong>{DISPOSITION_LABELS.CONTRADICTED}</strong>: the current evidence argues against
          this lead; do not rely on it.
        </p>
      ) : (
        <p>{DISPOSITION_LABELS[disposition]}</p>
      )}
      {(source !== undefined || postmortem !== undefined) && (
        <p>
          {source !== undefined && (
            <a href={source} target="_blank" rel="noopener noreferrer">
              {imported ? "Open source incident" : "Open past investigation"}
            </a>
          )}
          {source !== undefined && postmortem !== undefined && " · "}
          {postmortem !== undefined && (
            <a href={postmortem} target="_blank" rel="noopener noreferrer">
              Postmortem
            </a>
          )}
        </p>
      )}
      {incident.hasPostmortemText && <p>A redacted postmortem text informed this lead.</p>}
    </li>
  );
}
