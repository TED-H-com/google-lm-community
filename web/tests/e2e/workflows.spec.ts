import { preference } from "./ui-actions";
import { test, expect, type Page } from "../browser-fixtures";
async function login(page: Page) {
  await page.goto("/");
  await page.getByLabel("Access token", { exact: true }).fill("demo-owner");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Your notebooks" }),
  ).toBeVisible();
}
async function workspace(page: Page) {
  await login(page);
  await page.getByRole("link", { name: "Open", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "城市降溫 · Urban cooling" }),
  ).toBeVisible();
}
test("sign in and initialize a notebook", async ({ page }) => {
  await login(page);
  await page.getByRole("button", { name: "Initialize notebook" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Title", { exact: true }).fill("Field notes");
  await dialog.getByLabel("Embedding model").selectOption("fake");
  await dialog.getByRole("button", { name: "Initialize notebook" }).click();
  await expect(
    page.getByRole("heading", { name: "Field notes" }),
  ).toBeVisible();
});
test("add files, URLs, pasted text and a note; sources become ready", async ({
  page,
}) => {
  await workspace(page);
  await page.getByRole("button", { name: "Add sources", exact: true }).click();
  let dialog = page.getByRole("dialog");
  await dialog.locator("input[type=file]").setInputFiles({
    name: "field.txt",
    mimeType: "text/plain",
    buffer: Buffer.from("A new field observation 🌿𠮷"),
  });
  await expect(
    dialog.getByText("Added · processing in background"),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  let row = page.locator(".source-row").filter({ hasText: "field.txt" });
  await expect(row.getByText("Processing", { exact: true })).toHaveCount(0);
  await expect(row).toBeVisible();
  await page.getByRole("button", { name: "Add sources", exact: true }).click();
  dialog = page.getByRole("dialog");
  await dialog.getByRole("tab", { name: "Websites" }).click();
  await dialog
    .getByLabel("One URL per line")
    .fill("https://example.org/new-report");
  await dialog
    .getByRole("button", { name: "Add sources", exact: true })
    .click();
  await expect(
    dialog.getByText("Added · processing in background"),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  row = page
    .locator(".source-row")
    .filter({ hasText: "https://example.org/new-report" });
  await expect(row).toBeVisible();
  await expect(row.getByText("Processing", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Add sources", exact: true }).click();
  dialog = page.getByRole("dialog");
  await dialog.getByRole("tab", { name: "Pasted text" }).click();
  await dialog.getByLabel("Title", { exact: true }).fill("Observation");
  await dialog
    .getByLabel("Text content")
    .fill("Human observation, not derived.");
  await dialog
    .getByRole("button", { name: "Add sources", exact: true })
    .click();
  await expect(
    dialog.getByText("Added · processing in background"),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  await expect(
    page
      .locator(".source-row")
      .filter({ hasText: "Observation" })
      .getByText("Processing", { exact: true }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "New note", exact: true }).click();
  await page.getByLabel("Title", { exact: true }).fill("Next observations");
  await page.getByRole("button", { name: "Markdown", exact: true }).click();
  await page
    .getByLabel("Note content", { exact: true })
    .fill("## Follow up\nObserve shade at noon.");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(
    page.locator(".note-row").filter({ hasText: "Next observations" }),
  ).toBeVisible();
});
test("stream an answer and open its exact cited passage", async ({ page }) => {
  await workspace(page);
  await page
    .getByLabel("Ask a question about your sources…")
    .fill("What should we prioritize?");
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Stop", exact: true }),
  ).toBeVisible();
  await expect(page.getByText("Read 1 passage from 1 source")).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Stop", exact: true }),
  ).toHaveCount(0);
  await page
    .getByRole("button", { name: "Citation 1", exact: true })
    .last()
    .click();
  await expect(page.getByTestId("citation-highlight")).toHaveText(
    "樹蔭可降低行人感受到的熱負荷，應優先串連步行路線與大眾運輸節點。",
  );
  await expect(
    page.getByText("Page 3 · 現地觀察 / 步行環境", { exact: true }),
  ).toBeVisible();
});
test("an answer saved as a note appears in the notes panel without a reload", async ({
  page,
}) => {
  await workspace(page);
  await expect(
    page.locator(".note-row").filter({ hasText: "研究方向與待確認事項" }),
  ).toBeVisible();
  await page
    .getByLabel("Ask a question about your sources…")
    .fill("What should we prioritize?");
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  const answer = page.locator(".message-assistant").last();
  await expect(answer).toHaveAttribute("data-status", "completed");
  await answer
    .getByRole("button", { name: "Save as note", exact: true })
    .click();
  const row = page
    .locator(".note-row")
    .filter({ hasText: "Saved answer · 回答筆記" });
  await expect(row).toBeVisible();
  await expect(row.getByText("Derived", { exact: true })).toBeVisible();
});
test("keep partial answers on failure and stop, then retry", async ({
  page,
}) => {
  await workspace(page);
  await page
    .getByLabel("Ask a question about your sources…")
    .fill("[fail] interrupt");
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  await expect(
    page.locator(".message-assistant").last().getByRole("alert"),
  ).toContainText("Something went wrong while completing this request.");
  await expect(page.locator(".message-assistant").last()).toContainText(
    "把遮蔭連成",
  );
  await page
    .getByLabel("Ask a question about your sources…")
    .fill("A different question");
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  await expect(page.getByText("Read 1 passage from 1 source")).toBeVisible();
  await page.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(page.getByText("Stopped · partial answer kept")).toBeVisible();
});
test("edit notes, preserve managed notes, revoke tokens, switch language and theme", async ({
  page,
}) => {
  await workspace(page);
  await page
    .locator(".note-row")
    .filter({ hasText: "研究方向與待確認事項" })
    .click();
  await page.getByRole("button", { name: "Markdown", exact: true }).click();
  await page
    .getByLabel("Note content", { exact: true })
    .fill("## Revised\n確認繁體中文與 emoji 🌿𠮷。");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await page
    .locator(".note-row")
    .filter({ hasText: "研究方向與待確認事項" })
    .click();
  await page.getByRole("button", { name: "Markdown", exact: true }).click();
  await expect(page.getByLabel("Note content", { exact: true })).toHaveValue(
    "## Revised\n確認繁體中文與 emoji 🌿𠮷。",
  );
  await expect(page.getByText("v2", { exact: true })).toHaveCount(1);
  await page.getByRole("button", { name: "Back", exact: true }).click();
  await page.locator(".note-row").filter({ hasText: "外部訪談筆記" }).click();
  await expect(page.getByLabel("Title", { exact: true })).toHaveAttribute(
    "readonly",
  );
  await expect(page.getByLabel("Note content", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Edit this note in Joplin")).toBeVisible();
  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: "Revoke", exact: true }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Confirm", exact: true })
    .click();
  await expect(page.getByText("Revoked", { exact: true })).toBeVisible();
  await preference(page, "繁體中文");
  await expect(page.getByRole("heading", { name: "筆記本設定" })).toBeVisible();
  await preference(page, "深色", "筆記本選單");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await page.reload();
  await page.getByLabel("存取權杖", { exact: true }).fill("demo");
  await page.getByRole("button", { name: "登入", exact: true }).click();
  await expect(page.getByRole("heading", { name: "筆記本設定" })).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
});

test("non-streaming wait shows progress and retrieval without premature actions", async ({
  page,
}) => {
  await workspace(page);
  await page
    .getByLabel("Ask a question about your sources…")
    .fill("[wait] What should we prioritize?");
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  const answer = page.locator(".message-assistant").last();
  await expect(answer.getByRole("status")).toContainText("Writing the answer…");
  await expect(answer.locator(".message-actions")).toHaveCount(0);
  await answer.locator("summary").click();
  await expect(answer.locator(".retrieval-queries")).toContainText(
    "樹蔭與步行路線",
  );
  await expect(answer.getByRole("status")).toContainText("1 s");
  const directory = process.env.GLM_SHOTS_DIR;
  if (directory)
    await page.screenshot({
      path: `${directory}/review1-writing-progress-1440.png`,
      animations: "disabled",
    });
  await expect(answer).toHaveAttribute("data-status", "completed");
  await expect(
    answer.getByRole("button", { name: "Save as note", exact: true }),
  ).toBeVisible();
});
test("a passage link opens the source viewer on the cited range", async ({
  page,
}) => {
  await workspace(page);
  await page
    .getByLabel("Ask a question about your sources…")
    .fill("What should we prioritize?");
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  await page
    .getByRole("button", { name: "Citation 1", exact: true })
    .last()
    .click();
  await expect(page.getByTestId("citation-highlight")).toBeVisible();
  // The workspace keeps the reading location in the address; a passage link carries the same
  // values as a query and must end in the same place.
  const location = new URL(page.url());
  const reading = new URLSearchParams(location.hash.slice(1));
  expect(reading.get("source")).toBeTruthy();
  const link = new URLSearchParams({
    source: reading.get("source")!,
    version: reading.get("version")!,
    start: reading.get("start")!,
    end: reading.get("end")!,
  });
  await page.evaluate((target) => {
    history.pushState(null, "", target);
    dispatchEvent(new PopStateEvent("popstate"));
  }, `${location.pathname}/passage?${link}`);
  await expect(page).toHaveURL(/\/n\/[^/]+#source=/);
  await expect(page.getByTestId("citation-highlight")).toHaveText(
    "樹蔭可降低行人感受到的熱負荷，應優先串連步行路線與大眾運輸節點。",
  );
});
test("a passage link that names nothing readable says so", async ({ page }) => {
  await workspace(page);
  const location = new URL(page.url());
  await page.evaluate((target) => {
    history.pushState(null, "", target);
    dispatchEvent(new PopStateEvent("popstate"));
  }, `${location.pathname}/passage?source=x&version=1&start=5&end=2`);
  await expect(
    page.getByText("This passage is no longer available."),
  ).toBeVisible();
  await expect(
    page.getByRole("link", { name: "Open the notebook" }),
  ).toBeVisible();
});
test("signing out leaves nothing of the notebook on the screen", async ({
  page,
}) => {
  await workspace(page);
  await expect(
    page.getByText("Sources", { exact: true }).first(),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Notebook menu", exact: true })
    .click();
  await page.getByRole("menuitem", { name: "Sign out", exact: true }).click();
  await expect(page.getByLabel("Access token", { exact: true })).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "城市降溫 · Urban cooling" }),
  ).toHaveCount(0);
  await expect(page).toHaveURL(/\/$/);
  // The way back shows the sign-in form too, not what was there before.
  await page.goBack();
  await expect(page.getByLabel("Access token", { exact: true })).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "城市降溫 · Urban cooling" }),
  ).toHaveCount(0);
});

test("failed source shows detail and supports Try again and Remove", async ({
  page,
}) => {
  await workspace(page);
  const failedRow = page
    .locator(".source-row")
    .filter({ hasText: "Regional climate archive" });
  await expect(failedRow).toBeVisible();
  await expect(
    failedRow.getByText("HTTP 503 · Service unavailable"),
  ).toBeVisible();

  // Remove opens confirmation dialog; Cancel preserves the source
  await failedRow.getByRole("button", { name: "Remove", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await expect(
    dialog.getByText(
      "Archive this source? Existing citations retain their history.",
    ),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect(failedRow).toBeVisible();

  // Try again re-ingests the failed source
  await failedRow.getByRole("button", { name: "Try again", exact: true }).click();
  await expect(
    failedRow.getByText("Failed", { exact: true }),
  ).toHaveCount(0);

  // Add a failing URL source and confirm Remove via the dialog
  await page.getByRole("button", { name: "Add sources" }).click();
  await page.getByRole("tab", { name: "Websites" }).click();
  await page
    .getByLabel("One URL per line")
    .fill("https://example.org/fail-remove");
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Add sources" })
    .click();
  await page.getByRole("button", { name: "Close", exact: true }).click();
  const secondFailedRow = page
    .locator(".source-row")
    .filter({ hasText: "example.org/fail-remove" });
  await expect(
    secondFailedRow.getByText("Failed", { exact: true }),
  ).toBeVisible({ timeout: 5000 });
  await secondFailedRow
    .getByRole("button", { name: "Remove", exact: true })
    .click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Confirm", exact: true })
    .click();
  await expect(secondFailedRow).toHaveCount(0);
});

test("panel error boundary isolates a malformed source in the viewer, keeps fault on reload, and gets out", async ({
  page,
}) => {
  await login(page);
  await page.evaluate(async () => {
    await fetch("/api/v1/__mock/corrupt-source", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ corrupt: true }),
    });
  });
  await page.getByRole("link", { name: "Open", exact: true }).click();
  await page
    .locator(".source-row")
    .filter({ hasText: "Corrupted source" })
    .locator(".source-open")
    .click();
  await expect(
    page.getByText("This panel encountered an unexpected error"),
  ).toBeVisible();
  // Sources and Conversation panels remain usable while Viewer panel is in error boundary state
  await expect(
    page.getByLabel("Ask a question about your sources…"),
  ).toBeVisible();
  // Leave the fault in place, press Reload this panel, and verify it stays in the error boundary without losing other panels
  await page.getByRole("button", { name: "Reload this panel" }).click();
  await expect(
    page.getByText("This panel encountered an unexpected error"),
  ).toBeVisible();
  await expect(
    page.locator(".source-row").filter({ hasText: "臺北街道熱環境" }),
  ).toBeVisible();
  // Get out by closing the crashed viewer back to Notes
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await expect(
    page.getByText("This panel encountered an unexpected error"),
  ).toHaveCount(0);
  // Re-open the corrupt source, then get out by choosing a healthy source
  await page
    .locator(".source-row")
    .filter({ hasText: "Corrupted source" })
    .locator(".source-open")
    .click();
  await expect(
    page.getByText("This panel encountered an unexpected error"),
  ).toBeVisible();
  await page
    .locator(".source-row")
    .filter({ hasText: "臺北街道熱環境" })
    .locator(".source-open")
    .click();
  await expect(
    page.getByText("This panel encountered an unexpected error"),
  ).toHaveCount(0);
  await expect(
    page.getByLabel("Source", { exact: true }).getByText("臺北街道熱環境"),
  ).toBeVisible();
  await page.evaluate(async () => {
    await fetch("/api/v1/__mock/corrupt-source", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ corrupt: false }),
    });
  });
});

