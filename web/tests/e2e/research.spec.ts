import { readFile } from "node:fs/promises";
import path from "node:path";
import { test, expect, type Page } from "../browser-fixtures";

const shots = process.env.GLM_SHOTS_DIR;
async function capture(page: Page, name: string) {
  await page.evaluate(() => document.fonts.ready);
  expect(
    await page.evaluate(() =>
      [
        document.documentElement,
        ...document.querySelectorAll(
          ".research,.research-body,.conversation,.dialog,.research-options,.composer",
        ),
      ].every((el) => el.scrollWidth <= el.clientWidth + 1),
    ),
  ).toBe(true);
  if (shots)
    await page.screenshot({
      path: path.join(shots, name + ".png"),
      animations: "disabled",
    });
}

async function ask(page: Page, question: string, count: number) {
  await page.locator(".composer textarea").fill(question);
  await page.locator(".composer .primary").click();
  await expect(
    page.locator('.message-assistant[data-status="completed"]'),
  ).toHaveCount(count);
}

for (const language of ["en", "zh-Hant"])
  for (const theme of ["light", "dark"]) {
    test("research demo " + language + " " + theme, async ({ page }) => {
      const zh = language === "zh-Hant";
      const prefix = "demo-" + language + "-" + theme + "-";
      const question = zh
        ? "樹蔭對步行有何幫助？"
        : "What helps 街道 stay cool?";
      const excerpt = "路口綠蔭 🌿 Shade reduces heat.";
      await page.addInitScript(
        ({ language, theme }) => {
          localStorage.setItem("glm.language", language);
          localStorage.setItem("glm.theme", theme);
        },
        { language, theme },
      );
      await page.goto("/");
      await page
        .getByLabel(zh ? "存取權杖" : "Access token", { exact: true })
        .fill("demo");
      await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
      // Seed a second notebook through the same development worker as the UI.
      const base = "/api/v1/notebooks/reading";
      await page.evaluate(
        async ({ base, excerpt }) => {
          for (const [suffix, body] of [
            ["/init", { title: "Field notes" }],
            ["/sources", { kind: "text", title: "Walk", text: excerpt }],
          ] as const) {
            const result = await fetch(base + suffix, {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
                "X-GLM-Request": "1",
              },
              body: JSON.stringify(body),
            });
            if (!result.ok) throw Error(suffix + " " + result.status);
          }
        },
        { base, excerpt },
      );
      await page
        .getByRole("button", { name: zh ? "登入" : "Sign in", exact: true })
        .click();
      await page
        .getByRole("link", {
          name: zh ? "跨筆記本提問" : "Ask across notebooks",
        })
        .click();
      await expect
        .poll(() =>
          page.evaluate(
            async (base) =>
              (await (await fetch(base + "/sources")).json()).items[0]?.status,
            base,
          ),
        )
        .toBe("ready");
      await ask(page, question, 1);
      await expect(page.locator(".citation")).toHaveCount(2);
      expect(new URL(page.url()).hash).toBe("");
      await page.getByRole("checkbox", { name: /archive/ }).check();
      await page
        .getByRole("combobox", {
          name: zh ? "對話儲存位置" : "Save conversation in",
        })
        .selectOption("reading");
      await ask(page, question, 1);
      const id = new URLSearchParams(new URL(page.url()).hash.slice(1)).get(
        "research",
      );
      expect(id).toBeTruthy();
      await expect(page.locator(".research-coverage")).toContainText(
        zh ? "僅搜尋部分筆記本" : "Incomplete coverage",
      );
      await page
        .getByRole("button", { name: zh ? "重新命名" : "Rename", exact: true })
        .click();
      const title = "街道 / Streets";
      await page
        .getByRole("textbox", { name: zh ? "對話標題" : "Conversation title" })
        .fill(title);
      await page
        .getByRole("button", { name: zh ? "儲存" : "Save", exact: true })
        .click();
      await expect(page.locator(".research-title")).toHaveText(title);
      await capture(page, prefix + "1440");
      const downloaded = page.waitForEvent("download", { timeout: 5000 });
      await page.locator("a[download]").click();
      const download = await downloaded;
      const md = await readFile(await download.path(), "utf8");
      expect(md).toContain("# " + title);
      expect(md).toContain("> " + excerpt);
      await page.setViewportSize({ width: 768, height: 900 });
      await page.locator(".research .panel-header button.plain").click();
      await page
        .getByRole("combobox", {
          name: zh ? "已儲存的研究對話" : "Saved research",
        })
        .selectOption(id!);
      await expect(page.locator(".message-assistant")).toHaveCount(1);
      await ask(page, zh ? "還有什麼？" : "And the crossing?", 2);
      await capture(page, prefix + "768");
      await page.setViewportSize({ width: 390, height: 844 });
      await page.locator(".citation").first().click();
      await expect(page.getByTestId("citation-highlight")).toHaveText(excerpt);
      await capture(page, prefix + "390-passage");
      await page.keyboard.press("Escape");
      await page.locator(".research-mobile").click();
      await expect(
        page.getByRole("checkbox", { name: /archive/ }),
      ).toBeChecked();
      await capture(page, prefix + "390");
      await page
        .getByRole("button", { name: zh ? "刪除" : "Delete", exact: true })
        .click();
      await page
        .getByRole("button", { name: zh ? "確認" : "Confirm", exact: true })
        .click();
      await expect(page.locator(".research-title")).toHaveCount(0);
      await expect
        .poll(() =>
          page.evaluate(
            async (url) => (await fetch(url)).status,
            base + "/research/threads/" + id,
          ),
        )
        .toBe(404);
    });
  }
