import { http, HttpResponse, delay } from "msw";
import { mockRoot, page, problem } from "../../mocks/helpers";
import {
  data,
  now,
  makeSource,
  makeJob,
  sourceId,
  citation,
  sourceRef,
} from "../../mocks/data";
import type { SourceInput, SourcePatch, Chunk, Source } from "../../api/types";
import { validateBody } from "../../mocks/validation";
import { enrichContentStructure, isMarkdownSource } from "./ranges";
export const scope = "feature";
const base = `${mockRoot}/notebooks/:nb`;
const pending = new Map<string, number>();
let injectCorruptSource = false;
function advance(nb: string) {
  const d = data(nb);
  for (const source of d.sources) {
    const at = pending.get(source.id);
    if (at && Date.now() - at > 1300) {
      source.status = source.origin_uri?.includes("fail") ? "failed" : "ready";
      source.status_detail =
        source.status === "failed" ? "HTTP 503 · Service unavailable" : null;
      source.job = null;
      const job = d.jobs.find((x) => x.payload.source_id === source.id);
      if (job) {
        job.state = source.status === "ready" ? "succeeded" : "failed";
        job.progress = { stage: "complete", fraction: 1 };
      }
      pending.delete(source.id);
    }
  }
}
function create(
  nb: string,
  input: Omit<SourceInput, "kind"> & { kind: SourceInput["kind"] | "file" },
  media_type = "text/markdown",
) {
  const d = data(nb);
  const text = input.text ?? `Research from ${input.url}`;
  const found = d.sources.find(
    (s) =>
      s.status !== "archived" &&
      s.provenance === (input.provenance ?? "original") &&
      (input.url
        ? s.origin_uri === input.url
        : d.texts[s.id]?.[s.current_version ?? 1] === text),
  );
  if (found)
    return HttpResponse.json({ source: found, job: null, duplicate: true });
  const source = makeSource(
    input.title || input.url || "Untitled",
    input.kind,
    text,
    {
      status: "processing",
      origin_uri: input.url ?? null,
      media_type,
      provenance: input.provenance ?? "original",
    },
  );
  const job = makeJob(source.id);
  source.job = {
    id: job.id,
    state: "running",
    progress: { stage: "extract", fraction: 0.35 },
  };
  d.sources.push(source);
  d.texts[source.id] = { 1: text };
  d.jobs.unshift(job);
  pending.set(source.id, Date.now());
  return HttpResponse.json({ source, job, duplicate: false }, { status: 202 });
}
function chunk(source: Source, text: string): Chunk {
  return {
    id: source.id === sourceId ? citation.chunk_id : source.id,
    source_id: source.id,
    version: source.current_version ?? 1,
    ordinal: 0,
    is_current: true,
    approved: source.approved,
    text,
    heading_path: "Research",
    page_from: 1,
    page_to: 1,
    char_start: 0,
    char_end: Array.from(text).length,
    token_estimate: Math.ceil(text.length / 3),
  };
}
export const handlers = [
  http.post(`${mockRoot}/__mock/corrupt-source`, async ({ request }) => {
    const body = (await request.json()) as { corrupt: boolean };
    injectCorruptSource = Boolean(body.corrupt);
    return new HttpResponse(null, { status: 204 });
  }),
  http.get(`${base}/sources`, ({ params, request }) => {
    const nb = String(params.nb);
    advance(nb);
    const q = new URL(request.url).searchParams;
    const filtered = data(nb).sources.filter(
      (s) =>
        (q.has("status")
          ? s.status === q.get("status")
          : s.status !== "archived") &&
        (!q.has("kind") || s.kind === q.get("kind")) &&
        (!q.has("provenance") || s.provenance === q.get("provenance")) &&
        (!q.has("enabled") || String(s.enabled) === q.get("enabled")) &&
        (!q.has("q") ||
          (s.title ?? "").toLowerCase().includes(q.get("q")!.toLowerCase())),
    );
    if (injectCorruptSource && q.get("kind") !== "note") {
      return HttpResponse.json({
        items: [
          makeSource("Corrupted source", "text", "corrupt", {
            id: "src-corrupt",
            status: "ready",
            current_version: 1,
          }),
          ...filtered,
        ],
        next_cursor: null,
      });
    }
    return page(filtered, request);
  }),
  http.post(`${base}/sources`, async ({ params, request }) => {
    const input = (await request.json()) as SourceInput;
    const invalid = validateBody("SourceBody", input);
    if (invalid) return invalid;
    if (input.kind === "url" ? !input.url : input.text == null)
      return problem(422, "validation_error", "Content is required");
    return create(String(params.nb), input, input.media_type);
  }),
  http.post(`${base}/sources/upload`, async ({ params, request }) => {
    const form = await request.formData();
    const file = form.get("file") as File;
    if (file.size > 10 * 1024 * 1024)
      return problem(413, "upload_too_large", "File is too large");
    await delay(300);
    return create(
      String(params.nb),
      {
        kind: "file",
        title: String(form.get("title") ?? file.name),
        text: await file.text(),
      },
      file.type || "application/octet-stream",
    );
  }),
  http.get(`${base}/sources/:id`, ({ params }) => {
    if (injectCorruptSource && params.id === "src-corrupt") {
      return HttpResponse.json(
        makeSource("Corrupted source", "text", "corrupt", {
          id: "src-corrupt",
          status: "ready",
          current_version: 1,
        }),
      );
    }
    const s = data(String(params.nb)).sources.find((s) => s.id === params.id);
    return s
      ? HttpResponse.json(s)
      : problem(404, "not_found", "Source unavailable");
  }),
  http.patch(`${base}/sources/:id`, async ({ params, request }) => {
    const s = data(String(params.nb)).sources.find((s) => s.id === params.id);
    if (!s) return problem(404, "not_found", "Source unavailable");
    const input = (await request.json()) as SourcePatch;
    const invalid = validateBody("PatchBody", input);
    if (invalid) return invalid;
    Object.assign(s, {
      ...input,
      metadata: { ...s.metadata, ...input.metadata },
    });
    return HttpResponse.json(s);
  }),
  http.delete(`${base}/sources/:id`, ({ params, request }) => {
    const d = data(String(params.nb));
    const source = d.sources.find((s) => s.id === params.id);
    if (source) {
      if (new URL(request.url).searchParams.get("purge") === "true") {
        d.sources = d.sources.filter((s) => s.id !== source.id);
        delete d.texts[source.id];
      } else source.status = "archived";
    }
    return new HttpResponse(null, { status: 204 });
  }),
  http.put(`${base}/sources/:id/text`, async ({ params, request }) => {
    const d = data(String(params.nb));
    const source = d.sources.find((s) => s.id === params.id);
    if (!source) return problem(404, "not_found", "Source unavailable");
    if (source.metadata?.managed_by)
      return problem(
        409,
        "source_managed",
        "Edit this source in its owning application",
      );
    const input = (await request.json()) as { title?: string; text: string };
    const invalid = validateBody("EditBody", input);
    if (invalid) return invalid;
    if (!["text", "note"].includes(source.kind))
      return problem(
        409,
        "source_not_editable",
        "Only text and note sources can be edited",
      );
    source.current_version = (source.current_version ?? 0) + 1;
    if (input.title) source.title = input.title;
    d.texts[source.id][source.current_version] = input.text;
    source.stats.char_count = Array.from(input.text).length;
    return HttpResponse.json(
      { source, job: makeJob(source.id), duplicate: false },
      { status: 202 },
    );
  }),
  http.post(`${base}/sources/:id/refresh`, ({ params }) => {
    const d = data(String(params.nb));
    const source = d.sources.find((s) => s.id === params.id);
    if (!source) return problem(404, "not_found", "Source unavailable");
    source.status = "processing";
    pending.set(source.id, Date.now());
    const job = makeJob(source.id);
    d.jobs.unshift(job);
    return HttpResponse.json({ job }, { status: 202 });
  }),
  http.get(`${base}/sources/:id/versions`, ({ params }) => {
    if (injectCorruptSource && params.id === "src-corrupt") {
      return HttpResponse.json({
        next_cursor: null,
        items: [
          {
            version: 1,
            content_sha256: "demo-hash",
            extractor: "demo",
            char_count: 7,
            token_estimate: 3,
            created_at: now(),
            is_current: true,
          },
        ],
      });
    }
    const versions = data(String(params.nb)).texts[String(params.id)];
    if (!versions)
      return problem(404, "not_found", "Source unavailable");
    const latest = Math.max(...Object.keys(versions).map(Number));
    return HttpResponse.json({
      next_cursor: null,
      items: Object.entries(versions)
        .sort(([a], [b]) => Number(b) - Number(a))
        .map(([v, text]) => ({
          version: Number(v),
          content_sha256: "demo-hash",
          extractor: "demo",
          char_count: Array.from(text).length,
          token_estimate: Math.ceil(text.length / 3),
          created_at: now(),
          is_current: Number(v) === latest,
        })),
    });
  }),
  http.get(`${base}/sources/:id/content`, ({ params, request }) => {
    if (injectCorruptSource && params.id === "src-corrupt") {
      return HttpResponse.json({
        source_id: "src-corrupt",
        version: 1,
        start: 0,
        end: 7,
        total_chars: 7,
        text: null,
        structure: null,
      });
    }
    const d = data(String(params.nb));
    const q = new URL(request.url).searchParams;
    const expected = q.get("expected_notebook_id");
    if (expected !== null && expected !== d.notebook.id)
      return problem(
        409,
        "notebook_identity_mismatch",
        "The notebook identity has changed.",
      );
    const versions = d.texts[String(params.id)];
    const source = d.sources.find((s) => s.id === params.id);
    if (!versions || (expected !== null && (!source || source.status === "archived")))
      return problem(404, "not_found", "Source unavailable");
    const version = Number(
      q.get("version") ?? Math.max(...Object.keys(versions).map(Number)),
    );
    if (!(version in versions))
      return problem(404, "not_found", "Version unavailable");
    const chars = Array.from(versions[version]);
    const start = Number(q.get("start") ?? 0);
    const end = q.has("end")
      ? Number(q.get("end"))
      : Math.min(chars.length, start + 200000);
    if (
      !Number.isInteger(start) ||
      !Number.isInteger(end) ||
      start < 0 ||
      end < 0
    )
      return problem(422, "validation_error", "Invalid request");
    if (end < start || end > chars.length || end - start > 200000)
      return problem(
        422,
        "invalid_range",
        "Character range must be within the source and at most 200000 code points",
      );
    const isPdf = (source?.media_type ?? "").includes("pdf");
    const baseStruct = isPdf
      ? {
          unit_kind: "page",
          units: [{ page: 3, char_start: 0, char_end: chars.length }],
        }
      : null;
    const markdown = isMarkdownSource(source, isPdf ? "pdfium-v1" : undefined);
    return HttpResponse.json({
      source_id: params.id,
      version,
      start,
      end,
      total_chars: chars.length,
      text: chars.slice(start, end).join(""),
      structure: enrichContentStructure(chars, start, baseStruct, markdown, end),
    });
  }),
  http.get(`${base}/sources/:id/raw`, ({ params, request }) => {
    const text = data(String(params.nb)).texts[String(params.id)]?.[1];
    if (text === undefined)
      return problem(404, "not_found", "Source unavailable");
    const bytes = new TextEncoder().encode(text);
    const headers = {
      "Content-Type": "text/plain; charset=utf-8",
      "Accept-Ranges": "bytes",
    };
    const range = request.headers.get("Range");
    if (!range) return new HttpResponse(bytes, { headers });
    const match = /^bytes=(\d*)-(\d*)$/.exec(range);
    if (!match || (!match[1] && !match[2]))
      return new HttpResponse(null, {
        status: 416,
        headers: { "Content-Range": `bytes */${bytes.length}` },
      });
    const start = match[1]
      ? Number(match[1])
      : Math.max(0, bytes.length - Number(match[2]));
    const end =
      match[1] && match[2]
        ? Math.min(bytes.length - 1, Number(match[2]))
        : bytes.length - 1;
    if (start > end || start >= bytes.length)
      return new HttpResponse(null, {
        status: 416,
        headers: { "Content-Range": `bytes */${bytes.length}` },
      });
    return new HttpResponse(bytes.slice(start, end + 1), {
      status: 206,
      headers: {
        ...headers,
        "Content-Range": `bytes ${start}-${end}/${bytes.length}`,
      },
    });
  }),
  http.get(`${base}/sources/:id/chunks`, ({ params, request }) => {
    const d = data(String(params.nb));
    const source = d.sources.find((s) => s.id === params.id);
    return page(
      source
        ? [chunk(source, d.texts[source.id][source.current_version ?? 1])]
        : [],
      request,
    );
  }),
  http.get(`${base}/chunks/:id`, ({ params }) => {
    const d = data(String(params.nb));
    const source = d.sources.find(
      (s) =>
        s.id === params.id ||
        (s.id === sourceId && params.id === citation.chunk_id),
    );
    if (!source) return problem(404, "not_found", "Chunk unavailable");
    return HttpResponse.json({
      chunk: {
        ...chunk(source, d.texts[source.id][source.current_version ?? 1]),
        id: params.id,
      },
      before: [],
      after: [],
      source: sourceRef(source),
    });
  }),
];
