import { test, expect, type Page } from "../browser-fixtures";
import { mkdir, readFile } from "node:fs/promises";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const shots =
  process.env.GLM_SHOTS_DIR ??
  path.resolve(process.cwd(), "../.agent/shots");
const here = path.dirname(fileURLToPath(import.meta.url));
const catalog = (language: string): Record<string, string> =>
  JSON.parse(
    readFileSync(
      path.join(here, `../../src/features/archive/locales/${language}.json`),
      "utf8",
    ),
  );
const en = catalog("en");
/** The fixed start of a catalogue sentence (before its first variable). */
const lead = (text: string) => text.split("{")[0];

async function signIn(page: Page, language: string, target: string) {
  await page.goto(target);
  await page
    .getByLabel(language === "en" ? "Access token" : "存取權杖", {
      exact: true,
    })
    .fill("demo");
  await page
    .getByRole("button", {
      name: language === "en" ? "Sign in" : "登入",
      exact: true,
    })
    .click();
}
async function noOverflow(page: Page) {
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
}
async function capture(page: Page, name: string, anchor: string) {
  await page.evaluate(() => document.fonts.ready);
  await expect(page.locator(".loading")).toHaveCount(0);
  await page
    .locator(anchor)
    .evaluate((el) => el.scrollIntoView({ block: "start" }));
  await noOverflow(page);
  await page.screenshot({
    path: path.join(shots, `${name}.png`),
    animations: "disabled",
  });
}
const archiveFile = (content: string, name = "urban.glma") => ({
  name,
  mimeType: "application/octet-stream",
  buffer: Buffer.from(content),
});
async function chooseFile(page: Page, content: string, name?: string) {
  await page
    .locator("#archive input[type=file]")
    .setInputFiles(archiveFile(content, name));
}
const restoreButton = (page: Page, name = en["archive.restore.start"]) =>
  page.locator("#archive").getByRole("button", { name, exact: true });

for (const width of [1440, 768, 390])
  for (const theme of ["light", "dark"])
    for (const language of ["en", "zh-Hant"]) {
      test(`archive ${width} ${theme} ${language}`, async ({ page }) => {
        test.setTimeout(90000);
        const t = catalog(language);
        await mkdir(shots, { recursive: true });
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
        const suffix = `${theme}-${language}-${width}`;
        const section = page.locator("#archive");

        await signIn(page, language, "/n/urban/settings");
        await expect(
          section.getByRole("button", { name: t["archive.download.start"] }),
        ).toBeEnabled();
        await expect(
          section.getByText(lead(t["archive.restore.notEmpty"])),
        ).toBeVisible();
        await expect(section.locator("input[type=file]")).toHaveCount(0);
        await capture(page, `archive-download-${suffix}`, "#archive");
        await capture(
          page,
          `archive-not-empty-${suffix}`,
          "#archive-restore-title",
        );

        await signIn(page, language, "/n/fresh/settings");
        await expect(
          section.getByRole("button", { name: t["archive.restore.choose"] }),
        ).toBeVisible();
        await capture(
          page,
          `archive-restore-${suffix}`,
          "#archive-restore-title",
        );
        await chooseFile(page, "GLMA\ndamaged member");
        await restoreButton(page, t["archive.restore.start"]).click();
        await expect(
          section.getByText(t["archive.error.archive_damaged"]),
        ).toBeVisible();
        await capture(
          page,
          `archive-error-${suffix}`,
          "#archive-restore-title",
        );
        await chooseFile(page, "GLMA\n{}");
        await restoreButton(page, t["archive.restore.start"]).click();
        await expect(
          section.getByText(lead(t["archive.result.succeeded"])),
        ).toBeVisible();
        await capture(
          page,
          `archive-result-${suffix}`,
          "#archive-restore-title",
        );

        await signIn(page, language, "/n/moving/settings");
        await expect(
          section.getByText(t["archive.phase.loading"]),
        ).toBeVisible();
        await capture(
          page,
          `archive-running-${suffix}`,
          "#archive-restore-title",
        );

        await signIn(page, language, "/n/interrupted/settings");
        await expect(
          section.getByText(t["archive.restore.incomplete"]),
        ).toBeVisible();
        await capture(
          page,
          `archive-incomplete-${suffix}`,
          "#archive-restore-title",
        );
      });
    }