test("mobile passage link closes back to conversation and Back leaves the notebook", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await login(page);
  await page.evaluate((target) => {
    history.pushState(null, "", target);
    dispatchEvent(new PopStateEvent("popstate"));
  }, `/n/urban/passage?source=01M80000000000000000000001&version=1&start=38&end=67`);
  await expect(page).toHaveURL(/\/n\/urban#source=/);
  await expect(page.getByTestId("citation-highlight").first()).toBeVisible();
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await expect(
    page.getByLabel("Ask a question about your sources…"),
  ).toBeVisible();
  await page.goBack();
  await expect(
    page.getByRole("heading", { name: "Your notebooks" }),
  ).toBeVisible();
});

test("read-only notebook token hides write controls and handles inaccessible notebooks cleanly", async ({
  page,
}) => {
  await page.goto("/");
  await page
    .getByLabel("Access token", { exact: true })
    .fill("demo-urban-read");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "城市降溫 · Urban cooling" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Add sources", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByLabel("Ask a question about your sources…"),
  ).toHaveCount(0);
  await expect(
    page
      .getByText("This session has read-only access to this notebook.")
      .first(),
  ).toBeVisible();

  await page.getByRole("link", { name: "Settings", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Save", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByText(
      "Access tokens can only be managed by the notebook owner or a token with the tokens scope.",
    ),
  ).toBeVisible();

  await page.getByRole("link", { name: "Notebooks" }).click();
  await expect(
    page.getByRole("heading", { name: "Your notebooks" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Add a notebook" }),
  ).toHaveCount(0);
  await expect(page.getByText("6 sources")).toBeVisible();

  await page.evaluate((target) => {
    history.pushState(null, "", target);
    dispatchEvent(new PopStateEvent("popstate"));
  }, "/n/other-notebook");
  await expect(
    page.getByText("This notebook cannot be opened from this session"),
  ).toBeVisible();
  await expect(
    page.getByRole("link", { name: "Return to your notebook" }),
  ).toBeVisible();
});

test("fleet: start a stopped cloud notebook, inspect cloud accounts, and view Add notebook ways", async ({
  page,
}) => {
  await login(page);
  const archiveCard = page
    .locator(".notebook-card")
    .filter({ hasText: "Research archive" });
  await expect(archiveCard.getByText("Stopped", { exact: true })).toBeVisible();
  await expect(
    archiveCard.getByText(/Stopped manually with glm cloud stop/),
  ).toBeVisible();

  // 1. Timed-out cloud start (504) that reverts to STOPPED
  await page.evaluate(async () => {
    await fetch("/api/v1/__mock/cloud-start-mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        slug: "archive",
        mode: "timeout",
        targetState: "STOPPED",
        detail:
          "Timed out waiting for AVAILABLE; check cloud status before retrying",
      }),
    });
  });
  await archiveCard.getByRole("button", { name: "Start", exact: true }).click();
  await expect(archiveCard.getByRole("alert")).toContainText(
    "Cloud start timed out. Check the database state before retrying.",
  );
  await expect(
    archiveCard.getByText(
      "Timed out waiting for AVAILABLE; check cloud status before retrying",
    ),
  ).toHaveCount(0);
  await expect(
    archiveCard.getByRole("button", { name: "Start", exact: true }),
  ).toBeEnabled();

  // 2. Failed cloud start (409) in English and Traditional Chinese, plus reload after failed start
  await page.evaluate(async () => {
    await fetch("/api/v1/__mock/cloud-start-mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        slug: "archive",
        mode: "fail",
        targetState: "STOPPED",
        detail: "Cannot start a database in PROVISIONING",
      }),
    });
  });
  await archiveCard.getByRole("button", { name: "Start", exact: true }).click();
  await expect(archiveCard.getByRole("alert")).toContainText(
    "Could not start the cloud database.",
  );
  await expect(
    archiveCard.getByText("Cannot start a database in PROVISIONING"),
  ).toHaveCount(0);

  // Reload in Traditional Chinese after failed start: user still sees why it failed and can try again
  await page.evaluate(() => localStorage.setItem("glm.language", "zh-Hant"));
  await page.reload();
  await page.getByLabel("存取權杖", { exact: true }).fill("demo-owner");
  await page.getByRole("button", { name: "登入", exact: true }).click();
  const archiveCardZh = page
    .locator(".notebook-card")
    .filter({ hasText: "Research archive" });
  await expect(archiveCardZh.getByRole("alert")).toContainText(
    "無法啟動雲端資料庫。",
  );
  await expect(
    archiveCardZh.getByText("Cannot start a database in PROVISIONING"),
  ).toHaveCount(0);
  await expect(
    archiveCardZh.getByRole("button", { name: "啟動", exact: true }),
  ).toBeEnabled();

  // Switch back to English and succeed on retry
  await preference(page, "English", "筆記本選單");
  await page.evaluate(async () => {
    await fetch("/api/v1/__mock/cloud-start-mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ slug: "archive", mode: "succeed" }),
    });
  });
  await archiveCard.getByRole("button", { name: "Start", exact: true }).click();
  await expect(
    archiveCard.getByRole("link", { name: "Open", exact: true }),
  ).toBeVisible();

  await page.getByRole("button", { name: "Add a notebook" }).click();
  const dialog = page.getByRole("dialog");
  await expect(
    dialog.getByText("1. Register a database you already have"),
  ).toBeVisible();
  await expect(
    dialog.getByText("2. Create an Always Free cloud database"),
  ).toBeVisible();
  await expect(
    dialog.getByText(/research \(us-sanjose-1\): 1 free slot\(s\) available/),
  ).toBeVisible();
  await dialog.getByRole("link", { name: "Cloud databases" }).click();

  await expect(
    page.getByRole("heading", { name: "Cloud databases" }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "research", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "archive-west", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "field-east", exact: true }),
  ).toBeVisible();
  await expect(page.getByRole("alert")).toContainText(
    "Could not query Oracle Cloud right now. Please try again.",
  );
  await expect(
    page.getByText("OCI API key rejected (401 NotAuthenticated)"),
  ).toHaveCount(0);
  await expect(page.getByText("google-lm-canopy")).toBeVisible();
  await expect(
    page.getByText("Not registered as a notebook", { exact: true }),
  ).toBeVisible();
});

