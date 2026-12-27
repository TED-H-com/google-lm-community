import { describe, it, expect, vi, afterEach } from "vitest";
import {
  render,
  screen,
  waitFor,
  cleanup,
  fireEvent,
  act,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { References } from "../src/features/notes-editor/References";
import { notesAPI } from "../src/features/notes-editor/api";
import { APIError } from "../src/api/client";
const copy = {
  en: {
    empty: "Citations you insert appear here.",
    loading: "Loading…",
    validation: "Please check the entered information and try again.",
    http: "The request could not be completed.",
  },
  "zh-Hant": {
    empty: "插入的引用會顯示於此。",
    loading: "載入中…",
    validation: "請檢查輸入的內容後再試一次。",
    http: "無法完成此請求。",
  },
} as const;
type Language = keyof typeof copy;
function cited(count: number) {
  return Array.from(
    { length: count },
    (_, index) => `https://notes.example/p/${index}`,
  );
}
function hit(url: string, title = `Cited ${url.split("/").pop()}`) {
  return { source_id: url, title, url, available: true };
}
function mount(language: Language, urls: string[]) {
  localStorage.setItem("glm.language", language);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <References nb="test" urls={urls} onOpen={() => {}} />
      </I18nProvider>
    </QueryClientProvider>,
  );
  return {
    rerenderUrls: (nextUrls: string[]) =>
      view.rerender(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <References nb="test" urls={nextUrls} onOpen={() => {}} />
          </I18nProvider>
        </QueryClientProvider>,
      ),
  };
}
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
describe("cited source batches", () => {
  it.each(["en", "zh-Hant"] as const)(
    "loads citations past 500 links in batches (%s)",
    async (language) => {
      const text = copy[language];
      const calls: string[][] = [];
      const pending: {
        urls: string[];
        resolve: (value: { items: ReturnType<typeof hit>[] }) => void;
      }[] = [];
      vi.spyOn(notesAPI, "references").mockImplementation((_nb, sent) => {
        calls.push([...sent]);
        if (sent.length > 500) {
          return Promise.reject(
            new APIError(422, "validation_error", "too many"),
          );
        }
        return new Promise((resolve) => {
          pending.push({ urls: [...sent], resolve });
        });
      });
      mount(language, cited(501));
      await waitFor(() => {
        const ready =
          pending.length === 1 &&
          calls.length === 1 &&
          calls[0].length === 500;
        if (!ready) {
          throw new Error(
            `calls=${calls.map((batch) => batch.length).join(",") || "none"} pending=${pending.length} alert=${Boolean(screen.queryByRole("alert"))}`,
          );
        }
      });
      expect(screen.getByText(text.loading)).toBeTruthy();
      pending[0].resolve({
        items: pending[0].urls.map((url) => hit(url)),
      });
      await waitFor(() => {
        if (calls.length !== 2 || calls[1].length !== 1) {
          throw new Error(
            `calls=${calls.map((batch) => batch.length).join(",")}`,
          );
        }
      });
      expect(screen.getByText(text.loading)).toBeTruthy();
      pending[1].resolve({
        items: pending[1].urls.map((url) => hit(url)),
      });
      await waitFor(() => {
        expect(screen.getByRole("button", { name: "Cited 0" })).toBeTruthy();
        expect(screen.getByRole("button", { name: "Cited 500" })).toBeTruthy();
      });
      expect(screen.queryByRole("alert")).toBeNull();
      expect(calls.map((batch) => batch.length)).toEqual([500, 1]);
      expect(calls[1]).toEqual(["https://notes.example/p/500"]);
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "asks once for repeated links (%s)",
    async (language) => {
      const text = copy[language];
      const calls: string[][] = [];
      vi.spyOn(notesAPI, "references").mockImplementation(async (_nb, sent) => {
        calls.push([...sent]);
        if (sent.length > 500) {
          throw new APIError(422, "validation_error", "too many");
        }
        return {
          items: sent.map((url) =>
            hit(url, url.endsWith("/one") ? "One" : "Two"),
          ),
        };
      });
      const repeated = Array.from({ length: 600 }, (_, index) =>
        index % 2 === 0
          ? "https://a.example/one"
          : "https://a.example/two",
      );
      mount(language, repeated);
      await waitFor(() => {
        if (
          !screen.queryByRole("button", { name: "One" }) ||
          !screen.queryByRole("button", { name: "Two" })
        ) {
          throw new Error(
            `calls=${calls.map((batch) => batch.length).join(",") || "none"} alert=${screen.queryByRole("alert")?.textContent ?? ""} empty=${Boolean(screen.queryByText(text.empty))}`,
          );
        }
      });
      expect(calls).toEqual([
        ["https://a.example/one", "https://a.example/two"],
      ]);
      expect(screen.queryByRole("alert")).toBeNull();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "shows an error when a later citation batch fails (%s)",
    async (language) => {
      const text = copy[language];
      const calls: number[] = [];
      vi.spyOn(notesAPI, "references").mockImplementation(async (_nb, sent) => {
        calls.push(sent.length);
        if (sent.length > 500) {
          throw new APIError(422, "validation_error", "too many");
        }
        if (calls.length > 1) {
          throw new APIError(500, "http_error", "batch failed");
        }
        return { items: sent.map((url) => hit(url)) };
      });
      mount(language, cited(501));
      await waitFor(() => {
        const alert = screen.queryByRole("alert");
        if (
          calls.join(",") !== "500,1" ||
          !alert?.textContent?.includes(text.http)
        ) {
          throw new Error(
            `calls=${calls.join(",") || "none"} alert=${alert?.textContent ?? ""}`,
          );
        }
      });
      expect(screen.queryByRole("button", { name: "Cited 0" })).toBeNull();
      expect(screen.queryByText(text.validation)).toBeNull();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "shows the empty citation note without a request (%s)",
    (language) => {
      const references = vi
        .spyOn(notesAPI, "references")
        .mockResolvedValue({ items: [] });
      mount(language, []);
      expect(screen.getByText(copy[language].empty)).toBeTruthy();
      expect(references).not.toHaveBeenCalled();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "shows an error when a short citation list is refused (%s)",
    async (language) => {
      const calls: string[][] = [];
      vi.spyOn(notesAPI, "references").mockImplementation(async (_nb, sent) => {
        calls.push([...sent]);
        throw new APIError(503, "http_error", "unavailable");
      });
      mount(language, cited(2));
      await waitFor(() => {
        expect(screen.getByRole("alert").textContent).toContain(
          copy[language].http,
        );
      });
      expect(calls).toEqual([cited(2)]);
      fireEvent.click(screen.getByRole("button", { name: language === "en" ? "Try again" : "重試" }));
      await waitFor(() => expect(calls).toEqual([cited(2), cited(2)]));
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "passes the abort signal to each request and starts no batch after an abort (%s)",
    async (language) => {
      const text = copy[language];
      const batchSizes: number[] = [];
      const signals: (AbortSignal | undefined)[] = [];
      let releaseFirst: (value: { items: ReturnType<typeof hit>[] }) => void =
        () => {};
      const references = vi
        .spyOn(notesAPI, "references")
        .mockImplementation((_nb, sent, signal) => {
          batchSizes.push(sent.length);
          signals.push(signal);
          if (batchSizes.length === 1) {
            return new Promise((resolve) => {
              releaseFirst = resolve;
            });
          }
          return Promise.resolve({ items: sent.map((url) => hit(url)) });
        });
      const { rerenderUrls } = mount(language, cited(501));
      await waitFor(() => {
        expect(references).toHaveBeenCalledTimes(1);
      });
      rerenderUrls([]);
      expect(screen.getByText(text.empty)).toBeVisible();
      await act(async () => {
        releaseFirst({ items: [] });
      });
      expect({
        batchSizes,
        aborted: signals[0]?.aborted,
      }).toEqual({
        batchSizes: [500],
        aborted: true,
      });
    },
  );
});
