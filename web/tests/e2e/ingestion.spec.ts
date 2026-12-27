import { test, expect } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import { preference } from "./ui-actions";

for (const width of [1440, 768, 390]) {
  for (const theme of ["light", "dark"]) {
    test(`historical original and OCR notices ${width} ${theme}`, async ({
      page,
    }) => {
      await page.setViewportSize({ width, height: 900 });
      await page.addInitScript(
        ({ theme }) => {
          localStorage.setItem("glm.theme", theme);
          localStorage.setItem("glm.language", "en");
        },
        { theme },
      );
      await page.goto("/");
      await page.getByLabel("Access token", { exact: true }).fill("demo");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.getByRole("link", { name: "Open", exact: true }).click();
      // Enrich the normal schema-shaped fixture responses with historical fields.
      await page.evaluate(() => {
        const original = window.fetch;
        window.fetch = async (...args) => {
          const response = await original(...args);
          const url = String(args[0]);
          if (!url.includes("/sources/")) return response;
          if (!url.includes("/versions") && !url.includes("/content"))
            return response;
          const body = await response.json();
          if (url.includes("/versions")) {
            body.items[0].raw_released_at = "2026-11-10T12:00:00Z";
          } else {
            body.structure = {
              extraction: {
                method: "ocr",
                model: "page-reader",
                pages: [1, 3],
              },
            };
          }
          return new Response(JSON.stringify(body), {
            status: response.status,
            headers: response.headers,
          });
        };
      });
      await page
        .getByRole("button", { name: "Citation 1", exact: true })
        .click();
      await expect(page.getByTestId("citation-highlight")).toBeVisible();
      const shots = process.env.GLM_SHOTS_DIR ?? "test-results/ingestion";
      await mkdir(shots, { recursive: true });
      for (const language of ["en", "zh-Hant"]) {
        if (language === "zh-Hant") await preference(page, "繁體中文");
        if (!process.env.GLM_INGEST_BEFORE) {
          await expect(
            page.getByText(
              language === "en"
                ? "The original of this version is no longer kept. Its text and citations remain available."
                : "此版本的原始檔案已不再保留，文字與引用仍可查閱。",
              { exact: true },
            ),
          ).toBeVisible();
          await expect(page.getByText(/page-reader/)).toBeVisible();
          await expect(
            page.getByRole("link", {
              name: language === "en" ? "Open original" : "開啟原始檔案",
              exact: true,
            }),
          ).toHaveCount(0);
        }
        expect(
          await page.evaluate(
            () => document.documentElement.scrollWidth <= innerWidth,
          ),
        ).toBe(true);
        await page.screenshot({
          path: `${shots}/ingestion-${process.env.GLM_INGEST_BEFORE ? "before" : "after"}-${width}-${theme}-${language}.png`,
        });
      }
    });
  }
}
