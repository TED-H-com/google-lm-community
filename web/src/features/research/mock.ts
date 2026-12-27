/** Synthetic, in-memory demo. Only the dev mock worker imports these handlers. */
import { delay, http, HttpResponse } from "msw";
import type { components } from "../../api/generated";
import type { Citation, Message } from "../../api/types";
import {
  citation,
  citationMarkers,
  data,
  databases,
  id,
  makeMessage,
  now,
  sessionNotebook,
  sourceRef,
  type MockNotebook,
} from "../../mocks/data";
import { mockRoot, page, problem } from "../../mocks/helpers";
import { validateBody } from "../../mocks/validation";
import type { Selection, Thread } from "./api";

export const scope = "feature";
type Schemas = components["schemas"];
type Saved = MockNotebook["research"][number];
const root = `${mockRoot}/notebooks/:nb/research/threads`;
const path = root + "/:thread";
const messages = path + "/messages";
const missing = () =>
  problem(404, "not_found", "Research conversation unavailable");
const busy = () => problem(409, "thread_busy", "The thread is busy");
const invalid = () =>
  problem(422, "validation_error", "Invalid research request");
const empty = () => new HttpResponse(null, { status: 204 });

function storage(nb: string) {
  if (sessionNotebook)
    return problem(403, "insufficient_scope", "Owner required");
  if (!databases.some((b) => b.slug === nb && b.state === "ready"))
    return missing();
  return data(nb).research;
}
function lookup(nb: string, thread: string) {
  const rows = storage(nb);
  if (!Array.isArray(rows)) return rows;
  return rows.find((row) => row.thread.id === thread) ?? missing();
}
function selection(s: Partial<Selection> = {}): Selection {
  return {
    notebooks: s.notebooks ?? null,
    scope: s.scope ?? "default",
    k: s.k ?? 12,
    include_derived: s.include_derived ?? false,
    include_curated: s.include_curated ?? true,
  };
}
function validSlugs(s: Selection) {
  const names = s.notebooks ?? [];
  return (
    new Set(names).size === names.length &&
    names.every((n) => n && n.trim() === n && Array.from(n).length <= 255)
  );
}
function touch(saved: Saved) {
  saved.thread.updated_at = now();
  saved.thread.message_count = saved.messages.length;
}
const writing = (saved: Saved) =>
  saved.messages.some((m) => m.status === "streaming");

// Use at most one exact excerpt per fixture notebook. Build fresh locators
// on every turn, even if the thread already has quotes with the same IDs.
function excerpts(s: Selection) {
  const selected = s.notebooks ?? databases.map((b) => b.slug);
  const statuses: Schemas["NotebookSearchStatus"][] = [];
  const citations: Citation[] = [];
  const passages = [];
  for (const slug of [...selected].sort()) {
    const book = databases.find((b) => b.slug === slug);
    if (
      !s.notebooks &&
      s.scope === "default" &&
      book?.federation === "on_request"
    ) {
      statuses.push({
        notebook: slug,
        status: "skipped",
        reason: "on_request",
        hits: 0,
      });
      continue;
    }
    if (book?.state !== "ready") {
      statuses.push({
        notebook: slug,
        status: "unavailable",
        code: "notebook_unavailable",
      });
      continue;
    }
    const d = data(slug);
    const source = d.sources.find(
      (src) =>
        src.status === "ready" &&
        src.enabled &&
        (src.provenance === "original" ||
          s.include_derived ||
          (src.approved && s.include_curated)) &&
        d.texts[src.id]?.[src.current_version ?? 1]?.trim(),
    );
    statuses.push({ notebook: slug, status: "ok", hits: source ? 1 : 0 });
    if (!source || citations.length >= s.k) continue;
    const version = source.current_version ?? 1;
    const text = d.texts[source.id][version];
    const seeded =
      source.id === citation.source_id && text.includes(citation.quote);
    const quote = seeded
      ? citation.quote
      : Array.from(text).slice(0, 180).join("");
    const start = Array.from(text.slice(0, text.indexOf(quote))).length;
    const c: Citation = {
      notebook: slug,
      notebook_id: d.notebook.id,
      marker: citations.length + 1,
      source_id: source.id,
      source_kind: source.kind,
      source_title: source.title ?? null,
      chunk_id: seeded ? citation.chunk_id : source.id,
      version,
      quote,
      provenance: source.provenance,
      approved: source.approved,
      char_start: start,
      char_end: start + Array.from(quote).length,
      page_from: seeded ? citation.page_from : null,
      page_to: seeded ? citation.page_to : null,
      heading_path: seeded ? citation.heading_path : null,
      available: true,
    };
    citations.push(c);
    const { quote: preview, ...location } = c;
    passages.push({
      ...location,
      preview,
      source: sourceRef(source),
      score: 1,
    });
  }
  const coverage: Schemas["Coverage"] = {
    notebooks: statuses,
    partial: statuses.some((n) => n.status === "unavailable"),
    unchecked: 0,
    fusion: { rule: "notebook_rrf", constant: 60 },
  };
  return { coverage, citations, passages };
}

