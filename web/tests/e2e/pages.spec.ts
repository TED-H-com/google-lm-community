import { test, expect, type Page } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import { navigate, preference } from "./ui-actions";
const shots = process.env.GLM_SHOTS_DIR ?? path.resolve("test-results/shots");
async function login(page: Page) {
  await page.goto("/");
  await page.getByLabel("Access token", { exact: true }).fill("demo");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("link", { name: "Open", exact: true }).click();
  await navigate(page, "Pages");
  await expect(
    page.getByRole("heading", { name: "Pages", exact: true }),
  ).toBeVisible();
}
async function ask(page: Page, question = "Compare urban shade approaches") {
  await page.getByLabel("Your question", { exact: true }).fill(question);
  await page.getByRole("button", { name: "Ask notebook", exact: true }).click();
}
const frame = (page: Page) => page.frameLocator("iframe.page-frame.active");
test("page streams, swaps frames, settles, cites and records feedback", async ({
  page,
}) => {
  await login(page);
  await page.evaluate(() => {
    const ids: string[] = [];
    (window as unknown as { __streamRenderIds: string[] }).__streamRenderIds =
      ids;
    window.addEventListener("message", (e) => {
      if (e.data?.pageBridge === 1 && e.data?.type === "height") {
        ids.push(String(e.data.renderId));
      }
    });
    // Hold completion until the intermediate frame has been inspected. The fixture's
    // 5 ms deltas can otherwise finish between two browser assertions on a busy host.
    const original = window.fetch.bind(window);
    const released = new Promise<void>((resolve) => {
      Reflect.set(window, "finishPageStream", resolve);
    });
    window.fetch = async (input, init) => {
      const response = await original(input, init);
      if (!String(input).endsWith("/pages/answers") || !response.body)
        return response;
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      const encoder = new TextEncoder();
      return new Response(
        new ReadableStream({
          async start(controller) {
            let buffer = "";
            while (true) {
              const { done, value } = await reader.read();
              buffer += decoder.decode(value, { stream: !done });
              let end: number;
              while ((end = buffer.indexOf("\n\n")) >= 0) {
                const event = buffer.slice(0, end + 2);
                buffer = buffer.slice(end + 2);
                if (event.startsWith("event: message.completed"))
                  await released;
                controller.enqueue(encoder.encode(event));
              }
              if (done) break;
            }
            controller.close();
            reader.releaseLock();
          },
          cancel: () => reader.cancel(),
        }),
        { headers: response.headers, status: response.status },
      );
    };
  });
  await ask(page, "Compare urban shade [correct]");
  await expect(page.getByText("Building your answer…")).toBeVisible();
  await expect(frame(page).locator("h1")).toHaveText(
    "Shade that connects the city",
  );
  // The intermediate frame is visible before the test releases completion.
  await expect(page.getByRole("link", { name: "Download HTML" })).toHaveCount(
    0,
  );
  await page.evaluate(() => Reflect.get(window, "finishPageStream")());
  await expect(page.getByRole("link", { name: "Download HTML" })).toBeVisible();
  const renderCount = await page.evaluate(
    () =>
      new Set(
        (window as unknown as { __streamRenderIds: string[] })
          .__streamRenderIds,
      ).size,
  );
  expect(renderCount).toBeGreaterThanOrEqual(2);
  await expect(
    frame(page).getByRole("heading", { name: "Sources", exact: true }),
  ).toBeVisible();
  expect(await page.locator("iframe.active").getAttribute("sandbox")).toBe(
    "allow-scripts",
  );
  const bounds = await page.locator("iframe.active").boundingBox();
  expect(bounds!.height).toBeGreaterThan(400);
  // A reported height above 60 000 px caps the frame at 60 000 px instead of hiding it.
  const normalHeight = bounds!.height;
  const activeRenderId = await page.evaluate(() => {
    const f = document.querySelector(
      "iframe.page-frame.active",
    ) as HTMLIFrameElement;
    return f.srcdoc.match(/data-render-id="([^"]+)"/)?.[1];
  });
  for (const f of page.frames()) {
    if (f !== page.mainFrame() && f.url() === "about:srcdoc") {
      await f.evaluate((id) => {
        if (document.documentElement.dataset.renderId === id) {
          parent.postMessage(
            { pageBridge: 1, renderId: id, type: "height", height: 75000 },
            "*",
          );
        }
      }, activeRenderId);
    }
  }
  await expect(page.locator("iframe.page-frame.active")).toHaveCSS(
    "height",
    "60000px",
  );
  for (const f of page.frames()) {
    if (f !== page.mainFrame() && f.url() === "about:srcdoc") {
      await f.evaluate(
        ({ id, h }) => {
          if (document.documentElement.dataset.renderId === id) {
            parent.postMessage(
              { pageBridge: 1, renderId: id, type: "height", height: h },
              "*",
            );
          }
        },
        { id: activeRenderId, h: normalHeight },
      );
    }
  }
  await frame(page)
    .getByRole("link", { name: "Citation 1", exact: true })
    .first()
    .click();
  await expect(page.getByTestId("citation-highlight")).toBeVisible();
  await expect(page.getByTestId("citation-highlight")).toContainText(
    "樹蔭可降低",
  );
  await page.keyboard.press("Escape");
  await frame(page).locator(".block").first().hover();
  await frame(page)
    .getByRole("button", { name: "Useful", exact: true })
    .first()
    .click();
  await expect(page.getByText("Feedback saved")).toBeVisible();
  await frame(page)
    .getByRole("button", { name: "Follow up", exact: true })
    .first()
    .click();
  await expect(page.getByLabel("Your question", { exact: true })).toHaveValue(
    /Tell me more/,
  );
  await page.getByRole("button", { name: "Paper theme", exact: true }).click();
  await expect(frame(page).locator("html")).toHaveAttribute(
    "data-page-theme",
    "paper",
  );
  await page.getByRole("button", { name: "View draft", exact: true }).click();
  await expect(page.locator(".page-draft")).toContainText("[[P1]]");
  await page.getByRole("button", { name: "View page", exact: true }).click();
  await expect(frame(page).locator("h1")).toBeVisible();
});
test("hostile text stays inert and frame cannot access parent state or navigate top", async ({
  page,
}) => {
  await login(page);
  await ask(page, "Explain [hostile]");
  await expect(page.getByRole("link", { name: "Download HTML" })).toBeVisible();
  await expect(frame(page).locator("h1")).toHaveText("Untrusted text");
  expect(
    await page.evaluate(() => Reflect.get(window, "hacked")),
  ).toBeUndefined();
  await expect(frame(page).locator("script")).toHaveCount(1);
  await expect(frame(page).locator('a[href^="javascript:"]')).toHaveCount(0);
  await expect(frame(page).locator("style")).toHaveCount(1);
  await expect(frame(page).locator('meta[http-equiv="refresh"]')).toHaveCount(
    0,
  );
  await expect(frame(page).locator("main")).toContainText(
    '<meta/http-equiv="refresh"/content="0;url=https&colon;//evil.example/?d=DATA">',
  );
  const downloadHref = await page
    .getByRole("link", { name: "Download HTML" })
    .getAttribute("href");
  expect(downloadHref).toBeTruthy();
  const downloadedHtml = await page.evaluate(async (url) => {
    const res = await fetch(url!);
    return await res.text();
  }, downloadHref);
  expect(downloadedHtml).not.toMatch(/http-equiv=["']?refresh/i);
  const popup = await page.context().newPage();
  const navigations: string[] = [];
  popup.on("framenavigated", (f) => {
    if (f === popup.mainFrame()) navigations.push(f.url());
  });
  popup.on("request", (req) => {
    if (req.url().includes("evil.example")) navigations.push(req.url());
  });
  await popup.route("https://page.local/downloaded.html", (route) =>
    route.fulfill({ contentType: "text/html", body: downloadedHtml }),
  );
  await popup.goto("https://page.local/downloaded.html");
  await popup.waitForTimeout(300);
  expect(navigations).toEqual(["https://page.local/downloaded.html"]);
  await expect(popup.locator('meta[http-equiv="refresh"]')).toHaveCount(0);
  await expect(popup.locator("main")).toContainText(
    '<meta/http-equiv="refresh"/content="0;url=https&colon;//evil.example/?d=DATA">',
  );
  await popup.close();
  const child = page
    .frames()
    .find((f) => f.url() === "about:srcdoc" && f !== page.mainFrame())!;
  const access = await child.evaluate(() => {
    const blocked: Record<string, boolean> = {};
    for (const [name, fn] of Object.entries({
      cookie: () => document.cookie,
      storage: () => localStorage.getItem("glm.theme"),
      parent: () => parent.document.body,
      top: () => {
        top!.location.href = "https://example.org/escape";
      },
    })) {
      try {
        fn();
        blocked[name] = false;
      } catch {
        blocked[name] = true;
      }
    }
    return blocked;
  });
  expect(access).toEqual({
    cookie: true,
    storage: true,
    parent: true,
    top: true,
  });
  await expect(page).toHaveURL(/\/pages$/);
  // A same-window forgery must not open a source viewer.
  await page.evaluate(() =>
    window.postMessage(
      { pageBridge: 1, type: "cite", alias: "P1" },
      location.origin,
    ),
  );
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await frame(page)
    .getByRole("link", { name: "reference", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toContainText(
    "https://example.org/research",
  );
  await expect(
    page.getByRole("link", { name: "Open in a new tab" }),
  ).toHaveAttribute("rel", "noopener noreferrer");
});
for (const question of ["[invalid]", "[oversized]"])
  test(`rejects hostile structure ${question}`, async ({ page }) => {
    await login(page);
    await ask(page, question);
    await expect(
      page.getByRole("link", { name: "Download HTML" }),
    ).toBeVisible();
    await expect(page.locator('.page-frame-host [role="alert"]')).toBeVisible();
    await expect(page.locator("iframe")).toHaveCount(0);
    await page.getByRole("button", { name: "View draft", exact: true }).click();
    await expect(page.locator(".page-draft")).toBeVisible();
  });
for (const width of [1440, 768, 390])
  for (const theme of ["light", "dark"])
    for (const language of ["en", "zh-Hant"])
      test(`pages screenshot ${width} ${theme} ${language}`, async ({
        page,
      }) => {
        await mkdir(shots, { recursive: true });
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 900,
        });
        await page.addInitScript((theme) => {
          localStorage.setItem("glm.theme", theme);
          localStorage.setItem("glm.language", "en");
        }, theme);
        await login(page);
        if (language === "zh-Hant") await preference(page, "繁體中文");
        const suffix = `${language}-${theme}-${width}`;
        await page.screenshot({
          path: path.join(shots, `pages-empty-${suffix}.png`),
        });
        await page
          .getByLabel(language === "en" ? "Your question" : "你的問題", {
            exact: true,
          })
          .fill(
            language === "en"
              ? "Compare urban shade approaches"
              : "比較行道樹與遮棚",
          );
        await page
          .getByRole("button", {
            name: language === "en" ? "Ask notebook" : "詢問筆記本",
            exact: true,
          })
          .click();
        await expect(
          page.getByRole("link", {
            name: language === "en" ? "Download HTML" : "下載 HTML",
          }),
        ).toBeVisible();
        await expect(frame(page).locator("h1")).toBeVisible();
        await expect(frame(page).locator("svg")).toBeVisible();
        await frame(page).locator(".sources summary").click();
        await expect(
          frame(page).locator(".sources ol li").first(),
        ).toBeVisible();
        await page.waitForTimeout(100);
        await page.evaluate(() => document.fonts.ready);
        const toolbarCheck = await page.evaluate(() => {
          const toolbar = document.querySelector(".page-toolbar");
          if (!toolbar) return { ok: false, reason: "missing toolbar" };
          const controls = Array.from(
            toolbar.querySelectorAll<HTMLElement>("button, a.button"),
          );
          const rects = controls.map((el) => {
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            return {
              text: el.textContent?.trim() ?? "",
              top: Math.round(r.top),
              height: Math.round(r.height),
              left: Math.round(r.left),
              right: Math.round(r.right),
              borderTopColor: s.borderTopColor,
              scrollWidth: el.scrollWidth,
              clientWidth: el.clientWidth,
            };
          });
          return {
            ok: true,
            innerWidth: window.innerWidth,
            docScrollWidth: document.documentElement.scrollWidth,
            rects,
          };
        });
        expect(toolbarCheck.ok).toBe(true);
        expect(toolbarCheck.rects?.length).toBe(3);
        const [first, ...rest] = toolbarCheck.rects!;
        for (const r of rest) {
          expect(Math.abs(r.top - first.top)).toBeLessThanOrEqual(1);
          expect(Math.abs(r.height - first.height)).toBeLessThanOrEqual(1);
          expect(r.borderTopColor).toBe(first.borderTopColor);
        }
        for (const r of toolbarCheck.rects!) {
          expect(r.left).toBeGreaterThanOrEqual(0);
          expect(r.right).toBeLessThanOrEqual(toolbarCheck.innerWidth!);
          expect(r.scrollWidth).toBeLessThanOrEqual(r.clientWidth + 1);
        }
        await page.addStyleTag({
          content:
            "html, body, #app, .app-main, .pages-screen { height: auto !important; max-height: none !important; overflow: visible !important; }",
        });
        await page.screenshot({
          path: path.join(shots, `pages-answer-${suffix}.png`),
          fullPage: true,
        });
        expect(
          await page.evaluate(
            () => document.documentElement.scrollWidth <= innerWidth,
          ),
        ).toBe(true);
        await page
          .getByRole("button", {
            name: language === "en" ? "View draft" : "檢視草稿",
            exact: true,
          })
          .click();
        await page.screenshot({
          path: path.join(shots, `pages-draft-${suffix}.png`),
          fullPage: true,
        });
      });
test("tablet and plain format remain usable", async ({ page }) => {
  await page.setViewportSize({ width: 768, height: 900 });
  await login(page);
  await page
    .getByLabel("Answer format", { exact: true })
    .selectOption("markdown");
  await ask(page);
  // Plain answers replace the streaming status with the evidence badge.
  await expect(
    page
      .getByRole("article")
      .getByText("Original sources cited", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Citation 1", exact: true }),
  ).toBeVisible();
  await expect(page.locator("iframe")).toHaveCount(0);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
});

test("production page worker and srcdoc run under the actual server CSP", async ({
  page,
}) => {
  const { execFileSync } = await import("node:child_process");
  const { citation, makeMessage } = await import("../../src/mocks/data");
  const csp = execFileSync(
    "uv",
    [
      "--directory",
      "../server",
      "run",
      "python",
      "-c",
      "from glm.browser.static import CSP; print(CSP)",
    ],
    { encoding: "utf8" },
  ).trim();
  const m = {
    ...makeMessage("# Policy check\n\n## Evidence\nSupported text. [[P1]]"),
    id: "policy-page",
    format: "page",
    page: {
      lang: "en",
      renderer_version: "glm-pages-1",
      aliases: { P1: citation },
      blocks: [],
      warnings: [],
    },
  };
  await page.route("**/*", async (route) => {
    if (route.request().resourceType() === "document") {
      const response = await route.fetch();
      await route.fulfill({
        response,
        headers: { ...response.headers(), "content-security-policy": csp },
      });
      return;
    }
    if (!route.request().url().includes("/api/v1/")) {
      await route.continue();
      return;
    }
    const pathname = new URL(route.request().url()).pathname;
    const body = pathname.endsWith("/session")
      ? {
          authenticated: true,
          auth_disabled: true,
          actor: "user:local",
          notebook: null,
        }
      : pathname.endsWith("/pages/status")
        ? { available: true, reason: null }
        : pathname.endsWith("/page-data")
          ? m
          : pathname.endsWith("/pages")
            ? {
                items: [
                  {
                    id: m.id,
                    thread_id: m.thread_id,
                    title: "Policy check",
                    created_at: m.created_at,
                  },
                ],
                next_cursor: null,
              }
            : { items: [], next_cursor: null };
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });
  await page.goto(
    `http://127.0.0.1:${process.env.GLM_PRODUCTION_PORT}/n/urban/pages`,
  );
  await page
    .getByLabel("Saved pages", { exact: true })
    .selectOption("policy-page");
  await expect(frame(page).locator("h1")).toHaveText("Policy check");
  await expect(
    frame(page).getByRole("link", { name: "Citation 1" }),
  ).toBeVisible();
  const box = await page.locator("iframe.active").boundingBox();
  expect(box!.height).toBeGreaterThan(100);
});
