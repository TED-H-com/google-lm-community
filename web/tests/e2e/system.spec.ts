import { test, expect, type Page } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";

const shots =
  process.env.GLM_SHOTS_DIR ??
  path.resolve(process.cwd(), "../.agent/shots");

async function signIn(page: Page, language: string, target = "/n/urban/settings") {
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

for (const width of [1440, 390]) {
  for (const theme of ["light", "dark"]) {
    for (const language of ["en", "zh-Hant"]) {
      test(`system ${width} ${theme} ${language}`, async ({ page }) => {
        await mkdir(shots, { recursive: true });
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 900,
        });
        await page.addInitScript(
          ({ theme, language }) => {
            localStorage.setItem("glm.theme", theme);
            localStorage.setItem("glm.language", language);
            localStorage.setItem("glm.mock.doctor", "healthy");
          },
          { theme, language },
        );
        await signIn(page, language);

        const section = page.locator("#system");
        await expect(section).toBeVisible();
        await expect(section).toContainText(
          language === "en" ? "All checks passed" : "所有檢查正常",
        );
        await expect(section).toContainText("ef37b90");
        await expect(section).toContainText("v93");
        await expect(section).toContainText(".glma");
        await section.evaluate((el) => el.scrollIntoView({ block: "start" }));

        const suffix = `${theme}-${language}-${width}`;
        await capture(page, `system-healthy-${suffix}`);

        const recheckLabel = language === "en" ? "Check again" : "重新檢查";

        await page.evaluate(() =>
          localStorage.setItem("glm.mock.doctor", "failing_db"),
        );
        await section.getByRole("button", { name: recheckLabel }).click();
        await expect(section).toContainText(
          language === "en" ? "Attention required" : "需要注意",
        );
        await expect(section).toContainText(
          language === "en" ? "Unknown" : "無法取得",
        );
        await expect(section).not.toContainText("0 / 0");
        await expect(section).not.toContainText("0 B");
        await expect(section.locator(".system-action").first()).toContainText(
          "glm doctor",
        );
        await section.evaluate((el) => el.scrollIntoView({ block: "start" }));
        await capture(page, `system-failing-db-${suffix}`);

        await page.evaluate(() =>
          localStorage.setItem("glm.mock.doctor", "no_worker"),
        );
        await section.getByRole("button", { name: recheckLabel }).click();
        await expect(section.locator(".system-action").first()).toContainText(
          "glm service restart",
        );
        await section.evaluate((el) => el.scrollIntoView({ block: "start" }));
        await capture(page, `system-no-worker-${suffix}`);
      });
    }
  }
}

test("system tablet layout", async ({ page }) => {
  await page.setViewportSize({ width: 768, height: 900 });
  await page.addInitScript(() => {
    localStorage.setItem("glm.language", "en");
    localStorage.setItem("glm.mock.doctor", "healthy");
  });
  await signIn(page, "en");
  const section = page.locator("#system");
  await expect(section).toBeVisible();
  await expect(section).toContainText("All checks passed");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
});

test("system section is hidden for notebook token sessions", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.addInitScript(() => {
    localStorage.setItem("glm.language", "en");
    const origFetch = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.toString()
            : input.url;
      if (url.endsWith("/api/v1/session")) {
        return new Response(
          JSON.stringify({
            authenticated: true,
            auth_disabled: false,
            actor: "token:urban",
            notebook: "urban",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return origFetch(input, init);
    };
  });
  await page.goto("/n/urban/settings");
  await expect(page.locator(".settings-page")).toBeVisible();
  await expect(page.locator("#system")).toHaveCount(0);
});

