// @vitest-environment node
import { beforeAll, afterAll, describe, it, expect } from "vitest";
import { setupServer } from "msw/node";
import { handlers } from "../src/mocks/handlers";
import { validateSchema } from "../src/mocks/validation";
import { sessionAPI } from "../src/features/shell/api";
import { notebookAPI } from "../src/features/notebooks/api";
import { sourceAPI } from "../src/features/sources/api";
import { chatAPI } from "../src/features/chat/api";
import { tokenAPI } from "../src/features/settings/api";
import { jobAPI } from "../src/features/activity/api";
import { request, nbPath, json } from "../src/api/client";
import type { SourceResult, StreamEvent, Message } from "../src/api/types";
const real = !!process.env.GLM_E2E_BASE_URL;
const server = setupServer(...handlers());
beforeAll(() => {
  if (!real) server.listen({ onUnhandledRequest: "error" });
});
afterAll(() => {
  if (!real) server.close();
});
async function contract() {
  const notebooks = await notebookAPI.list();
  expect(notebooks.length).toBeGreaterThan(0);
  const nb =
    process.env.GLM_E2E_NOTEBOOK ??
    notebooks.find((n) => n.state === "ready")!.slug;
  expect((await notebookAPI.get(nb)).title).toBeTruthy();
  expect((await notebookAPI.stats(nb)).quota_bytes).toBeGreaterThan(0);
  expect(Array.isArray(await jobAPI.list(nb))).toBe(true);
  const created: string[] = [];
  let tid: string | undefined;
  let tokenId: string | undefined;
  const unique = `Contract ${Date.now()}`;
  const content = `${unique}\n🌿𠮷臺灣研究。 Shade connects walking routes.`;
  async function ready(id: string) {
    for (let i = 0; i < 60; i++) {
      const list = await sourceAPI.list(nb);
      const source = list.find((s) => s.id === id);
      if (source?.status === "ready") return source;
      if (source?.status === "failed")
        throw new Error(source.status_detail ?? "ingest_failed");
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    throw new Error("ingestion_timeout");
  }
  try {
    const source = await sourceAPI.create(nb, {
      kind: "text",
      title: unique,
      text: content,
    });
    created.push(source.source.id);
    expect(source.source.provenance).toBe("original");
    expect(source.job).toBeTruthy();
    await ready(source.source.id);
    const duplicate = await sourceAPI.create(nb, {
      kind: "text",
      title: unique,
      text: content,
    });
    expect(duplicate.duplicate).toBe(true);
    expect(duplicate.job).toBeNull();
    const s = await sourceAPI.get(nb, source.source.id);
    expect(s.current_version).toBeGreaterThan(0);
    await sourceAPI.patch(nb, s.id, {
      title: `${unique} edited`,
      enabled: false,
    });
    expect((await sourceAPI.get(nb, s.id)).enabled).toBe(false);
    await sourceAPI.patch(nb, s.id, { enabled: true });
    const range = await sourceAPI.content(nb, s.id, s.current_version!, 0);
    expect(range.text).toContain("🌿𠮷");
    await expect(
      sourceAPI.content(nb, s.id, s.current_version!, 0, range.total_chars + 1),
    ).rejects.toMatchObject({ status: 422, code: "invalid_range" });
    await expect(
      sourceAPI.content(nb, s.id, s.current_version!, 2, 1),
    ).rejects.toMatchObject({ status: 422, code: "invalid_range" });
    await expect(
      sourceAPI.content(nb, s.id, s.current_version!, range.total_chars + 1),
    ).rejects.toMatchObject({ status: 422, code: "invalid_range" });
    const emojiStart = Array.from(
      range.text.slice(0, range.text.indexOf("🌿")),
    ).length;
    expect(
      (
        await sourceAPI.content(
          nb,
          s.id,
          s.current_version!,
          emojiStart,
          emojiStart + 2,
        )
      ).text,
    ).toBe("🌿𠮷");
    await expect(
      request(
        `${nbPath(nb)}/sources/${s.id}`,
        json({ invented: true }, "PATCH"),
      ),
    ).rejects.toMatchObject({ status: 422, code: "validation_error" });
    await expect(
      request(`${nbPath(nb)}/sources`, json({ kind: "note" })),
    ).rejects.toMatchObject({ status: 422, code: "validation_error" });
    await expect(
      request(`${nbPath(nb)}/search`, json({ query: "Shade", k: 101 })),
    ).rejects.toMatchObject({ status: 422, code: "validation_error" });
    await expect(
      request(
        `${nbPath(nb)}/search`,
        json({ query: "Shade", invented: true }),
      ),
    ).rejects.toMatchObject({ status: 422, code: "validation_error" });
    expect(range.end - range.start).toBe(Array.from(range.text).length);
    expect(
      (await sourceAPI.versions(nb, s.id)).items[0].version,
    ).toBeGreaterThan(0);
    const chunks = await sourceAPI.chunks(nb, s.id);
    expect(chunks.length).toBeGreaterThan(0);
    expect(typeof chunks[0].text).toBe("string");
    expect((await sourceAPI.chunk(nb, chunks[0].id)).chunk.source_id).toBe(
      s.id,
    );
    await sourceAPI.text(nb, s.id, `${content}\n更新`, unique);
    await ready(s.id);
    expect((await sourceAPI.versions(nb, s.id)).items.length).toBeGreaterThan(
      1,
    );
    const note = await sourceAPI.create(nb, {
      kind: "note",
      title: `${unique} note`,
      text: `${content}\nNote`,
    });
    created.push(note.source.id);
    expect(note.source.kind).toBe("note");
    const form = new FormData();
    form.append(
      "file",
      new File([`${content}\nUpload`], "contract.txt", { type: "text/plain" }),
    );
    const uploaded = await request<SourceResult>(
      `${nbPath(nb)}/sources/upload`,
      { method: "POST", body: form },
    );
    created.push(uploaded.source.id);
    expect(uploaded.source.kind).toBe("file");
    const result = await chatAPI.search(nb, {
      query: "Shade",
      mode: "hybrid",
      k: 3,
      source_ids: [s.id],
      include_derived: false,
    });
    expect(Array.isArray(result.hits)).toBe(true);
    expect(typeof result.timing_ms.total_ms).toBe("number");
    expect(result.queries).toContain("Shade");
    for (const hit of result.hits)
      expect(Array.isArray(hit.query_ranks)).toBe(true);
    const models = await chatAPI.models();
    expect(Array.isArray(models.items)).toBe(true);
    // The same profiles, by name, for a session that belongs to one notebook.
    const asking = await chatAPI.notebookModels(nb);
    expect(asking.items.map((m) => m.name)).toEqual(
      models.items.map((m) => m.name),
    );
    const thread = await chatAPI.create(nb, unique);
    tid = thread.id;
    await chatAPI.rename(nb, tid, `${unique} renamed`);
    expect((await chatAPI.thread(nb, tid)).title).toBe(`${unique} renamed`);
    expect((await chatAPI.threads(nb)).some((t) => t.id === tid)).toBe(true);
    const events: StreamEvent[] = [];
    await chatAPI.send(
      nb,
      tid,
      {
        content: "What does the source say about shade?",
        source_ids: [s.id],
        model: models.defaults.chat,
        stream: true,
      },
      (e) => events.push(e),
      AbortSignal.timeout(60000),
    );
    expect(events[0].event).toBe("message.started");
    const retrieval = events.find((e) => e.event === "retrieval");
    expect(retrieval?.data.queries?.length).toBeGreaterThan(0);
    const completed = events.find((e) => e.event === "message.completed");
    expect(
      completed,
      "A deterministic configured model is required for the integration contract",
    ).toBeTruthy();
    expect(
      events.findIndex((e) => e.event === "thread.updated"),
    ).toBeGreaterThan(events.findIndex((e) => e.event === "message.completed"));
    if (completed?.event === "message.completed") {
      expect(
        completed.data.message.citations?.every((c) => c.source_id === s.id),
      ).toBe(true);
    }
    const messages = await chatAPI.messages(nb, tid);
    expect(messages.length).toBeGreaterThan(1);
    const answer = (completed!.data as { message: Message }).message;
    const saved = await chatAPI.note(nb, answer.id);
    created.push(saved.source_id);
    expect((await sourceAPI.get(nb, saved.source_id)).provenance).toBe(
      "derived",
    );
    const token = await tokenAPI.create(nb, unique, ["read"]);
    tokenId = token.record.id;
    expect(token.token.length).toBeGreaterThan(10);
    expect((await tokenAPI.list(nb)).some((t) => t.id === tokenId)).toBe(true);
    expect((await tokenAPI.revoke(nb, tokenId)).revoked_at).toBeTruthy();
    tokenId = undefined;
  } finally {
    if (tokenId) await tokenAPI.revoke(nb, tokenId);
    if (tid) await chatAPI.delete(nb, tid);
    for (const id of created) await sourceAPI.delete(nb, id, true);
  }
}
describe("API client contract", () => {
  it.skipIf(real)(
    "exercises the same calls against the mock API",
    contract,
    30000,
  );
  it.skipIf(real)(
    "validates cloud, database, and session mock payloads against generated OpenAPI schemas",
    async () => {
      const session = await sessionAPI.get();
      expect(validateSchema("SessionInfo", session)).toBe(true);
      expect(Array.isArray(session.scopes)).toBe(true);

      const nbs = await notebookAPI.list();
      expect(
        validateSchema("Page_DatabaseInfo_", { items: nbs, next_cursor: null }),
      ).toBe(true);

      const profiles = await notebookAPI.cloudProfiles();
      expect(
        validateSchema("Page_ProfileInfo_", {
          items: profiles,
          next_cursor: null,
        }),
      ).toBe(true);
      expect(profiles.some((p) => (p.free_available ?? 0) > 0)).toBe(true);
      expect(profiles.some((p) => p.free_available === 0)).toBe(true);
      expect(profiles.some((p) => Boolean(p.error))).toBe(true);

      const dbs = await notebookAPI.cloudDatabases();
      expect(
        validateSchema("Page_CloudDatabase_", {
          items: dbs,
          next_cursor: null,
        }),
      ).toBe(true);
      expect(dbs.some((d) => d.lifecycle_state === "AVAILABLE")).toBe(true);
      expect(dbs.some((d) => d.lifecycle_state === "STOPPED")).toBe(true);
      expect(dbs.some((d) => d.lifecycle_state === "STARTING")).toBe(true);
      expect(dbs.some((d) => d.registered_slug === null)).toBe(true);

      const started = await notebookAPI.cloudStart("archive");
      expect(validateSchema("CloudDatabase", started)).toBe(true);
      expect(started.lifecycle_state).toBe("AVAILABLE");
    },
  );
  it.skipIf(!real)(
    "exercises the deployed server when GLM_E2E_BASE_URL is set",
    contract,
    120000,
  );
});
