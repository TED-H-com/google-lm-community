import {
  nbPath,
  request,
  upload,
  json,
} from "../../api/client";
import type { Chunk, Source } from "../../api/types";
export interface NoteSummary {
  id: string;
  title: string | null;
  provenance: "original" | "derived";
  metadata: Record<string, unknown>;
  current_version: number | null;
  updated_at: string;
  status: string;
}
export interface NoteSnapshot extends Omit<NoteSummary, "current_version"> {
  text: string;
  resolved_links?: Record<string, string>;
  base_version: number;
  revision: string | null;
}
export interface PassageHit {
  chunk: Chunk;
  source: {
    id: string;
    title: string | null;
    provenance: string;
    metadata?: Record<string, unknown> | null;
    origin_uri?: string | null;
  };
  url: string;
}
export interface Attachment {
  id: string;
  url: string;
  filename: string;
  media_type: string;
}
const root = (nb: string) => `${nbPath(nb)}/notes`;
function writeBody(
  value: unknown,
  method: string,
  keepalive = false,
): RequestInit {
  const init = json(value, method);
  return {
    ...init,
    keepalive: keepalive && new Blob([String(init.body)]).size < 60000,
  };
}
export const notesAPI = {
  config: (nb: string) => request<{ public_url: string }>(`${root(nb)}/config`),
  references: (nb: string, urls: string[], signal?: AbortSignal) =>
    request<{
      items: {
        source_id: string;
        title: string | null;
        url: string;
        available: boolean;
      }[];
    }>(`${root(nb)}/references`, { ...json({ urls }), signal }),
  list: (nb: string, q = "", sort = "updated", cursor = "") =>
    request<{ items: NoteSummary[]; next_cursor: string | null }>(
      `${root(nb)}?q=${encodeURIComponent(q)}&sort=${sort}&limit=200${cursor ? `&cursor=${cursor}` : ""}`,
    ),
  get: (nb: string, id: string) => request<NoteSnapshot>(`${root(nb)}/${id}`),
  create: (
    nb: string,
    text: string,
    title: string | null,
    provenance = "original",
    creation_key?: string,
    keepalive = false,
  ) =>
    request<NoteSnapshot>(
      root(nb),
      writeBody({ text, title, provenance, creation_key }, "POST", keepalive),
    ),
  save: async (
    nb: string,
    base: NoteSnapshot,
    text: string,
    title: string | null,
    keepalive = false,
  ) => {
    await request(
      `${nbPath(nb)}/sources/${base.id}/text`,
      writeBody(
        {
          text,
          title,
          base_version: base.base_version,
          base_revision: base.revision,
        },
        "PUT",
        keepalive,
      ),
    );
    return notesAPI.get(nb, base.id);
  },
  pin: (nb: string, id: string, pinned: boolean) =>
    request(`${root(nb)}/${id}/pin`, json({ pinned }, "PATCH")),
  passages: (nb: string, query: string, source_ids?: string[]) =>
    request<{ items: PassageHit[] }>(
      `${root(nb)}/passages`,
      json({ query, source_ids, k: 12, include_derived: true }),
    ),
  ask: (nb: string, question: string) =>
    request<{ markdown: string }>(`${root(nb)}/ask`, json({ question })),
  attachment: (nb: string, file: File) =>
    upload<Attachment>(`${root(nb)}/attachments`, file, () => {}),
  citing: (nb: string, id: string) =>
    request<{ items: { id: string; title: string | null }[] }>(
      `${root(nb)}/citing/${id}`,
    ),
  source: (nb: string, id: string) =>
    request<Source>(`${nbPath(nb)}/sources/${id}`),
  chunks: (nb: string, id: string, cursor = "") =>
    request<{ items: Chunk[]; next_cursor: string | null }>(
      `${nbPath(nb)}/sources/${id}/chunks?limit=200${cursor ? `&cursor=${cursor}` : ""}`,
    ),
  content: (
    nb: string,
    id: string,
    version: number,
    start: number,
    end: number,
  ) =>
    request<{
      text: string;
      start: number;
      end: number;
      version: number;
      total_chars: number;
    }>(
      `${nbPath(nb)}/sources/${id}/content?version=${version}&start=${start}&end=${end}`,
    ),
};
