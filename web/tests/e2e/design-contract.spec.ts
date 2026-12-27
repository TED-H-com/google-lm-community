import { test, expect, type Page, type Locator } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { makeMessage } from "../../src/mocks/data";
import { navigate } from "./ui-actions";

const shots = process.env.GLM_SHOTS_DIR ?? path.resolve("../.agent/shots");
const phase = process.env.GLM_CONTRACT_PHASE ?? "after";
const sourceRoot = process.env.GLM_CONTRACT_SOURCE ?? process.cwd();
const require = createRequire(import.meta.url);

async function routeTo(page: Page, route: string) {
  await page.evaluate((route) => {
    history.pushState(null, "", route);
    dispatchEvent(new PopStateEvent("popstate"));
  }, route);
}

async function capture(page: Page, name: string) {
  await page.evaluate(() => document.fonts.ready);
  await expect(page.locator(".loading:visible")).toHaveCount(0);
  await mkdir(shots, { recursive: true });
  await page.screenshot({
    path: path.join(shots, `${phase}--${name}.png`),
    animations: "disabled",
  });
}

async function contract(page: Page, scope: Locator, name: string) {
  const measurements = await scope.evaluate((root) => {
    const visible = (el: Element) =>
      el.getClientRects().length > 0 &&
      !el.classList.contains("sr-only") &&
      getComputedStyle(el).visibility !== "hidden";
    const label = (el: Element) =>
      `${el.tagName}.${el.className}: ${el.getAttribute("aria-label") ?? el.textContent?.trim().slice(0, 60)}`;
    const panels = [
      ...root.querySelectorAll(
        ".pane, .panel-scroll, .dialog, .settings-section, .note-editor-view",
      ),
    ].filter(visible);
    const overflow = panels
      .filter((el) => el.scrollWidth > el.clientWidth + 1)
      .map(label);
    const chips = [
      ...root.querySelectorAll(".status:not(.derived), .evidence"),
    ].filter(visible);
    const missingIcons = chips
      .filter((el) => !el.querySelector("svg") || !el.textContent?.trim())
      .map(label);
    const inputs = [
      ...root.querySelectorAll(
        "input:not([type=checkbox]):not([type=radio]):not([type=hidden]), select, textarea",
      ),
    ].filter(visible);
    const smallInputs = inputs
      .filter(
        (el) =>
          el.getBoundingClientRect().height < 40 ||
          parseFloat(getComputedStyle(el).fontSize) < 16,
      )
      .map(label);
    const controls = [
      ...root.querySelectorAll(
        "button, a[href], input:not([type=hidden]), select, textarea, summary, [role=menuitem], [role=tab]",
      ),
    ].filter(visible);
    const smallTargets = controls
      .filter((el) => {
        if ((el as HTMLButtonElement).disabled) return false;
        // Labels and generated boxes belong to the actual interactive hit area.
        const target = el.matches("input[type=checkbox], input[type=radio]")
          ? (el.closest("label") ?? el)
          : el;
        const box = target.getBoundingClientRect();
        let width = box.width,
          height = box.height;
        for (const pseudo of ["::before", "::after"]) {
          const css = getComputedStyle(target, pseudo);
          if (
            css.content === "none" ||
            css.pointerEvents === "none" ||
            css.position !== "absolute"
          )
            continue;
          width = Math.max(width, parseFloat(css.width) || 0);
          height = Math.max(height, parseFloat(css.height) || 0);
        }
        return width < 43.9 || height < 43.9;
      })
      .map(label);
    return {
      overflow,
      missingIcons,
      smallInputs,
      smallTargets,
      documentOverflow: document.documentElement.scrollWidth > innerWidth,
    };
  });
  expect
    .soft(
      measurements.documentOverflow,
      `${name}: document stays within viewport`,
    )
    .toBe(false);
  expect
    .soft(measurements.overflow, `${name}: panels do not overflow`)
    .toEqual([]);
  expect
    .soft(
      measurements.missingIcons,
      `${name}: status and evidence chips have icon + word`,
    )
    .toEqual([]);
  if (page.viewportSize()!.width < 768) {
    expect
      .soft(
        measurements.smallTargets,
        `${name}: interactive hit areas are at least 44 × 44`,
      )
      .toEqual([]);
    expect
      .soft(
        measurements.smallInputs,
        `${name}: phone inputs are 40 high with 16px text`,
      )
      .toEqual([]);
  }
}

