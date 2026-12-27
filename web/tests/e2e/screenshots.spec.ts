import { preference, navigate } from "./ui-actions";
import { test, expect, type Page } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";
const shots =
  process.env.GLM_SHOTS_DIR ??
  path.resolve(process.cwd(), "../.agent/shots");
async function capture(page: Page, name: string) {
  await page.evaluate(() => document.fonts.ready);
  await expect(page.locator(".loading")).toHaveCount(0);
  await page.screenshot({
    path: path.join(shots, `${name}.png`),
    animations: "disabled",
  });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
}
for (const width of [1440, 390])
  for (const theme of ["light", "dark"])
    test(`screens ${width} ${theme}`, async ({ page }) => {
      test.setTimeout(90000);
      await mkdir(shots, { recursive: true });
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.addInitScript(
        ({ theme }) => {
          localStorage.setItem("glm.theme", theme);
          localStorage.setItem("glm.language", "en");
        },
        { theme },
      );
      await page.goto("/");
      const suffix = `${theme}-${width}`;
      await page.getByLabel("Access token", { exact: true }).waitFor();
      await capture(page, `signin-${suffix}`);
      await page.getByLabel("Access token", { exact: true }).fill("demo");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await expect(
        page.getByRole("heading", { name: "Your notebooks" }),
      ).toBeVisible();
      await capture(page, `notebooks-${suffix}`);
      await page.getByRole("button", { name: "Initialize notebook" }).click();
      await capture(page, `initialize-${suffix}`);
      await page
        .getByRole("dialog")
        .getByRole("button", { name: "Close", exact: true })
        .click();
      await page.getByRole("link", { name: "Open", exact: true }).click();
      await expect(
        page.getByRole("button", { name: "Citation 1", exact: true }),
      ).toBeVisible();
      await page.locator(".conversation").evaluate((el) => (el.scrollTop = 0));
      await capture(page, `workspace-en-${suffix}`);
      await preference(page, "繁體中文");
      await capture(page, `workspace-zh-${suffix}`);
      await preference(page, "English", "筆記本選單");
      if (width === 390)
        await page
          .locator(".mobile-tabs")
          .getByRole("button", { name: "Sources", exact: true })
          .click();
      await capture(page, `sources-${suffix}`);
      await page
        .getByRole("button", { name: "Add sources", exact: true })
        .click();
      await capture(page, `add-source-${suffix}`);
      await page
        .getByRole("dialog")
        .getByRole("button", { name: "Close", exact: true })
        .click();
      if (width === 390)
        await page
          .locator(".mobile-tabs")
          .getByRole("button", { name: "Conversation", exact: true })
          .click();
      await page
        .getByRole("button", { name: "Citation 1", exact: true })
        .click();
      await expect(page.getByTestId("citation-highlight")).toBeVisible();
      await capture(page, `source-viewer-${suffix}`);
      await page.getByRole("button", { name: "Close", exact: true }).click();
      if (width === 390)
        await page
          .locator(".mobile-tabs")
          .getByRole("button", { name: "Notes", exact: true })
          .click();
      await page
        .locator(".note-row")
        .filter({ hasText: "研究方向與待確認事項" })
        .click();
      await expect(
        page.getByLabel("Note content", { exact: true }),
      ).toBeVisible();
      await capture(page, `note-editor-${suffix}`);
      await navigate(page, "Settings");
      await expect(
        page.getByRole("heading", { name: "Notebook settings" }),
      ).toBeVisible();
      await capture(page, `settings-${suffix}`);
      await page.locator(".storage-legend").scrollIntoViewIfNeeded();
      await capture(page, `storage-${suffix}`);
      await page.locator(".token-list").scrollIntoViewIfNeeded();
      await capture(page, `access-tokens-${suffix}`);
      await page
        .getByRole("button", { name: "Create token", exact: true })
        .click();
      await capture(page, `create-token-${suffix}`);
      await page
        .getByRole("dialog")
        .getByRole("button", { name: "Close", exact: true })
        .click();
      await navigate(page, "Activity");
      await expect(
        page.getByRole("heading", { name: "Activity", exact: true }),
      ).toBeVisible();
      await capture(page, `activity-${suffix}`);
    });
