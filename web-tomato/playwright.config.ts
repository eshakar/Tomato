import { defineConfig, devices } from "@playwright/test";

/**
 * Runs against a platform that is already up, with TOMATO_EVAL_ENABLED=true.
 * scripts/e2e.ps1 passes the admin token in the environment.
 */
export default defineConfig({
  testDir: "./e2e",
  outputDir: "./test-results",
  fullyParallel: true,
  workers: 4,
  forbidOnly: Boolean(process.env.CI),
  timeout: 45_000,
  expect: { timeout: 10_000 },
  reporter: [["list"]],
  use: {
    ...devices["Desktop Chrome"],
    // An installed browser, such as msedge. Unset means the one Playwright downloads.
    channel: process.env.TOMATO_BROWSER || undefined,
    baseURL: process.env.TOMATO_URL ?? "http://127.0.0.1:8080",
    viewport: { width: 1440, height: 900 },
    // Traces and videos would record the sign-in, and with it the admin token.
    trace: "off",
    video: "off",
    screenshot: "off",
  },
});
