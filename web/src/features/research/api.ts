import { allPages, endpoint, json, nbPath, request } from "../../api/client";
import { sendStream } from "../../api/stream";
import type { components } from "../../api/generated";
import type {
  Citation,
  ContentRange,
  Message,
  StreamEvent,
} from "../../api/types";

export type Selection = components["schemas"]["Selection"];
export type Thread = components["schemas"]["ResearchThread"];

const root = (store: string) => `${nbPath(store)}/research/threads`;
const thread = (store: string, id: string) =>
  `${root(store)}/${encodeURIComponent(id)}`;
export const researchAPI = {
  threads: (store: string) => allPages<Thread>(root(store)),
  messages: (store: string, id: string, signal: AbortSignal) =>
    allPages<Message>(thread(store, id) + "/messages", signal),
  create: (
    store: string,
    title: string,
    selection: Selection,
    signal: AbortSignal,
  ) => request<Thread>(root(store), { ...json({ title, selection }), signal }),
  rename: (store: string, id: string, title: string) =>
    request<Thread>(thread(store, id), json({ title }, "PATCH")),
  remove: (store: string, id: string) =>
    request<void>(thread(store, id), { method: "DELETE" }),
  download: (store: string, id: string) =>
    endpoint(thread(store, id) + "/export"),
  send(
    store: string,
    id: string,
    content: string,
    model: string,
    selection: Selection,
    messages: Message[],
    receive: (event: StreamEvent) => void,
    signal: AbortSignal,
  ) {
    if (store)
      return sendStream(
        thread(store, id) + "/messages",
        { content, model, selection, stream: true },
        receive,
        signal,
      );
    const history = messages
      .filter((m) => m.status === "completed" && m.content)
      .slice(-20)
      .map((m) => ({
        role: m.role,
        content: Array.from(m.content).slice(0, 16000).join(""),
      }));
    return sendStream(
      "/ask",
      { question: content, model, ...selection, history, stream: true },
      receive,
      signal,
    );
  },
  async passage(c: Citation, signal: AbortSignal) {
    if (!c.notebook || !c.notebook_id) throw new Error("missing_identity");
    const params = new URLSearchParams({
      expected_notebook_id: c.notebook_id,
      version: String(c.version),
      start: String(Math.max(0, c.char_start - 180)),
    });
    const live = await request<ContentRange>(
      `${nbPath(c.notebook)}/sources/${encodeURIComponent(c.source_id)}/content?${params}`,
      { signal, cache: "no-store" },
    );
    const chars = Array.from(live.text);
    const start = c.char_start - live.start,
      end = c.char_end - live.start;
    if (
      live.version !== c.version ||
      live.source_id !== c.source_id ||
      start < 0 ||
      chars.slice(start, end).join("") !== c.quote
    )
      throw new Error("passage_changed");
    return {
      before: chars.slice(0, start).join(""),
      after: chars.slice(end, end + 180).join(""),
    };
  },
};
