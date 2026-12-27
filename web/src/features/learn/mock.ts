import { http, HttpResponse } from "msw";
import { mockRoot, page, problem } from "../../mocks/helpers";
import { citation, data, makeSource, sourceId } from "../../mocks/data";
import type {
  Candidate,
  Gap,
  Guide,
  Overview,
  Policy,
  Quality,
  Run,
  Watch,
  WatchConfig,
} from "./api";
export const scope = "feature";
const base = `${mockRoot}/notebooks/:nb`;
const stamp = "2026-11-10T07:00:00Z";
const policy: Policy = {
  enabled: true,
  watches: true,
  gaps: true,
  guides: true,
  overview: true,
  quality: true,
  digest: true,
  notifications: true,
  daily_at: "07:00",
  timezone: "Asia/Taipei",
  language: "zh-Hant",
  model_profile: null,
  model_calls: 40,
  model_tokens: 100000,
  pages_fetched: 100,
  new_sources: 20,
  megabytes: 50,
  max_items: 50,
  overview_changes: 3,
  inbox_days: 30,
  retention_days: 30,
  quality_k: 5,
  quality_questions: 30,
  quality_drop: 0.2,
  gap_similarity: 0.88,
  guide_tokens: 24000,
};
const overview: Overview = {
  provenance: "derived",
  created_at: stamp,
  body: {
    summary:
      "This notebook follows how shade, street trees and public transport shape everyday comfort in Taipei.\n筆記本整理臺北的樹蔭、街道設計與日常步行體驗，特別關注連續遮蔭與轉乘節點。",
    topics: [
      { name: "Street shade · 街道遮蔭", source_ids: [sourceId] },
      { name: "Walking & transit · 步行與轉乘", source_ids: [sourceId] },
    ],
    questions: [
      "How can shade form a continuous walking network?",
      "哪些路段應優先改善遮蔭？",
    ],
    open_gaps: [
      { id: "gap1", question: "How much does shade help older pedestrians?" },
    ],
    recent_changes: [{ id: sourceId, title: "臺北街道熱環境 · 田野觀察" }],
    coverage_limit: 50,
  },
};
const guide: Guide = {
  provenance: "derived",
  version: 1,
  body: {
    summary: "這份田野觀察記錄臺北步行路線的樹蔭、等候時間與熱負荷。",
    key_points: [
      {
        text: "連續樹蔭能改善行人熱舒適度，應優先照顧轉乘與等候空間。",
        citation,
      },
    ],
    questions: ["哪些步行路段需要優先改善遮蔭？"],
    entities: ["臺北", "𠮷野路口"],
    topics: ["街道遮蔭"],
  },
};
let counter = 30;
const stores = new Map<
  string,
  {
    settings: Policy;
    watches: Watch[];
    inbox: Candidate[];
    gaps: Gap[];
    runs: Run[];
    quality: Quality[];
  }
