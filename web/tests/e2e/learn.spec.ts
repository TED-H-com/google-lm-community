import { navigate, preference } from "./ui-actions";
import { test, expect, type Page } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";
const shots =
  process.env.GLM_SHOTS_DIR ??
  path.resolve(process.cwd(), "../.agent/shots");
const legacyQuote =
  "樹蔭可降低行人感受到的熱負荷，應優先串連步行路線與大眾運輸節點。";
async function login(page: Page) {
  await page.goto("/");
  await page.getByLabel("Access token", { exact: true }).fill("demo");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Open", exact: true }).click();
  await expect(page).toHaveURL(/\/n\/[^/]+$/);
  await navigate(page, "Learning");
}
async function navWithLanguage(
  page: Page,
  label: string,
  language: "en" | "zh-Hant",
) {
  if (language === "zh-Hant") {
    await preference(page, "English", "筆記本選單");
    await navigate(page, label);
    await preference(page, "繁體中文");
  } else {
    await navigate(page, label);
  }
}
async function capture(page: Page, name: string) {
  await expect(page.locator(".loading")).toHaveCount(0);
  await page.evaluate(() => document.fonts.ready);
  await page.screenshot({
    path: path.join(shots, name + ".png"),
    animations: "disabled",
  });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  expect(
    await page
      .locator(".learn-page")
      .evaluateAll((els) =>
        els.every((el) => el.scrollWidth <= el.clientWidth + 1),
      ),
  ).toBe(true);
}
for (const width of [1440, 768, 390])
  for (const theme of ["light", "dark"])
    for (const language of ["en", "zh-Hant"] as const) {
      test(`learning screens ${width} ${theme} ${language}`, async ({
        page,
      }) => {
        test.setTimeout(90000);
        await mkdir(shots, { recursive: true });
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 900,
        });
        await page.addInitScript(
          ({ theme }) => {
            localStorage.setItem("glm.theme", theme);
            localStorage.setItem("glm.language", "en");
          },
          { theme },
        );
        await login(page);
        const nb = new URL(page.url()).pathname.split("/")[2];
        if (language === "zh-Hant") {
          await preference(page, "繁體中文");
        }
        const names =
          language === "en"
            ? ["Overview", "Inbox", "Gaps", "Watches", "Quality"]
            : ["總覽", "收件匣", "知識缺口", "追蹤項目", "檢索品質"];
        const routes = [
          { slug: "learn", href: `/n/${nb}/learn` },
          { slug: "inbox", href: `/n/${nb}/learn/inbox` },
          { slug: "gaps", href: `/n/${nb}/learn/gaps` },
          { slug: "watches", href: `/n/${nb}/learn/watches` },
          { slug: "quality", href: `/n/${nb}/learn/quality` },
        ];
        for (let i = 0; i < routes.length; i++) {
          await page.locator(`.learn-tabs a[href="${routes[i].href}"]`).click();
          await expect(
            page.getByRole("heading", { name: names[i], exact: true }),
          ).toBeVisible();
          await capture(
            page,
            `learn-${routes[i].slug}-${language}-${theme}-${width}`,
          );
        }
        await page.locator(`.learn-tabs a[href="/n/${nb}/learn"]`).click();
        await page
          .getByRole("button", {
            name: language === "en" ? "Read digest" : "閱讀摘要",
            exact: true,
          })
          .click();
        await capture(page, `learn-digest-${language}-${theme}-${width}`);
        await page
          .getByRole("dialog")
          .getByRole("button", {
            name: language === "en" ? "Close" : "關閉",
            exact: true,
          })
          .click();
        await page
          .locator(`.learn-tabs a[href="/n/${nb}/learn/watches"]`)
          .click();
        await page
          .getByRole("button", {
            name: language === "en" ? "Add watch" : "新增追蹤",
            exact: true,
          })
          .click();
        await capture(page, `learn-watch-form-${language}-${theme}-${width}`);
        await page
          .getByRole("dialog")
          .getByRole("button", {
            name: language === "en" ? "Close" : "關閉",
            exact: true,
          })
          .click();
        await navWithLanguage(page, "Settings", language);
        await page
          .locator(".learn-settings")
          .evaluate((el) => el.scrollIntoView({ block: "start" }));
        await capture(page, `learn-settings-${language}-${theme}-${width}`);
        await navWithLanguage(page, "Conversation", language);
        await page
          .getByRole("button", {
            name: language === "en" ? "Citation 1" : "引用 1",
            exact: true,
          })
          .click();
        await page.locator(".learn-guide").scrollIntoViewIfNeeded();
        await page.locator(".learn-guide summary").first().click();
        await capture(page, `learn-guide-${language}-${theme}-${width}`);
        const reading = new URLSearchParams(new URL(page.url()).hash.slice(1));
        const link = new URLSearchParams({
          source: reading.get("source")!,
          version: reading.get("version")!,
          start: reading.get("start")!,
          end: reading.get("end")!,
        });
        await page.evaluate((target) => {
          history.pushState(null, "", target);
          dispatchEvent(new PopStateEvent("popstate"));
        }, `/n/${nb}/learn/source?${link}`);
        await expect(page).toHaveURL(/\/n\/[^/]+#source=/);
        await expect(page.getByTestId("citation-highlight")).toHaveText(
          legacyQuote,
        );
        await capture(page, `learn-evidence-${language}-${theme}-${width}`);
      });
    }
