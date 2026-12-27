import { request, json, nbPath, allPages } from "../../api/client";
import type {
  Thread,
  Message,
  Models,
  SearchRequest,
  SearchResult,
  SendMessage,
  StreamEvent,
} from "../../api/types";
import { sendStream } from "../../api/stream";
export const chatAPI = {
  /** Every profile with the reason it may be unavailable: the owner's view, for settings. */
  models: () => request<Models>("/models"),
  /** The profiles a session of this notebook can ask with. */
  notebookModels: (nb: string) => request<Models>(`${nbPath(nb)}/models`),
  threads: (nb: string) => allPages<Thread>(`${nbPath(nb)}/threads`),
  create: (nb: string, title?: string) =>
    request<Thread>(`${nbPath(nb)}/threads`, json({ title })),
  thread: (nb: string, id: string) =>
    request<Thread>(`${nbPath(nb)}/threads/${id}`),
  rename: (nb: string, id: string, title: string) =>
    request<Thread>(`${nbPath(nb)}/threads/${id}`, json({ title }, "PATCH")),
  delete: (nb: string, id: string) =>
    request<void>(`${nbPath(nb)}/threads/${id}`, { method: "DELETE" }),
  messages: (nb: string, id: string) =>
    allPages<Message>(`${nbPath(nb)}/threads/${id}/messages`),
  search: (nb: string, value: SearchRequest) =>
    request<SearchResult>(`${nbPath(nb)}/search`, json(value)),
  note: (nb: string, id: string) =>
    request<{ source_id: string; job_id: string }>(
      `${nbPath(nb)}/messages/${id}/note`,
      { method: "POST" },
    ),
  async send(
    nb: string,
    id: string,
    value: SendMessage,
    receive: (event: StreamEvent) => void,
    signal: AbortSignal,
  ) {
    await sendStream(
      `${nbPath(nb)}/threads/${id}/messages`,
      value,
      receive,
      signal,
    );
  },
};
