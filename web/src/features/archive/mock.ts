import { http, HttpResponse, delay } from "msw";
import { sessionNotebook } from "../../mocks/data";
import { mockRoot, problem } from "../../mocks/helpers";
import type {
  NotebookState,
  RestorePhase,
  RestoreState,
  RestoreStatus,
} from "./api";

export const scope = "feature";

/**
 * In-memory archive endpoints. Notebooks:
 * - `urban` holds content (restore refused), `reading` is uninitialized, `archive` is unreachable;
 * - `interrupted` holds a partial, incomplete restore; `moving` has a slow restore already running;
 * - any other slug is an empty, initialized notebook.
 * Uploaded files are judged by content: they must start with `GLMA`; `GLMA-ENC` is encrypted
 * (passphrase `correct horse battery`); the words damaged, truncated, newer, mismatch and slow
 * select a failure or a slow run.
 */
export const mockPassphrase = "correct horse battery";
const tables: [string, number][] = [
  ["notebook", 1],
  ["sources", 3],
  ["source_versions", 4],
  ["blobs", 3],
  ["chunks", 246],
  ["notes", 2],
  ["threads", 2],
  ["messages", 9],
  ["jobs", 6],
  ["access_tokens", 2],
  ["audit_log", 31],
];
const rowsTotal = tables.reduce((sum, [, rows]) => sum + rows, 0);
const archiveBytes = 4_718_592;

interface Run {
  status: RestoreStatus;
  startedAt: number;
  duration: number;
  /** Fraction already done when the run was seeded (for a restore found running). */
  offset: number;
  outcome: "ok" | "mismatch";
}
interface MockArchiveNotebook {
  state: NotebookState;
  content: { table: string; rows: number }[];
  restore: RestoreStatus | null;
  run: Run | null;
}
const notebooks = new Map<string, MockArchiveNotebook>();
let counter = 0;

const archiveInfo = (encrypted = false): RestoreStatus["archive"] => ({
  notebook_title: "城市降溫 · Urban cooling",
  notebook_id: "01JARCHIVENOTEBOOK00000000",
  created_at: "2026-11-09T22:15:00Z",
  without_credentials: false,
  encrypted,
  bytes: archiveBytes,
});

function emptyProgress(): RestoreStatus["progress"] {
  return {
    table: null,
    tables_done: 0,
    tables_total: tables.length,
    rows_done: 0,
    rows_total: rowsTotal,
    bytes_done: 0,
    bytes_total: archiveBytes,
  };
}

function newStatus(encrypted = false): RestoreStatus {
  counter += 1;
  return {
    id: `01JRESTORE${String(counter).padStart(16, "0")}`,
    state: "running",
    phase: "verifying",
    archive: archiveInfo(encrypted),
    progress: emptyProgress(),
    verification: null,
    reembedding: null,
    error: null,
    started_at: new Date().toISOString(),
    finished_at: null,
    actor: "owner",
  };
}

function startRun(
  n: MockArchiveNotebook,
  status: RestoreStatus,
  duration: number,
  offset = 0,
  outcome: Run["outcome"] = "ok",
) {
  n.state = "restoring";
  n.restore = status;
  n.run = { status, startedAt: Date.now(), duration, offset, outcome };
}

function seed(nb: string): MockArchiveNotebook {
  if (nb === "urban")
    return {
      state: "ready",
      content: [
        { table: "sources", rows: 3 },
        { table: "notes", rows: 2 },
      ],
      restore: null,
      run: null,
    };
  if (nb === "reading")
    return { state: "uninitialized", content: [], restore: null, run: null };
  if (nb === "outdated")
    return { state: "needs_migration", content: [], restore: null, run: null };
  if (nb === "archive")
    return { state: "unreachable", content: [], restore: null, run: null };
  if (nb === "intact") {
    const status = newStatus();
    Object.assign(status, {
      state: "incomplete",
      phase: "preparing",
      progress: emptyProgress(),
      error: {
        code: "restore_failed",
        detail:
          "The server stopped while preparing the notebook before dropping tables.",
      },
      started_at: "2026-11-10T08:02:00Z",
      finished_at: "2026-11-10T08:02:15Z",
    } satisfies Partial<RestoreStatus>);
    return {
      state: "restoring",
      content: [],
      restore: status,
      run: null,
    };
  }
  if (nb === "interrupted") {
    const status = newStatus();
    Object.assign(status, {
      state: "incomplete",
      phase: "loading",
      progress: {
        ...emptyProgress(),
        table: "chunks",
        tables_done: 4,
        rows_done: 11,
      },
      error: {
        code: "restore_failed",
        detail: "The server stopped while loading table chunks.",
      },
      started_at: "2026-11-10T08:02:00Z",
      finished_at: "2026-11-10T08:03:10Z",
    } satisfies Partial<RestoreStatus>);
    return {
      state: "restoring",
      content: [],
      restore: status,
      run: null,
    };
  }
  const n: MockArchiveNotebook = {
    state: "ready",
    content: [],
    restore: null,
    run: null,
  };
  if (nb === "moving") startRun(n, newStatus(), 3_600_000, 0.52);
  return n;
}

