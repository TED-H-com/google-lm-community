// @vitest-environment node
import { afterAll, beforeAll, beforeEach, expect, it } from "vitest";
import { setupServer } from "msw/node";
import { json, request } from "../src/api/client";
import type { Message, StreamEvent } from "../src/api/types";
import { researchAPI as api, type Thread } from "../src/features/research/api";
import { sessionAPI } from "../src/features/shell/api";
import { data, databases, quote, reset, sourceId } from "../src/mocks/data";
import { handlers } from "../src/mocks/handlers";
import { validateSchema } from "../src/mocks/validation";

const server = setupServer(...handlers("on"));
const root = "/notebooks/reading/research/threads";
const question = "街道 shade? 🌿";
const signal = new AbortController().signal;
beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterAll(() => server.close());
beforeEach(async () => {
  reset();
  databases.find((b) => b.slug === "reading")!.state = "ready";
  await sessionAPI.signIn("demo");
});

it("validates the generated request contracts and custom selection rules", async () => {
  for (const ask of [
    { question: " " },
    { question, notebooks: [] },
    { question, notebooks: ["urban", "urban"] },
    { question, k: 101 },
    { question, history: [{ role: "system", content: "no" }] },
    { question, store: "urban" },
  ]) {
    await expect(request("/ask", json(ask))).rejects.toMatchObject({
      status: 422,
    });
  }
  await expect(
    request(root, json({ title: "bad", selection: { notebooks: [" "] } })),
  ).rejects.toMatchObject({ status: 422 });
  const row = await request<Thread>(root, json({ title: "valid" }));
  expect(row.selection.notebooks).toBeNull();
  await expect(
    request(root + "/" + row.id, json({ title: "" }, "PATCH")),
  ).rejects.toMatchObject({ status: 422 });
  await expect(
    request(root + "/" + row.id + "/messages", json({ question })),
  ).rejects.toMatchObject({ status: 422 });
  databases.forEach((b) => (b.federation = "on_request"));
  await expect(request("/ask", json({ question }))).rejects.toMatchObject({
    status: 422,
  });
  const answer = await request<Message>(
    "/ask",
    json({ question, scope: "all", stream: false }),
  );
  expect(validateSchema("Message", answer)).toBe(true);
  expect(answer.citations?.map((c) => c.notebook)).toEqual([
    "reading",
    "urban",
  ]);
  expect(new Set(answer.citations?.map((c) => c.notebook_id)).size).toBe(2);
  expect(await api.messages("reading", row.id, signal)).toEqual([]);
});

it("streams qualified excerpts, keeps saved quotes after purge and searches afresh on follow-up", async () => {
  const row = await request<Thread>(
    root,
    json({
      title: "Field notes",
      selection: { notebooks: ["urban", "archive"] },
    }),
  );
  expect(validateSchema("ResearchThread", row)).toBe(true);
  const path = root + "/" + row.id;
  expect(await request(path)).toEqual(row);
  const events: StreamEvent[] = [];
  await api.send(
    "reading",
    row.id,
    question,
    "chat",
    row.selection,
    [],
    (e) => events.push(e),
    signal,
  );
  expect(events.map((e) => e.event)).toEqual([
    "message.started",
    "retrieval",
    "progress",
    ...Array(events.length - 4).fill("delta"),
    "message.completed",
  ]);
  expect(events[1].data).toMatchObject({
    coverage: {
      partial: true,
      notebooks: [
        { notebook: "archive", status: "unavailable" },
        { notebook: "urban", status: "ok" },
      ],
    },
  });
  const messages = await api.messages("reading", row.id, signal);
  expect(messages).toHaveLength(2);
  for (const m of messages) expect(validateSchema("Message", m)).toBe(true);
  const c = messages[1].citations![0];
  expect(c).toMatchObject({
    notebook: "urban",
    notebook_id: data("urban").notebook.id,
    quote,
  });
  expect((await api.passage(c, signal)).before).toContain("𠮷");
  await expect(
    api.passage({ ...c, notebook_id: data("reading").notebook.id }, signal),
  ).rejects.toMatchObject({ status: 409, code: "notebook_identity_mismatch" });
  await request("/notebooks/urban/sources/" + sourceId, { method: "DELETE" });
  await expect(api.passage(c, signal)).rejects.toMatchObject({ status: 404 });
  await request("/notebooks/urban/sources/" + sourceId + "?purge=true", {
    method: "DELETE",
  });
  await expect(api.passage(c, signal)).rejects.toMatchObject({ status: 404 });
  const followup = await request<Message>(
    path + "/messages",
    json({ content: "More?", stream: false }),
  );
  expect(followup.citations?.[0].source_id).not.toBe(sourceId);
  expect(followup.content).not.toContain(quote);
  expect((await api.messages("reading", row.id, signal))[1].citations).toEqual([
    c,
  ]);
  const renamed = await api.rename("reading", row.id, "降溫");
  expect(renamed.message_count).toBe(4);
  expect(await api.threads("reading")).toEqual([renamed]);
  expect(await api.threads("urban")).toEqual([]);
  const exportText = async () =>
    (await fetch(api.download("reading", row.id))).text();
  expect(await exportText()).toContain("# 降溫");
  expect(await exportText()).toContain("> " + quote);
  await request(path + "/messages/" + messages[1].id, { method: "DELETE" });
  expect(await exportText()).not.toContain(quote);
  await api.remove("reading", row.id);
  await expect(api.messages("reading", row.id, signal)).rejects.toMatchObject({
    status: 404,
  });
});

it("rejects concurrent sends and releases the stored demo thread after Stop", async () => {
  const row = await request<Thread>(
    root,
    json({ title: "Stop", selection: { notebooks: ["urban"] } }),
  );
  const abort = new AbortController();
  const path = root + "/" + row.id + "/messages";
  let opened!: () => void;
  const started = new Promise<void>((resolve) => {
    opened = resolve;
  });
  const sending = api.send(
    "reading",
    row.id,
    question,
    "chat",
    row.selection,
    [],
    (event) => {
      if (event.event === "message.started") opened();
    },
    abort.signal,
  );
  await started;
  await expect(
    request(path, json({ content: question })),
  ).rejects.toMatchObject({ status: 409, code: "thread_busy" });
  abort.abort();
  await expect(sending).rejects.toMatchObject({ name: "AbortError" });
  await expect
    .poll(async () => (await api.messages("reading", row.id, signal))[1].status)
    .toBe("cancelled");
  const reply = await request<Message>(
    path,
    json({ content: question, stream: false }),
  );
  expect(reply.status).toBe("completed");
});
