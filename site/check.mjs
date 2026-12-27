/** Smoke-test either the local preview or the published Pages URL. */
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";

const requireWeb = createRequire(
  new URL("../web/package.json", import.meta.url),
);
const { chromium } = requireWeb("@playwright/test");
const base = new URL(process.argv[2] ?? "http://127.0.0.1:18784/");
assert.ok(
  base.pathname.endsWith("/"),
  "Pass the project URL with a trailing slash.",
);

async function check(browser, lang, width, colorScheme) {
  const page = await browser.newPage({
    viewport: { width, height: width < 600 ? 844 : 900 },
    colorScheme,
    reducedMotion: "reduce",
  });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("response", (response) => {
    if (response.status() >= 400) errors.push(response.url());
  });
  page.setDefaultTimeout(10000);
  try {
    const en = lang === "en";
    await page.goto(new URL(en ? "en/" : "./", base).href);
    await page.evaluate(() => document.fonts.ready);
    const fit = async () =>
      assert.equal(
        await page.evaluate(() => document.documentElement.scrollWidth),
        width,
      );
    await fit();
    assert.equal(await page.locator("html").getAttribute("lang"), lang);
    assert.equal(
      await page.locator("html").getAttribute("data-theme"),
      colorScheme,
    );
    assert.ok(
      await page.locator(".scenery").evaluate((el) => el.naturalWidth > 0),
    );

    const toggle = page.locator("#toggle");
    if (await toggle.isVisible()) {
      await toggle.focus();
      await page.keyboard.press("Enter");
      assert.equal(await page.locator(":focus").getAttribute("href"), "#demo");
      await page.keyboard.press("Escape");
      assert.equal(await page.locator(":focus").getAttribute("id"), "toggle");
      await toggle.click();
    }
    await page.locator('#nav [href="#demo"]').click();
    const citations = new Set();
    for (const question of await page.locator(".choices button").all()) {
      await question.click();
      const links = await page.locator(".answers a:visible").all();
      assert.equal(links.length, 2);
      for (const link of links) {
        await link.click();
        const hash = await link.getAttribute("href");
        citations.add(hash);
        const source = page.locator(".document:visible");
        assert.equal(await source.getAttribute("id"), hash.slice(1));
        const file = new URL(
          await source.locator("a").getAttribute("href"),
        ).pathname
          .split("/")
          .at(-1);
        const raw = await readFile(
          new URL("../examples/quickstart/" + file, import.meta.url),
          "utf8",
        );
        const [start, end] = (await source.locator("footer span").textContent())
          .match(/\d+/g)
          .map(Number);
        assert.equal(
          await source.locator("mark").textContent(),
          [...raw].slice(start - 1, end).join(""),
        );
        await fit();
      }
    }
    assert.equal(citations.size, 6);
    for (const view of await page.locator(".steps button").all()) {
      await view.click();
      const id = await view.getAttribute("aria-controls");
      await page.locator("#" + id + " a").click();
      await page.waitForFunction(
        () => document.querySelector("dialog[open] img")?.naturalWidth > 0,
      );
      await page.keyboard.press("Escape");
      await fit();
    }
    for (const option of await page.locator("#remote option").all()) {
      const value = await option.getAttribute("value");
      await page.selectOption("#remote", value);
      assert.ok(
        (await page.locator("#preview").textContent()).includes(
          " " + value + " ",
        ),
      );
    }
    // Intercept copy locally so the smoke test never changes the caller's clipboard.
    await page.evaluate(() =>
      Object.defineProperty(navigator, "clipboard", {
        value: {
          writeText: async (text) => {
            window.lastCopy = text;
          },
        },
      }),
    );
    for (const block of await page.locator(".command").all()) {
      await block.locator("button").click();
      assert.equal(
        await page.evaluate(() => window.lastCopy),
        await block.locator("code").textContent(),
      );
    }
    for (const question of await page.locator("summary").all()) {
      await question.click();
      await fit();
    }
    await page.locator("#theme").click();
    await page.locator(".language").click();
    await page.waitForURL(new URL((en ? "./" : "en/") + "#demo", base).href);
    await page.waitForLoadState();
    assert.equal(
      await page.locator("html").getAttribute("lang"),
      en ? "zh-Hant" : "en",
    );
    assert.equal(
      await page.locator("html").getAttribute("data-theme"),
      colorScheme === "dark" ? "light" : "dark",
    );
    assert.deepEqual(errors, []);
    console.log("PASS", lang, width, colorScheme);
  } finally {
    await page.close();
  }
}
const browser = await chromium.launch();
try {
  for (const width of [390, 768, 1440]) {
    await Promise.all(
      ["zh-Hant", "en"].flatMap((lang) =>
        ["light", "dark"].map((theme) => check(browser, lang, width, theme)),
      ),
    );
  }
} finally {
  await browser.close();
}
