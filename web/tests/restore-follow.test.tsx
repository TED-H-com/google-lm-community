import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, cleanup, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as Tooltip from "@radix-ui/react-tooltip";
import { I18nProvider } from "../src/app/i18n";
import { APIError } from "../src/api/client";
import { Archive } from "../src/features/archive/Archive";
import * as archive from "../src/features/archive/api";
import type { RestoreState, RestoreStatus } from "../src/features/archive/api";
const copy = {
  en: {
    loading: "Loading…",
    running: "Running",
    finished: "Restore finished",
    failure:
      "Something went wrong. Try again; if it keeps happening, check the server log.",
    retry: "Try again",
    file: "Archive file (.glma)",
    start: "Restore",
  },
  "zh-Hant": {
    loading: "載入中…",
    running: "執行中",
    finished: "還原已完成",
    failure: "發生錯誤。請再試一次；若問題持續，請查看伺服器記錄。",
    retry: "重試",
    file: "封存檔（.glma）",
    start: "還原",
  },
} as const;
const progress: RestoreStatus["progress"] = {
  table: null,
  tables_done: 0,
  tables_total: 0,
  rows_done: 0,
  rows_total: 0,
  bytes_done: 0,
  bytes_total: 0,
};
function status(state: RestoreStatus["state"]): RestoreStatus {
  return {
    id: "restore",
    state,
    phase: state === "succeeded" ? "done" : "loading",
    archive: null,
    progress,
    verification: null,
    reembedding: null,
    error: null,
    started_at: "2026-11-14T00:00:00Z",
    finished_at: state === "running" ? null : "2026-11-14T00:05:00Z",
    actor: "user:owner",
  };
}
function notebook(restore: RestoreStatus | null, empty = false): RestoreState {
  return {
    notebook: { slug: "test", state: "ready", empty, content: [] },
    restore,
  };
}
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
function mount(language: keyof typeof copy) {
  localStorage.setItem("glm.language", language);
  const pending: Array<(value: RestoreState) => void> = [];
  vi.spyOn(archive.archiveAPI, "restoreState").mockImplementation(
    () =>
      new Promise((resolve) => {
        pending.push(resolve);
      }),
  );
  let follows = 0;
  vi.spyOn(archive, "followRestore").mockImplementation(() => {
    follows += 1;
    if (follows === 1) {
      return Promise.reject(new APIError(500, "http_error", "stream failed"));
    }
    return new Promise(() => {});
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <Tooltip.Provider>
          <Archive nb="test" />
        </Tooltip.Provider>
      </I18nProvider>
    </QueryClientProvider>,
  );
  return {
    pending,
    follows: () => follows,
  };
}
describe("restore stream failure", () => {
  it.each(["en", "zh-Hant"] as const)(
    "refreshes restore status and offers retry when the stream returns HTTP 500 (%s)",
    async (language) => {
      const text = copy[language];
      const { pending, follows } = mount(language);
      expect(screen.getByText(text.loading)).toBeVisible();
      await act(async () => {
        pending[0](notebook(status("running")));
      });
      await waitFor(() => {
        const retry = screen.queryByRole("button", { name: text.retry });
        const alert = screen.queryByRole("alert");
        if (pending.length < 2 || !retry) {
          throw new Error(
            `loads=${pending.length} retry=${Boolean(retry)} alert=${Boolean(alert)}`,
          );
        }
      });
      expect(screen.getByRole("alert")).toHaveTextContent(text.failure);
      expect(screen.getByText(text.running)).toBeVisible();
      await act(async () => {
        pending[1](notebook(status("running")));
      });
      expect(screen.getByText(text.running)).toBeVisible();
      const started = follows();
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      await waitFor(() => expect(follows()).toBe(started + 1));
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "replaces the running indicator when the refreshed status has finished (%s)",
    async (language) => {
      const text = copy[language];
      const { pending } = mount(language);
      expect(screen.getByText(text.loading)).toBeVisible();
      await act(async () => {
        pending[0](notebook(status("running")));
      });
      await waitFor(() => {
        const retry = screen.queryByRole("button", { name: text.retry });
        if (pending.length < 2 || !retry) {
          throw new Error(
            `loads=${pending.length} retry=${Boolean(retry)}`,
          );
        }
      });
      await act(async () => {
        pending[1](notebook(status("succeeded")));
      });
      expect(await screen.findByText(text.finished)).toBeVisible();
      expect(screen.queryByText(text.running)).not.toBeInTheDocument();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "keeps the running status and retry while status refresh is pending after starting a restore, then reconciles (%s)",
    async (language) => {
      const text = copy[language];
      const { pending, follows } = mount(language);
      vi.spyOn(archive, "uploadRestore").mockResolvedValue(status("running"));
      expect(screen.getByText(text.loading)).toBeVisible();
      await act(async () => {
        pending[0](notebook(null, true));
      });
      const input = await screen.findByLabelText(text.file);
      fireEvent.change(input, {
        target: {
          files: [
            new File(["archive"], "backup.glma", {
              type: "application/octet-stream",
            }),
          ],
        },
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: text.start }));
      });
      await waitFor(() => {
        expect(pending.length).toBe(2);
      });
      expect({
        running: Boolean(screen.queryByText(text.running)),
        retry: Boolean(screen.queryByRole("button", { name: text.retry })),
        restoreForm: Boolean(
          screen.queryByRole("button", { name: text.start }),
        ),
      }).toEqual({ running: true, retry: true, restoreForm: false });
      expect(screen.getByRole("alert")).toHaveTextContent(text.failure);
      await act(async () => {
        pending[1](notebook(status("running")));
      });
      expect(screen.getByText(text.running)).toBeVisible();
      expect(screen.getByRole("button", { name: text.retry })).toBeVisible();
      const started = follows();
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      await waitFor(() => expect(follows()).toBe(started + 1));
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "reconciles a newly started restore with a finished status once the refresh resolves (%s)",
    async (language) => {
      const text = copy[language];
      const { pending } = mount(language);
      vi.spyOn(archive, "uploadRestore").mockResolvedValue(status("running"));
      await act(async () => {
        pending[0](notebook(null, true));
      });
      const input = await screen.findByLabelText(text.file);
      fireEvent.change(input, {
        target: {
          files: [
            new File(["archive"], "backup.glma", {
              type: "application/octet-stream",
            }),
          ],
        },
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: text.start }));
      });
      await waitFor(() => {
        expect(pending.length).toBe(2);
      });
      expect({
        running: Boolean(screen.queryByText(text.running)),
        retry: Boolean(screen.queryByRole("button", { name: text.retry })),
        restoreForm: Boolean(
          screen.queryByRole("button", { name: text.start }),
        ),
      }).toEqual({ running: true, retry: true, restoreForm: false });
      await act(async () => {
        pending[1](notebook(status("succeeded")));
      });
      expect(await screen.findByText(text.finished)).toBeVisible();
      expect(screen.queryByText(text.running)).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: text.retry }),
      ).not.toBeInTheDocument();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "removes the running panel and retry and shows the archive form when the refreshed status has no restore (%s)",
    async (language) => {
      const text = copy[language];
      const { pending } = mount(language);
      vi.spyOn(archive, "uploadRestore").mockResolvedValue(status("running"));
      await act(async () => {
        pending[0](notebook(null, true));
      });
      const input = await screen.findByLabelText(text.file);
      fireEvent.change(input, {
        target: {
          files: [
            new File(["archive"], "backup.glma", {
              type: "application/octet-stream",
            }),
          ],
        },
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: text.start }));
      });
      await waitFor(() => {
        expect(pending.length).toBe(2);
      });
      expect({
        running: Boolean(screen.queryByText(text.running)),
        retry: Boolean(screen.queryByRole("button", { name: text.retry })),
        restoreForm: Boolean(
          screen.queryByRole("button", { name: text.start }),
        ),
      }).toEqual({ running: true, retry: true, restoreForm: false });
      await act(async () => {
        pending[1](notebook(null, true));
      });
      expect({
        running: Boolean(screen.queryByText(text.running)),
        retry: Boolean(screen.queryByRole("button", { name: text.retry })),
        restoreForm: Boolean(
          screen.queryByRole("button", { name: text.start }),
        ),
      }).toEqual({ running: false, retry: false, restoreForm: true });
    },
  );
});