function answer(
  request: Request,
  question: string,
  s: Selection,
  stream: boolean,
  model?: string | null,
  saved?: Saved,
) {
  if (!question.trim() || !validSlugs(s)) return invalid();
  if (saved && writing(saved)) return busy();
  const { coverage, citations, passages } = excerpts(s);
  if (coverage.notebooks.every((n) => n.status === "skipped")) return invalid();
  const tid = saved?.thread.id ?? "";
  const user = makeMessage(question, "user", tid);
  const assistant: Message = {
    ...makeMessage("", "assistant", tid),
    provenance: "derived",
    selection: s,
    model: {
      profile: model || "chat",
      provider: "demo",
      model: model === "fast" ? "fast" : "research",
    },
    status: "streaming",
    citations: [],
    markers: [],
    suggestions: [],
    evidence: null,
  };
  if (saved) {
    saved.messages.push(user, assistant);
    touch(saved);
  }
  const chinese = /\p{Script=Han}/u.test(question);
  const text = citations.length
    ? (chinese ? "示範引文" : "Sample excerpts") +
      "\n\n" +
      citations.map((c) => `${c.quote} [${c.marker}]`).join("\n\n")
    : chinese
      ? "找不到可引用的段落。"
      : "No passages were available to cite.";
  const queries = [question];
  const finish = () => {
    assistant.status = "completed";
    assistant.content = text;
    assistant.coverage = coverage;
    assistant.queries = queries;
    assistant.citations = citations;
    assistant.markers = citationMarkers(text, citations);
    if (citations.length) {
      assistant.support = citations.some((c) => c.provenance === "original")
        ? "original"
        : citations.some((c) => c.approved)
          ? "curated"
          : "derived";
    } else assistant.gap_code = "insufficient_evidence";
    assistant.evidence =
      assistant.support !== "original"
        ? "none"
        : coverage.partial || citations.some((c) => c.provenance !== "original")
          ? "partial"
          : "grounded";
    if (coverage.partial) {
      const detail = chinese
        ? "部分筆記本無法搜尋。"
        : "Some notebooks could not be searched.";
      assistant.warnings = [detail];
      assistant.warning_details = [{ code: "incomplete_coverage", detail }];
    }
    if (saved) touch(saved);
    return assistant;
  };
  if (!stream) return HttpResponse.json(finish());
  const cancel = () => {
    if (assistant.status !== "streaming") return;
    assistant.status = "cancelled";
    if (saved) touch(saved);
  };
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    async start(controller) {
      const emit = (event: string, value: unknown) =>
        controller.enqueue(
          encoder.encode(`event: ${event}\ndata: ${JSON.stringify(value)}\n\n`),
        );
      const stop = () => {
        if (assistant.status !== "streaming") return;
        cancel();
        controller.close();
      };
      if (request.signal.aborted) return stop();
      request.signal.addEventListener("abort", stop, { once: true });
      try {
        emit("message.started", {
          user_message: user,
          assistant_message: assistant,
        });
        emit("retrieval", {
          mode: "retrieval",
          query: question,
          queries,
          coverage,
          passages,
        });
        emit("progress", { stage: "writing", elapsed_ms: 0 });
        for (const part of text.match(/.{1,20}|\n/gu) ?? []) {
          await delay(65);
          if (assistant.status !== "streaming") return;
          assistant.content += part;
          emit("delta", { text: part });
        }
        emit("message.completed", { message: finish() });
        controller.close();
      } finally {
        request.signal.removeEventListener("abort", stop);
      }
    },
    cancel,
  });
  return new HttpResponse(body, {
    headers: {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-store",
    },
  });
}

