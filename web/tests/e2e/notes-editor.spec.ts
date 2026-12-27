import { test, expect, type Page } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import { preference } from "./ui-actions";
const shots =
  process.env.GLM_SHOTS_DIR ??
  path.resolve(process.cwd(), "../.agent/shots");
async function login(page: Page) {
  await page.goto("/");
  await page.getByLabel("Access token", { exact: true }).fill("demo");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Open", exact: true }).click();
  // Below 768 pixels the notebook's navigation lives in the notebook menu.
  if (page.viewportSize()!.width < 768) {
    await page
      .getByRole("button", { name: "Notebook menu", exact: true })
      .click();
    await page.getByRole("menuitem", { name: "Notes", exact: true }).click();
  } else
    await page
      .locator(".app-header")
      .getByRole("link", { name: "Notes", exact: true })
      .click();
}
async function openNote(page: Page) {
  await page
    .locator(".note-row")
    .filter({ hasText: "研究方向與待確認事項" })
    .click();
  await expect(
    page.getByRole("textbox", { name: "Note content", exact: true }),
  ).toBeVisible();
}
async function stored(page: Page) {
  return page.evaluate(async () => {
    const list = await (await fetch("/api/v1/notebooks/urban/notes")).json();
    const note = list.items.find(
      (n: { title: string }) => n.title === "研究方向與待確認事項",
    );
    return (await fetch(`/api/v1/notebooks/urban/notes/${note.id}`)).json();
  });
}
test("opening is read-only; edit, slash, citation, quote and autosave store Markdown", async ({
  page,
}) => {
  let writes = 0;
  page.on("request", (r) => {
    if (r.method() === "PUT" && r.url().endsWith("/text")) writes++;
  });
  await login(page);
  await openNote(page);
  await page.waitForTimeout(900);
  expect(writes).toBe(0);
  const editor = page.getByRole("textbox", {
    name: "Note content",
    exact: true,
  });
  await editor.fill("English and 臺灣 😀𠮷");
  await expect
    .poll(async () => (await stored(page)).text)
    .toContain("English and 臺灣 😀𠮷");
  await editor.press("End");
  await editor.press("Enter");
  await editor.press("/");
  await expect(page.locator(".milkdown-slash-menu")).toBeVisible();
  await page
    .locator(".milkdown-slash-menu")
    .getByText("Insert citation", { exact: true })
    .click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Search sources and passages").fill("shade");
  await dialog.getByRole("button", { name: "Search", exact: true }).click();
  await dialog.locator(".note-passage-result").click();
  await expect(page.locator("[data-note-citation]")).toHaveCount(1);
  await editor.press("Control+End");
  await editor.press("Enter");
  await editor.press("/");
  await page
    .locator(".milkdown-slash-menu")
    .getByText("Quote in note", { exact: true })
    .click();
  await dialog.getByLabel("Search sources and passages").fill("shade");
  await dialog.getByRole("button", { name: "Search", exact: true }).click();
  await dialog.locator(".note-passage-result").click();
  await expect(page.locator("[data-note-passage]")).toHaveCount(1);
  await expect.poll(async () => (await stored(page)).text).toContain("> 樹蔭");
  await expect
    .poll(async () => (await stored(page)).text)
    .toContain("/n/urban/passage?source=");
  await page.locator("[data-note-citation]").first().click();
  await expect(page.getByTestId("citation-highlight")).toHaveText(
    "樹蔭可降低行人感受到的熱負荷，應優先串連步行路線與大眾運輸節點。",
  );
});
test("managed notes have a reading view and no editable body", async ({
  page,
}) => {
  await login(page);
  await page.locator(".note-row").filter({ hasText: "外部訪談筆記" }).click();
  await expect(page.getByText("Edit this note in Joplin")).toBeVisible();
  await expect(page.locator("[contenteditable=true]")).toHaveCount(0);
  await expect(page.getByLabel("Title", { exact: true })).toHaveAttribute(
    "readonly",
  );
});
for (const choice of ["Keep mine", "Take theirs", "Keep both"])
  test(`two tabs resolve ${choice}`, async ({ page, context }) => {
    await login(page);
    await openNote(page);
    const second = await context.newPage();
    await login(second);
    await openNote(second);
    // Keep the second tab's stale base while the first saves.
    await page
      .getByRole("textbox", { name: "Note content", exact: true })
      .fill("First tab text");
    await expect
      .poll(async () => (await stored(page)).text)
      .toContain("First tab text");
    await second
      .getByRole("textbox", { name: "Note content", exact: true })
      .fill("Second tab text");
    await expect(
      second.getByRole("dialog", { name: "This note changed elsewhere" }),
    ).toBeVisible();
    await second.getByRole("button", { name: choice, exact: true }).click();
    await expect(
      second.getByRole("dialog", { name: "This note changed elsewhere" }),
    ).not.toBeVisible();
    if (choice === "Take theirs")
      await expect(
        second.getByRole("textbox", { name: "Note content", exact: true }),
      ).toContainText("First tab text");
    else if (choice === "Keep mine")
      await expect
        .poll(async () => (await stored(second)).text)
        .toContain("Second tab text");
    else
      expect(
        await second.evaluate(async () => {
          const result = await (
            await fetch("/api/v1/notebooks/urban/notes")
          ).json();
          return result.items.filter(
            (n: { title: string }) => n.title === "研究方向與待確認事項",
          ).length;
        }),
      ).toBe(2);
    await second.close();
  });
