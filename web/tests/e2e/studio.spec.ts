import { test, expect, type Page } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import { navigate, preference } from "./ui-actions";
const shots =
  process.env.GLM_SHOTS_DIR ??
  path.resolve(import.meta.dirname, "../../../.agent/shots");
const kinds = [
  "briefing",
  "study_guide",
  "faq",
  "timeline",
  "mind_map",
  "flashcards",
  "quiz",
  "comparison",
  "custom",
  "audio_overview",
  "extraction",
];
async function login(page: Page, language = "en", theme = "light") {
  await page.addInitScript(
    ({ theme, language }) => {
      localStorage.setItem("glm.theme", theme);
      localStorage.setItem("glm.language", "en");
      sessionStorage.setItem("glm.studio.lang", language);
    },
    { theme, language },
  );
  await page.goto("/");
  await page.getByLabel("Access token", { exact: true }).fill("demo");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Open", exact: true }).click();
  await navigate(page, "Studio");
  await expect(page.locator(".studio-tile")).toHaveCount(11);
  if (language === "zh-Hant") await preference(page, "繁體中文");
}
async function shot(page: Page, name: string) {
  await page.evaluate(() => document.fonts.ready);
  await expect(page.locator(".loading")).toHaveCount(0);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: path.join(shots, name + ".png"),
    animations: "disabled",
  });
}
for (const width of [1440, 768, 390])
  for (const theme of ["light", "dark"])
    for (const language of ["en", "zh-Hant"]) {
      test(`studio screens ${width} ${theme} ${language}`, async ({ page }) => {
        test.setTimeout(120000);
        await mkdir(shots, { recursive: true });
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 900,
        });
        await login(page, language, theme);
        const suffix = `${language}-${theme}-${width}`;
        await expect(page.getByTestId("studio-schedules")).toBeVisible();
        await expect(
          page.getByTestId("studio-schedules").locator(".text-danger").first(),
        ).toBeVisible();
        await shot(page, `studio-library-${suffix}`);
        await page.getByTestId("studio-schedules").scrollIntoViewIfNeeded();
        expect(
          await page.getByTestId("studio-schedules").evaluate((section) => {
            const bounds = section.getBoundingClientRect();
            return [...section.querySelectorAll("button")].every((button) => {
              const rect = button.getBoundingClientRect();
              return rect.left >= bounds.left && rect.right <= bounds.right;
            });
          }),
        ).toBe(true);
        await shot(page, `studio-schedules-${suffix}`);
        for (const [index, kind] of kinds.entries()) {
          await page.locator(".studio-tile").nth(index).click();
          await expect(page.getByRole("dialog")).toBeVisible();
          if (kind === "study_guide") {
            await expect(
              page.getByRole("button", {
                name: language === "en" ? "Generate" : "產生",
                exact: true,
              }),
            ).toBeEnabled();
            await page
              .getByLabel(
                language === "en"
                  ? "What should it focus on?"
                  : "想聚焦哪些內容？",
              )
              .fill("overbudget");
            await expect(
              page.getByTestId("studio-cost-estimate").locator(".text-danger"),
            ).toBeVisible();
          }
          if (kind === "extraction") {
            const fields = page
              .getByRole("dialog")
              .locator("textarea[required]");
            await fields.fill("Price\n Price ");
            await expect(fields).toHaveAttribute("aria-invalid", "true");
            await expect(
              page.getByRole("dialog").locator(".primary"),
            ).toBeDisabled();
            await expect(page.getByTestId("studio-cost-estimate")).toHaveCount(
              0,
            );
            await shot(page, `studio-extraction-invalid-${suffix}`);
            await fields.fill(
              Array.from({ length: 12 }, (_, i) => "價格 " + i).join("\n"),
            );
            await expect(
              page.getByTestId("studio-cost-estimate"),
            ).toBeVisible();
            await expect(
              page.getByRole("dialog").locator(".primary"),
            ).toBeEnabled();
          }
          await shot(page, `studio-${kind}-parameters-${suffix}`);
          await page
            .getByRole("dialog")
            .getByRole("button", {
              name: language === "en" ? "Close" : "關閉",
              exact: true,
            })
            .click();
          await page
            .locator(".studio-row")
            .nth(kinds.length - 1 - index)
            .click();
          await expect(page.locator(".studio-artifact")).toBeVisible();
          if (kind === "study_guide") {
            await expect(
              page.getByTestId("section-basis-concepts"),
            ).toContainText(language === "en" ? "guide units" : "來源導讀");
            await expect(
              page.getByTestId("unit-unverified").first(),
            ).toBeVisible();
          }
          if (kind === "comparison") {
            expect(
              await page
                .locator(".studio .table-scroll")
                .evaluate((el) => el.scrollWidth <= el.clientWidth),
            ).toBe(true);
          }
          if (kind === "audio_overview") {
            await expect(
              page.getByTestId("unit-unverified").first(),
            ).toBeVisible();
          }
          if (kind === "extraction") {
            await expect(page.getByRole("table")).toBeVisible();
            await expect(
              page.getByText(language === "en" ? "Incomplete" : "抽取未完成", {
                exact: true,
              }),
            ).toBeVisible();
            await expect(page.getByRole("status")).toContainText(
              language === "en" ? "invalid output" : "模型結果無效",
            );
          }
          await shot(page, `studio-${kind}-${suffix}`);
          if (kind === "quiz" || kind === "flashcards") {
            if (kind === "quiz")
              await page
                .locator('.studio-player input[type="radio"]')
                .first()
                .check();
            await page.locator(".studio-player .primary").click();
            await expect(
              page.locator(".studio-player .citation"),
            ).toBeVisible();
            await shot(page, `studio-${kind}-answer-${suffix}`);
          }
          await page.locator(".studio .panel-header button").click();
        }
        const root = await page.evaluate(() => {
          const p = location.pathname.split("/");
          return `/api/v1/notebooks/${p[2]}/artifacts`;
        });
        const response = await page.evaluate(
          async (url) => (await fetch(url)).json(),
          root,
        );
        const id = response.items[0].id;
        await page.evaluate(
          async ({ root, id }) =>
            fetch(`${root}/${id}/running`, { method: "POST" }),
          { root, id },
        );
        await page.locator("button.studio-row").last().click();
        await expect(
          page.locator('.studio-artifact [role="status"] progress'),
        ).toBeVisible();
        await shot(page, `studio-generating-${suffix}`);
        await page
          .locator(".studio-artifact")
          .getByRole("button", {
            name: language === "en" ? "Cancel generation" : "取消產生",
            exact: true,
          })
          .click();
        await expect(
          page.getByRole("button", {
            name:
              language === "en"
                ? "Resume from last checkpoint"
                : "從上次進度繼續",
          }),
        ).toBeVisible();
        await shot(page, `studio-cancelled-${suffix}`);
        await page.locator(".studio .panel-header button").click();
        await page.evaluate(
          async ({ root, id }) =>
            fetch(`${root}/${id}/fail`, { method: "POST" }),
          { root, id },
        );
        await page.locator("button.studio-row").last().click();
        await expect(
          page.locator(".studio-artifact").getByRole("alert"),
        ).toContainText(
          language === "en"
            ? "Something went wrong while completing this request."
            : "處理此請求時發生問題。",
        );
        await shot(page, `studio-failed-${suffix}`);
        await page.evaluate(
          async (url) => fetch(`${url}/_mock/empty`, { method: "POST" }),
          root,
        );
        await page
          .getByRole("button", {
            name: language === "en" ? "Delete artifact" : "刪除產出",
          })
          .click();
        await page
          .getByRole("dialog")
          .getByRole("button", {
            name: language === "en" ? "Confirm" : "確認",
            exact: true,
          })
          .click();
        await expect(
          page.getByText(
            language === "en" ? "Your studio starts here" : "從這裡開始製作",
          ),
        ).toBeVisible();
        await shot(page, `studio-empty-${suffix}`);
      });
    }
