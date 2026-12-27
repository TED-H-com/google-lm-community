import { responseError, APIError, checked, endpoint, nbPath, request } from "../../api/client";

/** Contract types for the owner-only archive endpoints (see docs/API.md). */
export type NotebookState =
  "ready" | "uninitialized" | "needs_migration" | "unreachable" | "restoring";
export type RestoreRunState = "running" | "succeeded" | "failed" | "incomplete";
export type RestorePhase =
  "verifying" | "preparing" | "loading" | "checking" | "finishing" | "done";
export interface ArchiveInfo {
  notebook_title: string | null;
  notebook_id: string;
  created_at: string;
  without_credentials: boolean;
  encrypted: boolean;
  bytes: number;
}
export interface RestoreProgress {
  table: string | null;
  tables_done: number;
  tables_total: number;
  rows_done: number;
  rows_total: number;
  bytes_done: number;
  bytes_total: number;
}
export interface TableCheck {
  table: string;
  rows: number;
  ok: boolean;
  detail: string | null;
}
export interface RestoreStatus {
  id: string;
  state: RestoreRunState;
  phase: RestorePhase;
  archive: ArchiveInfo | null;
  progress: RestoreProgress;
  verification: { ok: boolean; tables: TableCheck[] } | null;
  reembedding: { job_id: string } | null;
  error: { code: string; detail: string } | null;
  started_at: string;
  finished_at: string | null;
  actor: string;
}
export interface RestoreState {
  notebook: {
    slug: string;
    state: NotebookState;
    empty: boolean | null;
    content: { table: string; rows: number }[];
  };
  restore: RestoreStatus | null;
}
export type RestoreEventName = "status" | "progress" | "done" | "failed";

export const PASSPHRASE_HEADER = "X-Archive-Passphrase";
export const MIN_PASSPHRASE = 8;

/** Encodes a passphrase into a safe HTTP header ByteString (percent-encoding % and non-ASCII). */
export function encodePassphraseHeader(passphrase: string): string {
  return passphrase.replace(/[^\x20-\x24\x26-\x7e]/g, (ch) =>
    encodeURIComponent(ch),
  );
}

/** The file name from a Content-Disposition header, reduced to a safe base name. */
export function filenameFrom(
  disposition: string | null,
  fallback: string,
): string {
  let name: string | null = null;
  if (disposition) {
    const extended = /filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)/.exec(
      disposition,
    );
    const quoted = /filename\s*=\s*"((?:[^"\\]|\\.)*)"/.exec(disposition);
    const bare = /filename\s*=\s*([^;"\s]+)/.exec(disposition);
    try {
      if (extended) name = decodeURIComponent(extended[1].trim());
    } catch {
      name = null;
    }
    name ??= quoted ? quoted[1].replace(/\\(.)/g, "$1") : bare ? bare[1] : null;
  }
  const base = (name ?? "").split(/[\\/]/).pop()?.trim() ?? "";
  // eslint-disable-next-line no-control-regex
  const clean = base.replace(/[\u0000-\u001f<>:"|?*]/g, "_");
  return clean && clean !== "." && clean !== ".." ? clean : fallback;
}

/** A client-side name used until the server's Content-Disposition arrives. */
export function fallbackName(nb: string, now = new Date()) {
  const stamp = now
    .toISOString()
    .replace(/[-:]/g, "")
    .replace(/\.\d+Z$/, "Z");
  return `${nb}-${stamp}.glma`;
}

function networkError(code: string, cause: unknown) {
  if (cause instanceof APIError) return cause;
  if (cause instanceof DOMException && cause.name === "AbortError")
    return cause;
  return new APIError(0, code, cause instanceof Error ? cause.message : "");
}

/** Starts the download and resolves once the response headers are in. */
export async function openDownload(
  nb: string,
  options: {
    withoutCredentials: boolean;
    passphrase: string;
    signal?: AbortSignal;
  },
): Promise<{ body: ReadableStream<Uint8Array>; filename: string }> {
  const headers = new Headers({
    Accept: "application/octet-stream",
    "X-GLM-Request": "1",
  });
  // The passphrase travels in a header so it never appears in an address or a log of URLs.
  if (options.passphrase)
    headers.set(PASSPHRASE_HEADER, encodePassphraseHeader(options.passphrase));
  let response: Response;
  try {
    response = await fetch(
      endpoint(
        `${nbPath(nb)}/archive?without_credentials=${options.withoutCredentials}`,
      ),
      {
        headers,
        credentials: "same-origin",
        cache: "no-store",
        signal: options.signal,
      },
    );
  } catch (e) {
    throw networkError("network_error", e);
  }
  await checked(response);
  if (!response.body) throw new APIError(0, "download_interrupted", "");
  return {
    body: response.body,
    filename: filenameFrom(
      response.headers.get("Content-Disposition"),
      fallbackName(nb),
    ),
  };
}

/** Reads a download body chunk by chunk; a broken stream becomes `download_interrupted`. */
export async function readBody(
  body: ReadableStream<Uint8Array>,
  receive: (chunk: Uint8Array, total: number) => Promise<void> | void,
  signal?: AbortSignal,
): Promise<number> {
  const reader = body.getReader();
  let total = 0;
  const abort = () => void reader.cancel().catch(() => {});
  signal?.addEventListener("abort", abort, { once: true });
  try {
    while (true) {
      let part: ReadableStreamReadResult<Uint8Array>;
      try {
        part = await reader.read();
      } catch (e) {
        throw networkError("download_interrupted", e);
      }
      if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
      if (part.done) return total;
      total += part.value.byteLength;
      await receive(part.value, total);
    }
  } catch (e) {
    await reader.cancel().catch(() => {});
    throw e;
  } finally {
    signal?.removeEventListener("abort", abort);
    reader.releaseLock();
  }
}

/** Sends the raw archive bytes; reports bytes sent; resolves with the started restore. */
export function uploadRestore(
  nb: string,
  file: Blob,
  passphrase: string,
  progress: (sent: number, total: number) => void,
  signal?: AbortSignal,
  withCredentials = false,
): Promise<RestoreStatus> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const path = `${nbPath(nb)}/archive/restore${withCredentials ? "?with_credentials=true" : ""}`;
    xhr.open("POST", endpoint(path));
    xhr.setRequestHeader("X-GLM-Request", "1");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    if (passphrase)
      xhr.setRequestHeader(
        PASSPHRASE_HEADER,
        encodePassphraseHeader(passphrase),
      );
    xhr.upload.onprogress = (e) =>
      progress(e.loaded, e.lengthComputable ? e.total : file.size);
    xhr.upload.onload = () => progress(file.size, file.size);
    xhr.onload = async () => {
      let body: Record<string, unknown> | null = null;
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        body = null;
      }
      if (xhr.status >= 200 && xhr.status < 300 && body)
        resolve(body as unknown as RestoreStatus);
      else
        reject(
          await responseError(
            xhr.status,
            typeof body?.code === "string" ? body.code : "http_error",
            typeof body?.detail === "string" ? body.detail : xhr.statusText,
          ),
        );
    };
    xhr.onerror = () => reject(new APIError(0, "upload_interrupted", ""));
    xhr.onabort = () => reject(new DOMException("Aborted", "AbortError"));
    signal?.addEventListener("abort", () => xhr.abort(), { once: true });
    xhr.send(file);
  });
}

