// T176, T170a (US6-1, US6-6, FR-008, FR-043): the top-3 similar past incidents with why they match
// and their disposition (CONTRADICTED stands out), imported incidents labelled "imported" with a
// link to their source, and the postmortem link and postmortem-text note of each lead.
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { SimilarIncidents } from "../../src/features/investigations/SimilarIncidents";
import { safeHref, topSimilar } from "../../src/features/investigations/similar";
import type { SimilarIncident } from "../../src/features/investigations/similar";

afterEach(() => {
  cleanup();
});

const GRADED: SimilarIncident = {
  memoryEntryId: "aaaaaaaa-0000-4000-8000-000000000001",
  provenance: "GRADED_INVESTIGATION",
  title: "Payments 5xx after deploy",
  occurredAt: "2026-10-01T10:00:00Z",
  rootCause: "Bad config in v2.1",
  link: "https://roottrail.internal/investigations/aaaaaaaa-0000-4000-8000-000000000001",
  similarity: 0.91,
  matchingFeatures: ["alert:HighErrorRate", "service:payments"],
  disposition: "SUPPORTED_BY_EVIDENCE",
  postmortemLink: "https://wiki.example.com/pm/42",
  hasPostmortemText: true,
};

const IMPORTED: SimilarIncident = {
  memoryEntryId: "aaaaaaaa-0000-4000-8000-000000000002",
  provenance: "IMPORTED",
  title: "DB connection pool exhausted",
  occurredAt: "2025-03-02T10:00:00Z",
  rootCause: "Pool size too small",
  link: "https://jira.example.com/browse/INC-7",
  similarity: 0.8,
  matchingFeatures: ["symptom:timeouts"],
  disposition: "CONTRADICTED",
  postmortemLink: null,
  hasPostmortemText: false,
};

const THIRD: SimilarIncident = {
  ...GRADED,
  memoryEntryId: "aaaaaaaa-0000-4000-8000-000000000003",
  title: "Cache stampede",
  similarity: 0.7,
  disposition: "NOT_ASSESSED",
  postmortemLink: null,
  hasPostmortemText: false,
};

const FOURTH: SimilarIncident = {
  ...THIRD,
  memoryEntryId: "aaaaaaaa-0000-4000-8000-000000000004",
  title: "Fourth lead",
  similarity: 0.5,
};

function items() {
  const section = screen.getByRole("region", { name: "Similar past incidents" });
  return within(section).getAllByRole("listitem");
}

describe("similar incidents helpers", () => {
  it("keeps the three most similar incidents", () => {
    expect(topSimilar([FOURTH, THIRD, IMPORTED, GRADED]).map((i) => i.title)).toEqual([
      GRADED.title,
      IMPORTED.title,
      THIRD.title,
    ]);
    expect(topSimilar(undefined)).toEqual([]);
  });

  it("links only to http and https URLs", () => {
    expect(safeHref("https://wiki.example.com/pm/42")).toBe("https://wiki.example.com/pm/42");
    expect(safeHref("http://wiki.example.com/x")).toBe("http://wiki.example.com/x");
    expect(safeHref("javascript:alert(1)")).toBeUndefined();
    expect(safeHref("not a url")).toBeUndefined();
    expect(safeHref(null)).toBeUndefined();
  });
});

describe("similar incidents", () => {
  it("renders nothing without similar incidents", () => {
    render(<SimilarIncidents incidents={[]} />);
    expect(screen.queryByRole("region", { name: "Similar past incidents" })).toBeNull();
  });

  it("shows only the top three", () => {
    render(<SimilarIncidents incidents={[FOURTH, THIRD, IMPORTED, GRADED]} />);
    expect(items()).toHaveLength(3);
    expect(screen.queryByText("Fourth lead")).toBeNull();
  });

  it("shows why an incident matches and its disposition", () => {
    render(<SimilarIncidents incidents={[GRADED]} />);
    const [item] = items();
    expect(item).toHaveTextContent("Payments 5xx after deploy");
    expect(item).toHaveTextContent("Bad config in v2.1");
    expect(item).toHaveTextContent("alert:HighErrorRate");
    expect(item).toHaveTextContent("service:payments");
    expect(item).toHaveTextContent("91%");
    expect(item).toHaveTextContent("Supported by current evidence");
    expect(item).not.toHaveTextContent("imported");
  });

  it("makes a CONTRADICTED lead stand out", () => {
    render(<SimilarIncidents incidents={[IMPORTED]} />);
    const [item] = items();
    const warning = within(item as HTMLElement).getByRole("note", { name: "Contradicted" });
    expect(warning).toHaveTextContent("CONTRADICTED");
  });

  it("labels an imported incident and links to its source", () => {
    render(<SimilarIncidents incidents={[IMPORTED]} />);
    const [item] = items();
    expect(within(item as HTMLElement).getByText("imported")).toBeInTheDocument();
    expect(within(item as HTMLElement).getByRole("link", { name: /source/i })).toHaveAttribute(
      "href",
      "https://jira.example.com/browse/INC-7",
    );
    expect(within(item as HTMLElement).queryByRole("link", { name: /postmortem/i })).toBeNull();
  });

  it("shows the postmortem link and the postmortem-text note", () => {
    render(<SimilarIncidents incidents={[GRADED]} />);
    const [item] = items();
    const link = within(item as HTMLElement).getByRole("link", { name: /postmortem/i });
    expect(link).toHaveAttribute("href", "https://wiki.example.com/pm/42");
    expect(link).toHaveAttribute("rel", expect.stringContaining("noreferrer") as string);
    expect(item).toHaveTextContent(/redacted postmortem text informed this lead/i);
  });

  it("never renders an unsafe link", () => {
    render(
      <SimilarIncidents
        incidents={[{ ...GRADED, link: "javascript:alert(1)", postmortemLink: "javascript:x" }]}
      />,
    );
    const [item] = items();
    expect(within(item as HTMLElement).queryAllByRole("link")).toHaveLength(0);
  });
});
