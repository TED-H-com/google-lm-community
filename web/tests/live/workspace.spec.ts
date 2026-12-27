import { test, expect, type Page } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import type { Message, Source, Thread } from "../../src/api/types";
const nb = process.env.GLM_E2E_NOTEBOOK ?? "live";
const base = `/api/v1/notebooks/${nb}`;
const fixtures = process.env.GLM_LIVE_FIXTURES!;
const question = "What does the research say about shade and transit?";
const note =
  "臺灣的樹蔭 connects walking routes to transit stops 🌿𠮷，讓等候與步行更舒適。";
async function sources(page: Page): Promise<Source[]> {
  return (await (await page.request.get(`${base}/sources?limit=200`)).json())
    .items;
}
async function messages(page: Page): Promise<Message[]> {
  const thread =
    new URLSearchParams(new URL(page.url()).hash.slice(1)).get("thread") ??
    (await page.getByLabel("Conversations", { exact: true }).inputValue());
  return (
    await (
      await page.request.get(`${base}/threads/${thread}/messages?limit=200`)
    ).json()
  ).items;
}
async function start(page: Page, text = question) {
  await page.getByLabel("Ask a question about your sources…").fill(text);
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  const answer = page.locator(".message-assistant").last();
  await expect(answer).toHaveAttribute("data-status", "streaming");
  await expect(answer.locator(".message-actions")).toHaveCount(0);
  return answer;
}
async function finish(page: Page) {
  const answer = page.locator(".message-assistant").last();
  await expect(answer).toHaveAttribute("data-status", "completed", {
    timeout: 45000,
  });
  const last = (await messages(page)).at(-1)!;
  expect(last.status).toBe("completed");
  return last;
}
async function ask(page: Page, text = question) {
  await start(page, text);
  return finish(page);
}
async function nav(page: Page, label: string) {
  if (page.viewportSize()!.width < 768) {
    await page
      .getByRole("button", { name: "Notebook menu", exact: true })
      .click();
    await page.getByRole("menuitem", { name: label, exact: true }).click();
  } else await page.getByRole("link", { name: label, exact: true }).click();
}
async function preference(page: Page, label: string, menu = "Notebook menu") {
  await page.getByRole("button", { name: menu, exact: true }).click();
  await page.getByRole("menuitemradio", { name: label, exact: true }).click();
}
async function shot(page: Page, name: string) {
  const directory = process.env.GLM_SHOTS_DIR!;
  await mkdir(directory, { recursive: true });
  await page.evaluate(() => document.fonts.ready);
  await page.screenshot({
    path: path.join(directory, `review1-${name}.png`),
    animations: "disabled",
  });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
}

