import { http, HttpResponse, delay } from "msw";
import { mockRoot, problem } from "../../mocks/helpers";
import {
  cloudDatabases,
  cloudProfiles,
  data,
  databases,
  sessionNotebook,
  storage,
} from "../../mocks/data";
import type { NotebookPatch } from "../../api/types";
import { archiveNotebook, tickArchiveNotebook } from "../archive/mock";
export const scope = "foundation";

const knownArchiveSlugs = new Set([
  "urban",
  "fresh",
  "reading",
  "archive",
  "moving",
  "interrupted",
  "flaky",
  "outdated",
  "intact",
]);

function notebookReadinessProblem(slug: string, route: "get" | "sub") {
  const db = databases.find((x) => x.slug === slug);
  if (!db && !knownArchiveSlugs.has(slug)) {
    return problem(404, "notebook_not_found", `Unknown notebook: ${slug}`);
  }
  const arch = tickArchiveNotebook(slug);
  const state =
    arch.state === "restoring" ? "restoring" : db ? db.state : arch.state;
  if (state === "ready") return null;
  if (sessionNotebook) {
    return problem(401, "unauthorized", "Access token required");
  }
  if (state === "unreachable") {
    return problem(
      503,
      "database_unreachable",
      db?.error ?? "Notebook database is unreachable",
    );
  }
  if (state === "uninitialized") {
    return problem(
      409,
      "database_uninitialized",
      "Notebook database is not initialized; run glm db init",
    );
  }
  if (state === "restoring" && route === "sub") {
    return problem(
      409,
      "restore_incomplete",
      `A restore into '${slug}' is in state '${arch.restore?.state ?? "incomplete"}' (phase '${arch.restore?.phase ?? "loading"}'); finish the restore before using the notebook.`,
    );
  }
  return problem(
    409,
    "database_needs_migration",
    "Notebook database requires migrations",
  );
}

interface CloudStartOverride {
  mode: "succeed" | "fail" | "timeout" | "stay-starting" | "unavailable";
  detail?: string;
  targetState?: string;
  pollsBeforeTransition?: number;
  delayMs?: number;
}

const startOverrides = new Map<string, CloudStartOverride>();
const pollTransitions = new Map<
  string,
  { remaining: number; targetState: string; detail?: string }
>();

function advanceCloudTransition(slug: string) {
  const pending = pollTransitions.get(slug);
  if (!pending) return;
  if (pending.remaining > 0) {
    pending.remaining -= 1;
    return;
  }
  pollTransitions.delete(slug);
  const db = databases.find((x) => x.slug === slug);
  const cloudDb = cloudDatabases.find((x) => x.registered_slug === slug);
  if (!db || !cloudDb) return;
  if (pending.targetState === "AVAILABLE") {
    db.state = "ready";
    db.cloud_state = null;
    db.cloud_notice = null;
    db.error = null;
    db.counts = { sources: 8, chunks: 246 };
    cloudDb.lifecycle_state = "AVAILABLE";
    cloudDb.storage_used_bytes = 524288000;
    cloudDb.storage_error = null;
    cloudDb.notices = [];
    archiveNotebook(slug).state = "ready";
  } else {
    db.state = "unreachable";
    db.cloud_state = pending.targetState;
    db.error = pending.detail ?? `Cloud database is ${pending.targetState}`;
    cloudDb.lifecycle_state = pending.targetState;
    archiveNotebook(slug).state = "unreachable";
  }
}