test("failed autosave keeps the draft and retries", async ({ page }) => {
  await login(page);
  await openNote(page);
  await page.evaluate(() => {
    const original = window.fetch;
    let fail = true;
    window.fetch = (input, init) => {
      if (fail && init?.method === "PUT") {
        fail = false;
        return Promise.reject(new TypeError("Offline test"));
      }
      return original(input, init);
    };
  });
  await page
    .getByRole("textbox", { name: "Note content", exact: true })
    .fill("Retained after network failure");
  await expect(
    page.getByText("Offline · changes are still in this tab"),
  ).toBeVisible();
  await page.getByRole("button", { name: "Try again", exact: true }).click();
  await expect
    .poll(async () => (await stored(page)).text)
    .toContain("Retained after network failure");
});
for (const language of ["en", "zh-Hant"])
  for (const theme of ["light", "dark"])
    for (const width of [1440, 390])
      test(`notes screenshots ${language} ${theme} ${width}`, async ({
        page,
      }) => {
        await mkdir(shots, { recursive: true });
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 900,
        });
        await login(page);
        const zh = language === "zh-Hant";
        if (zh) await preference(page, "繁體中文");
        await preference(
          page,
          zh
            ? { light: "淺色", dark: "深色" }[theme]!
            : { light: "Light", dark: "Dark" }[theme]!,
          zh ? "筆記本選單" : "Notebook menu",
        );
        await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
        await page.screenshot({
          animations: "disabled",
          path: `${shots}/notes-list-${language}-${theme}-${width}.png`,
        });
        await page
          .locator(".note-row")
          .filter({ hasText: "研究方向與待確認事項" })
          .click();
        await expect(page.locator(".ProseMirror")).toBeVisible();
        await page.screenshot({
          animations: "disabled",
          path: `${shots}/notes-editor-${language}-${theme}-${width}.png`,
        });
        await page
          .getByRole("button", {
            name: language === "en" ? "Insert citation" : "插入引用",
            exact: true,
          })
          .click();
        await page.screenshot({
          animations: "disabled",
          path: `${shots}/notes-insert-${language}-${theme}-${width}.png`,
        });
        const dialog = page.getByRole("dialog");
        await dialog
          .getByLabel(
            language === "en"
              ? "Search sources and passages"
              : "搜尋來源與段落",
          )
          .fill("shade");
        await dialog
          .getByRole("button", {
            name: language === "en" ? "Search" : "搜尋",
            exact: true,
          })
          .click();
        await dialog.locator(".note-passage-result").click();
        await page.locator("[data-note-citation]").first().click();
        await expect(page.getByTestId("citation-highlight")).toBeVisible();
        await page.screenshot({
          animations: "disabled",
          path: `${shots}/notes-passage-${language}-${theme}-${width}.png`,
        });
        await page
          .getByRole("dialog")
          .getByRole("button", {
            name: language === "en" ? "Close" : "關閉",
            exact: true,
          })
          .click();
        await page
          .getByRole("button", {
            name: language === "en" ? "Back" : "返回",
            exact: true,
          })
          .click();
        await page
          .locator(".note-row")
          .filter({ hasText: "外部訪談筆記" })
          .click();
        await expect(
          page.getByText(
            language === "en"
              ? "Edit this note in Joplin"
              : "請在 Joplin 編輯此筆記",
          ),
        ).toBeVisible();
        await page.screenshot({
          animations: "disabled",
          path: `${shots}/notes-managed-${language}-${theme}-${width}.png`,
        });
        expect(
          await page.evaluate(
            () => document.documentElement.scrollWidth <= innerWidth,
          ),
        ).toBe(true);
      });

