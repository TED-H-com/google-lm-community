import { http, HttpResponse } from "msw";
import { mockRoot } from "../../mocks/helpers";
import type { DoctorCheck, DoctorReport } from "./api";

export const scope = "feature";

function baseChecks(): DoctorCheck[] {
  return [
    {
      id: "config.directory",
      status: "ok",
      notebook: null,
      message: {
        en: "directory: present and private",
        "zh-Hant": "directory：存在且僅擁有者可存取",
      },
      action: null,
      metrics: {},
    },
    {
      id: "config.databases",
      status: "ok",
      notebook: null,
      message: {
        en: "databases: present and private",
        "zh-Hant": "databases：存在且僅擁有者可存取",
      },
      action: null,
      metrics: {},
    },
    {
      id: "service.api",
      status: "ok",
      notebook: null,
      message: {
        en: "API answers with this version",
        "zh-Hant": "API 可回應，且版本相符",
      },
      action: null,
      metrics: {},
    },
    {
      id: "service.web",
      status: "ok",
      notebook: null,
      message: {
        en: "Web build matches this installation",
        "zh-Hant": "網頁建置版本與本機相符",
      },
      action: null,
      metrics: {},
    },
    {
      id: "service.backup",
      status: "ok",
      notebook: null,
      message: {
        en: "Newest completed backup (.glma): 4.2 hours old (with credentials)",
        "zh-Hant": "最新完整備份（.glma）距今 4.2 小時（包含憑證）",
      },
      action: null,
      metrics: {
        backup_dir: "/var/backups/google-lm",
        latest_file: "urban-20261110T094800Z.glma",
        age_hours: 4.2,
        with_credentials: true,
      },
    },
    {
      id: "database.connection",
      status: "ok",
      notebook: "urban",
      message: {
        en: "Oracle 23.26.4.0.0; round trip 12.8 ms",
        "zh-Hant": "Oracle 23.26.4.0.0；往返 12.8 毫秒",
      },
      action: null,
      metrics: { round_trip_ms: 12.8, database_version: "23.26.4.0.0" },
    },
    {
      id: "database.schema",
      status: "ok",
      notebook: "urban",
      message: {
        en: "Schema 93; updates pending: 0; unknown versions: 0; changed files: 0",
        "zh-Hant": "結構版本 93；待更新數：0；未知版本數：0；變更檔案數：0",
      },
      action: null,
      metrics: {
        current: 93,
        expected: 93,
        pending: [],
        unknown: [],
        changed: [],
      },
    },
    {
      id: "database.storage",
      status: "ok",
      notebook: "urban",
      message: {
        en: "Storage: 16.0% of 20 GiB",
        "zh-Hant": "儲存空間：已用 16.0%，配額 20 GiB",
      },
      action: null,
      metrics: {
        used_bytes: 3435973836,
        quota_bytes: 21474836480,
      },
    },
    {
      id: "database.sessions",
      status: "ok",
      notebook: "urban",
      message: {
        en: "Database sessions: 4 / 30",
        "zh-Hant": "資料庫連線數：4／30",
      },
      action: null,
      metrics: {
        used: 4,
        limit: 30,
      },
    },
    {
      id: "work.worker",
      status: "ok",
      notebook: "urban",
      message: {
        en: "Worker seen within 3 minutes",
        "zh-Hant": "3 分鐘內有背景工作程序回報",
      },
      action: null,
      metrics: {
        last_seen: "2026-11-10T14:00:00Z",
        age_seconds: 14,
      },
    },
    {
      id: "work.failed",
      status: "ok",
      notebook: "urban",
      message: {
        en: "Jobs failed in the last 24 hours: 0",
        "zh-Hant": "最近 24 小時失敗的工作數：0",
      },
      action: null,
      metrics: {
        count: {},
      },
    },
  ];
}

export function doctorFixture(mode: string): DoctorReport {
  const checks = baseChecks();
  if (mode === "failing_db") {
    for (const check of checks) {
      if (check.notebook === "urban" && check.id === "database.connection") {
        check.status = "failure";
        check.message = {
          en: "Check failed or exceeded its time limit",
          "zh-Hant": "檢查失敗或超過時間限制",
        };
        check.action = {
          en: "Check service logs and database connectivity, then run glm doctor again.",
          "zh-Hant": "請檢查本機服務紀錄與資料庫連線，再執行 glm doctor。",
        };
      }
      if (check.notebook === "urban" && check.id === "database.storage") {
        check.status = "warning";
        check.message = {
          en: "Storage usage is unavailable while the database cannot be reached",
          "zh-Hant": "資料庫無法連線，無法取得儲存空間用量",
        };
        check.metrics = {
          used_bytes: null,
          quota_bytes: 21474836480,
        };
      }
      if (check.notebook === "urban" && check.id === "database.sessions") {
        check.status = "warning";
        check.message = {
          en: "Database-wide session count is unavailable",
          "zh-Hant": "無法取得全資料庫的連線數",
        };
        check.metrics = {
          used: null,
          limit: 30,
        };
      }
      if (check.notebook === "urban" && check.id === "database.schema") {
        check.status = "failure";
        check.message = {
          en: "Schema 70; updates pending: 1; unknown versions: 0; changed files: 0",
          "zh-Hant": "結構版本 70；待更新數：1；未知版本數：0；變更檔案數：0",
        };
        check.action = {
          en: "Stop the service, run glm db migrate urban, then start it.",
          "zh-Hant": "請停止服務，執行 glm db migrate urban 後再啟動。",
        };
        check.metrics = {
          current: 70,
          expected: 93,
          pending: [93],
          unknown: [],
          changed: [],
        };
      }
      if (check.notebook === "urban" && check.id === "work.failed") {
        check.status = "warning";
        check.message = {
          en: "Jobs failed in the last 24 hours: 2",
          "zh-Hant": "最近 24 小時失敗的工作數：2",
        };
        check.action = {
          en: "Inspect failed jobs in Activity; fix the cause before retrying.",
          "zh-Hant": "請在筆記本的工作紀錄查看失敗工作，排除原因後再重試。",
        };
        check.metrics = {
          count: { "source.ingest": 2 },
        };
      }
    }
  } else if (mode === "no_worker") {
    for (const check of checks) {
      if (check.notebook === "urban" && check.id === "work.worker") {
        check.status = "failure";
        check.message = {
          en: "No worker heartbeat within 3 minutes",
          "zh-Hant": "超過 3 分鐘未收到背景工作程序回報",
        };
        check.action = {
          en: "Run glm up or glm service restart; inspect glm service logs.",
          "zh-Hant":
            "請執行 glm up 或 glm service restart，並查看 glm service logs。",
        };
        check.metrics = { last_seen: null, age_seconds: null };
      }
    }
  }
  return {
    version: {
      version: "1.2.0",
      commit: "ef37b90bd43be4c54bf1f0637209da919a5dafbd",
      built_at: "2026-11-10T14:00:00Z",
      web_built_at: "2026-11-10T14:00:00Z",
      web_commit: "ef37b90bd43be4c54bf1f0637209da919a5dafbd",
    },
    checked_at: "2026-11-10T14:05:00Z",
    duration_ms: 42,
    checks,
    ok: checks.every((c) => c.status !== "failure"),
  };
}

export const handlers = [
  http.get(`${mockRoot}/system/doctor`, () => {
    const mode =
      typeof localStorage !== "undefined"
        ? (localStorage.getItem("glm.mock.doctor") ?? "healthy")
        : "healthy";
    return HttpResponse.json(doctorFixture(mode));
  }),
];
