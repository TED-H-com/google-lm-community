import { test, expect } from "../browser-fixtures";
import fs from "node:fs/promises";
import path from "node:path";

const entry = "**/assets/index-*.js";
for (const language of ["en", "zh-Hant"]) {
  for (const theme of ["light", "dark"]) {
    for (const mode of ["abort", "delay"]) {
      test(`production startup notice ${language} ${theme} ${mode}`, async ({
        page,
      }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.addInitScript(
          ({ language, theme }) => {
            localStorage.setItem("glm.language", language);
            localStorage.setItem("glm.theme", theme);
          },
          { language, theme },
        );
        let release!: () => void;
        const pending = new Promise<void>((resolve) => {
          release = resolve;
        });
        await page.route(entry, async (route) => {
          if (mode === "delay") await pending;
          await route.abort();
        });
        await page.route("**/*.css", (route) => route.abort());
        try {
          const response = await page.goto("/", { waitUntil: "commit" });
          expect(response?.headers()["content-security-policy"]).toContain(
            "sha256-",
          );
          const fallback = page.locator("#glm-boot-fallback");
          if (mode === "delay") await expect(fallback).toBeHidden();
          await expect(fallback).toBeVisible({ timeout: 10000 });
          await expect(fallback.getByRole("heading")).toHaveText(
            language === "en"
              ? "Application could not start"
              : "應用程式無法啟動",
          );
          const reload = fallback.getByRole("button", {
            name: language === "en" ? "Reload" : "重新載入",
            exact: true,
          });
          await expect(reload).toBeVisible();
          expect(
            await fallback.evaluate(
              (el) => getComputedStyle(el).backgroundColor,
            ),
          ).toBe(theme === "dark" ? "rgb(37, 37, 37)" : "rgb(245, 245, 245)");
          const shots = process.env.GLM_SHOTS_DIR!;
          await fs.mkdir(shots, { recursive: true });
          await page.screenshot({
            path: path.join(
              shots,
              `startup-${language}-${theme}-${mode}-390.png`,
            ),
          });
          expect((await reload.boundingBox())!.height).toBeGreaterThanOrEqual(
            44,
          );
          for (const width of [768, 1440]) {
            await page.setViewportSize({ width, height: 900 });
            await expect(reload).toBeInViewport();
            expect(
              await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
            await page.screenshot({
              path: path.join(
                shots,
                `startup-${language}-${theme}-${mode}-${width}.png`,
              ),
            });
          }
        } finally {
          release();
          await page.unrouteAll({ behavior: "wait" });
        }
        // The notice's own button recovers once script and stylesheet requests are allowed.
        await page
          .getByRole("button", {
            name: language === "en" ? "Reload" : "重新載入",
            exact: true,
          })
          .click();
        await expect(page.locator("#app")).not.toBeEmpty();
        await expect(page.locator("#glm-boot-fallback")).toBeHidden();
      });
    }
  }
}

test("normal production startup never displays the fallback", async ({
  page,
}) => {
  await page.addInitScript(() => {
    (window as Window & { fallbackFlashed?: boolean }).fallbackFlashed = false;
    new MutationObserver((records) => {
      for (const record of records) {
        if (
          (record.target as Element).id === "glm-boot-fallback" &&
          record.attributeName === "hidden" &&
          !(record.target as HTMLElement).hidden
        )
          (window as Window & { fallbackFlashed?: boolean }).fallbackFlashed =
            true;
      }
    }).observe(document, {
      subtree: true,
      attributes: true,
      attributeFilter: ["hidden"],
    });
  });
  await page.goto("/");
  await expect(page.locator("#app")).not.toBeEmpty();
  await expect(page.locator("#glm-boot-fallback")).toBeHidden();
  expect(
    await page.evaluate(
      () => (window as Window & { fallbackFlashed?: boolean }).fallbackFlashed,
    ),
  ).toBe(false);
});