test.describe("archive section", () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem("glm.language", "en");
      // Exercise the browser-download path; the picker path has its own test.
      Object.defineProperty(window, "showSaveFilePicker", {
        value: undefined,
        configurable: true,
      });
    });
  });

  test("downloads an archive with the passphrase in a header", async ({
    page,
  }) => {
    await signIn(page, "en", "/n/urban/settings");
    const section = page.locator("#archive");
    await section
      .getByLabel(en["archive.download.withoutCredentials"], { exact: true })
      .check();
    const field = section.getByLabel(en["archive.download.passphrase"], {
      exact: true,
    });
    await field.fill("short");
    await section
      .getByRole("button", { name: en["archive.download.start"] })
      .click();
    await expect(
      section.getByText(en["archive.error.passphrase_too_short"]),
    ).toBeVisible();
    await field.fill("correct horse battery");
    await section
      .getByRole("button", { name: en["archive.download.showPassphrase"] })
      .click();
    await expect(field).toHaveAttribute("type", "text");
    const requested = page.waitForRequest((r) => /\/archive\?/.test(r.url()));
    const downloaded = page.waitForEvent("download");
    await section
      .getByRole("button", { name: en["archive.download.start"] })
      .click();
    const request = await requested;
    expect(request.url()).toContain("without_credentials=true");
    expect(request.url()).not.toContain("horse");
    expect(await request.headerValue("x-archive-passphrase")).toBe(
      "correct horse battery",
    );
    const download = await downloaded;
    expect(download.suggestedFilename()).toBe("urban-20261110T144232Z.glma");
    const file = await download.path();
    const bytes = await readFile(file);
    expect(bytes.subarray(0, 8).toString()).toBe("GLMA-ENC");
    expect(bytes.byteLength).toBeGreaterThan(6 * 48 * 1024);
    await expect(
      section.getByText(/Saved urban-20261110T144232Z\.glma/),
    ).toBeVisible();
  });

  test("streams into the save picker when the browser offers one", async ({
    page,
  }) => {
    await page.addInitScript(() => {
      const saved: number[] = [];
      Object.assign(window, { __saved: saved, __closed: false });
      Object.defineProperty(window, "showSaveFilePicker", {
        configurable: true,
        value: async (options: { suggestedName: string }) => {
          Object.assign(window, { __name: options.suggestedName });
          return {
            createWritable: async () => ({
              write: async (chunk: Uint8Array) => {
                saved.push(chunk.byteLength);
              },
              close: async () => {
                Object.assign(window, { __closed: true });
              },
              abort: async () => {},
            }),
          };
        },
      });
    });
    await signIn(page, "en", "/n/urban/settings");
    await page
      .locator("#archive")
      .getByRole("button", { name: en["archive.download.start"] })
      .click();
    await expect(
      page.locator("#archive").getByText(/Saved urban-.*\.glma/),
    ).toBeVisible();
    const result = await page.evaluate(() => {
      const w = window as unknown as {
        __saved: number[];
        __closed: boolean;
        __name: string;
      };
      return { chunks: w.__saved.length, closed: w.__closed, name: w.__name };
    });
    expect(result.chunks).toBeGreaterThan(1);
    expect(result.closed).toBe(true);
    expect(result.name).toBe("urban-20261110T144232Z.glma");
  });

  test("reports a download that stops part way", async ({ page }) => {
    await signIn(page, "en", "/n/flaky/settings");
    const section = page.locator("#archive");
    await section
      .getByRole("button", { name: en["archive.download.start"] })
      .click();
    await expect(
      section.getByText(en["archive.error.download_interrupted"]),
    ).toBeVisible();
  });

  test("refuses to restore into a notebook with content", async ({ page }) => {
    await signIn(page, "en", "/n/urban/settings");
    const section = page.locator("#archive");
    await expect(
      section.getByText(
        "Restoring needs an empty notebook. This one already holds sources (3 rows) and notes (2 rows).",
      ),
    ).toBeVisible();
    await expect(section.getByText(/glm db init NEW/)).toBeVisible();
    await expect(
      section.getByText("glm archive import FILE.glma --into urban --replace"),
    ).toBeVisible();
    await expect(section.locator("input[type=file]")).toHaveCount(0);
    await expect(
      section.getByRole("button", { name: en["archive.restore.start"] }),
    ).toHaveCount(0);
  });

  test("restores into an empty notebook with progress and verification", async ({
    page,
  }) => {
    await signIn(page, "en", "/n/fresh/settings");
    const section = page.locator("#archive");
    await expect(restoreButton(page)).toBeDisabled();
    await expect(section.getByText(en["archive.restore.noFile"])).toBeVisible();
    await chooseFile(page, "GLMA\n{}");
    await expect(section.getByText(/urban\.glma · /)).toBeVisible();
    const posted = page.waitForRequest(
      (r) => r.method() === "POST" && r.url().endsWith("/archive/restore"),
    );
    await restoreButton(page).click();
    const request = await posted;
    expect(await request.headerValue("content-type")).toBe(
      "application/octet-stream",
    );
    await expect(section.getByRole("progressbar")).toBeVisible();
    await expect(
      section.getByText(en["archive.progress.continues"]),
    ).toBeVisible();
    await expect(section.getByText(/of 309 rows/)).toBeVisible();
    await expect(
      section.getByText("Restore finished", { exact: true }),
    ).toBeVisible();
    await expect(
      section.getByText(
        "Checked against the archive: all 11 tables and 309 rows match.",
      ),
    ).toBeVisible();
    await expect(
      section.getByText(en["archive.result.reembedding"]),
    ).toBeVisible();
    await expect(
      section.getByText(en["archive.restore.nextNeedsEmpty"]),
    ).toBeVisible();
    await expect(section.locator("input[type=file]")).toHaveCount(0);
  });

  test("round-trips a downloaded archive into an empty notebook", async ({
    page,
  }) => {
    await signIn(page, "en", "/n/urban/settings");
    const downloaded = page.waitForEvent("download");
    await page
      .locator("#archive")
      .getByRole("button", { name: en["archive.download.start"] })
      .click();
    const file = await (await downloaded).path();
    await signIn(page, "en", "/n/fresh/settings");
    await page.locator("#archive input[type=file]").setInputFiles(file);
    await restoreButton(page).click();
    await expect(
      page.locator("#archive").getByText("Restore finished", { exact: true }),
    ).toBeVisible();
  });

  test("explains every rejected file in a sentence", async ({ page }) => {
    await signIn(page, "en", "/n/fresh/settings");
    const section = page.locator("#archive");
    const cases: [string, string, string?][] = [
      ["GLMA\ndamaged", "archive_damaged"],
      ["GLMA\ntruncated", "archive_truncated"],
      ["GLMA\nnewer", "archive_newer"],
      ["PK\u0003\u0004 not an archive", "archive_unsupported"],
      ["GLMA-ENC\n{}", "archive_passphrase_required"],
      ["GLMA-ENC\n{}", "archive_wrong_passphrase", "not the passphrase"],
    ];
    for (const [content, code, passphrase] of cases) {
      await chooseFile(page, content);
      await section
        .getByLabel(en["archive.restore.passphrase"], { exact: true })
        .fill(passphrase ?? "");
      await restoreButton(page).click();
      await expect(section.getByRole("alert")).toContainText(
        en[`archive.error.${code}`],
      );
    }
    await expect(section.getByRole("alert")).toContainText(
      "Details: The passphrase does not decrypt the archive.",
    );
    await chooseFile(page, "GLMA-ENC\n{}");
    await section
      .getByLabel(en["archive.restore.passphrase"], { exact: true })
      .fill("correct horse battery");
    await restoreButton(page).click();
    await expect(
      section.getByText("Restore finished", { exact: true }),
    ).toBeVisible();
    await expect(section.getByText(/ · encrypted/)).toBeVisible();
  });

  test("shows which tables differ when verification fails", async ({
    page,
  }) => {
    await signIn(page, "en", "/n/fresh/settings");
    const section = page.locator("#archive");
    await chooseFile(page, "GLMA\nmismatch");
    await restoreButton(page).click();
    await expect(
      section.getByText("Restore failed", { exact: true }),
    ).toBeVisible();
    await expect(section.getByText(en["archive.verify.differs"])).toBeVisible();
    await expect(
      section.getByText("246 rows in the archive, 245 restored"),
    ).toBeVisible();
    await expect(section.getByRole("alert")).toContainText(
      en["archive.error.verification_failed"],
    );
  });

  test("attaches to a restore already running when the page opens", async ({
    page,
  }) => {
    await signIn(page, "en", "/n/moving/settings");
    const section = page.locator("#archive");
    await expect(section.getByText(en["archive.phase.loading"])).toBeVisible();
    await expect(section.getByRole("progressbar")).toBeVisible();
    await expect(
      section.getByText(en["archive.download.blockedRunning"]),
    ).toBeVisible();
    await expect(
      section.getByRole("button", { name: en["archive.download.start"] }),
    ).toBeDisabled();
    await expect(section.locator("input[type=file]")).toHaveCount(0);
  });

  test("offers to run an incomplete restore again", async ({ page }) => {
    await signIn(page, "en", "/n/interrupted/settings");
    const section = page.locator("#archive");
    await expect(
      section.getByText(en["archive.restore.incomplete"]),
    ).toBeVisible();
    await expect(
      section.getByText(en["archive.download.blockedIncomplete"]),
    ).toBeVisible();
    await chooseFile(page, "GLMA\n{}");
    await restoreButton(page, en["archive.restore.again"]).click();
    await expect(
      section.getByText("Restore finished", { exact: true }),
    ).toBeVisible();
    await expect(
      section.getByRole("button", { name: en["archive.download.start"] }),
    ).toBeEnabled();
  });

  test("explains a notebook that cannot take an archive", async ({ page }) => {
    await signIn(page, "en", "/n/reading/settings");
    const section = page.locator("#archive");
    await expect(
      section.getByText(en["archive.restore.uninitialized"]),
    ).toBeVisible();
    await expect(
      section.getByText(en["archive.download.blockedUninitialized"]),
    ).toBeVisible();
  });

  test("mock reports real unready states on GET /notebooks/:nb and owner recovers uninitialized, needs_migration, and intact-mark notebooks through Settings", async ({
    page,
  }) => {
    await signIn(page, "en", "/n/reading");
    // Unready notebooks report 409/503 from GET /api/v1/notebooks/:nb in the mock just as on the real server
    const unreadyChecks = await page.evaluate(async () => {
      const slugs = ["reading", "archive", "moving", "interrupted", "outdated"];
      const out: Record<string, { status: number; code?: string }> = {};
      for (const s of slugs) {
        const r = await fetch(`/api/v1/notebooks/${s}`);
        const body = await r.json().catch(() => ({}));
        out[s] = { status: r.status, code: body.code };
      }
      return out;
    });
    expect(unreadyChecks.reading).toEqual({
      status: 409,
      code: "database_uninitialized",
    });
    expect(unreadyChecks.archive).toEqual({
      status: 503,
      code: "database_unreachable",
    });
    expect(unreadyChecks.moving).toEqual({
      status: 409,
      code: "database_needs_migration",
    });
    expect(unreadyChecks.interrupted).toEqual({
      status: 409,
      code: "database_needs_migration",
    });
    expect(unreadyChecks.outdated).toEqual({
      status: 409,
      code: "database_needs_migration",
    });

    // Non-settings route /n/reading shows the uninitialized ErrorState, and header Settings link reaches /n/reading/settings
    await expect(
      page.getByText("This notebook database has not been initialized yet."),
    ).toBeVisible();
    await page.getByRole("link", { name: "Settings", exact: true }).click();
    const section = page.locator("#archive");
    await expect(
      section.getByText(en["archive.restore.uninitialized"]),
    ).toBeVisible();

    // Initialize reading right in Settings -> restore form appears -> restore succeeds
    await section.getByLabel("Title", { exact: true }).fill("Reading restored");
    await section
      .getByRole("button", { name: "Initialize notebook", exact: true })
      .click();
    await expect(
      section.getByRole("button", { name: en["archive.restore.choose"] }),
    ).toBeVisible();
    await chooseFile(page, "GLMA\n{}");
    await restoreButton(page).click();
    await expect(
      section.getByText("Restore finished", { exact: true }),
    ).toBeVisible();

    // Needs-migration notebook (/n/outdated/settings): apply migrations -> restore form appears -> restore succeeds
    await signIn(page, "en", "/n/outdated/settings");
    await expect(
      section.getByText(en["archive.restore.needsMigration"]),
    ).toBeVisible();
    await section
      .getByRole("button", { name: "Apply migrations", exact: true })
      .click();
    await expect(
      section.getByRole("button", { name: en["archive.restore.choose"] }),
    ).toBeVisible();
    await chooseFile(page, "GLMA\n{}");
    await restoreButton(page).click();
    await expect(
      section.getByText("Restore finished", { exact: true }),
    ).toBeVisible();

    // Incomplete restore after drop (/n/interrupted/settings): Clear restore mark is refused with restore_incomplete
    await signIn(page, "en", "/n/interrupted/settings");
    await section
      .getByRole("button", { name: "Clear restore mark", exact: true })
      .click();
    await expect(section.locator(".archive-alert")).toContainText(
      en["archive.error.restore_incomplete"],
    );

    // Incomplete restore before drop (/n/intact/settings): Clear restore mark succeeds and returns notebook to ready
    await signIn(page, "en", "/n/intact/settings");
    await section
      .getByRole("button", { name: "Clear restore mark", exact: true })
      .click();
    await expect(
      section.getByRole("button", { name: en["archive.download.start"] }),
    ).toBeEnabled();
  });

  test("tablet layout does not overflow", async ({ page }) => {
    await page.setViewportSize({ width: 768, height: 900 });
    await signIn(page, "en", "/n/urban/settings");
    await expect(page.locator("#archive h2")).toBeVisible();
    await noOverflow(page);
  });
});
