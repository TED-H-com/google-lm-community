import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, cleanup, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { catalogs, I18nProvider } from "../src/app/i18n";
import { APIError } from "../src/api/client";
import { PageFrame } from "../src/features/pages/PageFrame";
import { pagesAPI } from "../src/features/pages/api";
import { sourceAPI } from "../src/features/sources/api";
import { makeMessage } from "../src/mocks/data";
import type { PageMessageData } from "../src/features/pages/types";
const copy = {
  en: {
    loading: "Loading…",
    retry: "Try again",
    failure: "Network connection lost. Check your connection and try again.",
  },
  "zh-Hant": {
    loading: "載入中…",
    retry: "重試",
    failure: "網路連線中斷，請檢查連線後重試。",
  },
} as const;
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
function installBrowserStubs() {
  class VisibleObserver {
    constructor(private callback: IntersectionObserverCallback) {}
    observe() {
      this.callback(
        [{ isIntersecting: true } as IntersectionObserverEntry],
        this as unknown as IntersectionObserver,
      );
    }
    disconnect() {}
    unobserve() {}
  }
  vi.stubGlobal("IntersectionObserver", VisibleObserver);
  vi.stubGlobal(
    "Worker",
    class {
      postMessage() {}
      terminate() {}
    },
  );
}
function mount(language: keyof typeof copy) {
  localStorage.setItem("glm.language", language);
  installBrowserStubs();
  vi.spyOn(sourceAPI, "list").mockResolvedValue([]);
  let rejectGet: (error: unknown) => void = () => {};
  const get = vi.spyOn(pagesAPI, "get").mockImplementation(
    () =>
      new Promise((_resolve, reject) => {
        rejectGet = reject;
      }),
  );
  const message = {
    ...makeMessage("Completed page body"),
    page: null,
  } as PageMessageData;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <PageFrame
          nb="test"
          message={message}
          mode="light"
          theme="workspace"
          onCitation={() => {}}
        />
      </I18nProvider>
    </QueryClientProvider>,
  );
  return {
    get,
    fail: (error: unknown = new TypeError("Failed to fetch")) => rejectGet(error),
  };
}
describe("page data loading", () => {
  it.each(["en", "zh-Hant"] as const)(
    "localizes a renderer-version failure and retries the page-data request (%s)",
    async (language) => {
      const { get, fail } = mount(language);
      expect(await screen.findByText(copy[language].loading)).toBeVisible();
      await act(async () => {
        fail(new APIError(409, "renderer_version", "This page needs its original renderer version."));
      });
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(catalogs[language]["error.code.renderer_version"]);
      expect.soft(alert).not.toHaveTextContent("This page needs its original renderer version.");
      const retry = screen.queryByRole("button", { name: copy[language].retry });
      expect.soft(retry).toBeEnabled();
      if (retry) {
        fireEvent.click(retry);
        await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
      }
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "replaces the spinner with the page-data error and a retry (%s)",
    async (language) => {
      const text = copy[language];
      const { get, fail } = mount(language);
      expect(await screen.findByText(text.loading)).toBeVisible();
      await act(async () => {
        fail();
      });
      expect(await screen.findByRole("alert")).toHaveTextContent(text.failure);
      expect(screen.queryByText(text.loading)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
      expect(screen.getByText(text.loading)).toBeVisible();
      await act(async () => {
        fail();
      });
      expect(await screen.findByRole("alert")).toHaveTextContent(text.failure);
      expect(screen.queryByText(text.loading)).not.toBeInTheDocument();
    },
  );
});
