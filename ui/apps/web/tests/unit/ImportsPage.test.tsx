// T176 (US6-3, FR-033): the historical import screen. An operator uploads a bundle with a dry-run
// toggle (on by default), then sees the run's status and report: imported, skipped with reasons and
// redaction counts. GET /me cannot tell platform-operator membership, so the screen is offered to
// OPERATOR and shows the API's 403 for operators outside the platform-operator group.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../../src/App";
import { ImportsPage } from "../../src/features/imports/ImportsPage";
import { importsPath, isFinished } from "../../src/features/imports/api";
import type { ImportRun } from "../../src/features/imports/api";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": status >= 400 ? "application/problem+json" : "application/json" },
  });
}

type Handler = (url: string, init: RequestInit | undefined) => Response | undefined;

function stubApi(roles: string[], handler: Handler, platformOperator = true) {
  const fetchMock = vi.fn((input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url === "/api/v1/me") {
      return Promise.resolve(
        json(200, {
          subject: "ops",
          displayName: "Ops",
          roles,
          services: ["payments"],
          platformOperator,
        }),
      );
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

const RUN_ID = "44444444-4444-4444-8444-444444444444";

const COMPLETED: ImportRun = {
  id: RUN_ID,
  dryRun: true,
  status: "COMPLETED",
  promotionBatchId: null,
  startedBy: "ops",
  startedAt: "2026-12-12T08:00:00Z",
  finishedAt: "2026-12-12T08:01:00Z",
  counts: {
    total: 5,
    imported: 3,
    updated: 0,
    skipped: 2,
    benchmarkReplayable: 1,
    benchmarkLabelOnly: 2,
    redactions: { EMAIL: 4, TOKEN_LIKE: 1 },
  },
  skipped: [
    { line: 2, sourceId: "INC-2", reason: "missing root cause" },
    { line: 5, sourceId: "INC-5", reason: "duplicate sourceId" },
  ],
};

function chooseBundle() {
  const input = screen.getByLabelText("Bundle (zip)");
  const file = new File(["zip"], "incidents.zip", { type: "application/zip" });
  fireEvent.change(input, { target: { files: [file] } });
  return file;
}

describe("imports helpers", () => {
  it("builds the import path with the dry-run flag", () => {
    expect(importsPath(true)).toBe("/api/v1/admin/imports?dryRun=true");
    expect(importsPath(false)).toBe("/api/v1/admin/imports?dryRun=false");
  });

  it("knows when a run is finished", () => {
    expect(isFinished({ status: "VALIDATING" })).toBe(false);
    expect(isFinished({ status: "IMPORTING" })).toBe(false);
    expect(isFinished({ status: "COMPLETED" })).toBe(true);
    expect(isFinished({ status: "FAILED" })).toBe(true);
  });
});

describe("imports screen", () => {
  it("is in the navigation of operators only", async () => {
    stubApi(["OPERATOR"], () => undefined);
    renderAt("/investigations");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Imports" })).toHaveAttribute(
      "href",
      "/admin/imports",
    );
    cleanup();
    stubApi(["AUDITOR"], () => undefined);
    renderAt("/investigations");
    const auditorNav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(auditorNav).queryByRole("link", { name: "Imports" })).toBeNull();
  });

  it("is offered only to platform operators", async () => {
    stubApi(["OPERATOR"], () => undefined, false);
    renderAt("/investigations");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).queryByRole("link", { name: "Imports" })).toBeNull();
    cleanup();
    stubApi(["OPERATOR"], () => undefined, false);
    renderAt("/admin/imports");
    expect(await screen.findByText(/platform-operator group/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Bundle (zip)")).toBeNull();
  });

  it("is refused to non-operators", async () => {
    stubApi(["AUDITOR"], () => undefined);
    renderAt("/admin/imports");
    expect(await screen.findByRole("heading", { name: "Historical import" })).toBeInTheDocument();
    expect(await screen.findByText(/platform-operator group/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Bundle (zip)")).toBeNull();
  });

  it("uploads a bundle as a dry run by default and shows the report", async () => {
    const fetchMock = stubApi(["OPERATOR"], (url, init) => {
      if (url.startsWith("/api/v1/admin/imports?") && init?.method === "POST") {
        return json(202, COMPLETED);
      }
      return undefined;
    });
    renderAt("/admin/imports");
    await screen.findByRole("heading", { name: "Historical import" });
    expect(screen.getByRole("checkbox", { name: /dry run/i })).toBeChecked();
    const button = screen.getByRole("button", { name: "Start import" });
    expect(button).toBeDisabled();
    const file = chooseBundle();
    fireEvent.click(button);

    const report = await screen.findByRole("region", { name: "Import run" });
    expect(report).toHaveTextContent("Completed");
    expect(report).toHaveTextContent("Dry run");
    expect(within(report).getByRole("row", { name: /Imported 3/ })).toBeInTheDocument();
    expect(within(report).getByRole("row", { name: /Skipped 2/ })).toBeInTheDocument();
    expect(report).toHaveTextContent("INC-2");
    expect(report).toHaveTextContent("missing root cause");
    expect(report).toHaveTextContent("duplicate sourceId");
    expect(within(report).getByRole("row", { name: /EMAIL 4/ })).toBeInTheDocument();
    expect(within(report).getByRole("row", { name: /TOKEN_LIKE 1/ })).toBeInTheDocument();

    const call = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    expect(call?.[0]).toBe("/api/v1/admin/imports?dryRun=true");
    const body = call?.[1]?.body;
    expect(body).toBeInstanceOf(FormData);
    expect((body as FormData).get("bundle")).toBeInstanceOf(File);
    expect(((body as FormData).get("bundle") as File).name).toBe(file.name);
    const headers = new Headers(call?.[1]?.headers);
    expect(headers.has("Content-Type")).toBe(false);
  });

  it("runs a real import when dry run is switched off", async () => {
    const fetchMock = stubApi(["OPERATOR"], (url, init) =>
      init?.method === "POST"
        ? json(202, { ...COMPLETED, dryRun: false, promotionBatchId: RUN_ID })
        : undefined,
    );
    renderAt("/admin/imports");
    await screen.findByRole("heading", { name: "Historical import" });
    fireEvent.click(screen.getByRole("checkbox", { name: /dry run/i }));
    chooseBundle();
    fireEvent.click(screen.getByRole("button", { name: "Start import" }));
    const report = await screen.findByRole("region", { name: "Import run" });
    expect(report).not.toHaveTextContent("Dry run");
    expect(report).toHaveTextContent(/promotion batch/i);
    const call = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    expect(call?.[0]).toBe("/api/v1/admin/imports?dryRun=false");
  });

  it("shows the API's 403 for operators outside the platform-operator group", async () => {
    stubApi(["OPERATOR"], (_url, init) =>
      init?.method === "POST"
        ? json(403, { status: 403, detail: "Imports need the platform-operator group." })
        : undefined,
    );
    renderAt("/admin/imports");
    await screen.findByRole("heading", { name: "Historical import" });
    chooseBundle();
    fireEvent.click(screen.getByRole("button", { name: "Start import" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Imports need the platform-operator group.",
    );
  });

  it("shows a 422 bundle validation problem", async () => {
    stubApi(["OPERATOR"], (_url, init) =>
      init?.method === "POST"
        ? json(422, { status: 422, detail: "manifest.json is missing" })
        : undefined,
    );
    renderAt("/admin/imports");
    await screen.findByRole("heading", { name: "Historical import" });
    chooseBundle();
    fireEvent.click(screen.getByRole("button", { name: "Start import" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("manifest.json is missing");
  });

  it("polls an unfinished run until it ends", async () => {
    let polls = 0;
    stubApi(["OPERATOR"], (url, init) => {
      if (init?.method === "POST") return json(202, { ...COMPLETED, status: "VALIDATING" });
      if (url === `/api/v1/admin/imports/${RUN_ID}`) {
        polls += 1;
        return json(200, polls < 2 ? { ...COMPLETED, status: "IMPORTING" } : COMPLETED);
      }
      return undefined;
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <ImportsPage pollMs={10} />
      </QueryClientProvider>,
    );
    await screen.findByLabelText("Bundle (zip)");
    chooseBundle();
    fireEvent.click(screen.getByRole("button", { name: "Start import" }));
    const report = await screen.findByRole("region", { name: "Import run" });
    expect(await within(report).findByText("Completed")).toBeInTheDocument();
    expect(polls).toBeGreaterThanOrEqual(2);
  });
});
