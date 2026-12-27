import { describe, it, expect, vi, afterEach } from "vitest";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  within,
  cleanup,
  act,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { APIError } from "../src/api/client";
import { QuoteSource } from "../src/features/notes-editor/QuoteSource";
import { notesAPI } from "../src/features/notes-editor/api";
import { makeSource } from "../src/mocks/data";
import type { Chunk } from "../src/api/types";
const copy = {
  en: {
    quote: "Quote in note",
    note: "Choose a note",
    passage: "Passage",
    loading: "Loading…",
    retry: "Try again",
    insert: "Insert quoted passage",
  },
  "zh-Hant": {
    quote: "引用至筆記",
    note: "選擇筆記",
    passage: "段落",
    loading: "載入中…",
    retry: "重試",
    insert: "插入引用段落",
  },
} as const;
const source = makeSource("Field notes", "text", "Shade along the route.", {
  id: "src-field",
});
function summary(id: string, title: string) {
  return {
    id,
    title,
    provenance: "original" as const,
    metadata: {},
    current_version: 1,
    updated_at: "2026-11-14T00:00:00Z",
    status: "ready",
  };
}
function chunk(id: string, text: string, start: number): Chunk {
  return {
    id,
    source_id: source.id,
    version: 1,
    ordinal: start,
    is_current: true,
    approved: false,
    text,
    char_start: start,
    char_end: start + Array.from(text).length,
  };
}
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
describe("quote dialog pages", () => {
  it.each(["en", "zh-Hant"] as const)(
    "offers notes and passages past the first page (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      vi.spyOn(notesAPI, "config").mockResolvedValue({ public_url: "" });
      vi.spyOn(notesAPI, "citing").mockResolvedValue({ items: [] });
      const list = vi.spyOn(notesAPI, "list").mockImplementation(
        async (_nb, _q, _sort, cursor = "") => {
          if (cursor === "") {
            return {
              items: [summary("note-early", "Early note")],
              next_cursor: "note-2",
            };
          }
          return {
            items: [summary("note-later", "Later note")],
            next_cursor: null,
          };
        },
      );
      const chunks = vi.spyOn(notesAPI, "chunks").mockImplementation(
        async (_nb, _id, cursor = "") => {
          if (cursor === "") {
            return {
              items: [chunk("chunk-early", "Early passage", 0)],
              next_cursor: "chunk-2",
            };
          }
          return {
            items: [chunk("chunk-later", "Later passage", 200)],
            next_cursor: null,
          };
        },
      );
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <QuoteSource nb="test" source={source} />
          </I18nProvider>
        </QueryClientProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: text.quote }));
      await waitFor(() => {
        const noteNames = [
          ...screen
            .getByRole("combobox", { name: text.note })
            .querySelectorAll("option"),
        ].map((option) => option.textContent);
        const passageNames = [
          ...screen
            .getByRole("combobox", { name: text.passage })
            .querySelectorAll("option"),
        ].map((option) => option.textContent);
        if (
          !noteNames.includes("Later note") ||
          !passageNames.includes("Later passage")
        ) {
          throw new Error(
            `notes=${noteNames.join("|")} passages=${passageNames.join("|")} noteCalls=${list.mock.calls.length} chunkCalls=${chunks.mock.calls.length}`,
          );
        }
      });
      expect(list.mock.calls.map((call) => call[3] ?? "")).toEqual([
        "",
        "note-2",
      ]);
      expect(chunks.mock.calls.map((call) => call[2] ?? "")).toEqual([
        "",
        "chunk-2",
      ]);
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "shows loading and prevents insertion while destination notes are still loading (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      vi.spyOn(notesAPI, "config").mockResolvedValue({ public_url: "" });
      vi.spyOn(notesAPI, "citing").mockResolvedValue({ items: [] });
      const create = vi.spyOn(notesAPI, "create").mockResolvedValue({
        id: "note-created",
        title: "Field notes",
        text: "",
        metadata: {},
        provenance: "original",
        base_version: 1,
        revision: null,
        updated_at: "2026-11-14T00:00:00Z",
        status: "ready",
      });
      let releaseSecondPage: (page: {
        items: ReturnType<typeof summary>[];
        next_cursor: string | null;
      }) => void = () => {};
      const list = vi.spyOn(notesAPI, "list").mockImplementation(
        async (_nb, _q, _sort, cursor = "") => {
          if (cursor === "") {
            return {
              items: [summary("note-early", "Early note")],
              next_cursor: "note-2",
            };
          }
          return new Promise((resolve) => {
            releaseSecondPage = resolve;
          });
        },
      );
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <QuoteSource
              nb="test"
              source={source}
              passage={{
                source_id: source.id,
                version: 1,
                start: 0,
                end: 22,
                text: "Shade along the route.",
              }}
            />
          </I18nProvider>
        </QueryClientProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: text.quote }));
      await waitFor(() => {
        expect(list).toHaveBeenCalledTimes(2);
      });
      const dialog = screen.getByRole("dialog");
      const insertButton = within(dialog).getByRole("button", {
        name: text.insert,
      }) as HTMLButtonElement;
      fireEvent.click(insertButton);
      expect({
        loading: Boolean(within(dialog).queryByText(text.loading)),
        insertDisabled: insertButton.disabled,
        newNoteWrites: create.mock.calls.length,
      }).toEqual({
        loading: true,
        insertDisabled: true,
        newNoteWrites: 0,
      });
      await act(async () => {
        releaseSecondPage({
          items: [summary("note-later", "Later note")],
          next_cursor: null,
        });
      });
      await waitFor(() => {
        expect(
          within(dialog).queryByText(text.loading),
        ).not.toBeInTheDocument();
        expect(insertButton.disabled).toBe(false);
      });
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "shows the alert with retry and prevents insertion including New note when a later destination page fails with 503 (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      vi.spyOn(notesAPI, "config").mockResolvedValue({ public_url: "" });
      vi.spyOn(notesAPI, "citing").mockResolvedValue({ items: [] });
      const create = vi.spyOn(notesAPI, "create").mockResolvedValue({
        id: "note-created",
        title: "Field notes",
        text: "",
        metadata: {},
        provenance: "original",
        base_version: 1,
        revision: null,
        updated_at: "2026-11-14T00:00:00Z",
        status: "ready",
      });
      let failSecondPage = true;
      const list = vi.spyOn(notesAPI, "list").mockImplementation(
        async (_nb, _q, _sort, cursor = "") => {
          if (cursor === "") {
            return {
              items: [summary("note-early", "Early note")],
              next_cursor: "note-2",
            };
          }
          if (failSecondPage) {
            throw new APIError(
              503,
              "database_unavailable",
              "Second destination page unavailable",
            );
          }
          return {
            items: [summary("note-later", "Later note")],
            next_cursor: null,
          };
        },
      );
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <QuoteSource
              nb="test"
              source={source}
              passage={{
                source_id: source.id,
                version: 1,
                start: 0,
                end: 22,
                text: "Shade along the route.",
              }}
            />
          </I18nProvider>
        </QueryClientProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: text.quote }));
      const dialog = await screen.findByRole("dialog");
      expect(await within(dialog).findByRole("alert")).toBeVisible();
      const retryButton = within(dialog).getByRole("button", {
        name: text.retry,
      });
      const insertButton = within(dialog).getByRole("button", {
        name: text.insert,
      }) as HTMLButtonElement;
      const insertDisabled = insertButton.disabled;
      fireEvent.click(insertButton);
      expect({
        alert: Boolean(within(dialog).queryByRole("alert")),
        retry: Boolean(retryButton),
        insertDisabled,
        newNoteWrites: create.mock.calls.length,
      }).toEqual({
        alert: true,
        retry: true,
        insertDisabled: true,
        newNoteWrites: 0,
      });
      expect(list).toHaveBeenCalledTimes(2);
      failSecondPage = false;
      fireEvent.click(retryButton);
      await waitFor(() => {
        expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
        expect(insertButton.disabled).toBe(false);
      });
      fireEvent.click(insertButton);
      await waitFor(() => {
        expect(create).toHaveBeenCalledTimes(1);
      });
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "keeps Insert and the destination select enabled with Later note selected during a held background refetch and blocks insertion when that refetch fails with 503 (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      vi.spyOn(notesAPI, "config").mockResolvedValue({ public_url: "" });
      vi.spyOn(notesAPI, "citing").mockResolvedValue({ items: [] });
      const create = vi.spyOn(notesAPI, "create").mockResolvedValue({
        id: "note-created",
        title: "Field notes",
        text: "",
        metadata: {},
        provenance: "original",
        base_version: 1,
        revision: null,
        updated_at: "2026-11-14T00:00:00Z",
        status: "ready",
      });
      const get = vi.spyOn(notesAPI, "get").mockResolvedValue({
        id: "note-later",
        title: "Later note",
        text: "Existing text",
        metadata: {},
        provenance: "original",
        base_version: 1,
        revision: null,
        updated_at: "2026-11-14T00:00:00Z",
        status: "ready",
      });
      const save = vi.spyOn(notesAPI, "save").mockResolvedValue({
        id: "note-later",
        title: "Later note",
        text: "Existing text",
        metadata: {},
        provenance: "original",
        base_version: 2,
        revision: null,
        updated_at: "2026-11-14T00:00:00Z",
        status: "ready",
      });
      let holdRefetch = false;
      let rejectRefetch: (error: unknown) => void = () => {};
      const list = vi.spyOn(notesAPI, "list").mockImplementation(async () => {
        if (!holdRefetch) {
          return {
            items: [
              summary("note-early", "Early note"),
              summary("note-later", "Later note"),
            ],
            next_cursor: null,
          };
        }
        return new Promise((_resolve, reject) => {
          rejectRefetch = reject;
        });
      });
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <QuoteSource
              nb="test"
              source={source}
              passage={{
                source_id: source.id,
                version: 1,
                start: 0,
                end: 22,
                text: "Shade along the route.",
              }}
            />
          </I18nProvider>
        </QueryClientProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: text.quote }));
      const dialog = await screen.findByRole("dialog");
      const noteSelect = within(dialog).getByRole("combobox", {
        name: text.note,
      }) as HTMLSelectElement;
      const insertButton = within(dialog).getByRole("button", {
        name: text.insert,
      }) as HTMLButtonElement;
      await waitFor(() => {
        expect(noteSelect.disabled).toBe(false);
        expect(insertButton.disabled).toBe(false);
      });
      fireEvent.change(noteSelect, { target: { value: "note-later" } });
      expect(noteSelect.value).toBe("note-later");
      holdRefetch = true;
      act(() => {
        void client.invalidateQueries({ queryKey: ["editor-notes", "test"] });
      });
      await waitFor(() => {
        expect(list).toHaveBeenCalledTimes(2);
      });
      const heldState = {
        selectDisabled: noteSelect.disabled,
        insertDisabled: insertButton.disabled,
        selectedNote: noteSelect.value,
        selectedOptionText:
          noteSelect.selectedOptions[0]?.textContent ?? null,
      };
      await act(async () => {
        rejectRefetch(
          new APIError(
            503,
            "database_unavailable",
            "Refetch destination notes unavailable",
          ),
        );
      });
      expect(await within(dialog).findByRole("alert")).toBeVisible();
      const retryButton = within(dialog).getByRole("button", {
        name: text.retry,
      });
      const failedState = {
        alert: Boolean(within(dialog).queryByRole("alert")),
        retry: Boolean(retryButton),
        selectDisabled: noteSelect.disabled,
        insertDisabled: insertButton.disabled,
      };
      fireEvent.click(insertButton);
      expect({
        heldState,
        failedState,
        writes:
          create.mock.calls.length +
          get.mock.calls.length +
          save.mock.calls.length,
      }).toEqual({
        heldState: {
          selectDisabled: false,
          insertDisabled: false,
          selectedNote: "note-later",
          selectedOptionText: "Later note",
        },
        failedState: {
          alert: true,
          retry: true,
          selectDisabled: true,
          insertDisabled: true,
        },
        writes: 0,
      });
    },
  );
});