test("composition, to-dos, tables, code, math and translated editor chrome", async ({
  page,
}) => {
  await login(page);
  await openNote(page);
  await preference(page, "繁體中文");
  const editor = page.getByRole("textbox", { name: "筆記內容", exact: true });
  await expect(editor).toBeVisible();
  await editor.fill("");
  await editor.dispatchEvent("compositionstart", { data: "" });
  await editor.evaluate((el) => {
    el.textContent = "/";
    el.dispatchEvent(
      new InputEvent("input", {
        data: "/",
        inputType: "insertCompositionText",
        isComposing: true,
        bubbles: true,
      }),
    );
  });
  await page.waitForTimeout(100);
  await expect(page.locator(".milkdown-slash-menu")).not.toBeVisible();
  await editor.evaluate((el) => {
    el.textContent = "繁體中文輸入 😀𠮷";
    el.dispatchEvent(
      new InputEvent("input", {
        data: "繁體中文輸入 😀𠮷",
        inputType: "insertCompositionText",
        isComposing: true,
        bubbles: true,
      }),
    );
  });
  await editor.dispatchEvent("compositionend", { data: "繁體中文輸入 😀𠮷" });
  await expect
    .poll(async () => (await stored(page)).text)
    .toContain("繁體中文輸入 😀𠮷");
  for (const [label, selector] of [
    ["待辦清單", ".unchecked"],
    ["表格", "table:visible"],
    ["程式碼", ".cm-editor"],
    ["數學公式", ".cm-editor"],
  ]) {
    await page.getByRole("button", { name: "Markdown", exact: true }).click();
    await page.getByLabel("筆記內容", { exact: true }).fill("");
    await page.getByRole("button", { name: "區塊", exact: true }).click();
    await editor.click();
    await editor.press("/");
    await expect(page.locator(".milkdown-slash-menu")).not.toContainText(
      "Heading",
    );
    await page
      .locator(".milkdown-slash-menu")
      .getByText(label, { exact: true })
      .click();
    await expect(page.locator(selector).first()).toBeVisible();
    if (label === "程式碼") {
      await expect(page.locator(".milkdown-code-block")).toContainText("複製");
      await page.locator(".cm-content").click();
      await page.keyboard.press("Control+f");
      await expect(
        page.getByPlaceholder("尋找", { exact: true }),
      ).toBeVisible();
    }
  }
});