function markdown({ thread, messages }: Saved) {
  const lines = ["# " + thread.title, ""];
  for (const m of messages) {
    lines.push(
      m.role === "user"
        ? "## Question / 提問"
        : "## Answer / 回答 · Derived / 衍生",
      "",
      m.content,
      "",
    );
    if (m.coverage?.partial)
      lines.push("**Incomplete coverage / 僅搜尋部分筆記本**", "");
    for (const c of m.citations ?? [])
      lines.push(
        `[${c.marker}] ${c.notebook} (${c.notebook_id}) · ${c.source_title ?? c.source_id}`,
        `${c.source_id} v${c.version} [${c.char_start}, ${c.char_end}) · ${c.provenance}`,
        "",
        "> " + c.quote.replaceAll("\n", "\n> "),
        "",
      );
  }
  return new HttpResponse(lines.join("\n"), {
    headers: {
      "Content-Type": "text/markdown; charset=utf-8",
      "Content-Disposition": `attachment; filename="research-${thread.id}.md"`,
    },
  });
}

export const handlers = [
  http.post(mockRoot + "/ask", async ({ request }) => {
    if (sessionNotebook)
      return problem(403, "insufficient_scope", "Owner session required");
    const body = (await request
      .json()
      .catch(() => null)) as Schemas["StatelessAsk"];
    return (
      validateBody("StatelessAsk", body) ??
      answer(
        request,
        body.question,
        selection(body),
        body.stream !== false,
        body.model,
      )
    );
  }),
  http.get(root, ({ params, request }) => {
    const rows = storage(String(params.nb));
    if (!Array.isArray(rows)) return rows;
    return page(
      rows
        .map((r) => r.thread)
        .sort(
          (a, b) =>
            b.updated_at.localeCompare(a.updated_at) ||
            b.id.localeCompare(a.id),
        ),
      request,
    );
  }),
  http.post(root, async ({ params, request }) => {
    const rows = storage(String(params.nb));
    if (!Array.isArray(rows)) return rows;
    const input = (await request
      .json()
      .catch(() => null)) as Schemas["CreateResearch"];
    const error = validateBody("CreateResearch", input);
    if (error) return error;
    const thread: Thread = {
      id: id(),
      title: input.title,
      selection: selection(input.selection),
      message_count: 0,
      last_message_preview: null,
      created_at: now(),
      updated_at: now(),
    };
    if (!validSlugs(thread.selection)) return invalid();
    rows.push({ thread, messages: [] });
    return HttpResponse.json(thread, { status: 201 });
  }),
  http.get(path, ({ params }) => {
    const row = lookup(String(params.nb), String(params.thread));
    return "thread" in row ? HttpResponse.json(row.thread) : row;
  }),
  http.patch(path, async ({ params, request }) => {
    const row = lookup(String(params.nb), String(params.thread));
    if (!("thread" in row)) return row;
    const input = (await request
      .json()
      .catch(() => null)) as Schemas["ThreadPatch"];
    const error = validateBody("ThreadPatch", input);
    if (error) return error;
    row.thread.title = input.title;
    touch(row);
    return HttpResponse.json(row.thread);
  }),
  http.delete(path, ({ params }) => {
    const rows = storage(String(params.nb));
    if (!Array.isArray(rows)) return rows;
    const index = rows.findIndex((r) => r.thread.id === params.thread);
    if (index < 0) return missing();
    if (writing(rows[index])) return busy();
    rows.splice(index, 1);
    return empty();
  }),
  http.get(messages, ({ params, request }) => {
    const row = lookup(String(params.nb), String(params.thread));
    return "thread" in row ? page(row.messages, request) : row;
  }),
  http.post(messages, async ({ params, request }) => {
    const row = lookup(String(params.nb), String(params.thread));
    if (!("thread" in row)) return row;
    const body = (await request
      .json()
      .catch(() => null)) as Schemas["ResearchSend"];
    return (
      validateBody("ResearchSend", body) ??
      answer(
        request,
        body.content,
        body.selection ? selection(body.selection) : row.thread.selection,
        body.stream !== false,
        body.model,
        row,
      )
    );
  }),
  http.delete(messages + "/:message", ({ params }) => {
    const row = lookup(String(params.nb), String(params.thread));
    if (!("thread" in row)) return row;
    if (writing(row)) return busy();
    const i = row.messages.findIndex((m) => m.id === params.message);
    if (i < 0) return missing();
    row.messages.splice(i, 1);
    touch(row);
    return empty();
  }),
  http.get(path + "/export", ({ params }) => {
    const row = lookup(String(params.nb), String(params.thread));
    return "thread" in row ? markdown(row) : row;
  }),
];
