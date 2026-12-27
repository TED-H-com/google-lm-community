import {
  request,
  json,
  nbPath,
  endpoint,
  checked,
  allPages,
} from "../../api/client";
import type { Format, PageEvent, PageMessageData, PageSummary } from "./types";
export const pagesAPI = {
  status: (nb: string) =>
    request<{
      available: boolean;
      reason: string | null;
      png_available: boolean;
    }>(`${nbPath(nb)}/pages/status`),
  list: (nb: string) => allPages<PageSummary>(`${nbPath(nb)}/pages`),
  get: (nb: string, id: string) =>
    request<PageMessageData>(`${nbPath(nb)}/messages/${id}/page-data`),
  download: (nb: string, id: string, mode: string, theme: string) =>
    endpoint(`${nbPath(nb)}/messages/${id}/page?mode=${mode}&theme=${theme}`),
  feedback: (nb: string, id: string, key: string, kind: string) =>
    request(
      `${nbPath(nb)}/messages/${id}/page-feedback`,
      json({ block_key: key, kind }),
    ),
  ask: (nb: string, question: string, thread_id: string) =>
    request<{ assistant_message: PageMessageData }>(
      `${nbPath(nb)}/pages/answers`,
      json({ question, thread_id, format: "page", stream: false }),
    ),
  async send(
    nb: string,
    question: string,
    format: Format,
    thread_id: string | undefined,
    receive: (e: PageEvent) => void,
    signal: AbortSignal,
  ) {
    const response = await checked(
      await fetch(endpoint(`${nbPath(nb)}/pages/answers`), {
        ...json({ question, format, thread_id, stream: true }),
        headers: { "Content-Type": "application/json", "X-GLM-Request": "1" },
        credentials: "same-origin",
        signal,
      }),
    );
    if (!response.body) throw new Error("stream_unavailable");
    const reader = response.body.getReader(),
      decoder = new TextDecoder();
    let buffer = "",
      ended = false;
    const cancel = () => void reader.cancel();
    signal.addEventListener("abort", cancel, { once: true });
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (signal.aborted) throw new DOMException("Aborted", "AbortError");
        buffer += decoder.decode(value, { stream: !done });
        buffer = buffer.replace(/\r\n/g, "\n").replace(/\r(?!$)/g, "\n");
        let end: number;
        while ((end = buffer.indexOf("\n\n")) >= 0) {
          const frame = buffer.slice(0, end);
          buffer = buffer.slice(end + 2);
          const event = frame.match(/^event: ?(.+)$/m)?.[1];
          const data = frame
            .split("\n")
            .filter((l) => l.startsWith("data:"))
            .map((l) => l.slice(5).trimStart())
            .join("\n");
          if (event && data) {
            receive({ event, data: JSON.parse(data) });
            if (["message.completed", "error"].includes(event)) ended = true;
          }
        }
        if (done) break;
      }
      if (!ended) throw new Error("stream_interrupted");
    } finally {
      signal.removeEventListener("abort", cancel);
      await reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  },
};
