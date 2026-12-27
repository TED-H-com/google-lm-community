import { http, HttpResponse } from "msw";
import { data, makeSource, now, citation } from "../../mocks/data";
import { mockRoot, problem } from "../../mocks/helpers";
import { passageLink } from "./links";
import type { Source } from "../../api/types";
export const scope = "feature";
const base = `${mockRoot}/notebooks/:nb`;
const revisions = new Map<string, string>();
const creations = new Map<string, string>();
const attachments = new Map<string, File>();
const channel =
  typeof window !== "undefined" && typeof BroadcastChannel !== "undefined"
    ? new BroadcastChannel("glm-notes-demo")
    : undefined;
channel?.addEventListener("message", (event) => {
  const { nb, source, text, revision } = event.data as {
    nb: string;
    source: Source;
    text: string;
    revision: string;
  };
  const d = data(nb);
  const index = d.sources.findIndex((s) => s.id === source.id);
  if (index < 0) d.sources.push(source);
  else d.sources[index] = source;
  d.texts[source.id] = {
    ...d.texts[source.id],
    [source.current_version ?? 1]: text,
  };
  revisions.set(source.id, revision);
});
function snapshot(nb: string, id: string) {
  const source = data(nb).sources.find((s) => s.id === id);
  if (!source) return null;
  return {
    ...source,
    text: data(nb).texts[id]?.[source.current_version ?? 1] ?? "",
    base_version: source.current_version ?? 0,
    revision: revisions.get(id) ?? `v${source.current_version}`,
  };
}
export const handlers = [
  http.get(`${base}/notes/config`, () => HttpResponse.json({ public_url: "" })),
  http.post(`${base}/notes/references`, async ({ params, request }) => {
    const body = (await request.json()) as { urls: string[] };
    return HttpResponse.json({
      items: body.urls.map((url) => ({
        url,
        source_id: citation.source_id,
        title: data(String(params.nb)).sources.find(
          (s) => s.id === citation.source_id,
        )?.title,
        available: true,
      })),
    });
  }),
  http.get(`${base}/notes`, ({ params, request }) => {
    const nb = String(params.nb),
      q = new URL(request.url).searchParams;
    const items = data(nb).sources.filter(
      (s) =>
        s.kind === "note" &&
        s.status !== "archived" &&
        ((s.title ?? "") + (snapshot(nb, s.id)?.text ?? ""))
          .toLowerCase()
          .includes((q.get("q") ?? "").toLowerCase()),
    );
    items.sort(
      (a, b) =>
        Number(!!b.metadata?.notes_pinned) -
          Number(!!a.metadata?.notes_pinned) ||
        (q.get("sort") === "title"
          ? (a.title ?? "").localeCompare(b.title ?? "")
          : b.updated_at.localeCompare(a.updated_at)),
    );
    return HttpResponse.json({ items, next_cursor: null });
  }),
  http.post(`${base}/notes`, async ({ params, request }) => {
    const nb = String(params.nb),
      body = (await request.json()) as {
        title: string | null;
        text: string;
        provenance?: "original" | "derived";
        creation_key?: string;
      };
    if (body.creation_key && creations.has(body.creation_key))
      return HttpResponse.json(snapshot(nb, creations.get(body.creation_key)!));
    const normalizedTitle =
      typeof body.title === "string" && body.title.trim()
        ? body.title.trim()
        : null;
    const source = makeSource(normalizedTitle, "note", body.text, {
      provenance: body.text.includes("<!-- glm:derived -->")
        ? "derived"
        : (body.provenance ?? "original"),
    });
    if (body.creation_key) creations.set(body.creation_key, source.id);
    data(nb).sources.push(source);
    data(nb).texts[source.id] = { 1: body.text };
    const revision = crypto.randomUUID();
    revisions.set(source.id, revision);
    channel?.postMessage({ nb, source, text: body.text, revision });
    return HttpResponse.json(snapshot(nb, source.id), { status: 202 });
  }),
  http.get(`${base}/notes/citing/:id`, ({ params }) => {
    const nb = String(params.nb),
      id = String(params.id);
    return HttpResponse.json({
      items: data(nb)
        .sources.filter(
          (s) =>
            s.kind === "note" &&
            snapshot(nb, s.id)?.text.includes(`source=${id}`),
        )
        .map((s) => ({ id: s.id, title: s.title })),
      next_cursor: null,
    });
  }),
  http.post(`${base}/notes/passages`, async ({ params, request }) => {
    const nb = String(params.nb),
      body = (await request.json()) as { query: string };
    const source = data(nb).sources.find((s) => s.id === citation.source_id)!;
    return HttpResponse.json({
      items:
        body.query === "missing"
          ? []
          : [
              {
                source,
                chunk: {
                  id: citation.chunk_id,
                  source_id: source.id,
                  version: 1,
                  ordinal: 0,
                  is_current: true,
                  text: citation.quote,
                  char_start: citation.char_start,
                  char_end: citation.char_end,
                },
                url: passageLink({
                  nb,
                  source: source.id,
                  version: 1,
                  start: citation.char_start,
                  end: citation.char_end,
                }),
              },
            ],
      next_cursor: null,
    });
  }),
  http.post(`${base}/notes/ask`, ({ params }) =>
    HttpResponse.json({
      markdown: `<!-- glm:derived -->\n\n*Written by a model / 模型撰寫*\n\nConnect shade along walking routes. [1](${passageLink({ nb: String(params.nb), source: citation.source_id, version: 1, start: citation.char_start, end: citation.char_end })})\n`,
      provenance: "derived",
    }),
  ),
  http.post(`${base}/notes/attachments`, async ({ params, request }) => {
    const file = (await request.formData()).get("file") as File,
      id = crypto.randomUUID();
    attachments.set(id, file);
    return HttpResponse.json(
      {
        id,
        url: `/api/v1/notebooks/${params.nb}/notes/attachments/${id}`,
        filename: file.name,
        media_type: file.type,
      },
      { status: 201 },
    );
  }),
  http.get(`${base}/notes/attachments/:id`, async ({ params }) => {
    const file = attachments.get(String(params.id));
    return file
      ? new HttpResponse(await file.arrayBuffer(), {
          headers: {
            "Content-Type": file.type,
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
          },
        })
      : problem(404, "not_found", "Missing attachment");
  }),
  http.patch(`${base}/notes/:id/pin`, async ({ params, request }) => {
    const source = data(String(params.nb)).sources.find(
      (s) => s.id === params.id,
    );
    if (!source) return problem(404, "not_found", "Missing note");
    const metadata = (source.metadata ??= {});
    metadata.notes_pinned = (
      (await request.json()) as { pinned: boolean }
    ).pinned;
    return HttpResponse.json({ pinned: metadata.notes_pinned });
  }),
  http.get(`${base}/notes/:id`, ({ params }) => {
    const value = snapshot(String(params.nb), String(params.id));
    return value
      ? HttpResponse.json(value)
      : problem(404, "not_found", "Missing note");
  }),
  http.put(`${base}/sources/:id/text`, async ({ params, request }) => {
    const nb = String(params.nb),
      id = String(params.id),
      value = snapshot(nb, id);
    if (!value) return problem(404, "not_found", "Missing source");
    if (value.metadata?.managed_by)
      return problem(409, "source_managed", "Edit this note in Joplin");
    const body = (await request.json()) as {
      text: string;
      title?: string | null;
      base_version?: number;
      base_revision?: string;
    };
    if (
      body.base_version !== undefined &&
      (body.base_version !== value.base_version ||
        (body.base_revision !== undefined &&
          body.base_revision !== value.revision))
    )
      return HttpResponse.json(
        {
          status: 409,
          code: "version_conflict",
          detail: "This note changed elsewhere",
          current_version: value.base_version,
          current_revision: value.revision,
        },
        { status: 409 },
      );
    const source = data(nb).sources.find((s) => s.id === id)!;
    source.current_version = (source.current_version ?? 0) + 1;
    if ("title" in body) {
      source.title =
        typeof body.title === "string" && body.title.trim()
          ? body.title.trim()
          : null;
    }
    source.updated_at = now();
    if (body.text.includes("<!-- glm:derived -->"))
      source.provenance = "derived";
    data(nb).texts[id][source.current_version] = body.text;
    const revision = crypto.randomUUID();
    revisions.set(id, revision);
    channel?.postMessage({ nb, source, text: body.text, revision });
    return HttpResponse.json(
      { source, job: null, duplicate: false },
      { status: 202 },
    );
  }),
];
