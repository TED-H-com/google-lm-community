import { test, expect } from "../browser-fixtures";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import en from "../../src/features/notes-editor/locales/en.json" with { type: "json" };
import zh from "../../src/features/notes-editor/locales/zh-Hant.json" with { type: "json" };

for (const language of ["en", "zh-Hant"])
  for (const theme of ["light", "dark"])
    for (const role of ["reader", "writer"]) {
      test(`empty notes invitation ${language} ${theme} ${role} fits 390px`, async ({
        page,
      }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.addInitScript(
          ({ language, theme }) => {
            localStorage.setItem("glm.language", language);
            localStorage.setItem("glm.theme", theme);
          },
          { language, theme },
        );
        await page.goto("/n/urban/notes");
        const token = page.getByLabel(
          language === "en" ? "Access token" : "存取權杖",
          { exact: true },
        );
        await expect(token).toBeVisible();
        // Remove fixture notes before the reader/writer session begins.
        await page.evaluate(async () => {
          const notes = await (
            await fetch("/api/v1/notebooks/urban/notes")
          ).json();
          for (const note of notes.items)
            await fetch(
              `/api/v1/notebooks/urban/sources/${note.id}?purge=true`,
              { method: "DELETE" },
            );
        });
        await token.fill(role);
        await page
          .getByRole("button", {
            name: language === "en" ? "Sign in" : "登入",
            exact: true,
          })
          .click();
        const t = language === "en" ? en : zh;
        const title =
          t[role === "reader" ? "editor.emptyReadOnly" : "editor.empty"];
        const detail =
          t[
            role === "reader" ? "editor.emptyReadOnlyHelp" : "editor.emptyHelp"
          ];
        await expect(page.getByText(title, { exact: true })).toHaveCount(1);
        const invitation = page.getByText(detail, { exact: true });
        await expect(invitation).toHaveCount(1);
        await expect(invitation).toBeInViewport();
        expect(
          await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
        const shots = process.env.GLM_SHOTS_DIR!;
        await mkdir(shots, { recursive: true });
        await page.screenshot({
          path: path.join(
            shots,
            `empty-notes-${language}-${theme}-${role}-390.png`,
          ),
        });
      });
    }

test("a mock cloud start can return 503 and leaves a usable Start action", async ({
  page,
}) => {
  await page.goto("/");
  await page.getByLabel("Access token", { exact: true }).fill("demo-owner");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  const card = page
    .locator(".notebook-card")
    .filter({ hasText: "Research archive" });
  await expect(
    card.getByRole("button", { name: "Start", exact: true }),
  ).toBeVisible();
  await page.evaluate(async () => {
    await fetch("/api/v1/__mock/cloud-start-mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ slug: "archive", mode: "unavailable" }),
    });
  });
  const response = page.waitForResponse((r) =>
    r.url().endsWith("/cloud/start"),
  );
  await card.getByRole("button", { name: "Start", exact: true }).click();
  expect((await response).status()).toBe(503);
  await expect(card.locator(".error-state")).toBeVisible();
  await expect(
    card.getByRole("button", { name: "Start", exact: true }),
  ).toBeEnabled();
});
