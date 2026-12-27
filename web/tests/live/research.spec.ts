/** Run through test_research_browser, which owns three isolated Oracle schemas. */
import { test, expect, type Page } from "../browser-fixtures";
import path from "node:path";

const question = "太陽能板電池儲能系統 Solar battery";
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
async function send(page: Page, text: string, count: number) {
  await page.locator(".composer textarea").fill(text);
  await page.locator(".composer .primary").click();
  await expect(
    page.locator('.message-assistant[data-status="completed"]'),
  ).toHaveCount(count);
}
test.skip(
  !process.env.GLM_RESEARCH_BROWSER,
  "Run via the three-notebook research fixture",
);
test("research across notebooks @live", async ({ page }) => {
  const signIn = await page.request.post("/api/v1/session", {
    headers: { "X-GLM-Request": "1" },
    data: { token: process.env.GLM_RESEARCH_TEST_OWNER },
  });
  expect(signIn.ok()).toBeTruthy();
  await page.addInitScript(() => {
    localStorage.setItem("glm.language", "en");
    localStorage.setItem("glm.theme", "light");
  });
  await page.goto("/");
  await page.getByRole("link", { name: "Ask across notebooks" }).click();
  await expect(
    page.getByRole("heading", { name: "Ask across notebooks" }),
  ).toBeVisible();
  await expect(
    page.getByRole("combobox", { name: "Answer model" }),
  ).toHaveValue("fake");
  await capture(page, "research-new-1440");
  await send(page, question, 1);
  const base = "/api/v1/notebooks/third/research/threads";
  const empty = await page.request.get(base);
  expect((await empty.json()).items).toEqual([]);
  await page.getByRole("checkbox", { name: /third/ }).uncheck();
  await page
    .getByRole("combobox", { name: "Save conversation in" })
    .selectOption("third");
  await expect(page.getByRole("checkbox", { name: /third/ })).not.toBeChecked();
  await send(page, question, 1);
  const answer = page.locator(".message-assistant").first();
  await expect(answer.locator(".citation")).toHaveCount(2);
  await expect(answer.locator(".research-coverage")).toContainText("second");
  await expect(answer.locator(".research-coverage")).not.toContainText("third");
  const hash = new URLSearchParams(new URL(page.url()).hash.slice(1));
  expect(hash.get("store")).toBe("third");
  const thread = base + "/" + hash.get("research");
  const items = (await (await page.request.get(thread + "/messages")).json())
    .items;
  const c = items[1].citations.find(
    (c: { notebook: string }) => c.notebook === "second",
  );
  await page.getByRole("button", { name: "Rename", exact: true }).click();
  await page
    .getByRole("textbox", { name: "Conversation title" })
    .fill("能源研究 / Energy");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.locator(".research-title")).toHaveText("能源研究 / Energy");
  await expect(page.getByRole("link", { name: "Export" })).toHaveAttribute(
    "href",
    thread + "/export",
  );
  await capture(page, "research-saved-1440");
  await answer.getByRole("button", { name: "Citation " + c.marker }).click();
  await expect(page.getByTestId("citation-highlight")).toHaveText(c.quote);
  await capture(page, "research-source-1440");
  await page.keyboard.press("Escape");
  await send(page, "那它的電池呢？", 2);
  await page.reload();
  await expect(page.locator(".message-assistant")).toHaveCount(2);
  await page.setViewportSize({ width: 768, height: 900 });
  await capture(page, "research-saved-768");
  await page.locator(".composer textarea").fill("Solar battery");
  await page.locator(".composer .primary").click();
  await expect(
    page.locator('.message-assistant[data-status="streaming"]'),
  ).toBeVisible();
  await page.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(
    page.locator('.message-assistant[data-status="cancelled"]'),
  ).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await capture(page, "research-light-390");
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.getByRole("button", { name: "Notebook menu" }).click();
  await page.getByRole("menuitemradio", { name: "Dark", exact: true }).click();
  await page.getByRole("button", { name: "Notebook menu" }).click();
  await page.getByRole("menuitemradio", { name: "繁體中文" }).click();
  await capture(page, "research-dark-1440");
  await page.setViewportSize({ width: 768, height: 900 });
  await capture(page, "research-dark-768");
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(
    page.getByRole("heading", { name: "跨筆記本提問" }),
  ).toBeVisible();
  await page.locator(".conversation").evaluate((el) => (el.scrollTop = 0));
  await capture(page, "research-saved-390");
  await page.getByRole("button", { name: "選項" }).click();
  await expect(
    page.getByRole("dialog").getByRole("combobox", { name: "對話儲存位置" }),
  ).toHaveValue("third");
  await capture(page, "research-options-390");
  await page.getByRole("button", { name: "完成", exact: true }).click();
  const purged = await page.request.delete(
    `/api/v1/notebooks/second/sources/${c.source_id}?purge=true`,
    { headers: { "X-GLM-Request": "1" } },
  );
  expect(purged.status()).toBe(204);
  const check = page.waitForResponse((res) =>
    res.url().includes("/" + c.source_id + "/content?"),
  );
  await answer
    .locator(".citation")
    .filter({ hasText: String(c.marker) })
    .click();
  expect((await check).status()).toBe(404);
  await expect(page.locator(".research-passage")).toContainText(
    "無法核對原文段落",
  );
  await expect(page.locator(".research-passage blockquote")).toHaveText(
    c.quote,
  );
  await capture(page, "research-history-390");
  await page.keyboard.press("Escape");
  await send(page, "Solar battery", 3);
  await page.getByRole("button", { name: "選項" }).click();
  await page.getByRole("button", { name: "刪除", exact: true }).click();
  await page.getByRole("button", { name: "確認", exact: true }).click();
  await expect
    .poll(async () => (await page.request.get(thread)).status())
    .toBe(404);

  // A notebook that has disappeared since the conversation was started.
  const stale = await page.request.post(base, {
    headers: { "X-GLM-Request": "1" },
    data: {
      title: "Stored research",
      selection: { notebooks: ["test", "removed"] },
    },
  });
  expect(stale.status()).toBe(201);
  const oldId = (await stale.json()).id;
  await page.goto("/");
  await page.goto("/research#store=third&research=" + oldId);
  await expect(page.locator(".research-title")).toHaveText("Stored research");
  await send(page, question, 1);
  await expect(page.locator(".research-coverage")).toContainText(
    "Incomplete coverage",
  );
  await expect(page.locator(".research-coverage")).toContainText("removed");
  await page.locator(".research-coverage").scrollIntoViewIfNeeded();
  await capture(page, "research-partial-390");
});

test.afterEach(async ({ page }, info) => {
  if (shots && info.status === "failed")
    await page.screenshot({ path: path.join(shots, "research-failed.png") });
});
