import { chromium } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import assert from "node:assert/strict";
const base = process.env.GLM_LIVE_URL;
if (!base) throw new Error("GLM_LIVE_URL is required");
const shots = process.env.GLM_SHOTS_DIR;
if (shots) await mkdir(shots, { recursive: true });
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({
    viewport: { width: 1440, height: 900 },
  });
  page.on("pageerror", (error) => console.log("BROWSER ERROR:", error.message));
  page.on("console", (message) => {
    if (message.type() === "error")
      console.log("BROWSER CONSOLE:", message.text());
  });
  const requests = [];
  page.on("response", (response) => {
    if (response.url().includes("/api/"))
      requests.push({
        path: new URL(response.url()).pathname,
        status: response.status(),
      });
  });
  await page.goto(base);
  await page.getByRole("heading", { name: "Live Oracle · 實機驗證" }).waitFor();
  await page.locator(".usage-track").waitFor();
  if (shots)
    await page.screenshot({ path: `${shots}/real-oracle-notebooks.png` });
  await page.goto(`${base}/n/live/settings`);
  await page.getByLabel("Title", { exact: true }).waitFor();
  assert.equal(
    await page.getByLabel("Title", { exact: true }).inputValue(),
    "Live Oracle · 實機驗證",
  );
  await page.locator(".storage-legend").waitFor();
  assert.equal(await page.locator(".storage-legend>div").count(), 6);
  await page
    .getByLabel("Description", { exact: true })
    .fill("Verified in the production SPA against real Oracle.");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await page.getByText("Saved", { exact: true }).waitFor();
  if (shots)
    await page.screenshot({ path: `${shots}/real-oracle-settings.png` });
  await page.goto(`${base}/n/live/activity`);
  await page.getByText("noop", { exact: true }).waitFor();
  if (shots)
    await page.screenshot({ path: `${shots}/real-oracle-activity.png` });
  console.log(
    JSON.stringify(
      {
        production_spa: "passed",
        notebook_list: "real Oracle",
        settings_write: "passed",
        storage_categories: 6,
        activity: "real noop job",
        requests,
      },
      null,
      2,
    ),
  );
} finally {
  await browser.close();
}
