import { test, expect } from "../browser-fixtures";
type ProofWindow = Window & {
  mount: (text: string) => Promise<void>;
  read: () => string;
  append: (text: string) => void;
  canonical: () => string;
};
const corpus = [
  "# 臺灣研究 😀𠮷\n\nEnglish **bold** and *emphasis*.\n",
  "- first\n  - 巢狀\n- [ ] 待辦\n- [x] 完成\n",
  "| 名稱 | 結果 |\n| --- | --- |\n| 臺灣 | 😀𠮷 |\n",
  '```python\nprint("臺灣")\n```\n\n$x^2$\n\n$$\na+b\n$$\n',
  "[link](https://example.org) ![image](:/0123456789abcdef)\n\nFootnote[^a]\n\n[^a]: 引用資料\n",
  "[1](/n/test/passage?source=SOURCE&version=1&start=2&end=5)\n\n> 原文 😀𠮷\n>\n> — [來源](/n/test/passage?source=SOURCE&version=1&start=2&end=5)\n",
  "<details><summary>原始 HTML</summary>keep this</details>\n\n==highlight== ++insert++ ~sub~ ^super^\n\n*[HTML]: Hypertext\n\n[reference][r]\n\n[r]: https://example.org\n",
];
test("Crepe custom nodes and lossless stable Markdown corpus", async ({
  page,
}) => {
  await page.goto("/tests/notes-editor-proof.html");
  await page.waitForFunction(() => "read" in window);
  for (const text of corpus) {
    await page.evaluate(
      (text) => (window as unknown as ProofWindow).mount(text),
      text,
    );
    expect(
      await page.evaluate(() => (window as unknown as ProofWindow).read()),
    ).toBe(text);
    await page.evaluate(() =>
      (window as unknown as ProofWindow).append(" appended"),
    );
    const saved = await page.evaluate(() =>
      (window as unknown as ProofWindow).read(),
    );
    // Every prose token must survive in its original order after a real document edit.
    const words = text.match(/[\p{L}\p{N}]+/gu) ?? [];
    let offset = 0;
    for (const word of words) {
      const found = saved.indexOf(word, offset);
      expect(found, `Lost or reordered: ${word}`).toBeGreaterThanOrEqual(
        offset,
      );
      offset = found + word.length;
    }

    await page.evaluate(
      (text) => (window as unknown as ProofWindow).mount(text),
      saved,
    );
    expect(
      await page.evaluate(() => (window as unknown as ProofWindow).read()),
    ).toBe(saved);
  }
  await page.evaluate(
    (text) => (window as unknown as ProofWindow).mount(text),
    corpus[5],
  );
  await expect(page.locator("[data-note-citation]")).toHaveCount(2);
  await expect(page.locator("[data-note-passage]")).toHaveCount(1);
  const canonical = await page.evaluate(() =>
    (window as unknown as ProofWindow).canonical(),
  );
  await page.evaluate(
    (text) => (window as unknown as ProofWindow).mount(text),
    canonical,
  );
  await expect(page.locator("[data-note-citation]")).toHaveCount(2);
  await expect(page.locator("[data-note-citation]").first()).toHaveAttribute(
    "href",
    "/n/test/passage?source=SOURCE&version=1&start=2&end=5",
  );
  expect(canonical).toContain("> 原文 😀𠮷");
});
test("Crepe Chinese composition does not open slash menu; menu labels translate", async ({
  page,
}) => {
  await page.goto("/tests/notes-editor-proof.html");
  const editor = page.locator(".ProseMirror");
  await editor.click();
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
    el.textContent = "臺灣輸入";
    el.dispatchEvent(
      new InputEvent("input", {
        data: "臺灣輸入",
        inputType: "insertCompositionText",
        isComposing: true,
        bubbles: true,
      }),
    );
  });
  await editor.dispatchEvent("compositionend", { data: "臺灣輸入" });
  await expect(editor).toContainText("臺灣輸入");
  await page.evaluate(() => (window as unknown as ProofWindow).mount(""));
  await editor.click();
  await page.keyboard.type("/");
  await expect(page.locator(".milkdown-slash-menu")).toBeVisible();
  await expect(page.locator(".milkdown-slash-menu")).toContainText("待辦事項");
  await expect(page.locator(".milkdown-slash-menu")).not.toContainText(
    "Heading",
  );
});
