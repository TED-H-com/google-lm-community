import { chromium, expect } from "@playwright/test";
import path from "node:path";

const {
  GLM_ARCHIVE_BASE: base,
  GLM_ARCHIVE_BROWSER_MODE: mode,
  GLM_ARCHIVE_BROWSER_DIR: directory,
} = process.env;
const secret = "臺灣研究封存密碼2026";
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(45000);
  await page.addInitScript(() => {
    localStorage.setItem("glm.language", "en");
    Object.defineProperty(window, "showSaveFilePicker", { value: undefined });
  });
  const slug =
    mode === "download" ? "test" : mode === "restore" ? "target" : "killed";
  await page.goto(`${base}/n/${slug}/settings`);
  await page
    .getByLabel("Access token", { exact: true })
    .fill("archive-browser-owner");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  const section = page.locator("#archive");
  if (mode === "download") {
    for (const encrypted of [false, true]) {
      await section
        .getByLabel("Passphrase (optional)", { exact: true })
        .fill(encrypted ? secret : "");
      const download = page.waitForEvent("download");
      await section
        .getByRole("button", { name: "Download archive", exact: true })
        .click();
      await (
        await download
      ).saveAs(
        path.join(directory, encrypted ? "encrypted.glma" : "plain.glma"),
      );
      await expect(
        section.getByLabel("Passphrase (optional)", { exact: true }),
      ).toHaveValue("");
    }
  } else {
    if (mode === "recover") {
      await expect(
        section.getByText("Incomplete", { exact: true }),
      ).toBeVisible();
    }
    await section
      .locator("input[type=file]")
      .setInputFiles(path.join(directory, "encrypted.glma"));
    await section.getByLabel("Passphrase", { exact: true }).fill(secret);
    await section
      .getByRole("button", {
        name: mode === "recover" ? "Restore again" : "Restore",
        exact: true,
      })
      .click();
    if (mode !== "start") {
      await expect(
        section.getByText("Restore finished", { exact: true }),
      ).toBeVisible({ timeout: 120000 });
    } else {
      await expect(section.getByRole("progressbar")).toBeVisible();
    }
  }
  console.log(`ARCHIVE_BROWSER ${mode} passed`);
} finally {
  await browser.close();
}