/** Turns one server-sent event's data into a status (or null when no restore is known). */
export function statusFrom(data: unknown): RestoreStatus | null {
  if (!data || typeof data !== "object") return null;
  if ("id" in data && "state" in data) return data as RestoreStatus;
  if ("restore" in data)
    return statusFrom((data as { restore: unknown }).restore);
  return null;
}

/** Incremental SSE framing (CRLF, comments, multi-line data, split reads). */
export async function readEvents(
  body: ReadableStream<Uint8Array>,
  receive: (event: string, data: unknown) => boolean | void,
  signal?: AbortSignal,
) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let stop = false;
  const abort = () => void reader.cancel().catch(() => {});
  signal?.addEventListener("abort", abort, { once: true });
  const dispatch = (frame: string) => {
    let event = "message";
    const data: string[] = [];
    for (const line of frame.split("\n")) {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:"))
        data.push(line.slice(5).replace(/^ /, ""));
    }
    if (!data.length) return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(data.join("\n"));
    } catch {
      return;
    }
    if (receive(event, parsed) === true) stop = true;
  };
  try {
    while (!stop) {
      const { done, value } = await reader.read();
      if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
      buffer += decoder.decode(value, { stream: !done });
      buffer = buffer.replace(/\r\n/g, "\n").replace(/\r(?!$)/g, "\n");
      let boundary: number;
      while (!stop && (boundary = buffer.indexOf("\n\n")) >= 0) {
        dispatch(buffer.slice(0, boundary));
        buffer = buffer.slice(boundary + 2);
      }
      if (done) {
        if (!stop && buffer.trim()) dispatch(buffer);
        break;
      }
    }
  } finally {
    signal?.removeEventListener("abort", abort);
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

/**
 * Follows the restore's events. Resolves `true` when the stream reported an
 * outcome (done, failed, or nothing running) and `false` when it ended early.
 */
export async function followRestore(
  nb: string,
  receive: (event: RestoreEventName, status: RestoreStatus | null) => void,
  signal?: AbortSignal,
): Promise<boolean> {
  let response: Response;
  try {
    response = await fetch(endpoint(`${nbPath(nb)}/archive/restore/events`), {
      headers: { Accept: "text/event-stream", "X-GLM-Request": "1" },
      credentials: "same-origin",
      cache: "no-store",
      signal,
    });
  } catch (e) {
    throw networkError("events_lost", e);
  }
  await checked(response);
  if (!response.body) return false;
  let finished = false;
  await readEvents(
    response.body,
    (event, data) => {
      if (!["status", "progress", "done", "failed"].includes(event)) return;
      const status = statusFrom(data);
      receive(event as RestoreEventName, status);
      if (
        event === "done" ||
        event === "failed" ||
        !status ||
        status.state !== "running"
      ) {
        finished = true;
        return true;
      }
    },
    signal,
  );
  return finished;
}

export interface RestoreClearResult {
  slug: string;
  cleared: boolean;
  state?: string;
  previous_state?: string;
  previous_phase?: string;
  tables?: number;
}

export const archiveAPI = {
  restoreState: (nb: string) =>
    request<RestoreState>(`${nbPath(nb)}/archive/restore`),
  clearRestoreMark: (nb: string) =>
    request<RestoreClearResult>(`${nbPath(nb)}/archive/restore-clear`, {
      method: "POST",
    }),
};
