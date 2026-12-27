import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { catalogs, I18nProvider } from "../src/app/i18n";
import { APIError } from "../src/api/client";
import { notesAPI } from "../src/features/notes-editor/api";
import { Passage } from "../src/features/notes-editor/Passage";
import { QuoteSource } from "../src/features/notes-editor/QuoteSource";
import { References } from "../src/features/notes-editor/References";
import { sourceAPI } from "../src/features/sources/api";
import { Viewer } from "../src/features/sources/Viewer";
import { Pages } from "../src/features/pages/Pages";
import { pagesAPI } from "../src/features/pages/api";
import { ParametersSheet } from "../src/features/studio/Parameters";
import { studioAPI } from "../src/features/studio/api";
import { data } from "../src/mocks/data";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function mount(language: "en" | "zh-Hant", view: ReactElement) {
  localStorage.setItem("glm.language", language);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><I18nProvider>{view}</I18nProvider></QueryClientProvider>);
}

describe("retrying localized read errors", () => {
  for (const language of ["en", "zh-Hant"] as const) {
    for (const site of ["references", "passage", "backlinks", "viewer", "viewer-versions", "quote-passages", "quote-notes", "studio-sources", "pages"] as const) {
      it(`${site} offers retry and omits server detail in ${language}`, async () => {
        const failure = new APIError(409, "database_needs_migration", "English database diagnostic");
        let calls: () => number;
        let view: ReactElement;
        if (site === "references") {
          const query = vi.spyOn(notesAPI, "references").mockRejectedValue(failure);
          calls = () => query.mock.calls.length;
          view = <References nb="test" urls={["https://example.test/cite"]} onOpen={() => {}} />;
        } else if (site === "passage") {
          const query = vi.spyOn(notesAPI, "source").mockRejectedValue(failure);
          vi.spyOn(notesAPI, "content").mockRejectedValue(failure);
          calls = () => query.mock.calls.length;
          view = <Passage nb="test" url="/n/test/passage?source=one&version=1&start=0&end=5" />;
        } else if (site === "backlinks") {
          const query = vi.spyOn(notesAPI, "citing").mockRejectedValue(failure);
          vi.spyOn(notesAPI, "config").mockResolvedValue({ public_url: "" });
          calls = () => query.mock.calls.length;
          view = <QuoteSource nb="test" source={data("test").sources[0]} />;
        } else if (site === "viewer" || site === "viewer-versions") {
          const query = site === "viewer"
            ? vi.spyOn(sourceAPI, "get").mockRejectedValue(failure)
            : vi.spyOn(sourceAPI, "versions").mockRejectedValue(failure);
          if (site === "viewer") vi.spyOn(sourceAPI, "versions").mockResolvedValue({ items: [] });
          else vi.spyOn(sourceAPI, "get").mockResolvedValue(data("test").sources[0]);
          calls = () => query.mock.calls.length;
          view = <Viewer nb="test" id="one" />;
        } else if (site === "quote-passages" || site === "quote-notes") {
          vi.spyOn(notesAPI, "citing").mockResolvedValue({ items: [] });
          vi.spyOn(notesAPI, "config").mockResolvedValue({ public_url: "" });
          const query = site === "quote-passages"
            ? vi.spyOn(notesAPI, "chunks").mockRejectedValue(failure)
            : vi.spyOn(notesAPI, "list").mockRejectedValue(failure);
          if (site === "quote-passages") vi.spyOn(notesAPI, "list").mockResolvedValue({ items: [], next_cursor: null });
          else vi.spyOn(notesAPI, "chunks").mockResolvedValue({ items: [], next_cursor: null });
          calls = () => query.mock.calls.length;
          view = <QuoteSource nb="test" source={{ ...data("test").sources[0], current_version: 1 }} />;
        } else if (site === "studio-sources") {
          const query = vi.spyOn(studioAPI, "sources").mockRejectedValue(failure);
          vi.spyOn(studioAPI, "estimate").mockResolvedValue({} as never);
          calls = () => query.mock.calls.length;
          view = <ParametersSheet nb="test" kind="briefing" onClose={() => {}} onCreated={() => {}} />;
        } else {
          const query = vi.spyOn(pagesAPI, "list").mockRejectedValue(failure);
          vi.spyOn(pagesAPI, "status").mockResolvedValue({ available: true, reason: null, png_available: false });
          calls = () => query.mock.calls.length;
          view = <Pages nb="test" />;
        }
        mount(language, view);
        if (site === "quote-passages" || site === "quote-notes") {
          fireEvent.click(screen.getByRole("button", { name: language === "en" ? "Quote in note" : "引用至筆記" }));
        }
        if (site === "studio-sources") {
          fireEvent.click(screen.getByText(language === "en" ? /Sources ·/ : /來源 ·/));
        }
        const alert = await screen.findByRole("alert");
        expect(alert).toHaveTextContent(catalogs[language]["error.code.database_needs_migration"]);
        expect.soft(alert).not.toHaveTextContent("English database diagnostic");
        const retry = screen.queryByRole("button", { name: language === "en" ? "Try again" : "重試" });
        expect.soft(retry).toBeEnabled();
        if (retry) {
          fireEvent.click(retry);
          await waitFor(() => expect(calls()).toBe(2));
        }
      });
    }
  }
});
