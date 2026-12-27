import { json, nbPath, request } from "../../api/client";
import type { components } from "../../api/generated";
import type { Page } from "../../api/types";
type Schemas = components["schemas"];
export type { Page };
export type WatchConfig = Schemas["WatchInput"];
export type Policy = Schemas["Policy"];
export type GapPatch = Schemas["GapPatch"];
export type RunInput = Schemas["RunInput"];
export interface Watch {
  id: string;
  kind: WatchConfig["kind"];
  config: WatchConfig;
  enabled: number;
  next_check_at: string;
  last_error: string | null;
}
export interface Candidate {
  id: string;
  url: string;
  title: string | null;
  snippet: string | null;
  reason: string;
  relevance: number;
  state: string;
  origin: string;
  gap_id: string | null;
  watch_id: string | null;
  source_id: string | null;
  last_error: string | null;
}
export interface Gap {
  id: string;
  question: string;
  description: string | null;
  asked_count: number;
  last_asked_at: string;
  state: string;
  resolved_source_id: string | null;
  last_error?: string | null;
  search_attempts?: number;
}
export interface Quality {
  id: string;
  created_at: string;
  embedding_set_id: string;
  sample_size: number;
  k: number;
  recall: number;
  mrr: number;
  alert: number;
}
export interface BacklogSummary {
  sources_total: number;
  guides_done: number;
  guides_pending: number;
  estimated_calls: number;
  estimated_tokens?: number;
  estimated_days: number | null;
  minimum_daily_tokens?: number;
}
export interface Run {
  id: string;
  state: string;
  stage: number;
  started_at: string;
  digest_source_id: string | null;
  report: {
    checked?: number;
    candidates?: number;
    gap_candidates?: number;
    budget?: string;
    skipped?: string[];
    errors?: string[];
    fatal_error?: string;
    quality?: Quality;
    storage?: {
      bytes: number;
      headroom_bytes: number;
      forecast_days: number | null;
    };
  };
}
export interface Overview {
  provenance: "derived";
  created_at: string;
  body: {
    summary: string;
    topics: { name: string; source_ids: string[] }[];
    questions: string[];
    open_gaps: { id: string; question: string }[];
    recent_changes: { id: string; title: string }[];
    coverage_limit: number;
  };
}
export interface Guide {
  provenance: "derived";
  version: number;
  body: {
    summary: string;
    questions: string[];
    entities: string[];
    topics: string[];
    key_points: {
      text: string;
      citation: {
        source_id: string;
        version: number;
        chunk_id: string;
        char_start: number;
        char_end: number;
        quote: string;
      };
    }[];
  };
}
const base = (nb: string) => nbPath(nb);
export const learnAPI = {
  list<T>(nb: string, path: string, cursor: string | null = null) {
    return request<Page<T>>(
      `${base(nb)}/${path}${path.includes("?") ? "&" : "?"}limit=50${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
    );
  },
  digest: (nb: string, id: string) =>
    request<{
      id: string;
      title: string;
      text: string | null;
      status: string;
      provenance: "derived";
    }>(`${base(nb)}/learn/digests/${id}`),
  status: (nb: string) =>
    request<{
      settings: Policy;
      scheduled?: boolean;
      schedule?: {
        paused: boolean;
        failures: number;
        last_error: string | null;
      };
      search_configured?: boolean;
      backlog?: BacklogSummary;
      usage: Record<string, number>;
      runs: Page<Run>;
    }>(`${base(nb)}/learn/status`),
  overview: (nb: string) =>
    request<{ overview: Overview | null }>(`${base(nb)}/learn/overview`),
  guide: (nb: string, id: string) =>
    request<{ guide: Guide | null; error?: string }>(
      `${base(nb)}/sources/${id}/guide`,
    ),
  run: (nb: string, dry = false) =>
    request(`${base(nb)}/learn/run`, json({ dry_run: dry })),
  watch: (nb: string, config: WatchConfig, id?: string) =>
    request(
      `${base(nb)}/watches${id ? `/${id}` : ""}`,
      json(config, id ? "PUT" : "POST"),
    ),
  removeWatch: (nb: string, id: string) =>
    request(`${base(nb)}/watches/${id}`, { method: "DELETE" }),
  runWatch: (nb: string, id: string) =>
    request(`${base(nb)}/watches/${id}/run`, json({})),
  decide: (nb: string, id: string, action: "accept" | "reject") =>
    request(`${base(nb)}/inbox/${id}/${action}`, json({})),
  gap: (nb: string, id: string, state: "open" | "dismissed") =>
    request(`${base(nb)}/gaps/${id}`, json({ state }, "PATCH")),
  configure: (nb: string, policy: Policy) =>
    request<Policy>(`${base(nb)}/learn/settings`, json(policy, "PUT")),
};