test.describe("real notebook @live", () => {
  test.beforeEach(async ({ page }) => {
    await page.route("**/*", (route) => {
      const url = new URL(route.request().url());
      return ["127.0.0.1", "localhost"].includes(url.hostname)
        ? route.continue()
        : route.abort();
    });
    await page.goto(`/n/${nb}`);
    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toBeVisible();
  });
  test("create multilingual note, upload Markdown and PDF, and observe ingestion without reload", async ({
    page,
  }) => {
    await page
      .getByRole("button", { name: "New note", exact: true })
      .first()
      .click();
    await page
      .getByLabel("Title", { exact: true })
      .fill("Walking observations");
    await page.getByLabel("Note content", { exact: true }).fill(note);
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
      page.locator(".note-row").filter({ hasText: "Walking observations" }),
    ).toBeVisible();
    await page
      .getByRole("button", { name: "Add sources", exact: true })
      .first()
      .click();
    const dialog = page.getByRole("dialog");
    const responses: Source[] = [];
    page.on("response", async (response) => {
      if (
        response.url().endsWith("/sources/upload") &&
        response.status() === 202
      )
        responses.push((await response.json()).source);
    });
    await dialog
      .locator("input[type=file]")
      .setInputFiles([
        path.join(fixtures, "field.md"),
        path.join(fixtures, "shade.pdf"),
      ]);
    await expect(
      dialog.getByText("Added · processing in background", { exact: true }),
    ).toHaveCount(2);
    await dialog.getByRole("button", { name: "Close", exact: true }).click();
    expect(responses).toHaveLength(2);
    expect(
      responses.every((s) => ["pending", "processing"].includes(s.status)),
    ).toBe(true);
    const noteRow = page
      .locator(".source-row")
      .filter({ hasText: "Walking observations" });
    await expect(noteRow).toHaveAttribute("data-status", "ready");
    for (const [filename, title, label] of [
      ["field.md", "Shade observations", "Markdown"],
      [
        "shade.pdf",
        "Shade study: transit shelters reduce heat while people wait.",
        "PDF",
      ],
    ]) {
      const uploaded = responses.find(
        (s) => s.metadata?.filename === filename,
      )!;
      const row = page.locator(`.source-row[data-source-id="${uploaded.id}"]`);
      await expect(row).toBeVisible();
      await expect(row).toHaveAttribute("data-status", "ready");
      await expect(row.locator(".source-open .truncate")).toHaveText(title);
      await expect(row).toContainText(label);
      const stored = (await sources(page)).find((s) => s.id === uploaded.id)!;
      expect(stored.title).toBe(title);
      expect(stored.metadata?.title_origin).not.toBe("given");
    }
    await page
      .locator(".note-row")
      .filter({ hasText: "Walking observations" })
      .click();
    await expect(
      page.getByLabel("Note content", { exact: true }),
    ).toContainText(note);
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await shot(page, "sources-ready-1440");
  });
  test("streams progressively, resolves exact citations and restores the same passage after reload", async ({
    page,
  }) => {
    await page
      .getByRole("button", { name: "New conversation", exact: true })
      .click();
    const answer = await start(page);
    await expect(answer.locator(".markdown")).not.toBeEmpty();
    const initial = await answer.locator(".markdown").innerText();
    await expect
      .poll(() => answer.locator(".markdown").innerText())
      .not.toBe(initial);
    await expect(answer.locator(".retrieved-passages")).toContainText(
      "passages from",
    );
    await answer.locator(".retrieved-passages summary").click();
    await expect(answer.locator(".retrieval-queries")).toContainText(question);
    await shot(page, "writing-1440");
    const message = await finish(page);
    expect(message.citations!.length).toBeGreaterThan(0);
    const citation = message.citations![0];
    await answer
      .getByRole("button", { name: `Citation ${citation.marker}`, exact: true })
      .first()
      .click();
    await expect
      .poll(async () =>
        (await page.getByTestId("citation-highlight").allTextContents()).join(
          "",
        ),
      )
      .toBe(citation.quote);
    const location = page.url();
    await page.reload();
    expect(page.url()).toBe(location);
    await expect
      .poll(async () =>
        (await page.getByTestId("citation-highlight").allTextContents()).join(
          "",
        ),
      )
      .toBe(citation.quote);
    // The first-turn title update follows completion and must update without a reload.
    await expect(
      page
        .getByLabel("Conversations", { exact: true })
        .locator("option:checked"),
    ).not.toHaveText("New conversation");
    await shot(page, "citation-light-1440");
    await preference(page, "Dark");
    await shot(page, "citation-dark-1440");
    await page
      .getByRole("button", { name: `Citation ${citation.marker}`, exact: true })
      .first()
      .hover();
    await expect(page.locator(".citation-popover")).toBeVisible();
    await shot(page, "citation-hover-dark-1440");
  });
  test("excluded sources never appear in the next answer's citations", async ({
    page,
  }) => {
    await page
      .getByRole("button", { name: "New conversation", exact: true })
      .click();
    const excluded = (await sources(page)).find(
      (s) => s.title === "Walking observations",
    )!;
    await page
      .getByRole("switch", {
        name: "Include Walking observations in answers",
        exact: true,
      })
      .click();
    await expect(
      page.getByRole("switch", {
        name: "Include Walking observations in answers",
        exact: true,
      }),
    ).toHaveAttribute("aria-checked", "false");
    const answer = await ask(page);
    expect(answer.citations!.length).toBeGreaterThan(0);
    expect(answer.citations!.every((c) => c.source_id !== excluded.id)).toBe(
      true,
    );
  });
  test("stop keeps partial text and permits the next question", async ({
    page,
  }) => {
    await page
      .getByRole("button", { name: "New conversation", exact: true })
      .click();
    const answer = await start(page);
    await expect(answer.locator(".markdown")).not.toBeEmpty();
    await page.getByRole("button", { name: "Stop", exact: true }).click();
    await expect(answer).toHaveAttribute("data-status", "cancelled");
    await expect(answer.locator(".markdown")).not.toBeEmpty();
    await expect(
      answer.getByRole("button", { name: "Ask again", exact: true }),
    ).toBeVisible();
    await shot(page, "stopped-1440");
    await expect
      .poll(async () => (await messages(page)).at(-1)!.status)
      .toBe("cancelled");
    await ask(
      page,
      "What do the shade observations recommend for transit stops?",
    );
  });
  test("reload during generation recovers to a finished or stopped answer with text", async ({
    page,
  }) => {
    await page
      .getByRole("button", { name: "New conversation", exact: true })
      .click();
    const answer = await start(page);
    await expect(answer.locator(".markdown")).not.toBeEmpty();
    await page.reload();
    const restored = page.locator(".message-assistant").last();
    await expect(restored).toBeVisible();
    if ((await restored.getAttribute("data-status")) === "streaming") {
      await expect(restored).toContainText("Still being written elsewhere");
      await shot(page, "recovering-1440");
    }
    await expect(restored).toHaveAttribute(
      "data-status",
      /completed|cancelled|failed/,
      { timeout: 30000 },
    );
    await expect(restored.locator(".markdown")).not.toBeEmpty();
    await expect(restored.locator(".stream-phase")).toHaveCount(0);
  });
  test("save an answer as a derived note and show provenance in the answer scope", async ({
    page,
  }) => {
    await page
      .getByRole("button", { name: "New conversation", exact: true })
      .click();
    await ask(page);
    await page
      .locator(".message-assistant")
      .last()
      .getByRole("button", { name: "Save as note", exact: true })
      .click();
    const row = page
      .locator(".note-row")
      .filter({ has: page.getByText("Derived", { exact: true }) });
    await expect(row).toHaveCount(1);
    await expect
      .poll(
        async () =>
          (await sources(page)).find((s) => s.provenance === "derived")?.status,
      )
      .toBe("ready");
    await row.click();
    await expect(page.locator(".right-pane .derived")).toBeVisible();
    await expect(
      page.getByLabel("Note content", { exact: true }),
    ).not.toBeEmpty();
    await expect(page.locator(".composer-footer")).toContainText(
      "model-written",
    );
    await shot(page, "derived-note-1440");
  });
  test("rename and delete conversations; preferences survive reload", async ({
    page,
  }) => {
    await page
      .getByRole("button", { name: "New conversation", exact: true })
      .click();
    await page
      .getByRole("button", { name: "Conversation actions", exact: true })
      .click();
    await page.getByRole("menuitem", { name: "Rename", exact: true }).click();
    await page
      .getByRole("dialog")
      .getByLabel("Title", { exact: true })
      .fill("Walking research");
    await page
      .getByRole("dialog")
      .getByRole("button", { name: "Save", exact: true })
      .click();
    await expect(
      page
        .getByLabel("Conversations", { exact: true })
        .locator("option:checked"),
    ).toHaveText("Walking research");
    await page
      .getByRole("button", { name: "Conversation actions", exact: true })
      .click();
    await page.getByRole("menuitem", { name: "Delete", exact: true }).click();
    await page
      .getByRole("dialog")
      .getByRole("button", { name: "Confirm", exact: true })
      .click();
    // The dialog closes before the server has answered: wait for the deletion itself.
    await expect
      .poll(async () => {
        const list: { items: Thread[] } = await (
          await page.request.get(`${base}/threads`)
        ).json();
        return list.items.every((t) => t.title !== "Walking research");
      })
      .toBe(true);
    await preference(page, "繁體中文");
    await preference(page, "深色", "筆記本選單");
    await page.reload();
    await expect(page.locator("html")).toHaveAttribute("lang", "zh-Hant");
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  });
  test("the notebook model default controls the next answer", async ({
    page,
  }) => {
    await nav(page, "Settings");
    await page
      .getByLabel("Conversation model", { exact: true })
      .selectOption("fake-alt");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect
      .poll(
        async () =>
          (await (await page.request.get(base)).json()).settings?.models?.chat,
      )
      .toBe("fake-alt");
    await nav(page, "Conversation");
    await expect(page.getByLabel("Answer model", { exact: true })).toHaveValue(
      "fake-alt",
    );
    const answer = await ask(page);
    expect(answer.model?.profile).toBe("fake-alt");
    await expect(
      page.locator(".message-assistant").last().locator(".model-caption"),
    ).toContainText("Alternate fixture · fixture-v2");
  });
  test("unsupported binary keeps the server reason; activity reaches final states", async ({
    page,
  }) => {
    await page
      .getByRole("button", { name: "Add sources", exact: true })
      .click();
    await page
      .getByRole("dialog")
      .locator("input[type=file]")
      .setInputFiles(path.join(fixtures, "unsupported.bin"));
    await expect(
      page
        .getByRole("dialog")
        .getByText("Added · processing in background", { exact: true }),
    ).toBeVisible();
    await page
      .getByRole("dialog")
      .getByRole("button", { name: "Close", exact: true })
      .click();
    const row = page
      .locator(".source-row")
      .filter({ hasText: "unsupported.bin" });
    await expect(row).toHaveAttribute("data-status", "failed");
    let retryInjected = false;
    const failureSnapshot = async () => {
      const source = (await sources(page)).find(
        (s) => s.metadata?.filename === "unsupported.bin",
      )!;
      // Deterministically exercise a retry after the UI saw a failed attempt.
      // Status and reason travel together in each API snapshot.
      if (!retryInjected) {
        retryInjected = true;
        return {
          ...source,
          status: "processing" as const,
          status_detail: null,
        };
      }
      return source;
    };
    let failed: Source | undefined;
    await expect
      .poll(async () => {
        failed = await failureSnapshot();
        return { status: failed.status, reason: !!failed.status_detail };
      })
      .toEqual({ status: "failed", reason: true });
    expect(failed!.title).toBeNull();
    await expect(row).toContainText(failed!.status_detail!);
    await shot(page, "source-failure-1440");
    await nav(page, "Activity");
    await expect(
      page.locator('.job-row[data-job-state="succeeded"]').first(),
    ).toBeVisible();
    await expect(
      page.locator('.job-row[data-job-state="failed"]').first(),
    ).toBeVisible();
    await shot(page, "activity-1440");
  });
  test("responsive real content, formatted source lines, menus and dark citation contrast", async ({
    page,
  }) => {
    const markdown = (await sources(page)).find(
      (s) => s.metadata?.filename === "field.md",
    )!;
    await page
      .locator(`.source-row[data-source-id="${markdown.id}"] .source-open`)
      .click();
    const content = await (
      await page.request.get(`${base}/sources/${markdown.id}/content`)
    ).json();
    await expect(page.locator(".source-text")).toHaveText(content.text, {
      useInnerText: false,
    });
    await expect(page.locator(".source-heading").first()).toBeVisible();
    for (const theme of ["light", "dark"]) {
      await preference(page, theme === "light" ? "Light" : "Dark");
      for (const width of [1440, 768, 390]) {
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 900,
        });
        await shot(page, `viewer-${theme}-${width}`);
        if (width === 390)
          await page
            .locator(".mobile-tabs")
            .getByRole("button", { name: "Conversation", exact: true })
            .click();
        await shot(page, `workspace-${theme}-${width}`);
        await page
          .getByRole("button", { name: "Conversation actions", exact: true })
          .click();
        await shot(page, `thread-menu-${theme}-${width}`);
        await page.keyboard.press("Escape");
        await preference(page, "繁體中文");
        await shot(page, `workspace-zh-${theme}-${width}`);
        await preference(page, "English", "筆記本選單");
        if (width === 390) {
          expect(
            (await page.locator(".conversation").boundingBox())!.height,
          ).toBeGreaterThan(460);
          await page
            .getByRole("button", { name: "Notebook menu", exact: true })
            .click();
          await shot(page, `menu-${theme}-${width}`);
          await page.keyboard.press("Escape");
          await page
            .locator(".mobile-tabs")
            .getByRole("button", { name: "Notes", exact: true })
            .click();
        }
      }
      await page.setViewportSize({ width: 1440, height: 900 });
    }
  });
  test("extract a cited table through the UI and verify stored JSON and CSV", async ({
    page,
  }) => {
    await nav(page, "Studio");
    await page
      .locator(".studio-tile")
      .filter({ hasText: "Extract a table" })
      .click();
    const dialog = page.getByRole("dialog");
    await dialog.getByLabel("Title (optional)").fill("Live evidence table");
    const fields = dialog.getByLabel("Columns (one per line)");
    const generate = dialog.getByRole("button", {
      name: "Generate",
      exact: true,
    });
    await expect(generate).toBeDisabled();
    await fields.fill("Evidence\n Evidence ");
    await expect(fields).toHaveAttribute("aria-invalid", "true");
    await expect(generate).toBeDisabled();
    await fields.fill("Evidence");
    await expect(dialog.getByTestId("studio-cost-estimate")).toBeVisible();
    const accepted = page.waitForResponse(
      (response) =>
        response.url().endsWith(`${base}/artifacts`) &&
        response.request().method() === "POST",
    );
    await dialog.getByRole("button", { name: "Generate", exact: true }).click();
    const identity = (await (await accepted).json()).id;
    const viewer = page.locator(".studio-artifact");
    await expect(viewer.locator(".studio-actions")).toBeVisible({
      timeout: 90000,
    });
    await expect(viewer.locator("table tbody tr").first()).toBeVisible();
    const stored = await (
      await page.request.get(`${base}/artifacts/${identity}`)
    ).json();
    expect(stored.provenance).toBe("derived");
    expect(stored.content.table.length).toBeGreaterThanOrEqual(2);
    expect(
      stored.content.table.some((row: { cells: { value: string | null }[] }) =>
        row.cells.some((cell) => cell.value !== null),
      ),
    ).toBe(true);
    const exported = await (
      await page.request.get(`${base}/artifacts/${identity}/export?format=json`)
    ).json();
    expect(exported.rows).toEqual(stored.content.table);
    expect(stored.accounting.source_basis).toBe("originals");
    expect(stored.accounting.mapped_groups).toBe(0);
    expect(exported.citations).toEqual(stored.citations);
    const csv = await page.request.get(
      `${base}/artifacts/${identity}/export?format=csv`,
    );
    expect(csv.ok()).toBe(true);
    expect(await csv.text()).toContain("Evidence citations");
    for (const width of [1440, 768, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await shot(page, `extraction-${width}`);
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    await viewer.getByRole("button", { name: "Regenerate" }).click();
    await expect(fields).toHaveValue("Evidence");
    await fields.fill("");
    await expect(generate).toBeDisabled();
    await fields.fill("Evidence\n原文");
    const regenerated = page.waitForResponse((response) =>
      response.url().endsWith(`${identity}/regenerate`),
    );
    await generate.click();
    expect((await regenerated).status()).toBe(202);
    await expect(
      viewer.getByRole("columnheader", { name: "原文" }),
    ).toBeVisible({ timeout: 45000 });
    await viewer.locator(".citation").first().click();
    await expect(page.getByTestId("citation-highlight").first()).toBeVisible();
  });
  test("generate a study guide from two sources, watch progress, open a citation, save as note, see the note in the Notes list, and delete the artifact", async ({
    page,
  }) => {
    await page
      .locator(".right-pane .tabs")
      .getByRole("button", { name: "Studio", exact: true })
      .click();
    await page
      .locator(".studio-tile")
      .filter({ hasText: "Study guide" })
      .click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByTestId("studio-cost-estimate")).toBeVisible();
    await dialog.getByLabel("Length").selectOption("short");
    await dialog.locator("summary").first().click();
    await expect(dialog.getByLabel("Shade observations")).toBeChecked();
    await expect(
      dialog.getByLabel(
        "Shade study: transit shelters reduce heat while people wait.",
      ),
    ).toBeChecked();
    await dialog
      .getByLabel("Title (optional)")
      .fill("Transit shade study guide");
    await dialog.getByRole("button", { name: "Generate", exact: true }).click();
    const viewer = page.locator(".studio-artifact");
    await expect(viewer).toBeVisible();
    await expect(
      viewer
        .getByRole("progressbar", { name: "Generation progress" })
        .or(viewer.locator(".studio-actions")),
    ).toBeVisible();
    await expect(viewer.locator(".studio-actions")).toBeVisible({
      timeout: 90000,
    });
    await expect(viewer).toContainText(
      "Written directly from original passages across 2 sources.",
    );
    await viewer.locator(".citation").first().click();
    await expect(page.getByTestId("citation-highlight").first()).toBeVisible();
    await page.getByRole("button", { name: "Close", exact: true }).click();
    await page
      .locator(".studio-row")
      .filter({ hasText: "Transit shade study guide" })
      .click();
    await viewer
      .getByRole("button", { name: "Save as note", exact: true })
      .click();
    await page
      .locator(".right-pane .tabs")
      .getByRole("button", { name: "Notes", exact: true })
      .click();
    const savedNoteRow = page
      .locator(".note-row")
      .filter({ hasText: "Transit shade study guide" });
    await expect(savedNoteRow).toBeVisible();
    await expect(savedNoteRow).toContainText("Derived");
    await page
      .locator(".right-pane .tabs")
      .getByRole("button", { name: "Studio", exact: true })
      .click();
    await page
      .locator(".studio-row")
      .filter({ hasText: "Transit shade study guide" })
      .click();
    await viewer
      .getByRole("button", { name: "Delete artifact", exact: true })
      .click();
    await page
      .getByRole("dialog")
      .getByRole("button", { name: "Confirm", exact: true })
      .click();
    await expect(
      page
        .locator(".studio-row")
        .filter({ hasText: "Transit shade study guide" }),
    ).toHaveCount(0);
  });
});
