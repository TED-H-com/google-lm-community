import { test, expect, type Page } from "../browser-fixtures";
import { readFile, mkdir } from "node:fs/promises";
import path from "node:path";

const nb = process.env.GLM_E2E_NOTEBOOK ?? "live";
const tokensPath = process.env.GLM_LIVE_TOKENS_FILE;

interface LiveTokens {
  owner: string;
  rw: string;
  ro: string;
}

async function getTokens(): Promise<LiveTokens> {
  if (!tokensPath) throw new Error("GLM_LIVE_TOKENS_FILE is required");
  return JSON.parse(await readFile(tokensPath, "utf-8")) as LiveTokens;
}

async function shot(page: Page, name: string) {
  const directory = process.env.GLM_SHOTS_DIR;
  if (!directory) return;
  await mkdir(directory, { recursive: true });
  await page.evaluate(() => document.fonts.ready);
  await page.screenshot({
    path: path.join(directory, `review2-live-${name}.png`),
    animations: "disabled",
  });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
}

test.describe("authenticated real notebook @live", () => {
  test.skip(!tokensPath, "Requires authenticated live server run");

  test.beforeEach(async ({ page }) => {
    await page.route("**/*", (route) => {
      const url = new URL(route.request().url());
      return ["127.0.0.1", "localhost"].includes(url.hostname)
        ? route.continue()
        : route.abort();
    });
  });

  test("deep link while signed out, wrong token, owner sign-in, reload, nonexistent notebook, sign out and Back", async ({
    page,
  }) => {
    const tokens = await getTokens();

    // 1. Deep link while signed out preserves the address
    await page.goto(`/n/${nb}/settings`);
    expect(new URL(page.url()).pathname).toBe(`/n/${nb}/settings`);
    await expect(
      page.getByLabel("Access token", { exact: true }),
    ).toBeVisible();

    // 2. Wrong token shows translated message without retry button
    await page
      .getByLabel("Access token", { exact: true })
      .fill("invalid-token-value");
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(
      page.getByText("Please sign in or check your access token."),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Try again", exact: true }),
    ).toHaveCount(0);

    // 3. Right owner token lands on the deep-linked settings page
    await page.getByLabel("Access token", { exact: true }).fill(tokens.owner);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "Notebook settings" }),
    ).toBeVisible();
    expect(new URL(page.url()).pathname).toBe(`/n/${nb}/settings`);

    // 4. Reload keeps session
    await page.reload();
    await expect(
      page.getByRole("heading", { name: "Notebook settings" }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Save", exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Create token", exact: true }),
    ).toBeVisible();

    // 5. Nonexistent notebook shows single whole-page answer, no workspace panels
    await page.goto("/n/no-such-notebook");
    await expect(
      page.getByText("This notebook cannot be opened from this session"),
    ).toBeVisible();
    await expect(
      page.getByRole("link", { name: "Back to your notebooks" }),
    ).toBeVisible();
    await expect(page.locator(".error-state")).toHaveCount(0);
    await shot(page, "owner-inaccessible-1440");

    // 6. Cloud fleet page against the real server renders cleanly for owner
    const cloudProfilesResPromise = page.waitForResponse((res) =>
      res.url().includes("/api/v1/cloud/profiles"),
    );
    await page.goto("/cloud");
    await cloudProfilesResPromise;
    await expect(
      page.getByRole("heading", { name: "Cloud databases" }),
    ).toBeVisible();
    await expect(page.locator(".cloud-page > .loading")).toHaveCount(0);
    await expect(page.locator(".cloud-page > .error-state")).toHaveCount(0);
    await expect(
      page
        .locator(".cloud-accounts")
        .or(page.getByText("No cloud accounts configured"))
        .or(page.getByText("Cloud SDK not installed")),
    ).toBeVisible();

    // Return to notebook and sign out, then Back
    await page.goto(`/n/${nb}`);
    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toBeVisible();
    await page
      .getByRole("button", { name: "Notebook menu", exact: true })
      .click();
    await page.getByRole("menuitem", { name: "Sign out", exact: true }).click();
    await expect(
      page.getByLabel("Access token", { exact: true }),
    ).toBeVisible();
    await page.goBack();
    await expect(
      page.getByLabel("Access token", { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toHaveCount(0);
  });

  test("notebook token with read and write works across workspace, notes, settings, and single-card home", async ({
    page,
  }) => {
    const tokens = await getTokens();
    await page.goto("/");
    await page.getByLabel("Access token", { exact: true }).fill(tokens.rw);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();

    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Add sources", exact: true }),
    ).toBeVisible();
    await expect(
      page.getByLabel("Ask a question about your sources…"),
    ).toBeVisible();

    // Settings: General is editable (perform a real write), Tokens section states scope requirement
    await page.getByRole("link", { name: "Settings", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "Notebook settings" }),
    ).toBeVisible();
    await page
      .getByLabel("Description", { exact: true })
      .fill("RW token verified description");
    const saveButton = page.getByRole("button", { name: "Save", exact: true });
    await expect(saveButton).toBeVisible();
    const patchPromise = page.waitForResponse(
      (res) =>
        res.url().endsWith(`/api/v1/notebooks/${nb}`) &&
        res.request().method() === "PATCH",
    );
    await saveButton.click();
    expect((await patchPromise).status()).toBe(200);
    await expect(
      page.getByText(
        "Access tokens can only be managed by the notebook owner or a token with the tokens scope.",
      ),
    ).toBeVisible();
    await expect(page.locator(".error-state")).toHaveCount(0);

    // Notes: open `/n/${nb}/notes` and create + save a note with the read+write token
    await page.goto(`/n/${nb}/notes`);
    await expect(
      page.getByRole("heading", { name: "Notes", exact: true }),
    ).toBeVisible();
    await page
      .locator(".note-library")
      .getByRole("button", { name: "New note", exact: true })
      .click();
    await page.getByLabel("Title", { exact: true }).fill("RW Token Note");
    await page.getByRole("button", { name: "Markdown", exact: true }).click();
    const notePostPromise = page.waitForResponse(
      (res) =>
        res.url().endsWith(`/api/v1/notebooks/${nb}/notes`) &&
        res.request().method() === "POST",
    );
    await page
      .getByLabel("Note content", { exact: true })
      .fill("Saved by rw token.");
    expect([200, 201, 202]).toContain((await notePostPromise).status());
    await expect(page.getByText("Saved", { exact: true })).toBeVisible();

    // Home list `/` shows single card with exact real source count and no Add a notebook button
    const statsRes = await page.request.get(`/api/v1/notebooks/${nb}/stats`, {
      headers: { Authorization: `Bearer ${tokens.rw}` },
    });
    expect(statsRes.ok()).toBe(true);
    const statsJson = (await statsRes.json()) as {
      sources_by_status?: Record<string, number>;
    };
    const exactSources = Object.values(
      statsJson.sources_by_status ?? {},
    ).reduce((acc, n) => acc + n, 0);
    expect(exactSources).toBeGreaterThan(0);

    await page.goto("/");
    await expect(
      page.getByRole("heading", { name: "Your notebooks" }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Add a notebook" }),
    ).toHaveCount(0);
    await expect(page.locator(".notebook-card")).toHaveCount(1);
    await expect(page.locator(".notebook-card")).toContainText(
      `${exactSources} sources`,
    );

    // Following a link to another notebook or /cloud shows single whole-page answer and does NOT sign out
    await page.goto("/cloud");
    await expect(
      page.getByText("This notebook cannot be opened from this session"),
    ).toBeVisible();
    await expect(
      page.getByRole("link", { name: "Return to your notebook" }),
    ).toBeVisible();
    await page.goto("/n/another-notebook");
    await expect(
      page.getByText("This notebook cannot be opened from this session"),
    ).toBeVisible();
    await page.getByRole("link", { name: "Return to your notebook" }).click();
    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toBeVisible();
  });

  test("read-only notebook token hides write actions across every screen in English and Traditional Chinese", async ({
    page,
  }) => {
    const tokens = await getTokens();

    // First verify in English at 1440 across /, Workspace, Viewer, Pages, Activity, Connect, Notes, and Settings
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/");
    await page.getByLabel("Access token", { exact: true }).fill(tokens.ro);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();

    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toBeVisible();
    await expect(
      page
        .locator(".chat-pane")
        .getByText("This session has read-only access to this notebook."),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Add sources", exact: true }),
    ).toHaveCount(0);

    // Open a source in the Viewer as a read-only token
    await page.locator(".source-open").first().click();
    await expect(page.getByLabel("Source", { exact: true })).toBeVisible();

    // Check `/` single-card home for read-only token
    await page.getByRole("link", { name: "Notebooks" }).click();
    await expect(page.locator(".notebook-card")).toHaveCount(1);
    await expect(
      page.getByRole("button", { name: "Add a notebook" }),
    ).toHaveCount(0);

    // Check Pages, Activity, Connect, Notes, and Settings in English
    await page.goto(`/n/${nb}/pages`);
    await expect(page.getByLabel("Ask for an illustrated answer…")).toHaveCount(
      0,
    );
    await expect(page.locator(".block-actions")).toHaveCount(0);

    await page.goto(`/n/${nb}/activity`);
    await expect(
      page.getByRole("heading", { name: "Activity", exact: true }),
    ).toBeVisible();

    await page.goto(`/n/${nb}/settings`);
    await expect(
      page.getByRole("heading", { name: "Notebook settings" }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Save", exact: true }),
    ).toHaveCount(0);
    await expect(
      page.getByRole("heading", { name: "Connect", exact: true }),
    ).toBeVisible();

    await page.goto(`/n/${nb}/notes`);
    await expect(
      page.getByRole("button", { name: "New note", exact: true }),
    ).toHaveCount(0);

    // Now switch to Traditional Chinese at 390x844 and check mobile screens
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => {
      localStorage.setItem("glm.language", "zh-Hant");
    });
    await page.goto(`/n/${nb}`);

    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toBeVisible();
    await expect(
      page
        .locator(".chat-pane")
        .getByText("目前的工作階段對此筆記本僅有唯讀權限。"),
    ).toBeVisible();
    await expect(page.getByLabel("針對來源提出問題…")).toHaveCount(0);
    await shot(page, "ro-workspace-zh-390");

    // Check Sources tab on mobile
    await page
      .locator(".mobile-tabs")
      .getByRole("button", { name: "來源", exact: true })
      .click();
    await expect(
      page
        .locator(".sources-pane")
        .getByText("目前的工作階段對此筆記本僅有唯讀權限。"),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "新增來源", exact: true }),
    ).toHaveCount(0);
    await shot(page, "ro-sources-zh-390");

    // Check Settings on mobile in Traditional Chinese (the exact case from the review)
    await page.getByRole("button", { name: "筆記本選單", exact: true }).click();
    await page.getByRole("menuitem", { name: "設定", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "筆記本設定" }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "儲存", exact: true }),
    ).toHaveCount(0);
    await expect(page.locator(".error-state")).toHaveCount(0);
    await expect(
      page.getByText(
        "只有筆記本擁有者或具備權杖管理權限的工作階段可以管理存取權杖。",
      ),
    ).toBeVisible();
    await shot(page, "ro-settings-zh-390");

    // Check Notes page on mobile in Traditional Chinese
    await page.getByRole("button", { name: "筆記本選單", exact: true }).click();
    await page.getByRole("menuitem", { name: "筆記", exact: true }).click();
    await expect(
      page.getByRole("button", { name: "新增筆記", exact: true }),
    ).toHaveCount(0);
    await shot(page, "ro-notes-zh-390");

    // Complete the same read-only surface checks in Traditional Chinese at phone width.
    await page.goto("/");
    await expect(page.locator(".notebook-card")).toHaveCount(1);
    await page.goto(`/n/${nb}/pages`);
    await expect(
      page.getByRole("heading", { name: "回答頁面", exact: true }),
    ).toBeVisible();
    await expect(page.locator(".pages-composer")).toHaveCount(0);
    await page.goto(`/n/${nb}/activity`);
    await expect(
      page.getByRole("heading", { name: "活動", exact: true }),
    ).toBeVisible();
    await page.goto(`/n/${nb}/settings`);
    await expect(
      page.getByRole("heading", { name: "連接工具", exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "儲存", exact: true }),
    ).toHaveCount(0);
    await page.goto(`/n/${nb}`);
    await page
      .locator(".mobile-tabs")
      .getByRole("button", { name: "來源", exact: true })
      .click();
    await page.locator(".source-open").first().click();
    await expect(page.getByRole("complementary", { name: "來源內容", exact: true })).toBeVisible();
    await shot(page, "ro-viewer-zh-390");
  });

  test("revoking a token while editing a note transitions to sign-in on write and preserves unsaved text across re-authentication", async ({
    page,
  }) => {
    const tokens = await getTokens();

    // Create a temporary read+write token and an initial note using the owner token
    const createdTokenRes = await page.request.post(
      `/api/v1/notebooks/${nb}/tokens`,
      {
        headers: { Authorization: `Bearer ${tokens.owner}` },
        data: { name: "ephemeral-rw", scopes: ["read", "write"] },
      },
    );
    expect(createdTokenRes.ok()).toBe(true);
    const createdToken = (await createdTokenRes.json()) as {
      record: { id: string };
      token: string;
    };

    const createdNoteRes = await page.request.post(
      `/api/v1/notebooks/${nb}/notes`,
      {
        headers: {
          Authorization: `Bearer ${tokens.owner}`,
          "Idempotency-Key": `live-revoke-note-${Date.now()}`,
        },
        data: {
          title: "Revocation Draft Note",
          text: "Saved before revocation.",
          provenance: "original",
        },
      },
    );
    expect(createdNoteRes.ok()).toBe(true);

    // Sign in with the temporary token and open the note in Markdown mode
    await page.goto(`/n/${nb}/notes`);
    await page
      .getByLabel("Access token", { exact: true })
      .fill(createdToken.token);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await page.getByText("Revocation Draft Note").click();
    await page.getByRole("button", { name: "Markdown", exact: true }).click();
    const editor = page.getByLabel("Note content", { exact: true });
    await expect(editor).toHaveValue("Saved before revocation.");

    // Revoke the temporary token while the note page stays open
    const revokeRes = await page.request.delete(
      `/api/v1/notebooks/${nb}/tokens/${createdToken.record.id}`,
      {
        headers: { Authorization: `Bearer ${tokens.owner}` },
      },
    );
    expect(revokeRes.ok()).toBe(true);

    // Type new text; autosave write gets 401 -> session check -> SignIn form
    await editor.fill("Typed after live token revocation.");
    await expect(
      page.getByLabel("Access token", { exact: true }),
    ).toBeVisible();

    // Sign back in with the valid rw token -> unsaved text is retained and saved
    await page.getByLabel("Access token", { exact: true }).fill(tokens.rw);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    const restoredEditor = page.getByLabel("Note content", { exact: true });
    await expect(restoredEditor).toHaveValue(
      "Typed after live token revocation.",
    );
    await expect(page.locator(".note-save-status")).toHaveText("Saved");
  });

  test("owner recovers an uninitialized notebook and a notebook that needs a migration by restoring an archive through the browser, while a notebook token sees no recovery controls", async ({
    page,
  }) => {
    // Two complete schema rebuilds plus initialization, migration and authentication.
    // Loaded runs took 90 s overall and exceeded the old 60 s restore expectation.
    // These bounds cover that database work; completion and restored content stay required.
    test.setTimeout(540000);
    const tokens = await getTokens();
    await page.addInitScript(() => {
      Object.defineProperty(window, "showSaveFilePicker", {
        value: undefined,
        configurable: true,
      });
    });

    // Anonymous pages and endpoints reveal no notebook state, including unknown slugs.
    for (const slug of ["uninit", "outdated", "interrupted", "absent"]) {
      await page.goto(`/n/${slug}/settings`);
      await expect(
        page.getByLabel("Access token", { exact: true }),
      ).toBeVisible();
      await expect(page.locator("#archive")).toHaveCount(0);
      for (const suffix of [
        "",
        "/archive/restore",
        "/archive/restore-clear",
        "/migrate",
      ]) {
        const url = `/api/v1/notebooks/${slug}${suffix}`;
        const response =
          suffix.endsWith("clear") || suffix === "/migrate"
            ? await page.request.post(url, {
                headers: { "X-GLM-Request": "1" },
              })
            : await page.request.get(url);
        expect(response.status()).toBe(401);
        expect((await response.json()).code).toBe("unauthorized");
      }
    }
    // 1. A notebook token sees no recovery controls or private state
    await page.goto("/");
    await page.getByLabel("Access token", { exact: true }).fill(tokens.rw);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toBeVisible();

    for (const target of [
      "/n/uninit/settings",
      "/n/outdated/settings",
      "/n/interrupted/settings",
    ]) {
      await page.goto(target);
      const slug = target.split("/")[2];
      const stateResponse = await page.request.get(
        `/api/v1/notebooks/${slug}/archive/restore`,
      );
      expect(stateResponse.status()).toBe(403);
      expect((await stateResponse.json()).code).toBe("insufficient_scope");
      const clearResponse = await page.request.post(
        `/api/v1/notebooks/${slug}/archive/restore-clear`,
        {
          headers: { "X-GLM-Request": "1" },
        },
      );
      expect(clearResponse.status()).toBe(403);
      expect((await clearResponse.json()).code).toBe("insufficient_scope");
      await expect(
        page.getByText("This notebook cannot be opened from this session"),
      ).toBeVisible();
      await expect(
        page.getByRole("button", { name: "Initialize notebook" }),
      ).toHaveCount(0);
      await expect(
        page.getByRole("button", { name: "Apply migrations" }),
      ).toHaveCount(0);
      await expect(
        page.getByRole("button", { name: "Clear restore mark" }),
      ).toHaveCount(0);
    }

    // Sign out of notebook token and sign in as owner
    await page.goto(`/n/${nb}`);
    await page
      .getByRole("button", { name: "Notebook menu", exact: true })
      .click();
    await page.getByRole("menuitem", { name: "Sign out", exact: true }).click();
    await page.getByLabel("Access token", { exact: true }).fill(tokens.owner);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "Your notebooks" }),
    ).toBeVisible();

    // Recover an interrupted post-load migration at phone width in Traditional Chinese.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => localStorage.setItem("glm.language", "zh-Hant"));
    await page.goto("/n/interrupted/settings");
    await expect(page.locator("#archive-restore-title")).toBeVisible();
    const clear = page
      .locator("#archive button")
      .filter({ hasText: "清除還原標記" });
    const cleared = page.waitForResponse((r) =>
      r.url().endsWith("/archive/restore-clear"),
    );
    await clear.click();
    expect((await cleared).status()).toBe(200);
    await expect(
      page.getByRole("heading", { name: "Interrupted notebook", exact: true }),
    ).toBeVisible();
    await shot(page, "recovered-interrupted-zh-390");
    await page.evaluate(() => localStorage.setItem("glm.language", "en"));
    await page.setViewportSize({ width: 1440, height: 900 });

    // 2. Download an archive from the populated live notebook through the browser
    await page.goto(`/n/${nb}/settings`);
    const archiveSection = page.locator("#archive");
    await archiveSection
      .getByLabel("Leave out access tokens and other credentials", {
        exact: true,
      })
      .check();
    const downloadPromise = page.waitForEvent("download");
    await archiveSection
      .getByRole("button", { name: "Download archive", exact: true })
      .click();
    const archivePath = await (await downloadPromise).path();
    expect(archivePath).toBeTruthy();

    // 3. Recover uninitialized notebook (uninit): open /n/uninit -> click Settings -> initialize -> restore archive
    await page.goto("/n/uninit");
    await expect(
      page.getByText("This notebook database has not been initialized yet."),
    ).toBeVisible();
    await page.getByRole("link", { name: "Settings", exact: true }).click();
    await expect(page.locator("#archive-restore-title")).toBeVisible();
    await expect(
      archiveSection.getByText(
        /This notebook database is not initialized yet\./,
      ),
    ).toBeVisible();
    await archiveSection
      .getByLabel("Title", { exact: true })
      .fill("Temporary uninit title");
    await archiveSection
      .getByLabel("Embedding model", { exact: true })
      .selectOption("fake");
    await archiveSection
      .getByRole("button", { name: "Initialize notebook", exact: true })
      .click();
    // Eager schema allocation took 43.55 s in the concurrent Oracle run; this
    // observes completion with headroom, without imposing a 30 s initialization SLA.
    await expect(
      archiveSection.getByRole("button", { name: "Choose file", exact: true }),
    ).toBeVisible({ timeout: 120000 });
    await archiveSection.locator("input[type=file]").setInputFiles(archivePath);
    await archiveSection
      .getByRole("button", { name: "Restore", exact: true })
      .click();
    await expect(
      archiveSection.getByText("Restore finished", { exact: true }),
    ).toBeVisible({ timeout: 180000 });
    await expect(
      archiveSection.getByText(/Checked against the archive: all/),
    ).toBeVisible();

    // Verify restored notebook uninit opens in the workspace with the restored title and sources
    await page.getByRole("link", { name: "Conversation", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toBeVisible();
    await expect(
      page
        .locator(".source-row")
        .filter({ hasText: "Shade observations" })
        .first(),
    ).toBeVisible();

    // 4. Recover needs_migration notebook (outdated): open /n/outdated/settings -> Apply migrations -> restore archive
    await page.goto("/n/outdated/settings");
    await expect(page.locator("#archive-restore-title")).toBeVisible();
    await expect(
      archiveSection.getByText(
        /This notebook database needs an update before it can take an archive\./,
      ),
    ).toBeVisible();
    await archiveSection
      .getByRole("button", { name: "Apply migrations", exact: true })
      .click();
    await expect(
      archiveSection.getByRole("button", { name: "Choose file", exact: true }),
    ).toBeVisible({ timeout: 30000 });
    await archiveSection.locator("input[type=file]").setInputFiles(archivePath);
    await archiveSection
      .getByRole("button", { name: "Restore", exact: true })
      .click();
    await expect(
      archiveSection.getByText("Restore finished", { exact: true }),
    ).toBeVisible({ timeout: 180000 });
    await expect(
      archiveSection.getByText(/Checked against the archive: all/),
    ).toBeVisible();

    await page.getByRole("link", { name: "Conversation", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
    ).toBeVisible();
    await expect(
      page
        .locator(".source-row")
        .filter({ hasText: "Shade observations" })
        .first(),
    ).toBeVisible();
  });
});