test("inbox keyboard triage, gap decisions and watch creation", async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem("glm.language", "en"));
  await login(page);
  const nb = new URL(page.url()).pathname.split("/")[2];
  await page.locator(`a[href="/n/${nb}/learn/inbox"]`).first().click();
  const rows = page.locator(".learn-item");
  await expect(rows).toHaveCount(3);
  await rows.first().focus();
  await page.keyboard.press("j");
  await expect(rows.nth(1)).toBeFocused();
  await page.keyboard.press("a");
  await expect(rows).toHaveCount(2);
  await rows.first().focus();
  await page.keyboard.press("r");
  await expect(rows).toHaveCount(1);
  await page
    .getByRole("combobox", { name: "Show", exact: true })
    .selectOption("accepted");
  await expect(rows).toHaveCount(1);
  await page.locator(`a[href="/n/${nb}/learn/gaps"]`).first().click();
  await page
    .getByRole("button", { name: "Dismiss", exact: true })
    .first()
    .click();
  await expect(
    page.getByRole("button", { name: "Reopen", exact: true }),
  ).toBeVisible();
  await page.locator(`a[href="/n/${nb}/learn/watches"]`).first().click();
  await page.getByRole("button", { name: "Add watch", exact: true }).click();
  await page.getByLabel("Name", { exact: true }).fill("A new feed");
  await page
    .getByLabel("URL", { exact: true })
    .fill("https://example.org/new-feed");
  await page.getByRole("button", { name: "Save watch", exact: true }).click();
  await expect(page.getByText("A new feed", { exact: true })).toBeVisible();
  await navigate(page, "Conversation");
  await expect(
    page
      .locator(".source-row")
      .filter({ hasText: "高齡行人的夏季步行與休憩需求" }),
  ).toBeVisible();
});

test("learning inbox loading, empty and recoverable error states", async ({
  page,
}) => {
  await mkdir(shots, { recursive: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => {
    localStorage.setItem("glm.language", "en");
    const original = window.fetch;
    window.fetch = async (input, init) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof Request
            ? input.url
            : input.href;
      if (url.includes("/inbox?")) {
        const mode = localStorage.getItem("learn-test-state") ?? "loading";
        if (mode === "loading")
          await new Promise((resolve) => setTimeout(resolve, 1500));
        return mode === "error"
          ? new Response(
              JSON.stringify({
                title: "Temporarily unavailable",
                detail: "Try again to reload the inbox.",
              }),
              {
                status: 503,
                headers: { "Content-Type": "application/problem+json" },
              },
            )
          : Response.json({ items: [], next_cursor: null });
      }
      return original(input, init);
    };
  });
  await login(page);
  const nb = new URL(page.url()).pathname.split("/")[2];
  await page.locator(`.learn-tabs a[href="/n/${nb}/learn/inbox"]`).click();
  await expect(page.locator(".loading")).toBeVisible();
  await page.screenshot({
    path: path.join(shots, "learn-loading-en-light-390.png"),
  });
  await expect(
    page.getByText("Nothing waiting for review", { exact: true }),
  ).toBeVisible();
  await capture(page, "learn-empty-en-light-390");
  await page.evaluate(() => localStorage.setItem("learn-test-state", "error"));
  await login(page);
  await page.locator(`.learn-tabs a[href="/n/${nb}/learn/inbox"]`).click();
  await expect(page.getByRole("alert")).toContainText(
    "The request could not be completed.",
  );
  await capture(page, "learn-error-en-light-390");
  await page.evaluate(() => localStorage.setItem("learn-test-state", "empty"));
  await page.getByRole("button", { name: "Try again", exact: true }).click();
  await expect(
    page.getByText("Nothing waiting for review", { exact: true }),
  ).toBeVisible();
});

test("learning failures explain recovery and zero budgets block the forecast", async ({
  page,
}) => {
  await mkdir(shots, { recursive: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => {
    localStorage.setItem("glm.language", "en");
    const original = window.fetch;
    window.fetch = async (input, init) => {
      const response = await original(input, init);
      const url =
        typeof input === "string"
          ? input
          : input instanceof Request
            ? input.url
            : input.href;
      if (response.ok && url.includes("/learn/status")) {
        const data = await response.json();
        data.schedule = {
          paused: true,
          failures: 3,
          failure_limit: 3,
          last_error: "Connection unavailable",
        };
        data.scheduled = false;
        data.settings.enabled = false;
        return Response.json(data);
      }
      if (response.ok && url.includes("/gaps?")) {
        const data = await response.json();
        data.items[0] = {
          ...data.items[0],
          state: "open",
          search_attempts: 3,
          last_error: "Search service unavailable",
        };
        return Response.json(data);
      }
      if (response.ok && url.includes("/guide")) {
        return Response.json({
          guide: null,
          error: "Model temporarily unavailable",
        });
      }
      return response;
    };
  });
  await login(page);
  const nb = new URL(page.url()).pathname.split("/")[2];
  await page.locator(`.learn-tabs a[href="/n/${nb}/learn/gaps"]`).click();
  await expect(page.getByText("Search service unavailable")).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Search again", exact: true }),
  ).toBeVisible();
  await capture(page, "learn-gap-error-en-light-390");
  await navigate(page, "Settings");
  await expect(
    page.getByText(/Schedule paused after three failed runs/),
  ).toBeVisible();
  await page
    .getByRole("spinbutton", { name: "Model calls", exact: true })
    .fill("0");
  await expect(
    page.getByText(/Enable guides and allow model calls and tokens/),
  ).toBeVisible();
  await page
    .locator(".learn-settings")
    .evaluate((el) => el.scrollIntoView({ block: "start" }));
  await capture(page, "learn-budget-blocked-en-light-390");
  await navigate(page, "Conversation");
  await page.getByRole("button", { name: "Citation 1", exact: true }).click();
  await page.locator(".learn-guide").scrollIntoViewIfNeeded();
  await expect(page.getByText("Model temporarily unavailable")).toBeVisible();
  await expect(page.getByText(/Guide generation failed/)).toBeVisible();
  await capture(page, "learn-guide-error-en-light-390");
});
