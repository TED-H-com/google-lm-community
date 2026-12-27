import { test, expect, type Page } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";
const shots =
  process.env.GLM_SHOTS_DIR ??
  path.resolve(process.cwd(), "../.agent/shots");
async function signIn(page: Page, language: string, target = "/") {
  await page.goto(target);
  await page
    .getByLabel(language === "en" ? "Access token" : "存取權杖", {
      exact: true,
    })
    .fill("demo");
  await page
    .getByRole("button", {
      name: language === "en" ? "Sign in" : "登入",
      exact: true,
    })
    .click();
}
async function capture(page: Page, name: string) {
  await page.evaluate(() => document.fonts.ready);
  await expect(page.locator(".loading")).toHaveCount(0);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: path.join(shots, `${name}.png`),
    animations: "disabled",
  });
}
for (const width of [1440, 390])
  for (const theme of ["light", "dark"])
    for (const language of ["en", "zh-Hant"]) {
      test(`connect ${width} ${theme} ${language}`, async ({
        page,
        context,
      }) => {
        await mkdir(shots, { recursive: true });
        await context.grantPermissions(["clipboard-read", "clipboard-write"]);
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
        await signIn(page, language, "/n/urban/settings");
        const section = page.locator("#connect");
        await expect(section.locator("pre")).toContainText("claude mcp add");
        await section.evaluate((el) => el.scrollIntoView({ block: "start" }));
        const suffix = `${theme}-${language}-${width}`;
        await capture(page, `connect-${suffix}`);
        await section.getByRole("button").click();
        expect(
          await page.evaluate(() => navigator.clipboard.readText()),
        ).toContain("claude mcp add");
        await page
          .getByRole("button", {
            name: language === "en" ? "Close" : "關閉",
            exact: true,
          })
          .click();
        for (const client of [
          "claude-desktop",
          "cursor",
          "codex",
          "joplin",
          "curl",
        ]) {
          await section.locator("select").selectOption(client);
          await expect(section.locator("pre")).toContainText(
            client === "joplin"
              ? "Model: urban"
              : client === "codex"
                ? "bearer_token_env_var"
                : client === "curl"
                  ? "/v1/chat/completions"
                  : "mcpServers",
          );
          expect(
            await page.evaluate(
              () => document.documentElement.scrollWidth <= innerWidth,
            ),
          ).toBe(true);
        }
        await section.locator("select").selectOption("joplin");
        await section.evaluate((el) => el.scrollIntoView({ block: "start" }));
        await capture(page, `connect-joplin-${suffix}`);
        // A link written with a passage id (answers given to other tools used to carry one)
        // opens the notebook's source viewer on that passage.
        await signIn(page, language, "/n/urban/passage?chunk_id=fixture");
        await expect(page).toHaveURL(/\/n\/urban#source=/);
        await expect(page.getByTestId("citation-highlight")).toHaveText(
          "樹蔭可降低行人感受到的熱負荷，應優先串連步行路線與大眾運輸節點。",
        );
        await capture(page, `connect-passage-${suffix}`);
      });
    }
test("connect tablet layout", async ({ page }) => {
  await page.setViewportSize({ width: 768, height: 900 });
  await page.addInitScript(() => localStorage.setItem("glm.language", "en"));
  await signIn(page, "en", "/n/urban/settings");
  await expect(page.locator("#connect pre")).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
});
