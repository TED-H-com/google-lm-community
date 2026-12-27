import { defineConfig } from "@playwright/test";
import { createServer } from "node:net";
import path from "node:path";
// Every feature spec shares this default; explicit evidence destinations still win.
process.env.GLM_SHOTS_DIR ??= path.resolve(
  import.meta.dirname,
  "../.agent/shots",
);
async function freePort(): Promise<number> {
  const server = createServer();
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  const port = typeof address === "object" && address ? address.port : 0;
  await new Promise<void>((resolve, reject) =>
    server.close((e) => (e ? reject(e) : resolve())),
  );
  return port;
}
const port = Number(process.env.GLM_E2E_PORT ?? (await freePort()));
process.env.GLM_E2E_PORT = String(port);
const productionPort = Number(
  process.env.GLM_PRODUCTION_PORT ?? (await freePort()),
);
process.env.GLM_PRODUCTION_PORT = String(productionPort);
export default defineConfig({
  testDir: "./tests/e2e",
  fullyParallel: false,
  workers: 1,
  timeout: 45000,
  expect: { timeout: 10000 },
  use: {
    baseURL: `http://127.0.0.1:${port}`,
    browserName: "chromium",
    headless: true,
    viewport: { width: 1440, height: 900 },
    trace: "retain-on-failure",
  },
  webServer: [
    {
      command: `VITE_MOCK_API=all pnpm exec vite --host 127.0.0.1 --port ${port}`,
      url: `http://127.0.0.1:${port}`,
      reuseExistingServer: false,
      timeout: 60000,
    },
    {
      command: `pnpm build && pnpm exec vite preview --host 127.0.0.1 --port ${productionPort} --strictPort`,
      url: `http://127.0.0.1:${productionPort}`,
      reuseExistingServer: false,
      timeout: 60000,
    },
  ],
});
