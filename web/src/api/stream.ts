import { checked, endpoint, json } from "./client";
import type { StreamEvent } from "./types";
/** Incremental UTF-8 + SSE framing: CR/LF, comments, multi-line data and incomplete reads. */
export async function readStream(
  body: ReadableStream<Uint8Array>,
  receive: (event: StreamEvent) => void,
  signal?: AbortSignal,
) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let ended = false;
  const abort = () => {
    void reader.cancel(signal?.reason);
  };
  signal?.addEventListener("abort", abort, { once: true });
  function dispatch(frame: string) {
    let event = "message";
    const data: string[] = [];
    for (const line of frame.split("\n")) {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:"))
        data.push(line.slice(5).replace(/^ /, ""));
    }
    if (!data.length) return;
    if (
      ![
        "message.started",
        "retrieval",
        "progress",
        "thread.updated",
        "delta",
        "message.completed",
        "error",
      ].includes(event)
    )
      return;
    receive({ event, data: JSON.parse(data.join("\n")) } as StreamEvent);
    if (event === "message.completed" || event === "error") ended = true;
  }
  try {
    if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
    while (true) {
      const { done, value } = await reader.read();
      if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
      buffer += decoder.decode(value, { stream: !done });
      // Keep a trailing CR until its possible LF arrives.
      buffer = buffer.replace(/\r\n/g, "\n").replace(/\r(?!$)/g, "\n");
      let boundary: number;
      while ((boundary = buffer.indexOf("\n\n")) >= 0) {
        dispatch(buffer.slice(0, boundary));
        buffer = buffer.slice(boundary + 2);
      }
      if (done) {
        if (buffer.trim()) dispatch(buffer.replace(/\r$/, "\n"));
        break;
      }
    }
    if (!ended) throw new Error("stream_interrupted");
  } finally {
    signal?.removeEventListener("abort", abort);
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function sendStream(
  path: string,
  value: unknown,
  receive: (event: StreamEvent) => void,
  signal: AbortSignal,
) {
  const response = await checked(
    await fetch(endpoint(path), {
      ...json(value),
      headers: { "Content-Type": "application/json", "X-GLM-Request": "1" },
      credentials: "same-origin",
      signal,
    }),
  );
  if (!response.body) throw new Error("stream_unavailable");
  await readStream(response.body, receive, signal);
}
