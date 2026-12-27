import { describe, it, expect, vi, afterEach } from "vitest";
import {
  render,
  screen,
  within,
  waitFor,
  cleanup,
  act,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as Tooltip from "@radix-ui/react-tooltip";
import { sourceViewers } from "../src/app/features";
import { I18nProvider } from "../src/app/i18n";
import { Viewer } from "../src/features/sources/Viewer";
import { useSources } from "../src/features/sources/hooks";
import { sourceAPI } from "../src/features/sources/api";
import { citation, makeSource } from "../src/mocks/data";
import type { Source } from "../src/api/types";

const copy = {
  en: {
    loading: "Loading…",
    failed: "Failed",
    failedDetail: "Processing failed",
    pending: "Pending",
    processing: "Processing",
    unavailable: "This citation is no longer available",
    version1: "v1",
  },
  "zh-Hant": {
    loading: "載入中…",
    failed: "失敗",
    failedDetail: "處理失敗",
    pending: "待處理",
    processing: "處理中",
    unavailable: "此引用已無法使用",
    version1: "第 1 版",
  },
} as const;
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
function mount(
  language: keyof typeof copy,
  source: Source,
) {
  // Lazy source extensions render their own spinners inside the viewer body.
  for (const extension of sourceViewers) {
    vi.spyOn(extension, "matches").mockReturnValue(false);
  }
  localStorage.setItem("glm.language", language);
  let releaseGet: (source: Source) => void = () => {};
  let releaseVersions: (page: { items: [] }) => void = () => {};
  vi.spyOn(sourceAPI, "get").mockImplementation(
    () =>
      new Promise((resolve) => {
        releaseGet = resolve;
      }),
  );
  vi.spyOn(sourceAPI, "versions").mockImplementation(
    () =>
      new Promise((resolve) => {
        releaseVersions = resolve;
      }),
  );
  const content = vi.spyOn(sourceAPI, "content");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const { container } = render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <Tooltip.Provider>
          <Viewer nb="test" id={source.id} onClose={() => {}} />
        </Tooltip.Provider>
      </I18nProvider>
    </QueryClientProvider>,
  );
  return {
    viewer: within(container.querySelector<HTMLElement>(".viewer-body")!),
    content,
    settle: () => {
      releaseGet(source);
      releaseVersions({ items: [] });
    },
  };
}
function ListStatus({ nb, id }: { nb: string; id: string }) {
  const sources = useSources(nb);
  const item = sources.data?.find((s) => s.id === id);
  return <span data-testid="list-status">{item?.status ?? "none"}</span>;
}
describe("source viewer without a version", () => {
  it.each(["en", "zh-Hant"] as const)(
    "replaces the spinner with the localized failed sentence and separate diagnostic detail (%s)",
    async (language) => {
      const text = copy[language];
      const source = makeSource("Regional climate archive", "url", "", {
        id: "failed-source",
        status: "failed",
        status_detail: "HTTP 503 · Service unavailable",
        current_version: null,
      });
      const { viewer, content, settle } = mount(language, source);
      expect(await viewer.findByText(text.loading)).toBeVisible();
      await act(async () => {
        settle();
      });
      await waitFor(() => {
        expect(viewer.queryByText(text.loading)).not.toBeInTheDocument();
        expect(
          viewer.getByText(text.failed, { selector: "strong" }),
        ).toBeVisible();
        expect(
          viewer.getByText(text.failedDetail, {
            selector: ".empty p:not(.caption)",
          }),
        ).toBeVisible();
        expect(
          viewer.getByText("HTTP 503 · Service unavailable", {
            selector: ".empty p.caption",
          }),
        ).toBeVisible();
      });
      expect(content).not.toHaveBeenCalled();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "replaces the spinner with the pending ingestion status (%s)",
    async (language) => {
      const text = copy[language];
      const source = makeSource("Street canopy survey", "file", "", {
        id: "pending-source",
        status: "pending",
        status_detail: null,
        current_version: null,
      });
      const { viewer, content, settle } = mount(language, source);
      expect(await viewer.findByText(text.loading)).toBeVisible();
      await act(async () => {
        settle();
      });
      await waitFor(() => {
        expect(viewer.queryByText(text.loading)).not.toBeInTheDocument();
        expect(
          viewer.getByText(text.pending, { selector: "strong" }),
        ).toBeVisible();
      });
      expect(content).not.toHaveBeenCalled();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "refetches while pending or processing and shows the version when ingestion finishes (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      const pendingSource = makeSource("New source", "file", "", {
        id: "new-source",
        status: "pending",
        status_detail: null,
        current_version: null,
      });
      const processingSource = makeSource("New source", "file", "", {
        id: "new-source",
        status: "processing",
        status_detail: null,
        current_version: null,
      });
      const readySource = makeSource(
        "New source",
        "file",
        "Ingested source passage.",
        {
          id: "new-source",
          status: "ready",
          status_detail: null,
          current_version: 1,
        },
      );
      let listCalls = 0;
      let getCalls = 0;
      let versionCalls = 0;
      vi.spyOn(sourceAPI, "list").mockImplementation(async () => {
        listCalls += 1;
        if (listCalls === 1) return [pendingSource];
        if (listCalls === 2) return [processingSource];
        return [readySource];
      });
      vi.spyOn(sourceAPI, "get").mockImplementation(async () => {
        getCalls += 1;
        if (getCalls === 1) return pendingSource;
        if (getCalls === 2) return processingSource;
        return readySource;
      });
      vi.spyOn(sourceAPI, "versions").mockImplementation(async () => {
        versionCalls += 1;
        if (versionCalls < 3) return { items: [] };
        return {
          items: [
            {
              version: 1,
              content_sha256: "abc",
              char_count: 24,
              token_estimate: 6,
              created_at: "2026-03-01T00:00:00Z",
              extractor: "text",
              is_current: true,
            },
          ],
        };
      });
      vi.spyOn(sourceAPI, "content").mockResolvedValue({
        source_id: "new-source",
        version: 1,
        start: 0,
        end: 24,
        total_chars: 24,
        text: "Ingested source passage.",
        structure: { format: "plain", lines: [] },
      });
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <Tooltip.Provider>
              <ListStatus nb="test" id="new-source" />
              <Viewer nb="test" id="new-source" onClose={() => {}} />
            </Tooltip.Provider>
          </I18nProvider>
        </QueryClientProvider>,
      );
      expect(
        await screen.findByText(text.pending, { selector: "strong" }),
      ).toBeVisible();
      await waitFor(
        () => {
          expect(screen.getByTestId("list-status")).toHaveTextContent("ready");
          expect(screen.getByText("Ingested source passage.")).toBeVisible();
          expect(
            screen.getByRole("option", { name: text.version1 }),
          ).toBeInTheDocument();
        },
        { timeout: 6500 },
      );
    },
    10000,
  );
  it.each(["en", "zh-Hant"] as const)(
    "sends at most two version requests in one second and shows unavailable when current_version 1 has an empty version list (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      const readySource = makeSource("Ready source", "file", "", {
        id: "ready-empty-versions",
        status: "ready",
        status_detail: null,
        current_version: 1,
      });
      vi.spyOn(sourceAPI, "get").mockResolvedValue(readySource);
      const versions = vi
        .spyOn(sourceAPI, "versions")
        .mockResolvedValue({ items: [] });
      const content = vi.spyOn(sourceAPI, "content");
      const client = new QueryClient({
        defaultOptions: {
          queries: { retry: false, refetchOnWindowFocus: false },
        },
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <Tooltip.Provider>
              <Viewer nb="test" id="ready-empty-versions" onClose={() => {}} />
            </Tooltip.Provider>
          </I18nProvider>
        </QueryClientProvider>,
      );
      await new Promise((resolve) => setTimeout(resolve, 1000));
      expect(versions.mock.calls.length).toBeLessThanOrEqual(2);
      expect(versions).toHaveBeenCalledTimes(2);
      expect(await screen.findByText(text.unavailable)).toBeVisible();
      expect(content).not.toHaveBeenCalled();
    },
    10000,
  );
  it.each(["en", "zh-Hant"] as const)(
    "sends at most two version requests in one second and shows unavailable when a citation of version 2 has only version 1 (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      const readySource = makeSource("Versioned source", "file", "", {
        id: "ready-only-v1",
        status: "ready",
        status_detail: null,
        current_version: 1,
      });
      vi.spyOn(sourceAPI, "get").mockResolvedValue(readySource);
      const versions = vi.spyOn(sourceAPI, "versions").mockResolvedValue({
        items: [
          {
            version: 1,
            content_sha256: "abc",
            char_count: 24,
            token_estimate: 6,
            created_at: "2026-03-01T00:00:00Z",
            extractor: "text",
            is_current: true,
          },
        ],
      });
      const content = vi.spyOn(sourceAPI, "content");
      const client = new QueryClient({
        defaultOptions: {
          queries: { retry: false, refetchOnWindowFocus: false },
        },
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <Tooltip.Provider>
              <Viewer
                nb="test"
                id="ready-only-v1"
                citation={{
                  ...citation,
                  source_id: "ready-only-v1",
                  version: 2,
                  char_start: 0,
                  char_end: 10,
                }}
                onClose={() => {}}
              />
            </Tooltip.Provider>
          </I18nProvider>
        </QueryClientProvider>,
      );
      await new Promise((resolve) => setTimeout(resolve, 1000));
      expect(versions.mock.calls.length).toBeLessThanOrEqual(2);
      expect(versions).toHaveBeenCalledTimes(2);
      expect(await screen.findByText(text.unavailable)).toBeVisible();
      expect(content).not.toHaveBeenCalled();
    },
    10000,
  );
});
