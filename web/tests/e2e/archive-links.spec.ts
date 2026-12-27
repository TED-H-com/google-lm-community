import { test, expect } from "../browser-fixtures";

test("imported editor URLs resolve without changing serialized Markdown", async ({ page }) => {
  await page.route("**/notes/attachments/**", (route) => route.fulfill({
    contentType: "image/gif",
    body: Buffer.from("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7", "base64"),
  }));
  await page.goto("/");
  const old = "/n/old/passage?source=01AAAAAAAAAAAAAAAAAAAAAAAA&version=1&start=1&end=3";
  const image = "/api/v1/notebooks/old/notes/attachments/01BBBBBBBBBBBBBBBBBBBBBBBB";
  const text = `😀𠮷 [1](${old}) [other](/n/elsewhere/passage?source=other) ![image](${image})`;
  await page.evaluate(async ({ old, image, text }) => {
    const modulePath = "/src/features/notes-editor/crepe.ts";
    const module = await import(/* @vite-ignore */ modulePath);
    const root = document.createElement("div");
    root.id = "archive-editor";
    document.body.replaceChildren(root);
    const editor = await module.createNoteEditor({
      root, text, t: (s: string) => s,
      changed: () => {}, composing: () => {}, action: () => {},
      upload: async () => "", openPassage: () => {},
      resolveUrl: (url: string) => ({ [old]: old.replace("/old/", "/new/"),
        [image]: image.replace("/old/", "/new/") })[url] ?? url,
    });
    (window as unknown as { archiveEditor: typeof editor }).archiveEditor = editor;
  }, { old, image, text });
  await expect(page.locator("#archive-editor a[data-note-citation]").first()).toHaveAttribute("href", old.replace("/old/", "/new/"));
  await expect(page.locator("#archive-editor img").first()).toHaveAttribute("src", image.replace("/old/", "/new/"));
  const serialized = await page.evaluate(() => (window as unknown as { archiveEditor: { read: () => string } }).archiveEditor.read());
  expect(serialized).toBe(text);
  await expect(page.locator('#archive-editor a[href="/n/elsewhere/passage?source=other"]')).toHaveCount(1);
  const edited = await page.evaluate(() => {
    const editor = (window as unknown as { archiveEditor: { insert: (text: string) => void; read: () => string } }).archiveEditor;
    editor.insert("Changed text");
    return editor.read();
  });
  expect(edited).toContain(old);
  expect(edited).toContain(image);
  expect(edited).not.toContain("/n/new/");
  await page.evaluate(() => (window as unknown as { archiveEditor: { destroy: () => Promise<void> } }).archiveEditor.destroy());
});
