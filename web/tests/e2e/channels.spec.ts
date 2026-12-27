import { test, expect, type Page } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";
const shots =
  process.env.GLM_SHOTS_DIR ??
  path.resolve(process.cwd(), "../.agent/shots");
async function open(page: Page, language = "en") {
  await page.goto("/n/urban/settings");
  await page
    .getByLabel(language === "en" ? "Access token" : "存取權杖", {
      exact: true,
    })
    .fill("demo-owner");
  await page
    .getByRole("button", {
      name: language === "en" ? "Sign in" : "登入",
      exact: true,
    })
    .click();
  await page.locator(".channels-section").scrollIntoViewIfNeeded();
  await expect(page.locator(".channels-table")).toBeVisible();
}
async function capture(page: Page, name: string) {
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
}
for (const width of [1440, 768, 390])
  for (const theme of ["light", "dark"])
    for (const language of ["en", "zh-Hant"]) {
      test(`channels screens ${width} ${theme} ${language}`, async ({
        page,
      }) => {
        await mkdir(shots, { recursive: true });
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 900,
        });
        await page.addInitScript(
          ({ theme, language }) => {
            localStorage.setItem("glm.theme", theme);
            localStorage.setItem("glm.language", language);
          },
          { theme, language },
        );
        await open(page, language);
        const suffix = `${theme}-${language}-${width}`;
        await page
          .locator(".channels-section")
          .evaluate((el) => el.scrollIntoView({ block: "start" }));
        await capture(page, `channels-${suffix}`);
        const label = language === "en" ? "Create pairing code" : "建立配對碼";
        await page
          .locator(".channels-section")
          .getByRole("button", { name: label, exact: true })
          .click();
        await capture(page, `channels-pair-${suffix}`);
        await page
          .getByRole("dialog")
          .getByRole("button", { name: label, exact: true })
          .click();
        await expect(page.locator(".channels-code")).toContainText(
          "/pair demo-once",
        );
        await capture(page, `channels-code-${suffix}`);
        await page.keyboard.press("Escape");
        await page
          .locator(".channels-section")
          .getByRole("button", {
            name: language === "en" ? "Bind chat ID" : "綁定聊天室 ID",
            exact: true,
          })
          .click();
        await capture(page, `channels-bind-${suffix}`);
        await page.keyboard.press("Escape");
        await page
          .locator(".channels-section")
          .getByRole("button", {
            name: language === "en" ? "Unbind" : "解除綁定",
            exact: true,
          })
          .first()
          .click();
        await capture(page, `channels-unbind-${suffix}`);
      });
    }
test("channels manage roles, test delivery, bind, and unbind on tablet", async ({
  page,
}) => {
  await page.setViewportSize({ width: 768, height: 900 });
  await open(page);
  const section = page.locator(".channels-section");
  await section.getByRole("button", { name: "Check connections" }).click();
  await expect(section.getByText("Connected", { exact: true })).toHaveCount(2);
  await section
    .getByLabel("Access for 研究小組 · Research group")
    .selectOption("reader");
  await expect(
    section.getByLabel("Access for 研究小組 · Research group"),
  ).toHaveValue("reader");
  await section.getByRole("button", { name: "Send test" }).first().click();
  await expect(
    page.getByText("Test notification queued. The worker will deliver it."),
  ).toBeVisible();
  await expect(
    section.getByRole("button", { name: "Send test" }).last(),
  ).toBeEnabled();
  await section.getByRole("button", { name: "Bind chat ID" }).click();
  await page
    .getByRole("dialog")
    .getByLabel("Chat ID", { exact: true })
    .fill("chat-321");
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Bind chat ID" })
    .click();
  const row = section.getByRole("row").filter({
    has: page.getByRole("cell").filter({
      has: page.locator("strong").filter({ hasText: "chat-321" }),
    }),
  });
  await expect(row).toBeVisible();
  await row.getByRole("button", { name: "Unbind" }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Confirm" })
    .click();
  await expect(row).toHaveCount(0);
  await capture(page, "channels-tablet");
});

for (const state of ["empty", "error", "denied", "loading"]) {
  test(`channels ${state} state`, async ({ page }) => {
    await page.goto("/");
    await page.getByLabel("Access token", { exact: true }).fill("demo-owner");
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await page.evaluate(async (state) => {
      const path = "/src/features/channels/mock.ts";
      const fixture = await import(/* @vite-ignore */ path);
      fixture.setChannelScenario(state);
    }, state);
    await page.getByRole("link", { name: "Open", exact: true }).click();
    await page.getByRole("link", { name: "Settings", exact: true }).click();
    const section = page.locator(".channels-section");
    await section.scrollIntoViewIfNeeded();
    if (state === "empty")
      await expect(
        section.getByText("No bot accounts configured"),
      ).toBeVisible();
    if (state === "error")
      await expect(section.getByRole("alert")).toContainText(
        "Something went wrong while completing this request.",
      );
    if (state === "denied")
      await expect(
        section.getByText("Only the notebook owner can manage channels."),
      ).toBeVisible();
    if (state === "loading")
      await expect(section.getByRole("status")).toBeVisible();
    await expect(
      section.getByRole("button", { name: "Create pairing code" }),
    ).toBeDisabled();
    await capture(page, `channels-${state}`);
  });
}
