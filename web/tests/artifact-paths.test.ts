import { afterEach, expect, it, vi } from "vitest";
import path from "node:path";

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
});
it("defaults the entire browser suite to screenshots inside this worktree", async () => {
  vi.stubEnv("GLM_SHOTS_DIR", undefined);
  await import("../playwright.config");
  expect(process.env.GLM_SHOTS_DIR).toBe(path.resolve("../.agent/shots"));
});
it("keeps an explicit screenshot destination", async () => {
  vi.stubEnv("GLM_SHOTS_DIR", path.resolve("../.agent/custom-shots"));
  await import("../playwright.config");
  expect(process.env.GLM_SHOTS_DIR).toBe(
    path.resolve("../.agent/custom-shots"),
  );
});
it("refuses live artifacts outside the harness private directory", async () => {
  vi.stubEnv("GLM_E2E_BASE_URL", "http://127.0.0.1:1");
  vi.stubEnv("GLM_LIVE_FIXTURES", undefined);
  vi.stubEnv("GLM_E2E_LIVE_OUTPUT_DIR", undefined);
  await expect(import("../playwright.live.config")).rejects.toThrow("private");
});
