import { readFile, mkdir } from "node:fs/promises";
import path from "node:path";
import type { Message, Source } from "../../src/api/types";
import { expect, test } from "../browser-fixtures";

const tokenFile = process.env.GLM_INSTALLED_SMOKE_TOKEN_FILE;
const nb = process.env.GLM_E2E_NOTEBOOK ?? "live";
const base = `/api/v1/notebooks/${nb}`;
const sentence = "Shaded transit stops keep people comfortable while they wait.";
const markdown = `# Transit shade 𠮷\n\n${sentence}\n\n等候區的樹蔭讓乘客更舒適。\n`;

test("installed release signs in, imports, and preserves an exact historical citation", async ({
  page,
}) => {
  if (!tokenFile) throw new Error("Requires isolated installed-release browser mode");
  test.setTimeout(120000);
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    return ["127.0.0.1", "localhost"].includes(url.hostname)
      ? route.continue()
      : route.abort();
  });
  await page.goto(`/n/${nb}`);
  await expect(page.getByLabel("Access token", { exact: true })).toBeVisible();
  const session = () => page.request.get("/api/v1/session");
  const anonymous = await session();
  expect(anonymous.ok()).toBe(true);
  expect(await anonymous.json()).toMatchObject({
    authenticated: false,
    auth_disabled: false,
  });
  await page.getByLabel("Access token", { exact: true }).fill(
    (await readFile(tokenFile, "utf-8")).trim(),
  );
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Research notebook · 研究筆記本" }),
  ).toBeVisible();
  const signedIn = await session();
  expect(signedIn.ok()).toBe(true);
  expect(await signedIn.json()).toMatchObject({
    authenticated: true,
    auth_disabled: false,
    actor: "user:owner",
    // Owner sessions can open any notebook, unlike a notebook-scoped grant.
    notebook: null,
  });

  // Use the same browser credentials, Origin, and request header as the web client.
  const mutate = (url: string, method: "PATCH" | "POST" | "PUT", data: object) =>
    page.evaluate(async ({ url, method, data }) => {
      const response = await fetch(url, {
        method,
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-GLM-Request": "1" },
        body: JSON.stringify(data),
      });
      return { status: response.status, body: await response.json() };
    }, { url, method, data });

  await page.getByRole("button", { name: "Add sources", exact: true }).first().click();
  const dialog = page.getByRole("dialog");
  const uploaded = page.waitForResponse(
    (response) => response.url().endsWith("/sources/upload") && response.status() === 202,
  );
  await dialog.locator("input[type=file]").setInputFiles({
    name: "transit-shade.md",
    mimeType: "text/markdown",
    buffer: Buffer.from(markdown),
  });
  const { source: uploadedSource } = (await (await uploaded).json()) as { source: Source };
  await expect(dialog.getByText("Added · processing in background", { exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  const sourceRow = page.locator(`.source-row[data-source-id="${uploadedSource.id}"]`);
  await expect(sourceRow).toHaveAttribute("data-status", "ready", { timeout: 45000 });

  // File uploads are immutable. Keep the upload coverage, then use an editable note
  // as the only active source so the writer cannot choose the file instead.
  const disabled = await mutate(`${base}/sources/${uploadedSource.id}`, "PATCH", { enabled: false });
  expect(disabled.status, disabled.body.code).toBe(200);
  const note = markdown.replace("Transit shade", "Versioned transit shade");
  const created = await mutate(`${base}/sources`, "POST", {
    kind: "note", title: "Versioned transit note", media_type: "text/markdown", text: note,
  });
  expect(created.status, created.body.code).toBe(202);
  const { source } = created.body as { source: Source };
  const waitForSourceVersion = (version: number) =>
    expect.poll(async () => {
      const response = await page.request.get(`${base}/sources/${source.id}`);
      expect(response.ok()).toBe(true);
      const current = (await response.json()) as Source;
      return [current.status, current.current_version];
    }, { timeout: 45000 }).toEqual(["ready", version]);
  await waitForSourceVersion(1);
  await page.reload();

  await page.getByRole("button", { name: "New conversation", exact: true }).click();
  await page.getByLabel("Ask a question about your sources…").fill(
    "What does the source say about shade at transit stops?",
  );
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  const answer = page.locator(".message-assistant").last();
  await expect(answer).toHaveAttribute("data-status", "streaming");
  await expect(answer).toHaveAttribute("data-status", "completed", { timeout: 45000 });
  const thread =
    new URLSearchParams(new URL(page.url()).hash.slice(1)).get("thread") ??
    (await page.getByLabel("Conversations", { exact: true }).inputValue());
  const response = await page.request.get(`${base}/threads/${thread}/messages?limit=200`);
  expect(response.ok()).toBe(true);
  const messages = (await response.json()).items as Message[];
  const citation = messages.at(-1)?.citations?.find((entry) => entry.source_id === source.id);
  expect(citation).toBeDefined();
  if (!citation) throw new Error("The installed answer did not cite the imported source");
  expect(citation.version).toBe(1);
  const contentUrl = `${base}/sources/${source.id}/content?version=${citation.version}`;
  const exact = await page.request.get(
    `${contentUrl}&start=${citation.char_start}&end=${citation.char_end}`,
  );
  expect(exact.ok()).toBe(true);
  expect(await exact.json()).toMatchObject({
    source_id: source.id,
    version: 1,
    start: citation.char_start,
    end: citation.char_end,
    text: citation.quote,
  });
  const full = await page.request.get(contentUrl);
  expect(full.ok()).toBe(true);
  const characters = Array.from((await full.json()).text as string);
  const markerIndex = characters.indexOf("𠮷");
  expect(markerIndex).toBeGreaterThanOrEqual(citation.char_start);
  expect(markerIndex).toBeLessThan(citation.char_end);
  expect(characters.slice(citation.char_start, citation.char_end).join("")).toBe(citation.quote);
  const highlight = () => expect.poll(async () =>
    (await page.getByTestId("citation-highlight").allTextContents()).join(""),
  ).toBe(citation.quote);
  await answer.getByRole("button", { name: `Citation ${citation.marker}`, exact: true }).first().click();
  await highlight();
  const location = page.url();
  const changedSentence = "Shaded transit stops are closed for repairs until Monday.";
  const edited = await mutate(`${base}/sources/${source.id}/text`, "PUT", {
    text: note.replace("𠮷", "𠮟").replace(sentence, changedSentence),
    base_version: 1,
  });
  expect(edited.status, edited.body.code).toBe(202);
  await waitForSourceVersion(2);
  const current = await page.request.get(`${base}/sources/${source.id}/content`);
  expect(current.ok()).toBe(true);
  const currentText = await current.json();
  expect(currentText.version).toBe(2);
  expect(currentText.text).toContain(changedSentence);
  expect(currentText.text).not.toContain(sentence);
  expect(citation.quote).toContain("𠮷");
  expect(currentText.text).not.toContain("𠮷");

  await page.reload();
  expect(page.url()).toBe(location);
  await highlight();
  const versions = page.getByRole("combobox", { name: "Version", exact: true });
  await expect(versions).toHaveValue("1");
  await versions.selectOption("2");
  await expect(versions).toHaveValue("2");
  await expect(page.locator(".source-text")).toContainText(changedSentence);
  await expect(page.getByTestId("citation-highlight")).toHaveCount(0);
  await page.reload();
  expect(page.url()).toBe(location);
  await highlight();
  await expect(versions).toHaveValue("1");

  const shots = process.env.GLM_SHOTS_DIR;
  if (shots) {
    await mkdir(shots, { recursive: true });
    await page.screenshot({ path: path.join(shots, "installed-citation.png"), animations: "disabled" });
  }
});
