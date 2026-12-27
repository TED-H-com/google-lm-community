import { describe, it, expect } from "vitest";
import { readStream } from "../src/api/stream";
import type { StreamEvent } from "../src/api/types";
const encoder = new TextEncoder();
function bytes(text: string, size = 1) {
  const values = encoder.encode(text);
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (let i = 0; i < values.length; i += size)
        controller.enqueue(values.slice(i, i + size));
      controller.close();
    },
  });
}
describe("stream reader", () => {
  it("handles split UTF-8, split CRLF frames, multi-line data and heartbeats", async () => {
    const events: StreamEvent[] = [];
    await readStream(
      bytes(
        ': heartbeat\r\n\r\nevent: delta\r\ndata: {"text":\r\ndata: "🌿𠮷繁體"}\r\n\r\nevent: message.completed\r\ndata: {"message":{"id":"done"}}\r\n\r\n',
      ),
      (event) => events.push(event),
    );
    expect(events).toHaveLength(2);
    expect(events[0]).toEqual({ event: "delta", data: { text: "🌿𠮷繁體" } });
  });
  it("keeps reading progress and the generated title after completion, ignoring unknown events", async () => {
    const events: StreamEvent[] = [];
    await readStream(
      bytes(
        'event: progress\ndata: {"stage":"writing","elapsed_ms":12000}\n\nevent: future.event\ndata: not-json\n\nevent: message.completed\ndata: {"message":{"id":"done"}}\n\n: title heartbeat\n\nevent: thread.updated\ndata: {"thread":{"id":"t","title":"A generated title"}}\n\n',
        3,
      ),
      (event) => events.push(event),
    );
    expect(events.map((e) => e.event)).toEqual([
      "progress",
      "message.completed",
      "thread.updated",
    ]);
  });
  it("delivers an error after preserving earlier deltas", async () => {
    const events: StreamEvent[] = [];
    await readStream(
      bytes(
        'event: delta\ndata: {"text":"partial"}\n\nevent: error\ndata: {"status":502,"code":"failed","detail":"lost"}\n\n',
        7,
      ),
      (e) => events.push(e),
    );
    expect(events.map((e) => e.event)).toEqual(["delta", "error"]);
  });
  it("rejects a truncated stream", async () => {
    await expect(
      readStream(bytes('event: delta\ndata: {"text":"partial"}\n\n'), () => {}),
    ).rejects.toThrow("stream_interrupted");
  });
  it("aborts a pending read and releases the underlying reader", async () => {
    let cancelled = false;
    const controller = new AbortController();
    const stream = new ReadableStream<Uint8Array>({
      cancel() {
        cancelled = true;
      },
    });
    const promise = readStream(stream, () => {}, controller.signal);
    controller.abort();
    await expect(promise).rejects.toMatchObject({ name: "AbortError" });
    expect(cancelled).toBe(true);
    expect(stream.locked).toBe(false);
  });
});
