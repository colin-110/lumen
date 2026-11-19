import { defineConfig, devices } from "@playwright/test";

/**
 * End-to-end tests drive the real UI in Chromium against a running stack.
 *
 *   npm run e2e                                   # local stack on :3000
 *   E2E_BASE_URL=https://… npm run e2e:smoke      # read-only checks on a deployment
 *
 * They use the real backend and the real LLM, so they are serial and patient.
 */
export default defineConfig({
  testDir: "./e2e",
  timeout: 120_000,
  expect: { timeout: 45_000 },
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: [["list"], ["html", { open: "never", outputFolder: "e2e-report" }]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://localhost:3000",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
