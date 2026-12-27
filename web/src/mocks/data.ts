import type {
  Source,
  Message,
  Thread,
  Citation,
  Notebook,
  DatabaseInfo,
  ProfileInfo,
  CloudDatabase,
  Job,
  AccessToken,
  StorageStats,
} from "../api/types";
import type { Thread as ResearchThread } from "../features/research/api";
let counter = 100;
export const id = () =>
  `01M800000000000000${String(++counter).padStart(8, "0")}`;
export const now = () => new Date().toISOString();
export const sourceId = "01M80000000000000000000001";
export const threadId = "01M80000000000000000000010";
export const quote =
  "樹蔭可降低行人感受到的熱負荷，應優先串連步行路線與大眾運輸節點。";
export const documentText = `臺北的夏日街道\nUrban heat & everyday mobility\n\n現地觀察：🌿 𠮷野路口的午後步行環境\n\n${quote}\n\n研究方法\n沿著三條通勤路線記錄樹冠覆蓋、遮蔭連續性與等候時間。觀察指出，即使平均氣溫相近，不同路段的體感仍可能差異很大。\n\nDesign implications\nShade should form a continuous network. Transit stops and pedestrian crossings deserve particular attention because people spend time waiting there.\n\n後續研究\n需要更多雨季與冬季的觀測，以及不同年齡使用者的訪談。\n`;
const start = Array.from(
  documentText.slice(0, documentText.indexOf(quote)),
).length;
export const citation: Citation = {
  marker: 1,
  chunk_id: "01M80000000000000000000021",
  source_id: sourceId,
  source_title: "臺北街道熱環境 · 田野觀察",
  source_kind: "file",
  provenance: "original",
  approved: false,
  version: 1,
  char_start: start,
  char_end: start + Array.from(quote).length,
  page_from: 3,
  page_to: 3,
  heading_path: "現地觀察 / 步行環境",
  quote,
  available: true,
};
export function makeSource(
  title: string | null,
  kind = "text",
  text = "",
  overrides: Partial<Source> = {},
): Source {
  return {
    id: id(),
    title,
    kind,
    provenance: "original",
    approved: false,
    approval: null,
    origin_uri: null,
    media_type: "text/markdown",
    status: "ready",
    status_detail: null,
    current_version: 1,
    enabled: true,
    refresh_policy: null,
    last_checked_at: null,
    last_changed_at: null,
    metadata: {},
    created_by: "user:owner",
    created_at: now(),
    updated_at: now(),
    stats: {
      char_count: Array.from(text).length,
      token_estimate: Math.ceil(text.length / 3),
      chunk_count: 1,
      raw_bytes: new TextEncoder().encode(text).length,
    },
    job: null,
    ...overrides,
  };
}
export function citationMarkers(
  content: string,
  citations: { marker: number }[],
): { marker: number; start: number; end: number }[] {
  const valid = new Set(citations.map((item) => item.marker));
  const spans: { marker: number; start: number; end: number }[] = [];
  for (const match of content.matchAll(/\[(\d{1,9})\]/g)) {
    const raw = match[1];
    if (!valid.has(Number(raw))) continue;
    const start = Array.from(content.slice(0, match.index ?? 0)).length;
    spans.push({ marker: Number(raw), start, end: start + raw.length + 2 });
  }
  return spans;
}
export function makeMessage(
  content: string,
  role: "user" | "assistant" = "assistant",
  thread_id = threadId,
): Message {
  const citations = role === "assistant" ? [citation] : [];
  return {
    id: id(),
    thread_id,
    role,
    content,
    format: "markdown",
    status: "completed",
    citations,
    markers: citationMarkers(content, citations),
    evidence: role === "assistant" ? "grounded" : null,
    gap: null,
    suggestions:
      role === "assistant"
        ? ["哪些路段應優先改善？", "How should we measure shade continuity?"]
        : [],
    model:
      role === "assistant"
        ? { profile: "chat", provider: "demo", model: "research" }
        : null,
    usage: null,
    warnings: [],
    error: null,
    created_at: now(),
  };
}
export function makeJob(source_id: string): Job {
  return {
    id: id(),
    kind: "source.ingest",
    payload: { source_id },
    state: "running",
    priority: 0,
    run_after: now(),
    attempts: 1,
    max_attempts: 3,
    locked_by: null,
    lease_until: null,
    progress: { stage: "extract", fraction: 0.35 },
    result: null,
    last_error: null,
    dedupe_key: null,
    created_by: "user:owner",
    created_at: now(),
    started_at: now(),
    finished_at: null,
    waiting_for_worker: false,
  };
}
export const storage: StorageStats = {
  bytes_by_category: {
    raw_files: 641728512,
    text: 18874368,
    vectors: 33554432,
    indexes: 25165824,
    models: 127795200,
    other: 16777216,
  },
  total_bytes: 863895552,
  quota_bytes: 21474836480,
  sources_by_status: { ready: 4, processing: 1, failed: 1 },
  chunks: 246,
  vectors: 246,
  models: ["GLM_MULTILINGUAL_E5_SMALL"],
};
export interface MockNotebook {
  notebook: Notebook;
  sources: Source[];
  texts: Record<string, Record<number, string>>;
  threads: Thread[];
  research: { thread: ResearchThread; messages: Message[] }[];
  messages: Record<string, Message[]>;
  jobs: Job[];
  tokens: AccessToken[];
}
export const OWNER_SCOPES = ["read", "write", "jobs", "tokens", "joplin"];
export const notebooks = new Map<string, MockNotebook>();
export let databases: DatabaseInfo[] = [];
export let cloudProfiles: ProfileInfo[] = [];
export let cloudDatabases: CloudDatabase[] = [];
export let signedIn = false;
export let sessionNotebook: string | null = null;
export let sessionScopes: string[] = OWNER_SCOPES;
export function setSignedIn(
  value: boolean,
  notebook: string | null = null,
  scopes: string[] = OWNER_SCOPES,
) {
  signedIn = value;
  sessionNotebook = value ? notebook : null;
  sessionScopes = value ? scopes : [];
}
export function data(nb = "urban"): MockNotebook {
  if (!notebooks.has(nb)) notebooks.set(nb, seed(nb));
  return notebooks.get(nb)!;
}
function seed(nb: string): MockNotebook {
  const sources = [
    makeSource("臺北街道熱環境 · 田野觀察", "file", documentText, {
      id: sourceId,
      media_type: "application/pdf",
    }),
    makeSource(
      "Cooling cities: a review of urban shade",
      "url",
      "Continuous shade helps people move comfortably through the city.",
      { origin_uri: "https://example.org/research/urban-shade" },
    ),
    makeSource(
      "訪談摘錄 · 通勤與候車",
      "text",
      "希望候車時可以有遮蔭，也希望行人路線更連續。",
    ),
    makeSource("Street canopy survey · 2025.csv", "file", "", {
      status: "processing",
      media_type: "text/csv",
    }),
    makeSource("Regional climate archive", "url", "", {
      origin_uri: "https://example.org/archive",
      status: "failed",
      status_detail: "HTTP 503 · Service unavailable",
    }),
    makeSource(
      "研究方向與待確認事項",
      "note",
      "## 下一步\n\n- 比較步行路線的連續遮蔭\n- 補上不同季節的觀察\n\nKeep the distinction between air temperature and thermal comfort.",
    ),
    makeSource(
      "Shade network · working synthesis",
      "note",
      "A connected shade network may be more useful than isolated patches.",
      { provenance: "derived" },
    ),
    makeSource("外部訪談筆記", "note", "這份筆記由 Joplin 管理。", {
      metadata: { managed_by: "joplin" },
    }),
  ];
  const texts: MockNotebook["texts"] = {};
  for (const source of sources)
    texts[source.id] = {
      1:
        source.id === sourceId
          ? documentText
          : source.kind === "note"
            ? source.provenance === "derived"
              ? "A connected shade network may be more useful than isolated patches."
              : "## 下一步\n\n- 比較步行路線的連續遮蔭\n- 補上不同季節的觀察\n\nKeep the distinction between air temperature and thermal comfort."
            : "Continuous shade helps people move comfortably through the city.",
    };
  const answer = makeMessage(
    "優先把遮蔭做成**連續的步行網絡**，連接住家、路口與大眾運輸站點，而不是只增加個別綠地。田野觀察特別指出，候車與等候過街的地方值得優先改善。[1]\n\n### Three useful lenses\n\n| Focus | What to examine |\n| --- | --- |\n| Continuity | Gaps along everyday routes |\n| Waiting | Exposure at crossings and stops |\n| Access | Routes used by older residents |\n\n下一步可以把樹冠資料與步行路線疊合，再用現地觀察確認最需要補足的路段。",
  );
  const job = makeJob(sources[3].id);
  sources[3].job = {
    id: job.id,
    state: "running",
    progress: { stage: "extract", fraction: 0.35 },
  };
  return {
    notebook: {
      id: id(),
      title: nb === "urban" ? "城市降溫 · Urban cooling" : nb,
      description:
        "Street shade, thermal comfort, and the routes we use every day.",
      icon: null,
      settings: { chat_model: "chat", fast_model: "fast" },
      created_at: now(),
      updated_at: now(),
    },
    sources,
    texts,
    research: [],
    threads: [
      {
        id: threadId,
        title: "從熱環境到步行體驗",
        created_at: now(),
        updated_at: now(),
        message_count: 2,
        last_message_preview: answer.content,
      },
    ],
    messages: {
      [threadId]: [
        makeMessage("街道降溫研究有哪些可以先採取的方向？", "user"),
        answer,
      ],
    },
    jobs: [
      job,
      {
        ...makeJob(sourceId),
        state: "succeeded",
        progress: { stage: "complete", fraction: 1 },
      },
    ],
    tokens: [
      {
        id: "01M80000000000000000000031",
        name: "Research reader",
        scopes: ["read"],
        created_at: now(),
        last_used_at: null,
        expires_at: null,
        revoked_at: null,
      },
    ],
  };
}
export function reset() {
  counter = 100;
  notebooks.clear();
  signedIn = false;
  sessionNotebook = null;
  sessionScopes = OWNER_SCOPES;
  databases = [
    {
      slug: "urban",
      state: "ready",
      cloud_state: null,
      cloud_notice: null,
      cloud_stop_reason: null,
      cloud_stops_at: null,
      cloud_deletes_at: null,
      title: "城市降溫 · Urban cooling",
      icon: null,
      schema_version: 1,
      error: null,
      counts: { sources: 8, chunks: 246 },
    },
    {
      slug: "reading",
      state: "uninitialized",
      cloud_state: null,
      cloud_notice: null,
      cloud_stop_reason: null,
      cloud_stops_at: null,
      cloud_deletes_at: null,
      title: null,
      icon: null,
      schema_version: 0,
      error: null,
      counts: {},
    },
    {
      slug: "archive",
      state: "unreachable",
      cloud_state: "STOPPED",
      cloud_notice: "Stopped with glm cloud stop; run glm cloud start archive",
      cloud_stop_reason: "manual",
      cloud_stops_at: null,
      cloud_deletes_at: "2027-02-08T00:00:00Z",
      title: "Research archive",
      icon: null,
      schema_version: 0,
      error: "Stopped with glm cloud stop; run glm cloud start archive",
      counts: {},
    },
  ];
  cloudProfiles = [
    {
      profile: "research",
      tenancy_id: "ocid1.tenancy.oc1..research",
      tenancy_name: "Urban Research Lab",
      home_region: "us-sanjose-1",
      eligible_26ai: true,
      eligibility_source:
        "service: list_autonomous_db_versions / is_free_tier_enabled",
      free_used: 1,
      free_available: 1,
      free_limit: 2,
      error: null,
      error_code: null,
    },
    {
      profile: "archive-west",
      tenancy_id: "ocid1.tenancy.oc1..archive",
      tenancy_name: "Climate Archive Foundation",
      home_region: "us-ashburn-1",
      eligible_26ai: true,
      eligibility_source:
        "service: list_autonomous_db_versions / is_free_tier_enabled",
      free_used: 2,
      free_available: 0,
      free_limit: 2,
      error: null,
      error_code: null,
    },
    {
      profile: "field-east",
      tenancy_id: "",
      tenancy_name: "",
      home_region: "ap-tokyo-1",
      eligible_26ai: false,
      eligibility_source: "",
      free_used: null,
      free_available: null,
      free_limit: 2,
      error: "OCI API key rejected (401 NotAuthenticated)",
      error_code: "cloud_query_failed",
    },
  ];
  cloudDatabases = [
    {
      id: "ocid1.autonomousdatabase.oc1.sjc.urban",
      compartment_id: "ocid1.tenancy.oc1..research",
      display_name: "google-lm-urban",
      db_name: "GLMURBAN3FA2B1C9",
      db_version: "26ai",
      lifecycle_state: "AVAILABLE",
      is_free_tier: true,
      tags: { "google-lm-slug": "urban" },
      etag: "etag-urban",
      stops_at: "2026-11-17T08:00:00Z",
      deletes_at: null,
      maintenance_begin: "2026-11-14T22:00:00Z",
      maintenance_end: "2026-11-15T00:00:00Z",
      profile: "research",
      region: "us-sanjose-1",
      registered_slug: "urban",
      storage_used_bytes: 863895552,
      storage_error: null,
      storage_error_code: null,
      stop_reason: null,
      notices: ["Stops in 7 days unless there is database activity"],
    },
    {
      id: "ocid1.autonomousdatabase.oc1.iad.archive",
      compartment_id: "ocid1.tenancy.oc1..archive",
      display_name: "google-lm-archive",
      db_name: "GLMARCHIVE8C1D4E20",
      db_version: "26ai",
      lifecycle_state: "STOPPED",
      is_free_tier: true,
      tags: { "google-lm-slug": "archive" },
      etag: "etag-archive",
      stops_at: null,
      deletes_at: "2027-02-08T00:00:00Z",
      maintenance_begin: "2026-11-16T04:00:00Z",
      maintenance_end: "2026-11-16T06:00:00Z",
      profile: "archive-west",
      region: "us-ashburn-1",
      registered_slug: "archive",
      storage_used_bytes: null,
      storage_error:
        "Database is not available; SQL storage statistics unavailable",
      storage_error_code: "not_available",
      stop_reason: "manual",
      notices: ["Stopped with glm cloud stop; run glm cloud start archive"],
    },
    {
      id: "ocid1.autonomousdatabase.oc1.iad.canopy",
      compartment_id: "ocid1.tenancy.oc1..archive",
      display_name: "google-lm-canopy",
      db_name: "GLMCANOPY7B2A9F11",
      db_version: "26ai",
      lifecycle_state: "STARTING",
      is_free_tier: true,
      tags: { "google-lm-slug": "canopy" },
      etag: "etag-canopy",
      stops_at: null,
      deletes_at: null,
      maintenance_begin: "2026-11-16T04:00:00Z",
      maintenance_end: "2026-11-16T06:00:00Z",
      profile: "archive-west",
      region: "us-ashburn-1",
      registered_slug: null,
      storage_used_bytes: null,
      storage_error:
        "Not registered; cloud API does not report free-tier storage use",
      storage_error_code: "unregistered",
      stop_reason: null,
      notices: [],
    },
  ];
  data();
}
reset();

export function sourceRef(source: Source) {
  return {
    id: source.id,
    title: source.title ?? null,
    kind: source.kind,
    provenance: source.provenance,
    approved: source.approved,
    origin_uri: source.origin_uri ?? null,
    media_type: source.media_type ?? null,
  };
}
