// US2 end to end (T123, quickstart V5): list -> filter -> detail -> trace, and the deep link
// `/investigations/{id}` that the Mattermost RCA posts use. Needs the backend stack, so it runs only
// when ROOTTRAIL_E2E_BASE_URL points at a running UI (e.g. the Vite dev server on :5173 proxying to
// roottrail-api) and ROOTTRAIL_E2E_SESSION holds a RootTrail session id for a user who can see at
// least one completed investigation (locally: a session created as in quickstart section 2).
// Optional: ROOTTRAIL_E2E_SESSION_COOKIE (default `roottrail_session`, the local/test profile name;
// `__Host-roottrail_session` elsewhere) and ROOTTRAIL_E2E_INVESTIGATION_ID (default: the newest
// COMPLETED investigation with an RCA). The session id is a secret: never log it.
import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";

const baseURL = process.env["ROOTTRAIL_E2E_BASE_URL"];
const sessionId = process.env["ROOTTRAIL_E2E_SESSION"];
const cookieName = process.env["ROOTTRAIL_E2E_SESSION_COOKIE"] ?? "roottrail_session";
const pinnedId = process.env["ROOTTRAIL_E2E_INVESTIGATION_ID"];

interface Summary {
  id: string;
  service: string;
  primaryAlert?: string;
  status: string;
  outcome?: string | null;
}

interface TracePage {
  steps: { seq?: number }[];
  chainVerified: boolean;
  nextAfterSeq?: number | null;
}

/** Text that must never reach the browser: credentials and unredacted secrets (FR-010). */
const SECRET_PATTERNS: readonly RegExp[] = [
  /Bearer\s+[A-Za-z0-9._~+/-]{8,}/,
  /-----BEGIN [A-Z ]*PRIVATE KEY-----/,
  /\bAKIA[0-9A-Z]{16}\b/,
  /postgres(?:ql)?(?:\+psycopg)?:\/\/[^:\s]+:[^@\s]+@/,
  /local-only-(?:app|migrator|retention|auditor)/,
];

test.describe("investigation history and trace (US2)", () => {
  test.skip(
    !baseURL || !sessionId,
    "set ROOTTRAIL_E2E_BASE_URL and ROOTTRAIL_E2E_SESSION to run against the backend stack",
  );

  let target: Summary;

  test.beforeEach(async ({ context }) => {
    await context.addCookies([
      {
        name: cookieName,
        value: sessionId ?? "",
        url: baseURL ?? "",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);
  });

  test.beforeAll(async ({ playwright }) => {
    const api = await playwright.request.newContext({
      baseURL: baseURL ?? "",
      extraHTTPHeaders: { Cookie: `${cookieName}=${sessionId ?? ""}` },
    });
    try {
      if (pinnedId) {
        const response = await api.get(`/api/v1/investigations/${encodeURIComponent(pinnedId)}`);
        expect(response.status(), "pinned investigation readable").toBe(200);
        target = (await response.json()) as Summary;
      } else {
        const response = await api.get("/api/v1/investigations?status=COMPLETED&outcome=RCA");
        expect(response.status(), "investigation list readable").toBe(200);
        const page = (await response.json()) as { items: Summary[] };
        const first = page.items[0];
        if (!first) throw new Error("no COMPLETED investigation with an RCA is visible");
        target = first;
      }
    } finally {
      await api.dispose();
    }
  });

  async function expectNoSecrets(page: Page) {
    const text = await page.locator("body").innerText();
    for (const pattern of SECRET_PATTERNS) expect(text).not.toMatch(pattern);
  }

  test("home opens the investigation list", async ({ page }) => {
    await page.goto("/");
    await expect(page).toHaveURL(/\/investigations$/);
    await expect(page.getByRole("heading", { name: "Investigations" })).toBeVisible();
  });

  test("list -> filter -> detail -> trace", async ({ page }) => {
    await page.goto("/investigations");
    await expect(page.getByRole("heading", { name: "Investigations" })).toBeVisible();
    await expect(page.getByRole("table")).toBeVisible();

    const form = page.getByRole("form", { name: "Filter investigations" });
    const service = form.getByLabel("Service");
    if ((await service.evaluate((element) => element.tagName)) === "SELECT") {
      await service.selectOption(target.service);
    } else {
      await service.fill(target.service);
    }
    if (target.outcome) {
      await form.getByLabel("Outcome").selectOption(target.outcome);
    }
    const filtered = page.waitForResponse(
      (response) =>
        response.url().includes("/api/v1/investigations?") &&
        response.url().includes(`service=${encodeURIComponent(target.service)}`),
    );
    await form.getByRole("button", { name: "Apply" }).click();
    expect((await filtered).status()).toBe(200);

    const rows = page.getByRole("table").locator("tbody tr");
    await expect(rows.first()).toBeVisible();
    for (const serviceCell of await rows.locator("td:first-child").allInnerTexts()) {
      expect(serviceCell.trim()).toBe(target.service);
    }
    await expectNoSecrets(page);

    const link = page.locator(`a[href="/investigations/${target.id}"]`);
    await expect(link).toBeVisible();
    await link.click();
    await expect(page).toHaveURL(new RegExp(`/investigations/${target.id}$`));
    await expect(page.getByRole("heading", { name: new RegExp(target.service) })).toBeVisible();
    await expect(page.getByRole("list", { name: "Hypotheses" })).toBeVisible();
    await expectNoSecrets(page);

    // Trace: every page loaded, steps in seq order without gaps, hash chain verified.
    const tracePages: Promise<TracePage>[] = [];
    page.on("response", (response) => {
      if (/\/api\/v1\/investigations\/[^/]+\/trace/.test(response.url())) {
        expect(response.status(), "trace page").toBe(200);
        tracePages.push(response.json() as Promise<TracePage>);
      }
    });
    await page.getByRole("tab", { name: "Trace" }).click();
    const steps = page.getByRole("list", { name: "Trace steps" }).locator(":scope > li");
    await expect(steps.first()).toBeVisible();
    const more = page.getByRole("button", { name: "Load more steps" });
    while (await more.isVisible()) {
      const loaded = await steps.count();
      await more.click();
      await expect(steps).not.toHaveCount(loaded);
    }
    await expect(page.getByText("Hash chain verified")).toBeVisible();
    await expect(page.getByText(/hash chain could not be verified/)).toHaveCount(0);

    const seqs = await steps.evaluateAll((items) =>
      items.map((item) => Number(item.getAttribute("data-seq"))),
    );
    expect(seqs.length).toBeGreaterThan(0);
    expect(seqs).toEqual(seqs.map((_, index) => index + 1));
    const pages = await Promise.all(tracePages);
    expect(pages.length).toBeGreaterThan(0);
    expect(pages.every((tracePage) => tracePage.chainVerified)).toBe(true);
    await expectNoSecrets(page);
  });

  test("deep link /investigations/{id} opens the detail", async ({ page }) => {
    await page.goto(`/investigations/${target.id}`);
    await expect(page.getByRole("heading", { name: new RegExp(target.service) })).toBeVisible();
    await expect(page.getByRole("tab", { name: "Trace" })).toBeVisible();
    await expect(page.getByText(/not found/i)).toHaveCount(0);
    await expectNoSecrets(page);
  });
});
