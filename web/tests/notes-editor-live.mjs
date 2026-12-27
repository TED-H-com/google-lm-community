import { chromium, expect } from "@playwright/test";
const base = process.env.GLM_EDITOR_BASE;
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const assets = [];
  page.on("request", (request) => assets.push(request.url()));
  await page.goto(`${base}/n/test/notes`);
  await expect(page.locator(".note-library")).toBeVisible();
  expect(assets.some((url) => /BlockEditor-.*\.js/.test(url))).toBe(false);
  await page
    .locator(".note-library")
    .getByRole("button", { name: "New note", exact: true })
    .click();
  await page.getByLabel("Title", { exact: true }).fill("Browser evidence note");
  const editor = page.getByRole("textbox", {
    name: "Note content",
    exact: true,
  });
  await editor.fill("Browser research 臺灣 😀𠮷");
  await page
    .getByRole("button", { name: "Insert citation", exact: true })
    .click();
  const dialog = page.getByRole("dialog");
  await dialog
    .getByLabel("Search sources and passages")
    .fill("Scientific evidence");
  await dialog.getByRole("button", { name: "Search", exact: true }).click();
  await dialog
    .locator(".note-passage-result")
    .filter({ hasText: "Evidence 臺灣" })
    .first()
    .click();
  await expect(page.locator("[data-note-citation]")).toHaveCount(1);
  expect(assets.some((url) => /BlockEditor-.*\.js/.test(url))).toBe(true);
  await editor.press("Control+End");
  await editor.press("Enter");
  await editor.press("/");
  await page
    .locator(".milkdown-slash-menu")
    .getByText("Quote in note", { exact: true })
    .click();
  await dialog
    .getByLabel("Search sources and passages")
    .fill("Scientific evidence");
  await dialog.getByRole("button", { name: "Search", exact: true }).click();
  await dialog
    .locator(".note-passage-result")
    .filter({ hasText: "Evidence 臺灣" })
    .first()
    .click();
  await expect(page.locator("[data-note-passage]")).toHaveCount(1);
  const read = async () =>
    page.evaluate(async () => {
      const listing = await (
        await fetch("/api/v1/notebooks/test/notes")
      ).json();
      const note = listing.items.find(
        (n) => n.title === "Browser evidence note",
      );
      return note
        ? await (await fetch(`/api/v1/notebooks/test/notes/${note.id}`)).json()
        : null;
    });
  await expect
    .poll(async () => (await read())?.text)
    .toContain("/n/test/passage?source=");
  await expect.poll(async () => (await read())?.text).toContain("> 甲😀𠮷乙。");
  const before = await read();
  await page.reload();
  await page
    .locator(".note-row")
    .filter({ hasText: "Browser evidence note" })
    .click();
  await expect(page.locator("[data-note-citation]")).toHaveCount(2);
  expect((await read()).text).toBe(before.text);
  await page.locator("[data-note-citation]").first().click();
  await expect(page.getByTestId("citation-highlight")).toContainText("😀𠮷");
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Close", exact: true })
    .click();
  const update = await page.evaluate(async ({ id, text }) => {
    const response = await fetch(`/api/v1/notebooks/test/sources/${id}/text`, {
      method: "PUT",
      headers: { "Content-Type": "application/json", "X-GLM-Request": "1" },
      body: JSON.stringify({ text: text + "\n\nExternal update 😀𠮷" }),
    });
    return response.status;
  }, before);
  expect(update).toBe(202);
  await page.reload();
  await page
    .locator(".note-row")
    .filter({ hasText: "Browser evidence note" })
    .click();
  await expect(
    page.getByRole("textbox", { name: "Note content", exact: true }),
  ).toContainText("External update 😀𠮷");
  expect(errors).toEqual([]);
  console.log(JSON.stringify(await read()));
} finally {
  await browser.close();
}