>();
function store(nb: string) {
  if (!stores.has(nb))
    stores.set(nb, {
      settings: { ...policy },
      watches: [
        {
          id: "watch1",
          kind: "feed",
          enabled: 1,
          next_check_at: "2026-11-11T07:00:00Z",
          last_error: null,
          config: {
            kind: "feed",
            target: "https://example.org/urban-climate/feed",
            title: "Urban climate research",
            enabled: true,
            interval_hours: 24,
            auto_accept: false,
            relevance_threshold: 0.84,
            daily_cap: 5,
            url_prefix: null,
          },
        },
        {
          id: "watch2",
          kind: "query",
          enabled: 1,
          next_check_at: "2026-11-11T07:00:00Z",
          last_error: null,
          config: {
            kind: "query",
            target: "臺北 街道 樹蔭 步行",
            title: "臺北街道遮蔭",
            enabled: true,
            interval_hours: 24,
            auto_accept: true,
            relevance_threshold: 0.8,
            daily_cap: 3,
            url_prefix: null,
          },
        },
      ],
      inbox: [
        {
          id: "candidate1",
          url: "https://example.org/research/shade-continuity",
          title: "Shade continuity along everyday walking routes",
          snippet:
            "A field study compares continuous canopy cover with isolated patches of shade near transit stops.",
          reason: "watch_feed",
          relevance: 0.91,
          state: "new",
          origin: "watch",
          gap_id: null,
          watch_id: "watch1",
          source_id: null,
          last_error: null,
        },
        {
          id: "candidate2",
          url: "https://example.org/research/older-pedestrians",
          title: "高齡行人的夏季步行與休憩需求",
          snippet:
            "調查比較不同年齡行人在有遮蔭與無遮蔭路段的停留時間、休憩頻率與熱舒適度。",
          reason: "gap_search",
          relevance: 0.86,
          state: "new",
          origin: "gap",
          gap_id: "gap1",
          watch_id: null,
          source_id: null,
          last_error: null,
        },
        {
          id: "candidate3",
          url: "https://example.org/research/taipei-canopy",
          title: "Taipei canopy coverage: a district-level survey",
          snippet:
            "Updated canopy measurements for residential streets and public transport connections.",
          reason: "watch_query",
          relevance: 0.74,
          state: "new",
          origin: "watch",
          gap_id: null,
          watch_id: "watch2",
          source_id: null,
          last_error: null,
        },
      ],
      gaps: [
        {
          id: "gap1",
          question: "How much does shade help older pedestrians?",
          description:
            "The notebook has street-level measurements, but little evidence about age-related comfort and rest needs.",
          asked_count: 3,
          last_asked_at: stamp,
          state: "candidates",
          resolved_source_id: null,
        },
        {
          id: "gap2",
          question: "雨季是否也需要連續遮蔭？",
          description: "現有觀察集中在夏季晴天，缺少雨季與冬季資料。",
          asked_count: 2,
          last_asked_at: stamp,
          state: "open",
          resolved_source_id: null,
        },
        {
          id: "gap3",
          question: "Where should shade improvements begin?",
          description: null,
          asked_count: 1,
          last_asked_at: stamp,
          state: "resolved",
          resolved_source_id: sourceId,
        },
      ],
      runs: [
        {
          id: "run1",
          state: "completed",
          stage: 10,
          started_at: stamp,
          digest_source_id: "digest1",
          report: {
            checked: 8,
            candidates: 3,
            storage: {
              bytes: 3.2 * 1024 ** 3,
              headroom_bytes: 16.8 * 1024 ** 3,
              forecast_days: 420,
            },
          },
        },
      ],
      quality: [
        {
          id: "quality3",
          created_at: stamp,
          embedding_set_id: "multilingual-e5-small",
          sample_size: 30,
          k: 5,
          recall: 0.933,
          mrr: 0.861,
          alert: 0,
        },
        {
          id: "quality2",
          created_at: "2026-11-09T07:00:00Z",
          embedding_set_id: "multilingual-e5-small",
          sample_size: 30,
          k: 5,
          recall: 0.9,
          mrr: 0.832,
          alert: 0,
        },
        {
          id: "quality1",
          created_at: "2026-11-08T07:00:00Z",
          embedding_set_id: "multilingual-e5-small",
          sample_size: 30,
          k: 5,
          recall: 0.867,
          mrr: 0.811,
          alert: 0,
        },
      ],
    });
  return stores.get(nb)!;
}
export const handlers = [
  http.get(`${base}/learn/digests/:id`, ({ params }) =>
    HttpResponse.json({
      id: "digest1",
      title: "Daily digest · 每日摘要",
      provenance: "derived",
      status: "ready",
      text: `## Source updates · 來源更新\n\n- Added [臺北街道熱環境 · 田野觀察](/n/${encodeURIComponent(String(params.nb))}/passage?source=${sourceId}&version=1&start=${citation.char_start}&end=${citation.char_end}) · v1 — ${citation.quote}\n\n- 3 suggested sources await review.\n- 已找到高齡行人研究資料，等待審閱。\n\nRecall@5: 0.933 · MRR: 0.861\n\nStorage headroom: 16.8 GB.`,
    }),
  ),
  http.get(`${base}/learn/evidence/:id`, () =>
    HttpResponse.json({
      id: sourceId,
      title: "臺北街道熱環境 · 田野觀察",
      version: 1,
      char_start: citation.char_start,
      char_end: citation.char_end,
      text: citation.quote,
    }),
  ),
  http.get(`${base}/learn/status`, ({ params }) => {
    const s = store(String(params.nb));
    return HttpResponse.json({
      settings: s.settings,
      scheduled: s.settings.enabled,
      search_configured: false,
      backlog: {
        sources_total: 16,
        guides_done: 13,
        guides_pending: 3,
        estimated_calls: 4,
        estimated_tokens: 18000,
        estimated_days: 1,
      },
      usage: {
        model_calls: 12,
        model_tokens: 18420,
        pages_fetched: 8,
        new_sources: 2,
      },
      runs: { items: s.runs, next_cursor: null },
    });
  }),
  http.get(`${base}/learn/overview`, () => HttpResponse.json({ overview })),
  http.get(`${base}/sources/:id/guide`, () => HttpResponse.json({ guide })),
  http.get(`${base}/learn/settings`, ({ params }) =>
    HttpResponse.json(store(String(params.nb)).settings),
  ),
  http.put(`${base}/learn/settings`, async ({ params, request }) => {
    const s = store(String(params.nb));
    s.settings = (await request.json()) as Policy;
    return HttpResponse.json(s.settings);
  }),
  http.post(`${base}/learn/run`, ({ params }) => {
    store(String(params.nb)).runs[0].state = "running";
    return HttpResponse.json({ id: "job1", state: "queued" }, { status: 202 });
  }),
  http.get(`${base}/learn/runs`, ({ params, request }) =>
    page(store(String(params.nb)).runs, request),
  ),
  http.get(`${base}/quality`, ({ params, request }) =>
    page(store(String(params.nb)).quality, request),
  ),
  http.get(`${base}/gaps`, ({ params, request }) =>
    page(store(String(params.nb)).gaps, request),
  ),
  http.patch(`${base}/gaps/:id`, async ({ params, request }) => {
    const gap = store(String(params.nb)).gaps.find((x) => x.id === params.id);
    if (!gap) return problem(404, "not_found", "Gap unavailable");
    gap.state = ((await request.json()) as { state: string }).state;
    return HttpResponse.json(gap);
  }),
  http.get(`${base}/inbox`, ({ params, request }) =>
    page(
      store(String(params.nb)).inbox.filter(
        (x) =>
          x.state === (new URL(request.url).searchParams.get("state") ?? "new"),
      ),
      request,
    ),
  ),
  http.post(`${base}/inbox/:id/:action`, ({ params }) => {
    const nb = String(params.nb);
    const item = store(nb).inbox.find((x) => x.id === params.id);
    if (!item) return problem(404, "not_found", "Candidate unavailable");
    item.state = params.action === "accept" ? "accepted" : "rejected";
    if (params.action === "accept" && !item.source_id) {
      const created = makeSource(
        item.title || item.url,
        "url",
        item.snippet || "",
        { origin_uri: item.url },
      );
      data(nb).sources.unshift(created);
      data(nb).texts[created.id] = { 1: item.snippet || "" };
      item.source_id = created.id;
    }
    return HttpResponse.json(item);
  }),
  http.get(`${base}/watches`, ({ params, request }) =>
    page(store(String(params.nb)).watches, request),
  ),
  http.post(`${base}/watches`, async ({ params, request }) => {
    const config = (await request.json()) as WatchConfig;
    const watch = {
      id: `watch${++counter}`,
      kind: config.kind,
      config,
      enabled: Number(config.enabled),
      next_check_at: stamp,
      last_error: null,
    };
    store(String(params.nb)).watches.push(watch);
    return HttpResponse.json(watch, { status: 201 });
  }),
  http.put(`${base}/watches/:id`, async ({ params, request }) => {
    const w = store(String(params.nb)).watches.find((x) => x.id === params.id);
    if (!w) return problem(404, "not_found", "Watch unavailable");
    w.config = (await request.json()) as WatchConfig;
    return HttpResponse.json(w);
  }),
  http.delete(`${base}/watches/:id`, ({ params }) => {
    const s = store(String(params.nb));
    s.watches = s.watches.filter((x) => x.id !== params.id);
    return new HttpResponse(null, { status: 204 });
  }),
  http.post(`${base}/watches/:id/run`, () =>
    HttpResponse.json({ id: "job2" }, { status: 202 }),
  ),
];
