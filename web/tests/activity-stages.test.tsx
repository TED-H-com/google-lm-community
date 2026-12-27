import fs from "node:fs";
import path from "node:path";
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { APIError } from "../src/api/client";
import { Activity } from "../src/features/activity/Activity";
import { jobAPI } from "../src/features/activity/api";
const copy = {
  en: {
    stage: "Stage",
    ocr: "Recognizing text",
    collect: "Collecting unanswered questions",
    watches: "Checking watches",
    settle: "Waiting for ingestion",
    unknown: "In progress",
    other: "Other background work",
    loading: "Loading…",
    empty: "All quiet here",
    http: "The request could not be completed.",
    retry: "Try again",
  },
  "zh-Hant": {
    stage: "階段",
    ocr: "辨識文字",
    collect: "收集未回答的問題",
    watches: "檢查追蹤項目",
    settle: "等待匯入完成",
    unknown: "進行中",
    other: "其他背景工作",
    loading: "載入中…",
    empty: "目前沒有工作",
    http: "無法完成此請求。",
    retry: "重試",
  },
} as const;
function job(id: string, kind: string, stage: string) {
  return {
    id,
    kind,
    state: "running",
    progress: { stage, fraction: 0.4 },
    last_error: null,
    waiting_for_worker: false,
    created_at: "2026-11-01T00:00:00Z",
  };
}
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
});
function mount(language: keyof typeof copy) {
  localStorage.setItem("glm.language", language);
  vi.spyOn(jobAPI, "list").mockResolvedValue([
    job("job-ocr", "source.ingest", "ocr"),
    job("job-collect", "learn.step", "collect"),
    job("job-watches", "learn.step", "watches"),
    job("job-settle", "learn.step", "settle"),
    job("job-unknown-stage", "source.ingest", "not_a_stage"),
    job("job-unknown-kind", "not.a.kind", "ready"),
  ] as never);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <Activity nb="urban" />
      </I18nProvider>
    </QueryClientProvider>,
  );
}
function extractStages(text: string, stages: Set<string>) {
  for (const match of text.matchAll(/["']stage["']\s*:\s*["']([^"']+)["']/g))
    stages.add(match[1]);
  const block = text.match(/STAGES\s*=\s*\(([^)]*)\)/);
  if (block) {
    for (const match of block[1].matchAll(/["']([^"']+)["']/g))
      stages.add(match[1]);
  }
  for (const match of text.matchAll(/generate\(\s*f?["']([a-z_]+)/g))
    stages.add(match[1]);
}
function emittedStages(extraSources: string[] = []) {
  const root = path.resolve(__dirname, "../../server/src/glm");
  const stages = new Set<string>();
  const walk = (dir: string) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        if (entry.name === "__pycache__") continue;
        walk(full);
      } else if (entry.name.endsWith(".py")) {
        if (full.endsWith(`${path.sep}answer${path.sep}service.py`)) continue;
        extractStages(fs.readFileSync(full, "utf-8"), stages);
      }
    }
  };
  walk(root);
  for (const source of extraSources) extractStages(source, stages);
  return [...stages].sort();
}
describe("activity stage labels", () => {
  it.each(["en", "zh-Hant"] as const)(
    "shows catalogue text for emitted stages and never a raw identifier (%s)",
    async (language) => {
      const text = copy[language];
      mount(language);
      expect(
        await screen.findAllByText(
          language === "en" ? "Source ingestion" : "來源匯入",
        ),
      ).not.toHaveLength(0);
      expect(screen.queryByText(`${text.stage}: ocr`)).not.toBeInTheDocument();
      expect(screen.getByText(`${text.stage}: ${text.ocr}`)).toBeVisible();
      expect(
        screen.getByText(`${text.stage}: ${text.collect}`),
      ).toBeVisible();
      expect(
        screen.queryByText(`${text.stage}: collect`),
      ).not.toBeInTheDocument();
      expect(
        screen.getByText(`${text.stage}: ${text.watches}`),
      ).toBeVisible();
      expect(
        screen.queryByText(`${text.stage}: watches`),
      ).not.toBeInTheDocument();
      expect(screen.getByText(`${text.stage}: ${text.settle}`)).toBeVisible();
      expect(
        screen.queryByText(`${text.stage}: settle`),
      ).not.toBeInTheDocument();
      expect(
        screen.getByText(`${text.stage}: ${text.unknown}`),
      ).toBeVisible();
      expect(
        screen.queryByText(`${text.stage}: not_a_stage`),
      ).not.toBeInTheDocument();
      expect(screen.getByText(text.other)).toBeVisible();
      expect(screen.queryByText("not.a.kind")).not.toBeInTheDocument();
      expect(
        screen.getByText(
          `${text.stage}: ${language === "en" ? "Completed" : "已完成"}`,
        ),
      ).toBeVisible();
    },
  );
  it("fails when an emitted stage has no text in either catalogue", () => {
    const en = JSON.parse(
      fs.readFileSync(
        path.resolve(__dirname, "../src/features/activity/locales/en.json"),
        "utf-8",
      ),
    ) as Record<string, string>;
    const zh = JSON.parse(
      fs.readFileSync(
        path.resolve(
          __dirname,
          "../src/features/activity/locales/zh-Hant.json",
        ),
        "utf-8",
      ),
    ) as Record<string, string>;
    const missing: string[] = [];
    for (const stage of emittedStages()) {
      for (const [language, catalog] of [
        ["en", en],
        ["zh-Hant", zh],
      ] as const) {
        const key = `activity.stage.${stage}`;
        const value = catalog[key];
        if (!value || !value.trim() || value.trim() === stage)
          missing.push(`${language}:${key}`);
      }
    }
    expect(missing).toEqual([]);
    expect(en["activity.stage.unknown"]?.trim()).toBeTruthy();
    expect(zh["activity.stage.unknown"]?.trim()).toBeTruthy();
    expect(en["activity.stage.unknown"]).not.toMatch(/[a-z]+_[a-z]+/);
    expect(zh["activity.stage.unknown"]).not.toMatch(/[a-z]+_[a-z]+/);
  });
  it("extracts single-quoted and double-quoted Python stage literals and flags missing entries", () => {
    const en = JSON.parse(
      fs.readFileSync(
        path.resolve(__dirname, "../src/features/activity/locales/en.json"),
        "utf-8",
      ),
    ) as Record<string, string>;
    const stages = emittedStages([
      "await ctx.progress({'stage': 'new_stage'})\nSTAGES = ('single_learn',)\ngenerate(f'single_studio:{idx}')",
    ]);
    const missing = stages.filter((stage) => !en[`activity.stage.${stage}`]);
    expect(missing).toEqual(["new_stage", "single_learn", "single_studio"]);
  });
  it("documents the ocr stage in docs/api/ingestion.md", () => {
    const doc = fs.readFileSync(
      path.resolve(__dirname, "../../docs/api/ingestion.md"),
      "utf-8",
    );
    expect(doc).toContain("stages `fetch,extract,ocr,chunk,embed,save,ready`");
  });
  it.each(["en", "zh-Hant"] as const)(
    "renders the loading, error, and empty states of the activity list (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      let calls = 0;
      let releasePending: (jobs: never[]) => void = () => {};
      vi.spyOn(jobAPI, "list").mockImplementation(() => {
        calls += 1;
        if (calls === 1) {
          return new Promise((resolve) => {
            releasePending = resolve;
          });
        }
        if (calls === 2) {
          return Promise.reject(
            new APIError(503, "http_error", "unavailable"),
          );
        }
        return Promise.resolve([]);
      });
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <Activity nb="urban" />
          </I18nProvider>
        </QueryClientProvider>,
      );
      expect(await screen.findByText(text.loading)).toBeVisible();
      releasePending([]);
      expect(await screen.findByText(text.empty)).toBeVisible();
      await client.invalidateQueries({ queryKey: ["jobs", "urban"] });
      expect(await screen.findByRole("alert")).toHaveTextContent(text.http);
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      await waitFor(() => {
        expect(screen.getByText(text.empty)).toBeVisible();
      });
    },
  );
});
