import { chromium } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";
import path from "node:path";
const dir = process.env.GLM_PAGES_RUN_DIR;
if (!dir) throw new Error("Set GLM_PAGES_RUN_DIR");
const browser = await chromium.launch();
try {
  const page = await browser.newPage({
    viewport: { width: 1440, height: 900 },
  });
  const file = path.join(dir, "live-page.html");
  await readFile(file);
  await page.goto(pathToFileURL(file).href);
  await page.screenshot({
    path: path.join(dir, "live-page.png"),
    fullPage: true,
  });
} finally {
  await browser.close();
}