export function archiveNotebook(nb: string) {
  if (!notebooks.has(nb)) notebooks.set(nb, seed(nb));
  return notebooks.get(nb)!;
}

export function tickArchiveNotebook(nb: string) {
  const n = archiveNotebook(nb);
  tick(n);
  return n;
}

const phaseAt = (f: number): RestorePhase =>
  f < 0.1
    ? "verifying"
    : f < 0.2
      ? "preparing"
      : f < 0.85
        ? "loading"
        : f < 0.95
          ? "checking"
          : f < 1
            ? "finishing"
            : "done";

/** Advances a running restore to the present moment. */
function tick(n: MockArchiveNotebook) {
  const run = n.run;
  if (!run) return;
  const f = Math.min(
    1,
    run.offset + (Date.now() - run.startedAt) / run.duration,
  );
  const s = run.status;
  const phase = phaseAt(f);
  s.phase = phase;
  const p = s.progress;
  p.bytes_done = Math.round(archiveBytes * Math.min(1, f / 0.1));
  if (phase === "loading" || phase === "checking") {
    const share = phase === "loading" ? (f - 0.2) / 0.65 : (f - 0.85) / 0.1;
    let rows = Math.floor(rowsTotal * share);
    p.rows_done = phase === "loading" ? rows : rowsTotal;
    let done = 0;
    for (const [table, count] of tables) {
      if (rows < count) {
        p.table = table;
        break;
      }
      rows -= count;
      done += 1;
    }
    p.tables_done =
      phase === "loading"
        ? done
        : Math.min(tables.length, Math.floor(tables.length * share));
    if (phase === "checking") p.table = tables[p.tables_done]?.[0] ?? null;
  } else if (phase === "finishing" || phase === "done") {
    p.table = null;
    p.rows_done = rowsTotal;
    p.tables_done = tables.length;
  }
  if (f < 1) return;
  const checks = tables.map(([table, rows]) => ({
    table,
    rows,
    ok: true,
    detail: null as string | null,
  }));
  s.finished_at = new Date().toISOString();
  n.run = null;
  if (run.outcome === "mismatch") {
    checks[4] = {
      ...checks[4],
      ok: false,
      detail: "246 rows in the archive, 245 restored",
    };
    s.state = "failed";
    s.phase = "checking";
    s.verification = { ok: false, tables: checks };
    s.error = {
      code: "verification_failed",
      detail: "Table chunks differs from the archive.",
    };
    n.state = "restoring";
    n.content = [];
    return;
  }
  s.state = "succeeded";
  s.verification = { ok: true, tables: checks };
  s.reembedding = { job_id: "01JREEMBED0000000000000000" };
  n.state = "ready";
  n.content = tables.map(([table, rows]) => ({ table, rows }));
}

function restoreState(nb: string): RestoreState {
  const n = archiveNotebook(nb);
  tick(n);
  return {
    notebook: {
      slug: nb,
      state: n.state,
      empty: n.state === "ready" ? n.content.length === 0 : null,
      content: n.state === "ready" ? n.content : [],
    },
    restore: n.restore,
  };
}

const encoder = new TextEncoder();

