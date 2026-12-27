import {
  request,
  json,
  nbPath,
  allPages,
  upload,
  endpoint,
} from "../../api/client";
import type {
  Source,
  SourceInput,
  SourcePatch,
  SourceResult,
  ContentRange,
  Version,
  Chunk,
  SourceRef,
} from "../../api/types";
const root = (nb: string) => `${nbPath(nb)}/sources`;
export const sourceAPI = {
  list: (nb: string, signal?: AbortSignal) =>
    allPages<Source>(root(nb), signal),
  get: (nb: string, id: string) => request<Source>(`${root(nb)}/${id}`),
  create: (nb: string, value: SourceInput) =>
    request<SourceResult>(root(nb), json(value)),
  upload: (
    nb: string,
    file: File,
    progress: (sent: number, total: number) => void,
  ) => upload<SourceResult>(`${root(nb)}/upload`, file, progress),
  patch: (nb: string, id: string, value: SourcePatch) =>
    request<Source>(`${root(nb)}/${id}`, json(value, "PATCH")),
  delete: (nb: string, id: string, purge = false) =>
    request<void>(`${root(nb)}/${id}?purge=${purge}`, { method: "DELETE" }),
  refresh: (nb: string, id: string) =>
    request(`${root(nb)}/${id}/refresh`, { method: "POST" }),
  text: (nb: string, id: string, text: string, title?: string) =>
    request<SourceResult>(
      `${root(nb)}/${id}/text`,
      json({ text, title }, "PUT"),
    ),
  content: (
    nb: string,
    id: string,
    version?: number,
    start = 0,
    end?: number,
    signal?: AbortSignal,
  ) =>
    request<ContentRange>(
      `${root(nb)}/${id}/content?start=${start}${end === undefined ? "" : `&end=${end}`}${version ? `&version=${version}` : ""}`,
      { signal },
    ),
  versions: (nb: string, id: string) =>
    request<{ items: Version[] }>(`${root(nb)}/${id}/versions`),
  chunks: (nb: string, id: string) =>
    allPages<Chunk>(`${root(nb)}/${id}/chunks`),
  chunk: (nb: string, id: string, neighbors = 1) =>
    request<{
      chunk: Chunk;
      before: Chunk[];
      after: Chunk[];
      source: SourceRef;
    }>(`${nbPath(nb)}/chunks/${id}?neighbors=${neighbors}`),
  raw: (nb: string, id: string, page?: number | null, version?: number) =>
    `${endpoint(`${root(nb)}/${id}/raw${version ? `?version=${version}` : ""}`)}${page ? `#page=${page}` : ""}`,
};