for (const width of [1440, 768, 390])
  for (const theme of ["light", "dark"])
    for (const language of ["en", "zh-Hant"]) {
      test(`design contract ${width} ${theme} ${language}`, async ({
        page,
      }) => {
        test.setTimeout(90000);
        const en = language === "en";
        const suffix = `${width}-${theme}-${en ? "en" : "zh"}`;
        const word = (english: string, chinese: string) =>
          en ? english : chinese;
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 900,
        });
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.addInitScript(
          ({ theme, language }) => {
            localStorage.setItem("glm.theme", theme);
            localStorage.setItem("glm.language", language);
          },
          { theme, language },
        );
        await page.goto("/");
        await page
          .getByLabel(word("Access token", "存取權杖"), { exact: true })
          .waitFor();
        await capture(page, `signin--${suffix}`);
        await contract(page, page.locator("body"), "sign in");
        await page
          .getByLabel(word("Access token", "存取權杖"), { exact: true })
          .fill("demo");
        await page
          .getByRole("button", { name: word("Sign in", "登入"), exact: true })
          .click();
        await page
          .getByRole("link", { name: word("Open", "開啟"), exact: true })
          .waitFor();
        await capture(page, `notebooks--${suffix}`);
        await contract(page, page.locator("body"), "notebooks");
        await page
          .getByRole("link", { name: word("Open", "開啟"), exact: true })
          .click();
        const chip = page.getByRole("button", {
          name: word("Citation 1", "引用 1"),
          exact: true,
        });
        await chip.waitFor();
        await expect(page.locator(".loading:visible")).toHaveCount(0);
        await page.locator(".conversation").evaluate((el) => {
          el.scrollTop = 0;
        });
        await capture(page, `workspace--${suffix}`);
        await contract(page, page.locator(".workspace"), "workspace");
        expect
          .soft(
            await page.locator(".workspace .primary:visible").count(),
            "workspace has at most one primary action",
          )
          .toBeLessThanOrEqual(1);
        expect
          .soft(
            await page
              .locator(".message-assistant .markdown")
              .allTextContents(),
            "completed prose has no literal citation markers",
          )
          .not.toEqual(
            expect.arrayContaining([expect.stringMatching(/\[\d+\]/)]),
          );

        if (width === 390) {
          await page
            .locator(".mobile-tabs")
            .getByRole("button", { name: word("Sources", "來源"), exact: true })
            .click();
          await capture(page, `sources--${suffix}`);
          await contract(page, page.locator(".workspace"), "phone sources");
          await page
            .locator(".mobile-tabs")
            .getByRole("button", {
              name: word("Conversation", "對話"),
              exact: true,
            })
            .click();
        } else if (width === 1440) await capture(page, `sources--${suffix}`);

        if (width === 768) {
          const toggle = page.getByRole("button", {
            name: word("Toggle sources", "切換來源面板"),
          });
          await toggle.click();
          expect
            .soft(
              await page.locator(".sources-pane").isVisible(),
              "tablet sources toggle opens over the docked right pane",
            )
            .toBe(true);
          await capture(page, `sources-floating--${suffix}`);
          await capture(page, `sources--${suffix}`);
          if (await page.locator(".sources-pane").isVisible()) {
            await page.keyboard.press("Escape");
            await expect(page.locator(".sources-pane")).toBeHidden();
            await page.keyboard.press("Control+/");
            await expect(page.locator(".sources-pane")).toBeVisible();
            await page
              .locator(".right-pane .tabs")
              .click({ position: { x: 330, y: 20 } });
            await expect(page.locator(".sources-pane")).toBeHidden();
            await toggle.click();
            await toggle.click();
            await expect(page.locator(".sources-pane")).toBeHidden();
          }
        }
        await chip.hover();
        await expect(page.locator(".citation-popover")).toBeVisible();
        await chip.dispatchEvent("click");
        await expect(page.getByTestId("citation-highlight")).toBeVisible();
        expect
          .soft(
            await page.locator(".citation-popover:visible").count(),
            "opening a viewer closes the citation popover",
          )
          .toBe(0);
        await capture(page, `viewer--${suffix}`);
        await page
          .getByRole("button", { name: word("Close", "關閉"), exact: true })
          .click();

        // Hold a real SSE response at a known delta; release it explicitly, never on a timer.
        const message = {
          ...makeMessage(""),
          id: "contract-answer",
          citations: [],
          evidence: null,
          suggestions: [],
          status: "streaming" as const,
        };
        await page.evaluate(
          ({ message, user }) => {
            const original = window.fetch.bind(window);
            window.fetch = async (input, init) => {
              if (
                init?.method !== "POST" ||
                !String(input).endsWith("/messages")
              )
                return original(input, init);
              const encoder = new TextEncoder();
              const stream = new ReadableStream({
                start(controller) {
                  const emit = (event: string, data: unknown) =>
                    controller.enqueue(
                      encoder.encode(
                        `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`,
                      ),
                    );
                  emit("message.started", {
                    user_message: user,
                    assistant_message: message,
                  });
                  emit("delta", { text: "Partial answer with evidence [8]." });
                  Reflect.set(window, "finishContractAnswer", () => {
                    emit("error", {
                      status: 502,
                      code: "interrupted",
                      detail: "Interrupted",
                      message: {
                        ...message,
                        content: "Partial answer with evidence [8].",
                        status: "failed",
                        error: { code: "interrupted", detail: "Interrupted" },
                      },
                    });
                    controller.close();
                  });
                },
              });
              return new Response(stream, {
                headers: { "Content-Type": "text/event-stream" },
              });
            };
          },
          { message, user: makeMessage("Evidence?", "user") },
        );
        await page.locator(".composer textarea").fill("Evidence?");
        await page.locator(".composer button.primary").click();
        const answer = page.locator('[data-message-id="contract-answer"]');
        await expect(answer).toContainText("Partial answer");
        await expect
          .soft(
            answer.locator(".citation, .citation-unavailable"),
            "streaming leaves uncited marker as plain text",
          )
          .toHaveCount(0, { timeout: 1000 });
        expect
          .soft(
            await answer.locator(".markdown").innerText(),
            "streaming keeps uncited [8] as literal text",
          )
          .toContain("[8]");
        await capture(page, `chat-streaming--${suffix}`);
        await page.evaluate(() =>
          Reflect.get(window, "finishContractAnswer")(),
        );
        await expect(answer).toHaveAttribute("data-status", "failed");
        await expect
          .soft(
            answer.locator(".citation, .citation-unavailable"),
            "interrupted answer leaves uncited marker as plain text",
          )
          .toHaveCount(0, { timeout: 1000 });
        expect
          .soft(
            await answer.locator(".markdown").innerText(),
            "interrupted keeps uncited [8] as literal text",
          )
          .toContain("[8]");
        await capture(page, `chat-interrupted--${suffix}`);

        await navigate(
          page,
          word("Settings", "設定"),
          word("Notebook menu", "筆記本選單"),
        );
        await expect(page.locator(".storage-legend")).toBeVisible();
        await capture(page, `settings--${suffix}`);
        await page.locator(".storage-legend").scrollIntoViewIfNeeded();
        await capture(page, `storage--${suffix}`);
        expect
          .soft(
            await page
              .locator(".storage-legend")
              .evaluate(
                (el) =>
                  getComputedStyle(el).gridTemplateColumns.split(" ").length,
              ),
            "storage legend has one column",
          )
          .toBe(1);
        await contract(page, page.locator(".settings-page"), "settings");
        for (const section of await page.locator(".settings-section").all()) {
          expect
            .soft(
              await section.locator(".primary:visible").count(),
              "each independent settings section has at most one primary action",
            )
            .toBeLessThanOrEqual(1);
        }
        await page
          .getByRole("button", {
            name: word("Create token", "建立權杖"),
            exact: true,
          })
          .click();
        await expect(page.getByRole("dialog")).toBeVisible();
        await capture(page, `token-dialog--${suffix}`);
        await contract(page, page.getByRole("dialog"), "token dialog");
        expect
          .soft(
            await page
              .getByRole("dialog")
              .locator("legend")
              .evaluate((el) => parseFloat(getComputedStyle(el).paddingLeft)),
            "legend has breathing room from its border",
          )
          .toBeGreaterThanOrEqual(4);
      });
    }

