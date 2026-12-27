import { http, HttpResponse, delay } from "msw";
import { mockRoot, page, problem } from "../../mocks/helpers";
import {
  data,
  id,
  now,
  makeMessage,
  citation,
  citationMarkers,
  makeSource,
  makeJob,
  sourceRef,
} from "../../mocks/data";
import type { SendMessage, StreamEvent, SearchRequest } from "../../api/types";
import { validateBody } from "../../mocks/validation";
export const scope = "feature";
const base = `${mockRoot}/notebooks/:nb`;
const models = {
  items: [
    {
      name: "chat",
      provider: "demo",
      model: "research",
      label: "Research · balanced",
      available: true,
      reason: null,
      streaming: true,
    },
    {
      name: "fast",
      provider: "demo",
      model: "fast",
      label: "Quick · concise",
      available: true,
      reason: null,
      streaming: true,
    },
  ],
  defaults: { chat: "chat", fast: "fast" },
};
export const handlers = [
  http.get(`${mockRoot}/models`, () => HttpResponse.json(models)),
  http.get(`${base}/models`, () => HttpResponse.json(models)),
  http.get(`${base}/threads`, ({ params, request }) =>
    page(data(String(params.nb)).threads, request),
  ),
  http.post(`${base}/threads`, async ({ params, request }) => {
    const input = (await request.json()) as { title?: string };
    const invalid = validateBody("ThreadCreate", input);
    if (invalid) return invalid;
    const d = data(String(params.nb));
    const thread = {
      id: id(),
      title: input.title ?? "",
      created_at: now(),
      updated_at: now(),
      message_count: 0,
      last_message_preview: null,
    };
    d.threads.unshift(thread);
    d.messages[thread.id] = [];
    return HttpResponse.json(thread, { status: 201 });
  }),
  http.get(`${base}/threads/:id`, ({ params }) =>
    HttpResponse.json(
      data(String(params.nb)).threads.find((t) => t.id === params.id),
    ),
  ),
  http.patch(`${base}/threads/:id`, async ({ params, request }) => {
    const thread = data(String(params.nb)).threads.find(
      (t) => t.id === params.id,
    );
    if (!thread) return problem(404, "not_found", "Thread unavailable");
    const input = await request.json();
    const invalid = validateBody("ThreadPatch", input);
    if (invalid) return invalid;
    Object.assign(thread, input);
    return HttpResponse.json(thread);
  }),
  http.delete(`${base}/threads/:id`, ({ params }) => {
    const d = data(String(params.nb));
    d.threads = d.threads.filter((t) => t.id !== params.id);
    delete d.messages[String(params.id)];
    return new HttpResponse(null, { status: 204 });
  }),
  http.get(`${base}/threads/:id/messages`, ({ params, request }) =>
    page(data(String(params.nb)).messages[String(params.id)] ?? [], request),
  ),
  http.post(`${base}/threads/:id/messages`, async ({ params, request }) => {
    const input = (await request.json()) as SendMessage;
    const invalid = validateBody("MessageRequest", input);
    if (invalid) return invalid;
    const d = data(String(params.nb));
    const tid = String(params.id);
    const user = makeMessage(input.content, "user", tid);
    const assistant = makeMessage("", "assistant", tid);
    assistant.status = "streaming";
    assistant.citations = [];
    assistant.evidence = null;
    assistant.suggestions = [];
    const eligible = d.sources.filter(
      (s) =>
        s.enabled &&
        s.status === "ready" &&
        (input.source_ids == null || input.source_ids.includes(s.id)),
    );
    const source =
      eligible.find((s) => s.id === citation.source_id) ?? eligible[0];
    const textContent = source
      ? (d.texts[source.id]?.[source.current_version ?? 1] ?? "")
      : "";
    const cited =
      source &&
      (source.id === citation.source_id
        ? citation
        : {
            ...citation,
            source_id: source.id,
            source_title: source.title ?? null,
            source_kind: source.kind,
            provenance: source.provenance,
            chunk_id: source.id,
            version: source.current_version ?? 1,
            char_start: 0,
            char_end: Array.from(textContent).length,
            quote: textContent,
          });
    assistant.model = {
      profile: input.model ?? "chat",
      provider: "demo",
      model: input.model === "fast" ? "fast" : "research",
    };
    const messages = d.messages[tid] ?? (d.messages[tid] = []);
    messages.push(user, assistant);
    const encoder = new TextEncoder();
    let cancelled = false;
    const stream = new ReadableStream<Uint8Array>({
      async start(controller) {
        const emit = (event: StreamEvent) => {
          if (!cancelled)
            controller.enqueue(
              encoder.encode(
                `event: ${event.event}\ndata: ${JSON.stringify(event.data)}\n\n`,
              ),
            );
        };
        try {
          emit({
            event: "message.started",
            data: { user_message: user, assistant_message: { ...assistant } },
          });
          await delay(220);
          if (cancelled) return;
          controller.enqueue(encoder.encode(": heartbeat\n\n"));
          emit({
            event: "retrieval",
            data: {
              mode: "retrieval",
              query: input.content,
              queries: [input.content, "樹蔭與步行路線"],
              passages:
                source && cited
                  ? [
                      {
                        marker: 1,
                        chunk_id: cited.chunk_id,
                        source: sourceRef(source),
                        heading_path: cited.heading_path,
                        page_from: 3,
                        preview: cited.quote,
                        score: 0.91,
                      },
                    ]
                  : [],
            },
          });
          if (input.content.includes("[wait]")) {
            for (let i = 0; i < 3 && !cancelled; i++) {
              emit({
                event: "progress",
                data: { stage: "writing", elapsed_ms: i * 1000 },
              });
              await delay(1000);
            }
          }
          const text = cited
            ? "把遮蔭連成日常步行的路線，是這些來源最一致的方向。樹蔭應優先連接路口與大眾運輸站點，讓等候與行走都更舒適。[1]\n\nA useful next step is to map the gaps between existing shaded segments and validate them with field observations."
            : "The sources do not contain an answer to this question.";
          for (const part of text.match(/.{1,12}|\n/g) ?? []) {
            await delay(45);
            if (cancelled) return;
            assistant.content += part;
            emit({ event: "delta", data: { text: part } });
            if (
              input.content.includes("[fail]") &&
              assistant.content.length > 55
            ) {
              assistant.status = "failed";
              assistant.error = {
                code: "model_error",
                detail: "Demo stream interrupted",
              };
              emit({
                event: "error",
                data: {
                  status: 502,
                  code: assistant.error.code,
                  detail: assistant.error.detail,
                  message: assistant,
                },
              });
              controller.close();
              return;
            }
          }
          assistant.status = "completed";
          assistant.citations = cited ? [cited] : [];
          assistant.markers = citationMarkers(
            assistant.content,
            assistant.citations,
          );
          assistant.evidence = cited ? "grounded" : "none";
          emit({ event: "message.completed", data: { message: assistant } });
          await delay(250);
          const thread = d.threads.find((t) => t.id === tid);
          if (thread) {
            thread.message_count = messages.length;
            thread.last_message_preview = assistant.content;
            if (!thread.title) thread.title = input.content.slice(0, 60);
          }
          if (thread) emit({ event: "thread.updated", data: { thread } });
          controller.close();
        } catch (error) {
          if (!cancelled) controller.error(error);
        }
      },
      cancel() {
        cancelled = true;
        assistant.status = "cancelled";
      },
    });
    return new HttpResponse(stream, {
      headers: {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
      },
    });
  }),
  http.post(`${base}/messages/:id/note`, ({ params }) => {
    const d = data(String(params.nb));
    const message = Object.values(d.messages)
      .flat()
      .find((m) => m.id === params.id);
    if (!message) return problem(404, "not_found", "Message unavailable");
    const source = makeSource(
      "Saved answer · 回答筆記",
      "note",
      message.content,
      { provenance: "derived" },
    );
    d.sources.push(source);
    d.texts[source.id] = { 1: message.content };
    const job = makeJob(source.id);
    d.jobs.unshift(job);
    return HttpResponse.json(
      { source_id: source.id, job_id: job.id },
      { status: 202 },
    );
  }),
  http.post(`${base}/search`, async ({ params, request }) => {
    const input = (await request.json()) as SearchRequest;
    const invalid = validateBody("SearchRequest", input);
    if (invalid) return invalid;
    const d = data(String(params.nb));
    const hits = d.sources
      .filter(
        (s) =>
          s.status === "ready" &&
          s.enabled &&
          (input.include_derived !== false || s.provenance === "original") &&
          (!input.source_ids || input.source_ids.includes(s.id)),
      )
      .map((source) => {
        const text = d.texts[source.id]?.[source.current_version ?? 1] ?? "";
        return {
          source: sourceRef(source),
          chunk: {
            id: source.id,
            source_id: source.id,
            version: source.current_version ?? 1,
            ordinal: 0,
            is_current: true,
            text,
            heading_path: null,
            page_from: null,
            page_to: null,
            char_start: 0,
            char_end: Array.from(text).length,
            token_estimate: Math.ceil(text.length / 3),
          },
          passage_text: text,
          score: 0.9,
          vector_rank: 1,
          text_rank: 1,
          query_ranks: [
            {
              query: input.query,
              rank: 1,
              score: 0.9,
              vector_rank: 1,
              text_rank: 1,
            },
          ],
        };
      })
      .filter((hit) =>
        hit.passage_text.toLowerCase().includes(input.query.toLowerCase()),
      )
      .slice(0, input.k ?? 10);
    return HttpResponse.json({
      query: input.query,
      queries: [input.query],
      mode: input.mode ?? "hybrid",
      planning: null,
      hits,
      timing_ms: {
        embedding_ms: 0,
        session_warmup_ms: 0,
        search_ms: 12,
        total_ms: 12,
      },
    });
  }),
];
