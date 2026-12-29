import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { APIError } from "../src/api/client";
import { Notes } from "../src/features/notes-editor/Notes";
import { notesAPI, type NoteSummary } from "../src/features/notes-editor/api";
const copy = {
  en: {
    empty: "No notes yet",
    emptyHelp:
      "You can read and search notes here once they are added to this notebook.",
    invite: "A place for your thinking",
    inviteHelp: "Write a note, gather passages, and keep the evidence close.",
    select: "Select a note",
    selectHelp: "Choose a note from the list to read it.",
    search: "Search notes",
    noResults: "No matching notes",
    loading: "Loading…",
    http: "The request could not be completed.",
    retry: "Try again",
  },
  "zh-Hant": {
    empty: "尚無筆記",
    emptyHelp: "此筆記本新增筆記後，你可在此閱讀與搜尋。",
    invite: "記下你的想法",
    inviteHelp: "撰寫筆記、收集引文，讓證據隨手可得。",
    select: "選擇一篇筆記",
    selectHelp: "從清單中選擇一篇筆記即可閱讀。",
    search: "搜尋筆記",
    noResults: "沒有符合的筆記",
    loading: "載入中…",
    http: "無法完成此請求。",
    retry: "重試",
  },
} as const;
const fieldNote: NoteSummary = {
  id: "note-field",
  title: "Field notes",
  provenance: "original",
  metadata: {},
  current_version: 1,
  updated_at: "2026-11-01T00:00:00Z",
  status: "ready",
};
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
});
function mount(
  language: keyof typeof copy,
  items: NoteSummary[],
  role: "reader" | "writer",
) {
  localStorage.setItem("glm.language", language);
  vi.spyOn(notesAPI, "list").mockResolvedValue({ items, next_cursor: null });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (role === "reader") {
    client.setQueryData(["session"], {
      authenticated: true,
      auth_disabled: false,
      actor: "token:reader",
      scopes: ["read"],
      notebook: "urban",
    });
  }
  render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <Notes nb="urban" />
      </I18nProvider>
    </QueryClientProvider>,
  );
}
describe("notes welcome", () => {
  it.each(["en", "zh-Hant"] as const)(
    "asks a read-only user to select a note when the notebook already has notes (%s)",
    async (language) => {
      const text = copy[language];
      mount(language, [fieldNote], "reader");
      expect(
        await screen.findByRole("button", { name: fieldNote.title! }),
      ).toBeVisible();
      expect(screen.queryByText(text.empty)).not.toBeInTheDocument();
      expect(screen.queryByText(text.emptyHelp)).not.toBeInTheDocument();
      expect(screen.getByText(text.select)).toBeVisible();
      expect(screen.getByText(text.selectHelp)).toBeVisible();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "asks a writer to select a note when the notebook already has notes (%s)",
    async (language) => {
      const text = copy[language];
      mount(language, [fieldNote], "writer");
      expect(
        await screen.findByRole("button", { name: fieldNote.title! }),
      ).toBeVisible();
      expect(screen.queryByText(text.invite)).not.toBeInTheDocument();
      expect(screen.queryByText(text.inviteHelp)).not.toBeInTheDocument();
      expect(screen.getByText(text.select)).toBeVisible();
      expect(screen.getByText(text.selectHelp)).toBeVisible();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "keeps the empty-notebook message when a read-only list has no notes (%s)",
    async (language) => {
      const text = copy[language];
      mount(language, [], "reader");
      expect(await screen.findByText(text.empty)).toBeVisible();
      expect(screen.getByText(text.emptyHelp)).toBeVisible();
      expect(screen.queryByText(text.select)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: fieldNote.title! })).not.toBeInTheDocument();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "keeps the writing invitation when a writer has no notes (%s)",
    async (language) => {
      const text = copy[language];
      mount(language, [], "writer");
      expect(await screen.findByText(text.invite)).toBeVisible();
      expect(screen.getByText(text.inviteHelp)).toBeVisible();
      expect(screen.queryByText(text.select)).not.toBeInTheDocument();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "says a search has no matches without claiming the notebook is empty (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      vi.spyOn(notesAPI, "list").mockImplementation(async (_nb, q = "") => ({
        items: q ? [] : [fieldNote],
        next_cursor: null,
      }));
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      client.setQueryData(["session"], {
        authenticated: true,
        auth_disabled: false,
        actor: "token:reader",
        scopes: ["read"],
        notebook: "urban",
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <Notes nb="urban" />
          </I18nProvider>
        </QueryClientProvider>,
      );
      expect(
        await screen.findByRole("button", { name: fieldNote.title! }),
      ).toBeVisible();
      fireEvent.change(screen.getByLabelText(text.search), {
        target: { value: "nonexistent" },
      });
      expect(await screen.findByText(text.noResults)).toBeVisible();
      expect(screen.queryByText(text.empty)).not.toBeInTheDocument();
      expect(screen.queryByText(text.invite)).not.toBeInTheDocument();
      expect(screen.getByText(text.select)).toBeVisible();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "shows the loading state without claiming the notebook is empty (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      vi.spyOn(notesAPI, "list").mockImplementation(
        () => new Promise(() => {}),
      );
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      client.setQueryData(["session"], {
        authenticated: true,
        auth_disabled: false,
        actor: "token:reader",
        scopes: ["read"],
        notebook: "urban",
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <Notes nb="urban" />
          </I18nProvider>
        </QueryClientProvider>,
      );
      expect(await screen.findByText(text.loading)).toBeVisible();
      expect(screen.queryByText(text.empty)).not.toBeInTheDocument();
      expect(screen.queryByText(text.invite)).not.toBeInTheDocument();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "shows the error state with retry without claiming the notebook is empty (%s)",
    async (language) => {
      const text = copy[language];
      localStorage.setItem("glm.language", language);
      vi.spyOn(notesAPI, "list").mockRejectedValue(
        new APIError(503, "http_error", "unavailable"),
      );
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      client.setQueryData(["session"], {
        authenticated: true,
        auth_disabled: false,
        actor: "token:reader",
        scopes: ["read"],
        notebook: "urban",
      });
      render(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <Notes nb="urban" />
          </I18nProvider>
        </QueryClientProvider>,
      );
      expect(await screen.findByRole("alert")).toHaveTextContent(text.http);
      expect(screen.getByRole("button", { name: text.retry })).toBeVisible();
      expect(screen.queryByText(text.empty)).not.toBeInTheDocument();
      expect(screen.queryByText(text.invite)).not.toBeInTheDocument();
    },
  );
});

it.each(["en", "zh-Hant"] as const)(
  "names the notes region inside the shell's main landmark (%s)",
  async (language) => {
    mount(language, [], "reader");
    expect(screen.queryByRole("main")).not.toBeInTheDocument();
    const name = language === "en" ? "Notes" : "筆記";
    expect(await screen.findByRole("region", { name })).toBeVisible();
  },
);