test("studio generation, citations, study controls, transcript seeking, and workspace panel", async ({
  page,
}) => {
  await login(page);
  await page.locator(".studio-tile").first().click();
  await expect(page.getByTestId("studio-cost-estimate")).toBeVisible();
  await page.getByLabel("Title (optional)").fill("My briefing");
  await page.getByLabel("Output language").selectOption("zh-Hant");
  await page.getByRole("button", { name: "Generate", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "My briefing" }),
  ).toBeVisible();
  await page.locator(".studio-artifact .citation").first().click();
  await expect(page.getByTestId("citation-highlight")).toBeVisible();
  await navigate(page, "Studio");
  await page
    .locator(".studio-row")
    .filter({ hasText: "A walk through the evidence" })
    .click();
  await page.locator("audio").evaluate(async (el) => {
    const audio = el as HTMLAudioElement;
    if (audio.readyState < 1)
      await new Promise<void>((resolve) =>
        audio.addEventListener("loadedmetadata", () => resolve(), {
          once: true,
        }),
      );
  });
  await expect(
    page.locator(".studio-transcript-line button.plain").nth(1),
  ).toBeDisabled();
  await page.locator(".studio-chapters button").nth(1).click();
  await expect
    .poll(() =>
      page
        .locator("audio")
        .evaluate((el) => (el as HTMLAudioElement).currentTime),
    )
    .toBeCloseTo(2);
  await page.getByLabel("Speed", { exact: true }).selectOption("1.5");
  expect(
    await page
      .locator("audio")
      .evaluate((el) => (el as HTMLAudioElement).playbackRate),
  ).toBe(1.5);
  await page.getByRole("button", { name: "Schedule", exact: true }).click();
  await page.getByRole("button", { name: "Save schedule" }).click();
  await page.getByRole("button", { name: "All artifacts" }).click();
  await expect(page.getByTestId("studio-schedules")).toBeVisible();
  await navigate(page, "Conversation");
  await page
    .locator(".right-pane .tabs")
    .getByRole("button", { name: "Studio", exact: true })
    .click();
  await expect(page.locator(".right-pane .studio-tile")).toHaveCount(11);
});
test("studio cancelled state at tablet width", async ({ page }) => {
  await page.setViewportSize({ width: 768, height: 900 });
  await login(page);
  const root = await page.evaluate(async () => {
    const p = location.pathname.split("/");
    return `/api/v1/notebooks/${p[2]}/artifacts`;
  });
  const response = await page.evaluate(
    async (url) => (await fetch(url)).json(),
    root,
  );
  const id = response.items[0].id;
  await page.evaluate(
    async ({ root, id }) => fetch(`${root}/${id}/cancel`, { method: "POST" }),
    { root, id },
  );
  await page.locator("button.studio-row").last().click();
  await expect(
    page.getByRole("button", { name: "Resume from last checkpoint" }),
  ).toBeVisible();
  await shot(page, "studio-cancelled-en-light-768");
  await page
    .getByRole("button", { name: "Resume from last checkpoint" })
    .click();
  await expect(page.locator(".studio-artifact .studio-actions")).toBeVisible();
});