test("attachments stay out of sources and notebook answers mark the note derived", async ({
  page,
}) => {
  await login(page);
  await openNote(page);
  const count = await page.evaluate(
    async () =>
      (await (await fetch("/api/v1/notebooks/urban/sources")).json()).items
        .length,
  );
  await page.locator(".note-tools input[type=file]").setInputFiles({
    name: "pixel.png",
    mimeType: "image/png",
    buffer: Buffer.from(
      "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8XcAAAAASUVORK5CYII=",
      "base64",
    ),
  });
  await expect
    .poll(async () => (await stored(page)).text)
    .toContain("/notes/attachments/");
  expect(
    await page.evaluate(
      async () =>
        (await (await fetch("/api/v1/notebooks/urban/sources")).json()).items
          .length,
    ),
  ).toBe(count);
  await page
    .getByRole("button", { name: "Ask the notebook here", exact: true })
    .click();
  const dialog = page.getByRole("dialog");
  await dialog
    .getByLabel("Question", { exact: true })
    .fill("What supports continuous shade?");
  await dialog
    .getByRole("button", { name: "Ask the notebook here", exact: true })
    .click();
  await expect
    .poll(async () => (await stored(page)).provenance)
    .toBe("derived");
  await expect(page.locator(".note-writing")).toContainText(
    "Written by a model",
  );
  await expect(page.locator(".note-writing")).not.toContainText("glm:derived");
});

test("copy a source passage and paste it as a quoted block", async ({
  page,
  context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await login(page);
  await openNote(page);
  await page
    .getByRole("button", { name: "Insert citation", exact: true })
    .click();
  let dialog = page.getByRole("dialog");
  await dialog.getByLabel("Search sources and passages").fill("shade");
  await dialog.getByRole("button", { name: "Search", exact: true }).click();
  await dialog.locator(".note-passage-result").click();
  await page.locator("[data-note-citation]").click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Quote in note", exact: true })
    .click();
  dialog = page.getByRole("dialog").last();
  await dialog
    .getByRole("button", { name: "Copy quoted passage", exact: true })
    .click();
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Close", exact: true })
    .click();
  const editor = page.getByRole("textbox", {
    name: "Note content",
    exact: true,
  });
  await editor.click();
  await editor.press("Control+End");
  await editor.press("Enter");
  await editor.press("Control+V");
  await expect(page.locator("[data-note-passage]")).toHaveCount(1);
  await expect.poll(async () => (await stored(page)).text).toContain("> 樹蔭");
});

test("hiding the tab flushes the latest edit immediately", async ({ page }) => {
  await login(page);
  await openNote(page);
  await page
    .getByRole("textbox", { name: "Note content", exact: true })
    .fill("Latest text before tab hide 😀𠮷");
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "hidden",
    });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await expect
    .poll(async () => (await stored(page)).text, { timeout: 2000 })
    .toContain("Latest text before tab hide 😀𠮷");
});

test("switching notes retains a draft when saving fails", async ({ page }) => {
  await login(page);
  await openNote(page);
  await page.evaluate(() => {
    const original = window.fetch;
    window.fetch = (input, init) =>
      init?.method === "PUT"
        ? Promise.reject(new TypeError("Offline test"))
        : original(input, init);
  });
  await page
    .getByRole("textbox", { name: "Note content", exact: true })
    .fill("Keep my unsaved draft");
  await page.locator(".note-row").filter({ hasText: "外部訪談筆記" }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Cancel", exact: true })
    .click();
  await expect(
    page.getByRole("textbox", { name: "Note content", exact: true }),
  ).toContainText("Keep my unsaved draft");
  await expect(page.getByText("Edit this note in Joplin")).toHaveCount(0);
});

test("workspace panel replacement recovers an offline draft", async ({
  page,
}) => {
  await login(page);
  await page.getByRole("link", { name: "Conversation", exact: true }).click();
  await openNote(page);
  await page.evaluate(() => {
    const original = window.fetch;
    window.fetch = (input, init) =>
      init?.method === "PUT"
        ? Promise.reject(new TypeError("Offline test"))
        : original(input, init);
  });
  await page
    .getByRole("textbox", { name: "Note content", exact: true })
    .fill("Recover this panel draft");
  await page.getByRole("button", { name: "Citation 1", exact: true }).click();
  await expect(page.getByTestId("citation-highlight")).toBeVisible();
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await openNote(page);
  await expect(
    page.getByRole("textbox", { name: "Note content", exact: true }),
  ).toContainText("Recover this panel draft");
});
