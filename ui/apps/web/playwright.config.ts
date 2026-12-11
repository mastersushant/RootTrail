import { defineConfig, devices } from "@playwright/test";

// Without ROOTTRAIL_E2E_BASE_URL the specs run against `vite preview` (vite.config.ts) with no
// backend; specs that need the backend stack (investigations.spec.ts) skip themselves. With it
// (for example http://localhost:5173, the Vite dev server proxying /api to roottrail-api on :8080)
// they run against that running stack and no web server is started.
const stackURL = process.env["ROOTTRAIL_E2E_BASE_URL"];
const baseURL = stackURL ?? "http://localhost:4173";

export default defineConfig({
  testDir: "tests/e2e",
  forbidOnly: !!process.env["CI"],
  retries: process.env["CI"] ? 1 : 0,
  reporter: process.env["CI"] ? [["github"], ["html", { open: "never" }]] : "list",
  use: {
    baseURL,
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  ...(stackURL
    ? {}
    : {
        webServer: {
          command: "pnpm build && pnpm preview",
          url: baseURL,
          reuseExistingServer: !process.env["CI"],
          timeout: 120_000,
        },
      }),
});