const featureCases = process.env.GLM_VISUAL_EVIDENCE
  ? [1440, 768, 390].flatMap((width) =>
      ["light", "dark"].flatMap((theme) =>
        ["en", "zh-Hant"].map((language) => ({ width, theme, language })),
      ),
    )
  : [
      { width: 1440, theme: "light", language: "en" },
      { width: 768, theme: "dark", language: "en" },
      { width: 390, theme: "dark", language: "zh-Hant" },
    ];
for (const { width, theme, language } of featureCases) {
  test(`feature contract ${width} ${theme} ${language}`, async ({ page }) => {
    test.setTimeout(90000);
    const en = language === "en";
    const suffix = `${width}-${theme}-${en ? "en" : "zh"}`;
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.addInitScript(
      ({ theme, language }) => {
        localStorage.setItem("glm.theme", theme);
        localStorage.setItem("glm.language", language);
      },
      { theme, language },
    );
    await page.goto("/");
    await page
      .getByLabel(en ? "Access token" : "存取權杖", { exact: true })
      .fill("demo");
    await page
      .getByRole("button", { name: en ? "Sign in" : "登入", exact: true })
      .click();
    await page
      .getByRole("link", { name: en ? "Open" : "開啟", exact: true })
      .click();
    await routeTo(page, "/n/urban/notes");
    await page
      .locator(".note-row")
      .filter({ hasText: "研究方向與待確認事項" })
      .click();
    const editor = page
      .locator('.note-block-editor [contenteditable="true"]')
      .first();
    await expect(editor).toBeVisible();
    await capture(page, `notes--${suffix}`);
    await contract(page, page.locator(".notes-screen"), "notes");
    await editor.fill("Shade observations");
    await editor.press("End");
    await editor.press("Enter");
    await editor.press("/");
    const menu = page.locator(".milkdown-slash-menu");
    await expect(menu).toBeVisible();
    await capture(page, `notes-slash--${suffix}`);
    expect
      .soft(
        await menu
          .locator("h6")
          .first()
          .evaluate((el) => getComputedStyle(el).textTransform),
        "slash menu headings retain sentence case",
      )
      .toBe("none");
    expect
      .soft(
        await menu
          .locator(".tab-group li")
          .evaluateAll((els) =>
            els.every((el) => getComputedStyle(el).whiteSpace === "nowrap"),
          ),
        "slash tabs do not split words",
      )
      .toBe(true);
    await editor.press("Escape");
    await page
      .locator(".note-tools")
      .getByRole("button", { name: "Markdown", exact: true })
      .click();
    await expect(page.locator(".note-markdown")).toBeVisible();
    await capture(page, `notes-markdown--${suffix}`);
    await contract(page, page.locator(".notes-screen"), "Markdown editor");

    await routeTo(page, "/n/urban/studio");
    await expect(page.locator("button.studio-row")).toHaveCount(11);
    await capture(page, `studio-library--${suffix}`);
    await page.locator("button.studio-row").last().click();
    await expect(page.locator(".studio-claim .citation").first()).toBeVisible();
    await capture(page, `studio-briefing--${suffix}`);
    expect
      .soft(
        await page.locator(".studio-claim .markdown p .citation").count(),
        "Studio citations stay inside the prose paragraph",
      )
      .toBeGreaterThan(0);
    await contract(page, page.locator(".studio"), "Studio briefing");
    const exportSummary = page.locator(".studio-actions summary");
    if (await exportSummary.count()) {
      await exportSummary.click();
      await capture(page, `studio-export--${suffix}`);
      expect
        .soft(
          await page
            .locator(".studio-actions details > .row")
            .evaluate((el) => getComputedStyle(el).position),
          "export menu floats without stretching the action row",
        )
        .toBe("absolute");
      expect
        .soft(
          await page.locator(".studio-actions details a").evaluateAll((links) =>
            links.every((link) => {
              const range = document.createRange();
              range.selectNodeContents(link);
              return range.getClientRects().length === 1;
            }),
          ),
          "export choices remain readable on one line",
        )
        .toBe(true);
    }
    await page.locator(".studio .panel-header button").first().click();
    await page
      .locator("button.studio-row")
      .filter({ hasText: /A walk through the evidence|走讀研究證據/ })
      .click();
    await expect(page.locator("audio")).toBeVisible();
    expect
      .soft(
        await page.locator(".studio-audio label").evaluate((label) => {
          const text = [...label.childNodes].find(
            (node) =>
              node.nodeType === Node.TEXT_NODE && node.textContent?.trim(),
          );
          if (!text) return false;
          const range = document.createRange();
          range.selectNodeContents(text);
          return range.getClientRects().length === 1;
        }),
        "audio speed label stays on one line",
      )
      .toBe(true);
    await capture(page, `studio-audio--${suffix}`);
    await page.locator(".studio .panel-header button").first().click();
    await page.evaluate(async () => {
      const root = "/api/v1/notebooks/urban/artifacts";
      const list = await (await fetch(root)).json();
      await fetch(`${root}/${list.items[0].id}/cancel`, { method: "POST" });
    });
    await page.locator("button.studio-row").last().click();
    await expect(
      page.locator(".studio-artifact > button.primary"),
    ).toBeVisible();
    await capture(page, `studio-cancelled--${suffix}`);

    await routeTo(page, "/n/urban/pages");
    const select = page.locator(".pages-library select");
    await expect(select.locator("option")).toHaveCount(2);
    await select.selectOption({ index: 1 });
    const frame = page.frameLocator("iframe.page-frame.active");
    await expect(frame.locator("h1")).toBeVisible();
    await frame.locator(".block").first().hover();
    await capture(page, `pages--${suffix}`);
    expect
      .soft(
        await frame.locator(".block-actions button").first().textContent(),
        "page interface follows UI language, independently of English document",
      )
      .toBe(en ? "Useful" : "有幫助");
    await contract(page, page.locator(".pages-screen"), "Pages");
    await contract(page, frame.locator("body"), "standalone page");
    await frame.locator(".citation-chip").first().click();
    await expect(page.getByTestId("citation-highlight")).toBeVisible();
    await capture(page, `pages-citation--${suffix}`);
    expect
      .soft(
        await page
          .getByRole("dialog")
          .getByRole("button", { name: en ? "Close" : "關閉", exact: true })
          .count(),
        "source modal has one close control",
      )
      .toBe(1);
    await page.keyboard.press("Escape");

    await routeTo(page, "/n/urban/learn");
    await expect(page.locator(".learn-tabs")).toBeVisible();
    await capture(page, `learn--${suffix}`);
    await contract(page, page.locator("body"), "Learning");
    await routeTo(page, "/n/urban/activity");
    await expect(page.locator(".job-row").first()).toBeVisible();
    await capture(page, `activity--${suffix}`);
    await contract(page, page.locator("body"), "Activity");
    await routeTo(page, "/n/urban/settings");
    await page.locator(".learn-settings fieldset").scrollIntoViewIfNeeded();
    await capture(page, `settings-learn--${suffix}`);
    const system = page.locator("#system");
    await expect(system).toContainText(
      en ? "All checks passed" : "所有檢查正常",
    );
    await system.scrollIntoViewIfNeeded();
    await capture(page, `system--${suffix}`);
    await page.evaluate(() =>
      localStorage.setItem("glm.mock.doctor", "failing_db"),
    );
    await system
      .getByRole("button", { name: en ? "Check again" : "重新檢查" })
      .click();
    await expect(system).toContainText(en ? "Attention required" : "需要注意");
    await system.scrollIntoViewIfNeeded();
    await capture(page, `system-failed--${suffix}`);
    expect
      .soft(
        await system.innerText(),
        "doctor messages do not expose server structures",
      )
      .not.toMatch(/source\.ingest|\{.*\}|\[93\]/);
    await contract(page, system, "System failures");
    const archive = page.locator("#archive");
    await archive.scrollIntoViewIfNeeded();
    await capture(page, `archive--${suffix}`);
    expect
      .soft(
        await archive.innerText(),
        "restore explanation uses translated table names",
      )
      .not.toMatch(/\b(?:sources|notes)\s*[（(]/);

    await routeTo(page, "/n/urban");
    if (width === 390) {
      await page
        .locator(".mobile-tabs")
        .getByRole("button", { name: en ? "Notes" : "筆記", exact: true })
        .click();
    }
    await page
      .locator(".right-pane > .tabs")
      .getByRole("button", { name: en ? "Studio" : "工作室", exact: true })
      .click();
    await expect(page.locator("button.studio-row")).toHaveCount(11);
    await page.locator("button.studio-row").last().click();
    await expect(page.locator(".studio-artifact > button")).toBeVisible();
    await capture(page, `workspace-studio-resume--${suffix}`);
    expect
      .soft(
        await page.locator(".right-pane .primary").count(),
        "workspace panel resume is secondary",
      )
      .toBe(0);
    await page.locator(".studio .panel-header button").click();
    await page
      .locator("button.studio-row")
      .filter({ hasText: /Urban heat quiz|都市熱環境測驗/ })
      .click();
    await expect(page.locator(".studio-player")).toBeVisible();
    await capture(page, `workspace-studio-study--${suffix}`);
    expect
      .soft(
        await page.locator(".right-pane .primary").count(),
        "workspace study actions are secondary",
      )
      .toBe(0);
  });
}

for (const width of [1440, 768, 390])
  for (const theme of ["light", "dark"])
    for (const language of ["en", "zh-Hant"]) {
      test(`boot contrast ${width} ${theme} ${language}`, async ({ page }) => {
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
        await page.route("**/src/main.tsx", (route) => route.abort());
        await page.goto("/");
        const button = page.locator("#glm-boot-reload");
        await expect(button).toBeVisible();
        for (const loaded of [false, true]) {
          if (loaded) {
            await page.addStyleTag({
              content: readFileSync(
                require.resolve("@toeverything/theme/style.css"),
                "utf8",
              ),
            });
            for (const file of ["tokens.css", "app.css"]) {
              await page.addStyleTag({
                content: readFileSync(
                  path.join(sourceRoot, "src/styles", file),
                  "utf8",
                ),
              });
            }
          }
          for (const state of ["hover", "focus", "pressed"]) {
            if (state === "focus") await button.focus();
            else await button.hover();
            if (state === "pressed") await page.mouse.down();
            const ratio = await button.evaluate((el) => {
              const css = getComputedStyle(el);
              const luminance = (value: string) => {
                const c = value
                  .match(/[\d.]+/g)!
                  .slice(0, 3)
                  .map(Number)
                  .map((v) => v / 255)
                  .map((v) =>
                    v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4,
                  );
                return c[0] * 0.2126 + c[1] * 0.7152 + c[2] * 0.0722;
              };
              let bg = css.backgroundColor;
              if (bg === "rgba(0, 0, 0, 0)")
                bg = getComputedStyle(el.parentElement!).backgroundColor;
              const values = [luminance(css.color), luminance(bg)].sort(
                (a, b) => a - b,
              );
              return (values[1] + 0.05) / (values[0] + 0.05);
            });
            expect
              .soft(ratio, `boot ${state}, styles ${loaded}: label contrast`)
              .toBeGreaterThanOrEqual(4.5);
            if (state === "hover")
              await capture(
                page,
                `boot-${loaded ? "loaded" : "bare"}--${width}-${theme}-${language === "en" ? "en" : "zh"}`,
              );
            // Release off the button to avoid triggering the reload action.
            if (state === "pressed") {
              await page.mouse.move(0, 0);
              await page.mouse.up();
            }
          }
        }
      });
    }