test("tablet layout fits and panes remain accessible", async ({ page }) => {
  await mkdir(shots, { recursive: true });
  await page.setViewportSize({ width: 768, height: 900 });
  await page.goto("/");
  await page.getByLabel("Access token", { exact: true }).fill("demo");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Open", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Citation 1", exact: true }),
  ).toBeVisible();
  await page.locator(".conversation").evaluate((el) => (el.scrollTop = 0));
  await capture(page, "workspace-light-768");
  await preference(page, "繁體中文");
  await capture(page, "workspace-zh-light-768");
  await preference(page, "深色", "筆記本選單");
  await capture(page, "workspace-zh-dark-768");
  await preference(page, "English", "筆記本選單");
  await capture(page, "workspace-dark-768");
  await preference(page, "Light");
  await page.getByRole("button", { name: "Toggle sources" }).click();
  await expect(
    page.getByRole("heading", { name: "Sources", exact: true }),
  ).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
});

for (const width of [1440, 390])
  for (const lang of ["en", "zh-Hant"] as const)
    test(`round2 screens ${width} ${lang}`, async ({ page }) => {
      test.setTimeout(90000);
      await mkdir(shots, { recursive: true });
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.addInitScript(
        ({ lang }) => {
          localStorage.setItem("glm.theme", "light");
          localStorage.setItem("glm.language", lang);
        },
        { lang },
      );
      const suffix = `${lang}-${width}`;

      // 1. Owner session: notebooks (with stopped cloud card), Add notebook modal, /cloud fleet, and inaccessible notebook
      await page.goto("/");
      await page
        .getByLabel(lang === "en" ? "Access token" : "存取權杖", {
          exact: true,
        })
        .fill("demo-owner");
      await page
        .getByRole("button", {
          name: lang === "en" ? "Sign in" : "登入",
          exact: true,
        })
        .click();
      await expect(
        page.getByRole("heading", {
          name: lang === "en" ? "Your notebooks" : "你的筆記本",
        }),
      ).toBeVisible();
      await capture(page, `round2-notebooks-owner-${suffix}`);

      await page
        .getByRole("button", {
          name: lang === "en" ? "Add a notebook" : "新增筆記本",
        })
        .click();
      await capture(page, `round2-add-notebook-owner-${suffix}`);
      await page
        .getByRole("dialog")
        .getByRole("link", {
          name: lang === "en" ? "Cloud databases" : "雲端資料庫",
        })
        .click();
      await expect(
        page.getByRole("heading", {
          name: lang === "en" ? "Cloud databases" : "雲端資料庫",
        }),
      ).toBeVisible();
      await capture(page, `round2-cloud-fleet-owner-${suffix}`);

      await page.evaluate((target) => {
        history.pushState(null, "", target);
        dispatchEvent(new PopStateEvent("popstate"));
      }, "/n/no-such-notebook");
      await expect(
        page.getByText(
          lang === "en"
            ? "This notebook cannot be opened from this session"
            : "目前的工作階段無法開啟此筆記本",
        ),
      ).toBeVisible();
      await capture(page, `round2-inaccessible-owner-${suffix}`);

      // 2. Read-only notebook token session: workspace, settings, single-notebook card at /, and inaccessible notebook
      await page.goto("/");
      await page
        .getByLabel(lang === "en" ? "Access token" : "存取權杖", {
          exact: true,
        })
        .fill("demo-urban-read");
      await page
        .getByRole("button", {
          name: lang === "en" ? "Sign in" : "登入",
          exact: true,
        })
        .click();
      await expect(
        page.getByRole("heading", { name: "城市降溫 · Urban cooling" }),
      ).toBeVisible();
      await page.locator(".conversation").evaluate((el) => (el.scrollTop = 0));
      await capture(page, `round2-workspace-token-ro-${suffix}`);

      await navigate(
        page,
        lang === "en" ? "Settings" : "設定",
        lang === "en" ? "Notebook menu" : "筆記本選單",
      );
      await expect(
        page.getByRole("heading", {
          name: lang === "en" ? "Notebook settings" : "筆記本設定",
        }),
      ).toBeVisible();
      await capture(page, `round2-settings-token-ro-${suffix}`);

      await page
        .getByRole("link", {
          name: lang === "en" ? "Notebooks" : "筆記本",
        })
        .click();
      await expect(
        page.getByRole("heading", {
          name: lang === "en" ? "Your notebooks" : "你的筆記本",
        }),
      ).toBeVisible();
      await capture(page, `round2-notebooks-token-ro-${suffix}`);

      await page.evaluate((target) => {
        history.pushState(null, "", target);
        dispatchEvent(new PopStateEvent("popstate"));
      }, "/n/other-notebook");
      await expect(
        page.getByText(
          lang === "en"
            ? "This notebook cannot be opened from this session"
            : "目前的工作階段無法開啟此筆記本",
        ),
      ).toBeVisible();
      await capture(page, `round2-inaccessible-token-ro-${suffix}`);
    });