export const handlers = [
  http.post(`${mockRoot}/__mock/cloud-start-mode`, async ({ request }) => {
    const body = (await request.json()) as CloudStartOverride & {
      slug?: string;
    };
    const slug = body.slug ?? "*";
    if (body.mode === "succeed" && !body.pollsBeforeTransition) {
      startOverrides.delete(slug);
    } else {
      startOverrides.set(slug, body);
    }
    return new HttpResponse(null, { status: 204 });
  }),
  http.get(`${mockRoot}/notebooks`, () => {
    if (sessionNotebook)
      return problem(401, "unauthorized", "A valid owner token is required");
    for (const db of databases) {
      advanceCloudTransition(db.slug);
    }
    return HttpResponse.json({ items: databases, next_cursor: null });
  }),
  http.get(`${mockRoot}/notebook-storage`, () => {
    if (sessionNotebook)
      return problem(401, "unauthorized", "A valid owner token is required");
    return HttpResponse.json(
      Object.fromEntries(
        databases.map((db) => [db.slug, db.state === "ready" ? storage : null]),
      ),
    );
  }),
  http.get(`${mockRoot}/cloud/profiles`, ({ request }) => {
    if (sessionNotebook)
      return problem(401, "unauthorized", "A valid owner token is required");
    const url = new URL(request.url);
    const profile = url.searchParams.get("profile");
    const namesOnly = url.searchParams.get("names_only") === "true";
    const matched = profile
      ? cloudProfiles.filter((p) => p.profile === profile)
      : cloudProfiles;
    const items = namesOnly
      ? matched.map((p) => ({
          profile: p.profile,
          tenancy_id: "",
          tenancy_name: "",
          home_region: "",
          eligible_26ai: false,
          eligibility_source: "",
          free_used: null,
          free_available: null,
          free_limit: 2,
          error: null,
          error_code: null,
        }))
      : matched;
    return HttpResponse.json({ items, next_cursor: null });
  }),
  http.get(`${mockRoot}/cloud/databases`, ({ request }) => {
    if (sessionNotebook)
      return problem(401, "unauthorized", "A valid owner token is required");
    const url = new URL(request.url);
    const profile = url.searchParams.get("profile");
    const items = profile
      ? cloudDatabases.filter((db) => db.profile === profile)
      : cloudDatabases;
    for (const item of items) {
      if (item.registered_slug) advanceCloudTransition(item.registered_slug);
    }
    return HttpResponse.json({ items, next_cursor: null });
  }),
  http.post(`${mockRoot}/notebooks/:nb/cloud/start`, async ({ params }) => {
    if (sessionNotebook)
      return problem(401, "unauthorized", "A valid owner token is required");
    const slug = String(params.nb);
    const db = databases.find((x) => x.slug === slug);
    const cloudDb = cloudDatabases.find((x) => x.registered_slug === slug);
    if (!db || !cloudDb)
      return problem(404, "notebook_not_found", `Unknown notebook: ${slug}`);

    const override = startOverrides.get(slug) ?? startOverrides.get("*");
    if (override?.mode === "unavailable") {
      return problem(503, "cloud_query_failed", override.detail ?? "Cloud service is temporarily unavailable");
    }
    db.cloud_state = "STARTING";
    cloudDb.lifecycle_state = "STARTING";
    await delay(override?.delayMs ?? 150);

    if (override?.mode === "fail") {
      const target = override.targetState ?? "STOPPED";
      const detail =
        override.detail ?? "Cannot start a database in PROVISIONING";
      db.state = "unreachable";
      db.cloud_state = target;
      db.error = detail;
      cloudDb.lifecycle_state = target;
      return problem(409, "cloud_start_failed", detail);
    }

    if (override?.mode === "timeout") {
      const target = override.targetState ?? "STOPPED";
      const detail =
        override.detail ??
        "Timed out waiting for AVAILABLE; check cloud status before retrying";
      if ((override.pollsBeforeTransition ?? 0) > 0) {
        pollTransitions.set(slug, {
          remaining: override.pollsBeforeTransition!,
          targetState: target,
          detail,
        });
      } else {
        db.state = "unreachable";
        db.cloud_state = target;
        db.error = detail;
        cloudDb.lifecycle_state = target;
      }
      return problem(504, "cloud_start_timeout", detail);
    }

    if (override?.mode === "stay-starting") {
      pollTransitions.set(slug, {
        remaining: override.pollsBeforeTransition ?? 2,
        targetState: override.targetState ?? "AVAILABLE",
        detail: override.detail,
      });
      return problem(
        504,
        "cloud_start_timeout",
        override.detail ??
          "Timed out waiting for AVAILABLE; check cloud status before retrying",
      );
    }

    db.state = "ready";
    db.cloud_state = null;
    db.cloud_notice = null;
    db.error = null;
    db.counts = { sources: 8, chunks: 246 };
    cloudDb.lifecycle_state = "AVAILABLE";
    cloudDb.storage_used_bytes = 524288000;
    cloudDb.storage_error = null;
    cloudDb.notices = [];
    archiveNotebook(slug).state = "ready";
    return HttpResponse.json(cloudDb);
  }),
  http.get(`${mockRoot}/notebooks/:nb/stats`, ({ params }) => {
    const slug = String(params.nb);
    if (sessionNotebook && sessionNotebook !== slug)
      return problem(401, "unauthorized", "Access token required");
    const err = notebookReadinessProblem(slug, "sub");
    if (err) return err;
    return HttpResponse.json(storage);
  }),
  http.get(`${mockRoot}/notebooks/:nb`, ({ params }) => {
    const slug = String(params.nb);
    if (sessionNotebook && sessionNotebook !== slug)
      return problem(401, "unauthorized", "Access token required");
    const err = notebookReadinessProblem(slug, "get");
    if (err) return err;
    return HttpResponse.json(data(slug).notebook);
  }),
  http.patch(`${mockRoot}/notebooks/:nb`, async ({ params, request }) => {
    const slug = String(params.nb);
    if (sessionNotebook && sessionNotebook !== slug)
      return problem(401, "unauthorized", "Access token required");
    const err = notebookReadinessProblem(slug, "sub");
    if (err) return err;
    const patch = (await request.json()) as NotebookPatch;
    const d = data(slug);
    Object.assign(d.notebook, patch);
    const info = databases.find((x) => x.slug === slug);
    if (info) info.title = d.notebook.title;
    return HttpResponse.json(d.notebook);
  }),
  http.post(`${mockRoot}/notebooks/:nb/init`, async ({ params, request }) => {
    if (sessionNotebook)
      return problem(401, "unauthorized", "A valid owner token is required");
    await delay(300);
    const slug = String(params.nb);
    const input = (await request.json()) as { title: string };
    const db = databases.find((x) => x.slug === slug);
    if (!db && !knownArchiveSlugs.has(slug))
      return problem(404, "notebook_not_found", "Unknown notebook");
    if (db) {
      db.state = "ready";
      db.title = input.title;
    }
    const arch = archiveNotebook(slug);
    arch.state = "ready";
    arch.content = [];
    arch.restore = null;
    arch.run = null;
    const d = data(slug);
    d.notebook.title = input.title;
    d.sources = [];
    d.threads = [];
    return HttpResponse.json(d.notebook);
  }),
  http.post(`${mockRoot}/notebooks/:nb/migrate`, ({ params }) => {
    if (sessionNotebook)
      return problem(401, "unauthorized", "A valid owner token is required");
    const slug = String(params.nb);
    const db = databases.find((x) => x.slug === slug);
    if (!db && !knownArchiveSlugs.has(slug))
      return problem(404, "notebook_not_found", "Unknown notebook");
    if (db) db.state = "ready";
    const arch = archiveNotebook(slug);
    arch.state = "ready";
    arch.restore = null;
    arch.run = null;
    return HttpResponse.json({ applied: [1] });
  }),
];
