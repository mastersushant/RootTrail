// T146, T146a (US3-1, US3-4, FR-028, FR-030, FR-040, FR-043): the Grade tab on the investigation
// detail page records a verdict, the actual cause, category, usefulness and an optional postmortem
// (link and/or text), and shows the grade history (latest first) with attached postmortems. The
// history is shown to everyone who may see the investigation (auditors included); the form only
// when the API reports `gradable`; a PURGED tombstone has no Grade tab.
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";
import {
  MAX_ACTUAL_CAUSE,
  MAX_POSTMORTEM_TEXT,
  gradesPath,
  latestFirst,
  toGradeRequest,
  validateGrade,
} from "../../src/features/grading/api";
import type { Grade, GradeDraft } from "../../src/features/grading/api";

vi.mock("../../src/features/trace/TraceTimeline", () => ({
  TraceTimeline: () => <div data-testid="trace-timeline" />,
}));

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

type Handler = (url: string, init: RequestInit | undefined) => Response | undefined;

function stubApi(roles: string[], handler: Handler, services: string[] = ["payments"]) {
  const fetchMock = vi.fn((input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url === "/api/v1/me") {
      return Promise.resolve(json(200, { subject: "u1", displayName: "User", roles, services }));
    }
    return Promise.resolve(handler(url, init) ?? new Response(null, { status: 404 }));
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function renderAt(path: string) {
  render(<App history={createMemoryHistory({ initialEntries: [path] })} />);
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const ID = "11111111-1111-4111-8111-111111111111";

const DETAIL = {
  id: ID,
  service: "payments",
  primaryAlert: "HighErrorRate",
  status: "COMPLETED",
  outcome: "RCA",
  grade: "UNGRADED",
  startedAt: "2026-12-10T08:00:00Z",
  completedAt: "2026-12-10T08:03:00Z",
  deliveryStatus: "DELIVERED",
  rca: { version: 1, summary: "Bad deploy", hypotheses: [] },
  gradable: true,
};

const OLD_GRADE: Grade = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  verdict: "WRONG",
  actualRootCause: "Database failover",
  actualCategory: "INFRASTRUCTURE",
  usefulness: "NOT_USEFUL",
  grader: "alice",
  channel: "MATTERMOST",
  createdAt: "2026-12-10T09:00:00Z",
  supersedes: null,
  postmortemUrl: null,
  postmortemText: null,
};

const NEW_GRADE: Grade = {
  id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  verdict: "PARTIALLY_CORRECT",
  actualRootCause: "Bad deploy plus a slow database",
  actualCategory: "DEPLOY",
  usefulness: "USEFUL",
  grader: "bob",
  channel: "WEB",
  createdAt: "2026-12-11T10:00:00Z",
  supersedes: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  postmortemUrl: "https://wiki.example/pm/42",
  postmortemText: "Timeline: [REDACTED:EMAIL] rolled back at 08:10",
};

const USEFULNESS_ONLY: Grade = {
  id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
  verdict: null,
  actualRootCause: null,
  actualCategory: null,
  usefulness: "USEFUL",
  grader: "carol",
  channel: "MATTERMOST",
  createdAt: "2026-12-10T12:00:00Z",
  supersedes: null,
  postmortemUrl: null,
  postmortemText: null,
};

const EMPTY_DRAFT: GradeDraft = {
  verdict: "",
  actualRootCause: "",
  actualCategory: "",
  usefulness: "",
  postmortemUrl: "",
  postmortemText: "",
};

async function openGradeTab() {
  const tabs = await screen.findByRole("tablist");
  fireEvent.click(within(tabs).getByRole("tab", { name: "Grade" }));
  return screen.findByRole("form", { name: "Grade this investigation" });
}

describe("grading helpers", () => {
  it("builds the grades path", () => {
    expect(gradesPath(ID)).toBe(`/api/v1/investigations/${ID}/grades`);
  });

  it("requires a verdict, and an actual cause unless the verdict is CORRECT", () => {
    expect(validateGrade(EMPTY_DRAFT).verdict).toBeDefined();
    expect(validateGrade({ ...EMPTY_DRAFT, verdict: "WRONG" }).actualRootCause).toBeDefined();
    expect(
      validateGrade({ ...EMPTY_DRAFT, verdict: "WRONG", actualRootCause: "  " }),
    ).toHaveProperty("actualRootCause");
    expect(validateGrade({ ...EMPTY_DRAFT, verdict: "CORRECT" })).toEqual({});
    expect(
      validateGrade({
        ...EMPTY_DRAFT,
        verdict: "WRONG",
        actualRootCause: "x".repeat(MAX_ACTUAL_CAUSE + 1),
      }).actualRootCause,
    ).toBeDefined();
  });

  it("accepts only http(s) postmortem links and at most 20,000 characters of text", () => {
    const base: GradeDraft = { ...EMPTY_DRAFT, verdict: "CORRECT" };
    expect(validateGrade({ ...base, postmortemUrl: "ftp://wiki/pm" }).postmortemUrl).toBeDefined();
    expect(
      validateGrade({ ...base, postmortemUrl: "javascript:alert(1)" }).postmortemUrl,
    ).toBeDefined();
    expect(validateGrade({ ...base, postmortemUrl: "https://wiki/pm" })).toEqual({});
    expect(validateGrade({ ...base, postmortemUrl: "http://wiki/pm" })).toEqual({});
    expect(MAX_POSTMORTEM_TEXT).toBe(20_000);
    expect(validateGrade({ ...base, postmortemText: "x".repeat(20_000) })).toEqual({});
    expect(
      validateGrade({ ...base, postmortemText: "x".repeat(20_001) }).postmortemText,
    ).toBeDefined();
  });

  it("omits empty optional fields from the request", () => {
    expect(toGradeRequest({ ...EMPTY_DRAFT, verdict: "CORRECT" })).toEqual({ verdict: "CORRECT" });
    expect(
      toGradeRequest({
        verdict: "WRONG",
        actualRootCause: " DB failover ",
        actualCategory: "INFRASTRUCTURE",
        usefulness: "NOT_USEFUL",
        postmortemUrl: " https://wiki/pm ",
        postmortemText: "text",
      }),
    ).toEqual({
      verdict: "WRONG",
      actualRootCause: "DB failover",
      actualCategory: "INFRASTRUCTURE",
      usefulness: "NOT_USEFUL",
      postmortemUrl: "https://wiki/pm",
      postmortemText: "text",
    });
  });

  it("orders the history latest first", () => {
    expect(latestFirst([OLD_GRADE, NEW_GRADE, USEFULNESS_ONLY]).map((g) => g.id)).toEqual([
      NEW_GRADE.id,
      USEFULNESS_ONLY.id,
      OLD_GRADE.id,
    ]);
  });
});

describe("Grade tab on the investigation detail", () => {
  it("is shown to a viewer of the service and lists the history latest first", async () => {
    stubApi(["VIEWER"], (url) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, DETAIL);
      if (url === gradesPath(ID)) return json(200, [OLD_GRADE, USEFULNESS_ONLY, NEW_GRADE]);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    await openGradeTab();
    const history = await screen.findByRole("list", { name: "Grade history" });
    const rows = within(history).getAllByRole("listitem");
    expect(rows).toHaveLength(3);
    expect(rows[0]).toHaveTextContent("Partially correct");
    expect(rows[0]).toHaveTextContent("bob");
    expect(rows[0]).toHaveTextContent("Bad deploy plus a slow database");
    expect(rows[0]).toHaveTextContent("Useful");
    expect(
      within(rows[0] as HTMLElement).getByRole("link", { name: "https://wiki.example/pm/42" }),
    ).toHaveAttribute("href", "https://wiki.example/pm/42");
    expect(rows[0]).toHaveTextContent("Timeline: [REDACTED:EMAIL] rolled back at 08:10");
    expect(rows[1]).toHaveTextContent("Usefulness rating only");
    expect(rows[2]).toHaveTextContent("Wrong");
    expect(rows[2]).toHaveTextContent("Database failover");
  });

  it("says when the investigation has no grade yet", async () => {
    stubApi(["OPERATOR"], (url) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, DETAIL);
      if (url === gradesPath(ID)) return json(200, []);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    await openGradeTab();
    expect(await screen.findByText("Not graded yet.")).toBeInTheDocument();
  });

  it("shows an auditor the history but no form when the investigation is not gradable", async () => {
    const fetchMock = stubApi(["AUDITOR"], (url) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, { ...DETAIL, gradable: false });
      if (url === gradesPath(ID)) return json(200, [NEW_GRADE]);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    const tabs = await screen.findByRole("tablist");
    fireEvent.click(within(tabs).getByRole("tab", { name: "Grade" }));
    const history = await screen.findByRole("list", { name: "Grade history" });
    expect(within(history).getAllByRole("listitem")).toHaveLength(1);
    expect(screen.getByText(/You cannot grade this investigation/)).toBeInTheDocument();
    expect(
      screen.queryByRole("form", { name: "Grade this investigation" }),
    ).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(gradesPath(ID), expect.anything());
  });

  it("follows the API's gradable flag, not the caller's roles or visible services", async () => {
    // A viewer whose /me lists no services still grades when the API says gradable.
    stubApi(
      ["VIEWER"],
      (url) => {
        if (url === `/api/v1/investigations/${ID}`) return json(200, DETAIL);
        if (url === gradesPath(ID)) return json(200, []);
        return undefined;
      },
      [],
    );
    renderAt(`/investigations/${ID}`);
    expect(await openGradeTab()).toBeInTheDocument();
    cleanup();
    vi.unstubAllGlobals();

    // An operator of the service gets no form while the API says not gradable (e.g. running).
    stubApi(["OPERATOR"], (url) => {
      if (url === `/api/v1/investigations/${ID}`) {
        return json(200, { ...DETAIL, status: "RUNNING", gradable: false });
      }
      if (url === gradesPath(ID)) return json(200, []);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    const tabs = await screen.findByRole("tablist");
    fireEvent.click(within(tabs).getByRole("tab", { name: "Grade" }));
    expect(await screen.findByText("Not graded yet.")).toBeInTheDocument();
    expect(
      screen.queryByRole("form", { name: "Grade this investigation" }),
    ).not.toBeInTheDocument();
  });

  it("shows no grade form when the detail carries no gradable flag", async () => {
    const withoutFlag: Partial<typeof DETAIL> = { ...DETAIL };
    delete withoutFlag.gradable;
    stubApi(["VIEWER"], (url) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, withoutFlag);
      if (url === gradesPath(ID)) return json(200, []);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    const tabs = await screen.findByRole("tablist");
    fireEvent.click(within(tabs).getByRole("tab", { name: "Grade" }));
    expect(await screen.findByText("Not graded yet.")).toBeInTheDocument();
    expect(
      screen.queryByRole("form", { name: "Grade this investigation" }),
    ).not.toBeInTheDocument();
  });

  it("shows no grade form on a PURGED tombstone", async () => {
    const fetchMock = stubApi(["VIEWER"], (url) =>
      url === `/api/v1/investigations/${ID}`
        ? json(200, { ...DETAIL, status: "PURGED", rca: null, purgedAt: "2027-12-10T00:00:00Z" })
        : undefined,
    );
    renderAt(`/investigations/${ID}`);
    expect(await screen.findByText(/was purged/)).toBeInTheDocument();
    expect(
      screen.queryByRole("form", { name: "Grade this investigation" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Grade" })).not.toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalledWith(gradesPath(ID), expect.anything());
  });

  it("requires the actual cause unless the verdict is Correct", async () => {
    stubApi(["VIEWER"], (url) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, DETAIL);
      if (url === gradesPath(ID)) return json(200, []);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    const form = await openGradeTab();
    const submit = within(form).getByRole("button", { name: "Save grade" });
    expect(submit).toBeDisabled();

    fireEvent.change(within(form).getByLabelText("Verdict"), { target: { value: "WRONG" } });
    expect(submit).toBeDisabled();
    expect(within(form).getByText(/Actual root cause is required/)).toBeInTheDocument();

    fireEvent.change(within(form).getByLabelText(/Actual root cause/), {
      target: { value: "Database failover" },
    });
    expect(submit).toBeEnabled();

    fireEvent.change(within(form).getByLabelText(/Actual root cause/), { target: { value: "" } });
    fireEvent.change(within(form).getByLabelText("Verdict"), { target: { value: "CORRECT" } });
    expect(submit).toBeEnabled();
  });

  it("counts postmortem characters, enforces the 20,000 limit and refuses non-http links", async () => {
    stubApi(["VIEWER"], (url) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, DETAIL);
      if (url === gradesPath(ID)) return json(200, []);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    const form = await openGradeTab();
    fireEvent.change(within(form).getByLabelText("Verdict"), { target: { value: "CORRECT" } });
    const submit = within(form).getByRole("button", { name: "Save grade" });

    expect(within(form).getByText(/stored with the grade and never fetched/)).toBeInTheDocument();
    expect(within(form).getByText("0 / 20,000 characters")).toBeInTheDocument();

    const text = within(form).getByLabelText("Postmortem text (optional)");
    fireEvent.change(text, { target: { value: "hello" } });
    expect(within(form).getByText("5 / 20,000 characters")).toBeInTheDocument();
    fireEvent.change(text, { target: { value: "x".repeat(20_001) } });
    expect(within(form).getByText("20,001 / 20,000 characters")).toBeInTheDocument();
    expect(within(form).getByText(/at most 20,000 characters/)).toBeInTheDocument();
    expect(submit).toBeDisabled();
    fireEvent.change(text, { target: { value: "" } });
    expect(submit).toBeEnabled();

    const link = within(form).getByLabelText("Postmortem link (optional)");
    fireEvent.change(link, { target: { value: "ftp://wiki/pm" } });
    expect(within(form).getByText(/must start with http:\/\/ or https:\/\//)).toBeInTheDocument();
    expect(submit).toBeDisabled();
    fireEvent.change(link, { target: { value: "https://wiki/pm" } });
    expect(submit).toBeEnabled();
  });

  it("posts the grade with the postmortem and refreshes the history", async () => {
    let grades: unknown[] = [];
    const fetchMock = stubApi(["VIEWER"], (url, init) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, DETAIL);
      if (url === gradesPath(ID) && init?.method === "POST") {
        grades = [{ ...NEW_GRADE, verdict: "WRONG", actualRootCause: "Database failover" }];
        return json(201, grades[0]);
      }
      if (url === gradesPath(ID)) return json(200, grades);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    const form = await openGradeTab();
    fireEvent.change(within(form).getByLabelText("Verdict"), { target: { value: "WRONG" } });
    fireEvent.change(within(form).getByLabelText(/Actual root cause/), {
      target: { value: "Database failover" },
    });
    fireEvent.change(within(form).getByLabelText("Category"), {
      target: { value: "INFRASTRUCTURE" },
    });
    fireEvent.change(within(form).getByLabelText("Usefulness"), { target: { value: "USEFUL" } });
    fireEvent.change(within(form).getByLabelText("Postmortem link (optional)"), {
      target: { value: "https://wiki.example/pm/42" },
    });
    fireEvent.change(within(form).getByLabelText("Postmortem text (optional)"), {
      target: { value: "Timeline" },
    });
    fireEvent.click(within(form).getByRole("button", { name: "Save grade" }));

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        gradesPath(ID),
        expect.objectContaining({ method: "POST" }),
      );
    });
    const call = fetchMock.mock.calls.find(
      ([url, init]) => url === gradesPath(ID) && init?.method === "POST",
    );
    expect(JSON.parse(call?.[1]?.body as string)).toEqual({
      verdict: "WRONG",
      actualRootCause: "Database failover",
      actualCategory: "INFRASTRUCTURE",
      usefulness: "USEFUL",
      postmortemUrl: "https://wiki.example/pm/42",
      postmortemText: "Timeline",
    });
    const history = await screen.findByRole("list", { name: "Grade history" });
    expect(within(history).getByText(/Database failover/)).toBeInTheDocument();
    expect(await screen.findByRole("status")).toHaveTextContent("Grade saved.");
    expect(within(form).getByLabelText(/Actual root cause/)).toHaveValue("");
  });

  it("shows why the API refused the grade", async () => {
    stubApi(["VIEWER"], (url, init) => {
      if (url === `/api/v1/investigations/${ID}`) return json(200, DETAIL);
      if (url === gradesPath(ID) && init?.method === "POST") {
        return json(403, { title: "Forbidden", status: 403 });
      }
      if (url === gradesPath(ID)) return json(200, []);
      return undefined;
    });
    renderAt(`/investigations/${ID}`);
    const form = await openGradeTab();
    fireEvent.change(within(form).getByLabelText("Verdict"), { target: { value: "CORRECT" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save grade" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent(
      "Not allowed: you are not in one of this service's owning groups.",
    );
  });
});
