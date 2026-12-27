import { chromium } from "../web/node_modules/@playwright/test/index.mjs";
import assert from "node:assert/strict";
const base = process.env.GLM_LIVE_URL;
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.addInitScript(() => { localStorage.setItem("glm.language", "zh-Hant"); localStorage.setItem("glm.theme", "light"); });
  await page.goto(`${base}/n/studio/studio`);
  await page.locator(".studio-row").first().waitFor();
  for (const [title, name] of [["簡報文件", "briefing"], ["心智圖", "mind_map"], ["語音總覽", "audio_overview"]]) {
    await page.locator(".studio-row").filter({ hasText: title }).click();
    await page.locator(".studio-artifact").waitFor();
    await page.screenshot({ animations: "disabled", path: `${process.env.GLM_SHOTS_DIR}/real-${name}.png` });
    await page.locator(".studio-artifact .citation").first().click();
    await page.getByTestId("citation-highlight").waitFor();
    assert.match(await page.getByTestId("citation-highlight").innerText(), /😀𠮷/);
    await page.screenshot({ animations: "disabled", path: `${process.env.GLM_SHOTS_DIR}/real-${name}-citation.png` });
    await page.getByRole("dialog").getByRole("button", { name: "關閉", exact: true }).click();
    await page.getByRole("button", { name: "所有產出", exact: true }).click();
  }
  assert.deepEqual(errors, []);
  console.log("Production browser: briefing, mind map, audio, exact Unicode citations passed.");
} finally { await browser.close(); }
