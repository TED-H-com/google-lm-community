import { defineConfig } from "@playwright/test";
import path from "node:path";
const fixtures = process.env.GLM_LIVE_FIXTURES;
if (!fixtures)
  throw new Error(
    "Run make e2e-live to provision a private artifact directory",
  );
if (!process.env.GLM_E2E_BASE_URL)
  throw new Error("Run make e2e-live to provision the local API and worker");
export default defineConfig({
  testDir: "./tests/live",
  fullyParallel: false,
  workers: 1,
  timeout: 90000,
  expect: { timeout: 20000 },
  use: {
    baseURL: process.env.GLM_E2E_BASE_URL,
    browserName: "chromium",
    headless: true,
    viewport: { width: 1440, height: 900 },
    trace: "retain-on-failure",
  },
  outputDir: path.join(fixtures, "playwright-live"),
});
