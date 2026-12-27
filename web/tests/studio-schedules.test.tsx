import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, cleanup, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { catalogs, I18nProvider } from "../src/app/i18n";
import { APIError } from "../src/api/client";
import { Studio } from "../src/features/studio/Studio";
import { studioAPI, type StudioSchedule } from "../src/features/studio/api";
const copy = {
  en: {
    empty: "Your studio starts here",
    schedules: "Schedules",
    loading: "Loading…",
    failure: "The request could not be completed.",
    retry: "Try again",
    pause: "Pause",
  },
  "zh-Hant": {
    empty: "從這裡開始製作",
    schedules: "定期排程",
    loading: "載入中…",
    failure: "無法完成此請求。",
    retry: "重試",
    pause: "暫停",
  },
} as const;
const morning: StudioSchedule = {
  id: "sched-1",
  name: "morning",
  enabled: true,
  paused_reason: null,
  consecutive_failures: 0,
  spec: { timezone: "UTC" },
  timezone: "UTC",
  changed_only: true,
  request: { kind: "briefing", title: "Morning briefing" },
  next_run_at: "2026-11-15T08:00:00Z",
  last_run_at: null,
  last_artifact: null,
};
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
function mount(language: keyof typeof copy) {
  localStorage.setItem("glm.language", language);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <Studio nb="test" />
      </I18nProvider>
    </QueryClientProvider>,
  );
}
describe("studio schedules", () => {
  it.each(["en", "zh-Hant"] as const)(
    "localizes a database migration failure and allows retry (%s)",
    async (language) => {
      vi.spyOn(studioAPI, "kinds").mockResolvedValue([]);
      vi.spyOn(studioAPI, "list").mockResolvedValue([]);
      const schedules = vi.spyOn(studioAPI, "schedules")
        .mockRejectedValueOnce(new APIError(409, "database_needs_migration", "Database needs migration"))
        .mockResolvedValueOnce([morning]);
      mount(language);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(catalogs[language]["error.code.database_needs_migration"]);
      expect.soft(alert).not.toHaveTextContent("Database needs migration");
      const retry = screen.queryByRole("button", { name: copy[language].retry });
      expect.soft(retry).toBeEnabled();
      if (retry) {
        fireEvent.click(retry);
        await waitFor(() => expect(schedules).toHaveBeenCalledTimes(2));
        expect(await screen.findByText("Morning briefing")).toBeVisible();
      }
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "does not expose an untranslated internal schedule error (%s)",
    async (language) => {
      vi.spyOn(studioAPI, "kinds").mockResolvedValue([]);
      vi.spyOn(studioAPI, "list").mockResolvedValue([]);
      vi.spyOn(studioAPI, "schedules").mockRejectedValue(new APIError(500, "internal_error", "An internal error occurred"));
      mount(language);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(catalogs[language]["error.code.internal_error"]);
      expect(alert).not.toHaveTextContent("An internal error occurred");
      expect(screen.getByRole("button", { name: copy[language].retry })).toBeEnabled();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "shows a schedule loading and error state with retry (%s)",
    async (language) => {
      const text = copy[language];
      let calls = 0;
      let resolveRetry: (schedules: StudioSchedule[]) => void = () => {};
      vi.spyOn(studioAPI, "kinds").mockResolvedValue([]);
      vi.spyOn(studioAPI, "list").mockResolvedValue([]);
      vi.spyOn(studioAPI, "schedules").mockImplementation(() => {
        calls += 1;
        if (calls === 1) {
          return Promise.reject(
            new APIError(503, "http_error", "unavailable"),
          );
        }
        return new Promise((resolve) => {
          resolveRetry = resolve;
        });
      });
      mount(language);
      expect(await screen.findByText(text.empty)).toBeVisible();
      await waitFor(() => {
        const heading = screen.queryByRole("heading", { name: text.schedules });
        const alert = screen.queryByRole("alert");
        const retry = screen.queryByRole("button", { name: text.retry });
        if (!heading || !alert || !retry) {
          throw new Error(
            `heading=${Boolean(heading)} alert=${Boolean(alert)} retry=${Boolean(retry)}`,
          );
        }
      });
      expect(screen.getByRole("alert")).toHaveTextContent(text.failure);
      expect(screen.queryByText(text.loading)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      expect(await screen.findByText(text.loading)).toBeVisible();
      await act(async () => {
        resolveRetry([morning]);
      });
      expect(await screen.findByText("Morning briefing")).toBeVisible();
      expect(screen.getByRole("button", { name: text.pause })).toBeEnabled();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "leaves the schedules section hidden when the notebook has none (%s)",
    async (language) => {
      const text = copy[language];
      vi.spyOn(studioAPI, "kinds").mockResolvedValue([]);
      vi.spyOn(studioAPI, "list").mockResolvedValue([]);
      vi.spyOn(studioAPI, "schedules").mockResolvedValue([]);
      mount(language);
      expect(await screen.findByText(text.empty)).toBeVisible();
      expect(
        screen.queryByRole("heading", { name: text.schedules }),
      ).not.toBeInTheDocument();
    },
  );
});