function decodePassphraseHeader(raw: string | null): string {
  if (!raw) return "";
  if (!raw.includes("%")) return raw;
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

function hasBrowserOrAuthHeader(request: Request): boolean {
  return (
    Boolean(request.headers.get("authorization")) ||
    request.headers.get("x-glm-request") === "1"
  );
}

export const handlers = [
  http.get(`${mockRoot}/notebooks/:nb/archive`, async ({ params, request }) => {
    if (!hasBrowserOrAuthHeader(request))
      return problem(
        403,
        "csrf_rejected",
        "Cross-site browser request was rejected.",
      );
    const nb = String(params.nb);
    const n = archiveNotebook(nb);
    tick(n);
    const rawPassphrase = request.headers.get("X-Archive-Passphrase");
    const passphrase = decodePassphraseHeader(rawPassphrase);
    if (rawPassphrase !== null && Array.from(passphrase).length < 8)
      return problem(
        422,
        "passphrase_too_short",
        "The passphrase needs at least 8 characters.",
      );
    if (n.state === "uninitialized")
      return problem(
        409,
        "database_uninitialized",
        "The notebook database is not initialized.",
      );
    if (n.state === "needs_migration")
      return problem(
        409,
        "database_needs_migration",
        "The notebook database requires migrations.",
      );
    if (n.state === "unreachable")
      return problem(
        503,
        "database_unreachable",
        "Database connection timed out.",
      );
    if (n.run)
      return problem(
        409,
        "restore_running",
        "A restore is already running.",
      );
    if (n.restore?.state === "incomplete")
      return problem(
        409,
        "restore_incomplete",
        "A restore into this notebook did not finish.",
      );
    const rawWithout = new URL(request.url).searchParams.get(
      "without_credentials",
    );
    if (!passphrase && rawWithout === "false")
      return problem(
        422,
        "plain_credentials_refused",
        "Credentials are included in a download only when a passphrase is supplied.",
      );
    const without = !passphrase || rawWithout === "true";
    const header = passphrase ? "GLMA-ENC" : "GLMA";
    const manifest = JSON.stringify({
      notebook: nb,
      without_credentials: without,
    });
    const chunks = [
      encoder.encode(`${header}\n${manifest}\n`),
      ...Array.from({ length: 6 }, (_, i) =>
        new Uint8Array(48 * 1024).fill(65 + i),
      ),
    ];
    let cancelled = false;
    const stream = new ReadableStream<Uint8Array>({
      async start(controller) {
        for (const chunk of chunks) {
          await delay(60);
          if (cancelled) return;
          controller.enqueue(chunk);
          if (nb === "flaky" && chunk !== chunks[0]) {
            controller.error(new TypeError("connection reset"));
            return;
          }
        }
        controller.close();
      },
      cancel() {
        cancelled = true;
      },
    });
    return new HttpResponse(stream, {
      headers: {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": `attachment; filename="${nb}-20261110T144232Z.glma"`,
      },
    });
  }),
  http.get(`${mockRoot}/notebooks/:nb/archive/restore`, async ({ params }) => {
    await delay(80);
    return HttpResponse.json(restoreState(String(params.nb)));
  }),
  http.post(
    `${mockRoot}/notebooks/:nb/archive/restore`,
    async ({ params, request }) => {
      if (!hasBrowserOrAuthHeader(request))
        return problem(
          403,
          "csrf_rejected",
          "Cross-site browser request was rejected.",
        );
      const nb = String(params.nb);
      const n = archiveNotebook(nb);
      tick(n);
      const body = new Uint8Array(await request.arrayBuffer());
      const text = new TextDecoder().decode(body.slice(0, 4096));
      const rawPassphrase = request.headers.get("X-Archive-Passphrase");
      const passphrase = decodePassphraseHeader(rawPassphrase);
      if (rawPassphrase !== null && Array.from(passphrase).length < 8)
        return problem(
          422,
          "passphrase_too_short",
          "The passphrase needs at least 8 characters.",
        );
      if (n.state === "uninitialized" || n.state === "needs_migration")
        return problem(
          409,
          "notebook_not_prepared",
          "Initialize the notebook database before restoring.",
        );
      if (n.state === "unreachable")
        return problem(
          503,
          "database_unreachable",
          "Database connection timed out.",
        );
      if (n.run)
        return problem(409, "restore_running", "A restore is already running.");
      if (n.content.length && n.restore?.state !== "incomplete")
        return problem(
          409,
          "notebook_not_empty",
          `The notebook holds ${n.content.map((c) => `${c.rows} ${c.table}`).join(", ")}.`,
        );
      if (body.byteLength > 64 * 1024 * 1024)
        return problem(
          413,
          "archive_too_large",
          "Uploads are limited to 64 MB.",
        );
      if (!text.startsWith("GLMA"))
        return problem(
          422,
          "archive_unsupported",
          "The file does not start with a google-lm archive header.",
        );
      const encrypted = text.startsWith("GLMA-ENC");
      if (!encrypted && passphrase)
        return problem(
          422,
          "archive_not_encrypted",
          "This archive is not encrypted: do not supply a passphrase.",
        );
      if (encrypted && !passphrase)
        return problem(
          422,
          "archive_passphrase_required",
          "The archive is encrypted.",
        );
      if (encrypted && passphrase !== mockPassphrase)
        return problem(
          422,
          "archive_wrong_passphrase",
          "The passphrase does not decrypt the archive.",
        );
      if (text.includes("damaged"))
        return problem(
          422,
          "archive_damaged",
          "Checksum mismatch in member tables/chunks.jsonl.",
        );
      if (text.includes("truncated"))
        return problem(
          422,
          "archive_truncated",
          "The archive ends before its end-of-archive record.",
        );
      if (text.includes("newer"))
        return problem(
          409,
          "archive_newer",
          "This archive needs google-lm 2.0 or newer (format 3).",
        );
      const withCredentials =
        new URL(request.url).searchParams.get("with_credentials") === "true";
      const status = newStatus(encrypted);
      status.archive = {
        ...status.archive!,
        without_credentials: !withCredentials,
        bytes: body.byteLength,
      };
      status.progress.bytes_total = body.byteLength;
      startRun(
        n,
        status,
        text.includes("slow") ? 3_600_000 : 2400,
        0,
        text.includes("mismatch") ? "mismatch" : "ok",
      );
      await delay(120);
      return HttpResponse.json(status, { status: 202 });
    },
  ),
  http.post(
    `${mockRoot}/notebooks/:nb/archive/restore-clear`,
    async ({ params, request }) => {
      if (!hasBrowserOrAuthHeader(request))
        return problem(
          403,
          "csrf_rejected",
          "Cross-site browser request was rejected.",
        );
      if (sessionNotebook)
        return problem(401, "unauthorized", "A valid owner token is required");
      const nb = String(params.nb);
      const n = archiveNotebook(nb);
      tick(n);
      if (n.run)
        return problem(
          409,
          "restore_running",
          "A restore is currently running.",
        );
      if (
        !n.restore ||
        (n.restore.state !== "incomplete" && n.state !== "restoring")
      ) {
        return HttpResponse.json({
          slug: nb,
          cleared: false,
          state: "ready",
        });
      }
      if (n.restore.phase === "preparing" || n.restore.phase === "verifying") {
        const prevPhase = n.restore.phase;
        const prevState = n.restore.state;
        n.restore = null;
        n.state = "ready";
        n.content = [{ table: "sources", rows: 3 }];
        return HttpResponse.json({
          slug: nb,
          cleared: true,
          previous_state: prevState,
          previous_phase: prevPhase,
          tables: tables.length,
        });
      }
      return problem(
        409,
        "restore_incomplete",
        "Cannot clear the restore mark: schema objects were dropped during loading.",
      );
    },
  ),
  http.get(`${mockRoot}/notebooks/:nb/archive/restore/events`, ({ params }) => {
    const n = archiveNotebook(String(params.nb));
    let cancelled = false;
    const stream = new ReadableStream<Uint8Array>({
      async start(controller) {
        const emit = (event: string, data: unknown) =>
          controller.enqueue(
            encoder.encode(
              `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`,
            ),
          );
        tick(n);
        if (!n.run) {
          emit("status", n.restore ?? { restore: null });
          controller.close();
          return;
        }
        const status = n.run.status;
        emit("status", status);
        let phase = status.phase;
        while (!cancelled) {
          await delay(200);
          if (cancelled) return;
          controller.enqueue(encoder.encode(": keep-alive\n\n"));
          tick(n);
          if (status.state === "succeeded") {
            emit("done", status);
            break;
          }
          if (status.state !== "running") {
            emit("failed", status);
            break;
          }
          emit(status.phase === phase ? "progress" : "status", status);
          phase = status.phase;
        }
        controller.close();
      },
      cancel() {
        cancelled = true;
      },
    });
    return new HttpResponse(stream, {
      headers: {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
      },
    });
  }),
];