test("entry script abort and bounded-time delay show self-contained index.html notice with reload in en and zh-Hant across light and dark themes, and normal start shows no flash", async ({
  page,
}) => {
  test.setTimeout(60000);
  const entryScriptPattern =
    /\/(assets\/index-[^/]+\.js|src\/main\.tsx)(\?.*)?$/;

  // 1. Normal start shows no flash of #glm-boot-fallback
  await page.addInitScript(() => {
    if (!localStorage.getItem("glm.language"))
      localStorage.setItem("glm.language", "en");
    if (!localStorage.getItem("glm.theme"))
      localStorage.setItem("glm.theme", "light");
  });
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "Your research, together." }),
  ).toBeVisible();
  const sawVisibleFallbackOnNormalStart = await page.evaluate(() => {
    const el = document.getElementById("glm-boot-fallback");
    return Boolean(el && !el.hidden && getComputedStyle(el).display !== "none");
  });
  expect(sawVisibleFallbackOnNormalStart).toBe(false);

  // 2. Aborting the entry script request (plus bundle stylesheet) in English (light theme) shows notice and reload recovers once unblocked
  let blockEntry = true;
  await page.route(entryScriptPattern, async (route) => {
    if (blockEntry) {
      await route.abort("failed");
    } else {
      await route.continue();
    }
  });
  await page.route(/\/assets\/.*\.css$/, async (route) => {
    if (blockEntry) {
      await route.abort("failed");
    } else {
      await route.continue();
    }
  });

  await page.goto("/");
  const fallback = page.locator("#glm-boot-fallback");
  await expect(fallback).toBeVisible();
  await expect(
    fallback.getByRole("heading", { name: "Application could not start" }),
  ).toBeVisible();
  await expect(
    fallback.getByText(
      "The application did not finish starting in time. Please try again.",
    ),
  ).toBeVisible();
  const lightColors = await page.evaluate(() => {
    const bodyBg = getComputedStyle(
      document.getElementById("glm-boot-fallback")!,
    ).backgroundColor;
    const btnBg = getComputedStyle(
      document.getElementById("glm-boot-reload")!,
    ).backgroundColor;
    return {
      theme: document.documentElement.dataset.theme,
      lang: document.documentElement.lang,
      bodyBg,
      btnBg,
    };
  });
  expect(lightColors.theme).toBe("light");
  expect(lightColors.lang).toBe("en");
  expect(lightColors.bodyBg).toBe("rgb(245, 245, 245)");
  expect(lightColors.btnBg).toBe("rgb(18, 123, 197)");

  // Clicking Reload after unblocking the entry script loads the app
  blockEntry = false;
  await fallback.getByRole("button", { name: "Reload", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Your research, together." }),
  ).toBeVisible();
  await expect(fallback).toBeHidden();

  // 3. Aborting the entry script request in Traditional Chinese (dark theme) shows zh-Hant notice with dark theme tokens
  await page.evaluate(() => {
    localStorage.setItem("glm.language", "zh-Hant");
    localStorage.setItem("glm.theme", "dark");
  });
  blockEntry = true;
  await page.goto("/");
  await expect(fallback).toBeVisible();
  await expect(
    fallback.getByRole("heading", { name: "應用程式無法啟動" }),
  ).toBeVisible();
  await expect(
    fallback.getByText("應用程式未能在時間內完成啟動，請再試一次。"),
  ).toBeVisible();
  await expect(
    fallback.getByRole("button", { name: "重新載入", exact: true }),
  ).toBeVisible();
  const darkColors = await page.evaluate(() => {
    const bodyBg = getComputedStyle(
      document.getElementById("glm-boot-fallback")!,
    ).backgroundColor;
    const cardBg = getComputedStyle(
      document.querySelector(".glm-boot-card")!,
    ).backgroundColor;
    return {
      theme: document.documentElement.dataset.theme,
      lang: document.documentElement.lang,
      bodyBg,
      cardBg,
    };
  });
  expect(darkColors.theme).toBe("dark");
  expect(darkColors.lang).toBe("zh-Hant");
  expect(darkColors.bodyBg).toBe("rgb(37, 37, 37)");
  expect(darkColors.cardBg).toBe("rgb(20, 20, 20)");
  await page.unroute(entryScriptPattern);
  await page.unroute(/\/assets\/.*\.css$/);

  // 4. Delaying the entry script past the bound in English shows the notice and reload button
  const holdResolvers: (() => void)[] = [];
  await page.route(entryScriptPattern, async (route) => {
    await new Promise<void>((resolve) => {
      holdResolvers.push(resolve);
    });
    await route.continue().catch(() => {});
  });
  await page.evaluate(() => {
    localStorage.setItem("glm.language", "en");
    localStorage.setItem("glm.theme", "light");
  });
  await page.goto("/", { waitUntil: "commit" });
  await expect(fallback).toBeHidden();
  await expect(
    fallback.getByRole("heading", { name: "Application could not start" }),
  ).toBeVisible({ timeout: 8000 });
  await expect(
    fallback.getByRole("button", { name: "Reload", exact: true }),
  ).toBeVisible();
  for (const r of holdResolvers.splice(0)) r();

  // 5. Delaying the entry script past the bound in Traditional Chinese shows the zh-Hant notice and reload button
  await page.evaluate(() => {
    localStorage.setItem("glm.language", "zh-Hant");
    localStorage.setItem("glm.theme", "dark");
  });
  await page.goto("/", { waitUntil: "commit" });
  await expect(fallback).toBeHidden();
  await expect(
    fallback.getByRole("heading", { name: "應用程式無法啟動" }),
  ).toBeVisible({ timeout: 8000 });
  await expect(
    fallback.getByRole("button", { name: "重新載入", exact: true }),
  ).toBeVisible();
  for (const r of holdResolvers.splice(0)) r();
  await page.unroute(entryScriptPattern);
});
