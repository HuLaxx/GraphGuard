import { defineConfig, devices } from "@playwright/test";

const webPort = Number(process.env.ANALYST_WEB_PORT || 3124);
const apiPort = Number(process.env.API_PORT || 8011);

/**
 * Analyst UI acceptance against the production build and the real GraphQL API.
 * Build first with the same API_PORT: Next.js bakes rewrites into the build.
 * The E2E_STORE_* commands (see e2e/analyst-states.spec.ts) control the database.
 */
export default defineConfig({
  testDir: "./e2e",
  testMatch: /analyst-.*\.spec\.ts/,
  // Tests share one database, and a retry would hide a flaky recovery.
  workers: 1,
  retries: 0,
  timeout: 120_000,
  expect: { timeout: 20_000 },
  reporter: [["list"], ["json", { outputFile: "test-results/analyst.json" }]],
  use: { ...devices["Desktop Chrome"], baseURL: `http://127.0.0.1:${webPort}`, trace: "retain-on-failure", screenshot: "only-on-failure" },
  webServer: [
    {
      command: process.env.E2E_API_COMMAND || `python -m uvicorn backend.graphql.server:app --port ${apiPort}`,
      cwd: "..",
      url: `http://127.0.0.1:${apiPort}/health`,
      timeout: 60_000,
      reuseExistingServer: false,
    },
    {
      command: `npx next start --port ${webPort} --hostname 127.0.0.1`,
      url: `http://127.0.0.1:${webPort}/demo`,
      timeout: 60_000,
      reuseExistingServer: false,
    },
  ],
});
