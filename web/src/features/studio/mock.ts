import { http, HttpResponse } from "msw";
import {
  citation,
  data as mockData,
  id,
  makeJob,
  makeSource,
  quote,
} from "../../mocks/data";
import { mockRoot, page, problem } from "../../mocks/helpers";
import { validateBody } from "../../mocks/validation";
import type {
  Artifact,
  Create,
  KindId,
  ScheduleBody,
  StudioSchedule,
  Template,
  Unit,
} from "./api";
export const scope = "feature";
const base = `${mockRoot}/notebooks/:nb/artifacts`;
const scheduleStore = new Map<string, StudioSchedule[]>();
const kinds: KindId[] = [
  "briefing",
  "study_guide",
  "faq",
  "timeline",
  "mind_map",
  "flashcards",
  "quiz",
  "comparison",
  "custom",
  "audio_overview",
  "extraction",
];
const labels = [
  "Street heat briefing",
  "Shade study guide",
  "Urban heat FAQ",
  "Fieldwork timeline",
  "A network of shade",
  "Street design flashcards",
  "Urban heat quiz",
  "Shade comparison",
  "Research questions",
  "A walk through the evidence",
  "Evidence table",
];
const zhLabels = [
  "街道熱環境簡報",
  "遮蔭學習指南",
  "都市熱環境常見問題",
  "田野調查時間軸",
  "遮蔭網絡",
  "街道設計記憶卡",
  "都市熱環境測驗",
  "遮蔭比較",
  "研究問題",
  "走讀研究證據",
  "證據表格",
];
const store = new Map<string, Artifact[]>();
const templates: Template[] = [];
const wav = (() => {
  const buf = new ArrayBuffer(44 + 24000 * 4 * 2);
  const v = new DataView(buf);
  const text = (offset: number, s: string) =>
    [...s].forEach((c, i) => v.setUint8(offset + i, c.charCodeAt(0)));
  text(0, "RIFF");
  v.setUint32(4, buf.byteLength - 8, true);
  text(8, "WAVEfmt ");
  v.setUint32(16, 16, true);
  v.setUint16(20, 1, true);
  v.setUint16(22, 1, true);
  v.setUint32(24, 24000, true);
  v.setUint32(28, 48000, true);
  v.setUint16(32, 2, true);
  v.setUint16(34, 16, true);
  text(36, "data");
  v.setUint32(40, buf.byteLength - 44, true);
  return buf;
})();
function make(body: Create, index = kinds.indexOf(body.kind)): Artifact {
  const zh = body.language === "zh-Hant";
  const text = zh
    ? quote
    : "Shade should connect walking routes with transit stops, where people spend time waiting.";
  let units: Unit[] = [
    { text, refs: [1], provenance: "derived" },
    {
      provenance: "derived",
      text: zh
        ? "需要更多季節與使用者的觀察，才能評估不同路段的需求。"
        : "More observations across seasons and user groups are needed to assess different routes.",
      refs: [1],
      unverified: true,
      unverified_reason: zh
        ? "數值未見於引文：95%"
        : "figures not in cited passages: 95%",
    },
  ];
  if (["faq", "flashcards", "quiz"].includes(body.kind))
    units = units.map((u) => ({
      ...u,
      question: zh
        ? "遮蔭應優先串連哪些地方？"
        : "Which places should a shade network connect?",
      choices: [
        zh ? "步行路線與大眾運輸節點" : "Walking routes and transit stops",
        zh ? "只有停車場" : "Only parking areas",
      ],
      correct: 0,
    }));
  if (body.kind === "mind_map")
    units = [
      {
        text: zh ? "連續的遮蔭網絡" : "A continuous shade network",
        provenance: "derived",
        refs: [1],
        children: units,
      },
    ];
  if (body.kind === "timeline")
    units = units.map((u, i) => ({ ...u, date: `${2025 + i}` }));
  if (body.kind === "comparison")
    units = units.map((u, i) => ({
      ...u,
      subject: i ? "Transit stops" : "Walking routes",
      dimension: zh ? "遮蔭需求" : "Shade needs",
    }));
  if (body.kind === "audio_overview")
    units = units.map((u, i) => ({ ...u, speaker: (i ? 2 : 1) as 1 | 2 }));
  const usesGuides = body.kind === "study_guide";
  return {
    id: id(),
    kind: body.kind,
    title: body.title || (zh ? zhLabels[index] : labels[index]),
    language: body.language ?? "en",
    parameters: body.parameters,
    state: "ready",
    provenance: "derived",
    progress: { fraction: 1 },
    last_error: null,
    citations: [citation],
    accounting: usesGuides
      ? {
          source_count: 12,
          mapped_groups: 3,
          source_basis: "guides",
          unverified_units: 1,
        }
      : { source_count: 1, source_basis: "originals", unverified_units: 1 },
    parts: [],
    content: {
      ...(body.kind === "extraction"
        ? {
            table: [
              {
                source_id: citation.source_id,
                source_title: citation.source_title ?? citation.source_id,
                incomplete_fields: body.parameters.fields?.filter(
                  (name) => name === "Missing",
                ),
                cells: (body.parameters.fields ?? ["Evidence", "Missing"]).map(
                  (field, i) => ({
                    field,
                    value: i === 0 ? text : null,
                    refs: i === 0 ? [1] : [],
                  }),
                ),
              },
            ],
          }
        : {}),
      view: body.kind,
      sections: [
        {
          id:
            body.kind === "study_guide"
              ? "concepts"
              : body.kind === "custom"
                ? "custom"
                : body.kind === "faq"
                  ? "questions"
                  : "summary",
          units,
          source_basis: usesGuides ? "guides" : "originals",
          original_passages: usesGuides ? 4 : 1,
          guide_units: usesGuides ? 18 : 0,
        },
      ],
      ...(body.kind === "audio_overview"
        ? {
            audio: {
              enabled: true,
              provider: "fake",
              duration: 4,
              bytes: wav.byteLength,
              chapters: [
                {
                  title: zh ? "街道的熱與遮蔭" : "Heat and shade on the street",
                  start: 0,
                },
                {
                  title: zh ? "還有哪些問題？" : "What remains uncertain?",
                  start: 2,
                },
              ],
              transcript: units.map((u, i) => ({
                provenance: "derived",
                text: u.text,
                refs: u.refs ?? [1],
                name: i ? "Jamie" : "Alex",
                start: i * 2,
                end: i * 2 + (u.unverified ? 0 : 2),
                ...(u.unverified ? { unverified: true } : {}),
                ...(u.unverified_reason
                  ? { unverified_reason: u.unverified_reason }
                  : {}),
              })),
            },
          }
        : {}),
    },
  };
}
function data(nb: string) {
  if (!store.has(nb)) {
    const language =
      (typeof sessionStorage !== "undefined" &&
        sessionStorage.getItem("glm.studio.lang") === "zh-Hant") ||
      (typeof localStorage !== "undefined" &&
        localStorage.getItem("glm.language") === "zh-Hant")
        ? "zh-Hant"
        : "en";
    const zh = language === "zh-Hant";
    const items = kinds.map((kind) =>
      make({
        kind,
        parameters: {
          hosts: [{ name: "Alex" }, { name: "Jamie" }],
          ...(kind === "extraction" ? { fields: ["Evidence", "Missing"] } : {}),
        },
        language,
      }),
    );
    store.set(nb, items);
    if (!scheduleStore.has(nb)) {
      scheduleStore.set(nb, [
        {
          id: id(),
          name: "daily-brief",
          artifact_id: items[0].id,
          enabled: true,
          paused_reason: null,
          consecutive_failures: 0,
          spec: { daily_at: "08:30", timezone: "Asia/Taipei" },
          weekday: null,
          timezone: "Asia/Taipei",
          changed_only: true,
          request: {
            kind: "briefing",
            title: zh ? zhLabels[0] : labels[0],
            language,
          },
          last_run_at: "2026-11-10T00:30:00Z",
          next_run_at: "2026-11-11T00:30:00Z",
          last_artifact: {
            id: items[0].id,
            state: "ready",
            last_error: null,
            accounting: { budget_tokens: 3600 },
          },
        },
        {
          id: id(),
          name: "weekly-guide",
          artifact_id: items[1].id,
          enabled: false,
          paused_reason: zh
            ? "連續 3 次失敗後自動暫停：模型回傳無效 JSON"
            : "Paused automatically after 3 consecutive failures: model returned invalid JSON",
          consecutive_failures: 3,
          spec: { daily_at: "09:00", timezone: "Asia/Taipei" },
          weekday: 0,
          timezone: "Asia/Taipei",
          changed_only: true,
          request: {
            kind: "study_guide",
            title: zh ? zhLabels[1] : labels[1],
            language,
          },
          last_run_at: "2026-11-09T01:00:00Z",
          next_run_at: null,
          last_artifact: {
            id: items[1].id,
            state: "failed",
            last_error: "model returned invalid JSON",
            accounting: { budget_tokens: 1800 },
          },
        },
      ]);
    }
  }
  return store.get(nb)!;
}
export const handlers = [
  http.get(`${base}/kinds`, () =>
    HttpResponse.json({
      items: kinds.map((kind) => ({
        id: kind,
        labels: { en: kind, "zh-Hant": kind },
        view: kind,
        parameters: {},
      })),
      next_cursor: null,
    }),
  ),
  http.get(`${base}/sources`, ({ params }) =>
    HttpResponse.json({
      items: mockData(String(params.nb))
        .sources.filter(
          (s) =>
            s.provenance === "original" &&
            s.status === "ready" &&
            s.current_version != null,
        )
        .map((s) => ({
          id: s.id,
          title: s.title,
          kind: s.kind,
          current_version: s.current_version,
          updated_at: s.updated_at,
        })),
      next_cursor: null,
    }),
  ),
  http.get(`${base}/templates`, () =>
    HttpResponse.json({ items: templates, next_cursor: null }),
  ),
  http.post(`${base}/templates`, async ({ request }) => {
    const raw = await request.json();
    const invalid = validateBody("Template", raw);
    if (invalid) return invalid;
    const body = raw as Template;
    const value = { ...body, id: id() };
    templates.push(value);
    return HttpResponse.json(value, { status: 201 });
  }),
  http.post(`${base}/estimate`, async ({ request }) => {
    const raw = await request.json();
    const invalid = validateBody("Create", raw);
    if (invalid) return invalid;
    const body = raw as Create;
    const overBudget =
      body.parameters?.length === "long" ||
      String(body.parameters?.focus || "")
        .toLowerCase()
        .includes("overbudget");
    const sectionCalls =
      body.kind === "briefing" || body.kind === "study_guide"
        ? 3
        : body.kind === "audio_overview"
          ? 6
          : 1;
    const speechMin =
      body.kind === "audio_overview" && body.parameters?.speech_profile
        ? body.parameters.length === "short"
          ? 5
          : body.parameters.length === "long"
            ? 20
            : 12
        : 0;
    return HttpResponse.json({
      source_count: overBudget ? 12 : 1,
      passage_count: overBudget ? 120 : 2,
      source_tokens: overBudget ? 240000 : 480,
      model: body.parameters?.model || "default",
      reducer_model: overBudget ? "fast" : null,
      source_basis: overBudget ? "guides" : "originals",
      map_calls: overBudget ? 3 : 0,
      section_calls: sectionCalls,
      estimated_calls: 4 * (overBudget ? sectionCalls + 6 : sectionCalls),
      estimated_input_tokens: overBudget ? 480000 : sectionCalls * 1200,
      estimated_output_tokens: overBudget ? 240000 : sectionCalls * 2400,
      estimated_total_tokens: overBudget ? 720000 : sectionCalls * 3600,
      total_budget: 600000,
      within_budget: !overBudget,
      estimated_speech_minutes: speechMin,
      estimated_speech_characters: speechMin * 600,
    });
  }),
  http.get(`${base}/schedules`, ({ params }) => {
    const nb = String(params.nb);
    data(nb);
    return HttpResponse.json({
      items: scheduleStore.get(nb) ?? [],
      next_cursor: null,
    });
  }),
  http.patch(`${base}/schedules/:name`, async ({ params, request }) => {
    const nb = String(params.nb);
    const list = scheduleStore.get(nb) ?? [];
    const raw = await request.json();
    const invalid = validateBody("SchedulePatch", raw);
    if (invalid) return invalid;
    const body = raw as { enabled: boolean };
    const found = list.find(
      (s) => s.id === params.name || s.name === params.name,
    );
    if (!found) return problem(404, "not_found", "Schedule not found");
    found.enabled = body.enabled;
    if (body.enabled) found.paused_reason = null;
    return HttpResponse.json(found);
  }),
  http.delete(`${base}/schedules/:name`, ({ params }) => {
    const nb = String(params.nb);
    scheduleStore.set(
      nb,
      (scheduleStore.get(nb) ?? []).filter(
        (s) => s.id !== params.name && s.name !== params.name,
      ),
    );
    return new HttpResponse(null, { status: 204 });
  }),
  http.get(`${base}/feed-token`, () =>
    HttpResponse.json({ url: "https://example.invalid/private-studio-feed" }),
  ),
  http.post(`${base}/feed-token`, () =>
    HttpResponse.json({ url: "https://example.invalid/private-studio-feed" }),
  ),
  http.get(base, ({ params, request }) =>
    page(data(String(params.nb)), request),
  ),
  http.post(base, async ({ params, request }) => {
    const raw = await request.json();
    const invalid = validateBody("Create", raw);
    if (invalid) return invalid;
    const value = make(raw as Create);
    data(String(params.nb)).push(value);
    return HttpResponse.json(value, { status: 202 });
  }),
  http.post(`${base}/:id/regenerate`, async ({ params, request }) => {
    const raw = await request.json();
    const invalid = validateBody("Regenerate", raw);
    if (invalid) return invalid;
    const value = make(raw as Create);
    data(String(params.nb)).push(value);
    return HttpResponse.json(value, { status: 202 });
  }),
  http.get(`${base}/:id/audio`, ({ request }) => {
    const range = request.headers.get("range");
    const match = range?.match(/bytes=(\d+)-(\d*)/);
    const start = match ? Number(match[1]) : 0;
    const end = match?.[2]
      ? Math.min(Number(match[2]) + 1, wav.byteLength)
      : wav.byteLength;
    return new HttpResponse(wav.slice(start, end), {
      status: match ? 206 : 200,
      headers: {
        "Content-Type": "audio/wav",
        "Accept-Ranges": "bytes",
        "Content-Length": String(end - start),
        ...(match
          ? { "Content-Range": `bytes ${start}-${end - 1}/${wav.byteLength}` }
          : {}),
      },
    });
  }),
  http.get(
    `${base}/:id/events`,
    () =>
      new HttpResponse("data: {}\n\n", {
        headers: { "Content-Type": "text/event-stream" },
      }),
  ),
  http.get(
    `${base}/:id/export`,
    () =>
      new HttpResponse("# Derived content\nStudy notes [1]", {
        headers: {
          "Content-Type": "text/markdown",
          "Content-Disposition": 'attachment; filename="studio.md"',
        },
      }),
  ),
  http.get(`${base}/:id`, ({ params }) => {
    const value = data(String(params.nb)).find((a) => a.id === params.id);
    return value
      ? HttpResponse.json(value)
      : problem(404, "not_found", "Artifact not found");
  }),
  http.delete(`${base}/:id`, ({ params, request }) => {
    const nb = String(params.nb);
    const url = new URL(request.url);
    if (url.searchParams.get("delete_schedule") === "true") {
      scheduleStore.set(
        nb,
        (scheduleStore.get(nb) ?? []).filter(
          (s) => s.artifact_id !== params.id && s.name !== params.id,
        ),
      );
    }
    store.set(
      nb,
      data(nb).filter((a) => a.id !== params.id),
    );
    return new HttpResponse(null, { status: 204 });
  }),
  http.post(`${base}/:id/schedule`, async ({ params, request }) => {
    const nb = String(params.nb);
    const raw = await request.json();
    const invalid = validateBody("ScheduleBody", raw);
    if (invalid) return invalid;
    const body = raw as ScheduleBody;
    const art = data(nb).find((a) => a.id === params.id);
    if (art) {
      art.schedules = Array.from(
        new Set([...(art.schedules ?? []), body.name]),
      );
    }
    const list = scheduleStore.get(nb) ?? [];
    const item: StudioSchedule = {
      id: id(),
      name: body.name,
      artifact_id: String(params.id),
      enabled: body.enabled ?? true,
      paused_reason: null,
      consecutive_failures: 0,
      spec: {
        ...body.spec,
        timezone: body.spec.timezone ?? "UTC",
      },
      weekday: body.weekday ?? null,
      timezone: body.spec.timezone ?? "UTC",
      changed_only: body.changed_only ?? true,
      request: {
        kind: art?.kind ?? "briefing",
        title: art?.title ?? body.name,
        language: art?.language ?? "en",
      },
      last_run_at: null,
      next_run_at: "2026-11-11T09:00:00Z",
      last_artifact: art
        ? {
            id: art.id,
            state: art.state,
            last_error: art.last_error,
            accounting: { budget_tokens: 3600 },
          }
        : null,
    };
    scheduleStore.set(nb, [...list.filter((s) => s.name !== body.name), item]);
    return HttpResponse.json({ kind: "studio.scheduled", ...item });
  }),
  http.post(`${base}/:id/:action`, ({ params }) => {
    const nb = String(params.nb);
    if (params.id === "_mock" && params.action === "empty") {
      store.set(nb, []);
      scheduleStore.set(nb, []);
      return HttpResponse.json({ ok: true });
    }
    const value = data(nb).find((a) => a.id === params.id);
    if (value && params.action === "running") {
      value.state = "running";
      value.progress = {
        fraction: 0.5,
        stage: "section:1",
      };
      value.last_error = null;
    }
    if (value && params.action === "fail") {
      value.state = "failed";
      value.last_error = "Speech endpoint returned HTTP 502";
    }
    if (value && params.action === "cancel") {
      value.state = "cancelled";
      value.last_error = "Cancelled by user";
    }
    if (value && params.action === "resume") {
      value.state = "ready";
      value.last_error = null;
      value.progress = { fraction: 1 };
    }
    if (value && params.action === "note") {
      const d = mockData(nb);
      const md = `# ${value.title}\n\n<!-- glm:derived -->\n\nDerived content · Check the original sources.\n`;
      const source = makeSource(value.title, "note", md, {
        provenance: "derived",
      });
      d.sources.push(source);
      d.texts[source.id] = { 1: md };
      const job = makeJob(source.id);
      d.jobs.unshift(job);
      value.note_source_id = source.id;
      return HttpResponse.json(
        { source_id: source.id, job_id: job.id, duplicate: false },
        { status: 202 },
      );
    }
    return HttpResponse.json(value ?? {});
  }),
];
