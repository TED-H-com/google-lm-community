import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, cleanup, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as Tooltip from "@radix-ui/react-tooltip";
import { APIError, responseError } from "../src/api/client";
import { I18nProvider } from "../src/app/i18n";
import {
  ErrorState,
  canRetryError,
  sourceTitle,
  translateErrorCode,
  formatAnswerWarnings,
} from "../src/components/ui";
import fs from "node:fs";
import { execFileSync } from "node:child_process";
import path from "node:path";
import { Activity } from "../src/features/activity/Activity";
import { jobAPI } from "../src/features/activity/api";
import { Archive } from "../src/features/archive/Archive";
import { archiveAPI } from "../src/features/archive/api";
import { Channels } from "../src/features/channels/Channels";
import { channelAPI } from "../src/features/channels/api";
import { Chat } from "../src/features/chat/Chat";
import { CloudFleet, Notebooks } from "../src/features/notebooks/Notebooks";
import { Pages } from "../src/features/pages/Pages";
import { PlainPageMessage } from "../src/features/pages/PageMessage";
import { pagesAPI } from "../src/features/pages/api";
import { NoteAutosave } from "../src/features/notes-editor/autosave";
import { Notes } from "../src/features/notes-editor/Notes";
import { QuoteSource } from "../src/features/notes-editor/QuoteSource";
import { notesAPI } from "../src/features/notes-editor/api";
import { Settings } from "../src/features/settings/Settings";
import { tokenAPI } from "../src/features/settings/api";
import { Studio } from "../src/features/studio/Studio";
import { studioAPI } from "../src/features/studio/api";
import { Shell } from "../src/features/shell/Shell";
import { Sources } from "../src/features/sources/Sources";
import { Viewer } from "../src/features/sources/Viewer";
import { Workspace } from "../src/features/workspace/Workspace";
import "../src/features/archive/feature";
import "../src/features/studio/feature";
import "../src/features/channels/feature";
import "../src/features/notes-editor/feature";
import { render as renderPage } from "../packages/page-renderer/index.js";
import { ThemeProvider } from "../src/app/theme";
import { Notifications } from "../src/components/toasts";
import { chatAPI } from "../src/features/chat/api";
import { notebookAPI } from "../src/features/notebooks/api";
import { sessionAPI } from "../src/features/shell/api";
import { sourceAPI } from "../src/features/sources/api";
import { citation, data, makeMessage, makeSource } from "../src/mocks/data";
import type { Message } from "../src/api/types";

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    useParams: () => ({}),
    useNavigate: () => () => {},
    useBlocker: () => ({ status: "idle" }),
    Link: ({
      children,
      className,
      to,
      onClick,
    }: {
      children: React.ReactNode;
      className?: string;
      to?: string;
      onClick?: () => void;
    }) => (
      <a href={to ?? "#"} className={className} onClick={onClick}>
        {children}
      </a>
    ),
  };
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
  sessionStorage.clear();
});

describe("sourceTitle fallback chain", () => {
  const t = (key: string) =>
    key === "sources.untitled" || key === "common.untitledSource"
      ? "Untitled source"
      : key;

  it("parses addresses with port, credentials, percent-encoded Chinese, query token, file:, mailto:, and invalid URLs, uses one function in page renderer and PlainPageMessage, and never saves fallback as note title", async () => {
    expect(
      sourceTitle(
        {
          title: "Explicit title",
          metadata: { filename: "file.pdf" },
          origin_uri: "https://example.org/doc",
        },
        t,
      ),
    ).toBe("Explicit title");

    expect(
      sourceTitle(
        {
          title: null,
          metadata: { filename: "report-2026.pdf" },
          origin_uri: "https://example.org/doc",
        },
        t,
      ),
    ).toBe("report-2026.pdf");

    // Port (non-default kept, default stripped)
    expect(
      sourceTitle(
        { title: null, origin_uri: "http://localhost:8080/docs/page" },
        t,
      ),
    ).toBe("localhost:8080/docs/page");
    expect(
      sourceTitle(
        {
          title: null,
          origin_uri: "https://intranet.example.com:8443/wiki/Page",
        },
        t,
      ),
    ).toBe("intranet.example.com:8443/wiki/Page");
    expect(
      sourceTitle(
        { title: null, origin_uri: "https://example.com:443/docs/" },
        t,
      ),
    ).toBe("example.com/docs");

    // Credentials stripped
    expect(
      sourceTitle(
        { title: null, origin_uri: "https://user:pw@example.com/a" },
        t,
      ),
    ).toBe("example.com/a");

    // Percent-encoded Chinese path decoded
    expect(
      sourceTitle(
        {
          title: null,
          origin_uri: "https://example.org/%E8%B3%87%E6%96%99/%E5%A0%B1%E5%91%8A",
        },
        t,
      ),
    ).toBe("example.org/資料/報告");

    // Query string with secret token and hash stripped
    expect(
      sourceTitle(
        {
          title: null,
          origin_uri: "https://example.com/path/to/doc?token=secret#section",
        },
        t,
      ),
    ).toBe("example.com/path/to/doc");

    // file: and mailto:-like addresses
    expect(
      sourceTitle(
        {
          title: null,
          origin_uri: "file:///tmp/docs/%E5%A0%B1%E5%91%8A.pdf",
        },
        t,
      ),
    ).toBe("/tmp/docs/報告.pdf");
    expect(
      sourceTitle(
        {
          title: null,
          origin_uri: "mailto:editor@example.com?subject=secret",
        },
        t,
      ),
    ).toBe("editor@example.com");

    // Unparseable address still strips credentials/query and decodes path
    expect(
      sourceTitle(
        {
          title: null,
          origin_uri:
            "http://user:secret@[invalid/path/%E8%B3%87%E6%96%99?token=secret#frag",
        },
        t,
      ),
    ).toBe("[invalid/path/資料");

    expect(
      sourceTitle(
        {
          title: null,
          metadata: {},
          origin_uri: null,
        },
        t,
      ),
    ).toBe("Untitled source");

    // Page renderer uses the same function, never source_id
    const pageEn = renderPage({
      draft: "## Findings\nSupported claim. [[P1]]",
      citations: {
        P1: {
          marker: 1,
          source_id: "01JRAWIDENTIFIER0000000001",
          source_title: null,
          version: 1,
          char_start: 0,
          char_end: 10,
          quote: "Supported",
          provenance: "original",
        },
      },
      options: { lang: "en" },
    });
    expect(pageEn.ok).toBe(true);
    if (pageEn.ok) {
      expect(pageEn.html).toContain("<strong>Untitled source</strong>");
      expect(pageEn.html).not.toContain("01JRAWIDENTIFIER0000000001");
    }

    const pageZh = renderPage({
      draft: "## 結論\n有根據的敘述。 [[P1]]",
      citations: {
        P1: {
          marker: 1,
          source_id: "01JRAWIDENTIFIER0000000001",
          source_title: null,
          version: 1,
          char_start: 0,
          char_end: 5,
          quote: "有根據",
          provenance: "original",
        },
      },
      options: { lang: "zh-TW" },
    });
    expect(pageZh.ok).toBe(true);
    if (pageZh.ok) {
      expect(pageZh.html).toContain("<strong>未命名來源</strong>");
      expect(pageZh.html).not.toContain("01JRAWIDENTIFIER0000000001");
    }

    // PlainPageMessage resolves untitled file source via notebook sources
    const fileSource = makeSource(null as unknown as string, "file", "Body", {
      id: "src-file-1",
      title: null,
      metadata: { filename: "urban-cooling-2026.pdf" },
    });
    const listSpy = vi.spyOn(sourceAPI, "list").mockResolvedValue([fileSource]);
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    qc.setQueryData(["sources", "urban"], [fileSource]);
    render(
      <QueryClientProvider client={qc}>
        <I18nProvider>
          <PlainPageMessage
            notebook="urban"
            message={{
              ...makeMessage("See finding [1]."),
              citations: [
                {
                  ...citation,
                  marker: 1,
                  source_id: "src-file-1",
                  source_title: null,
                },
              ],
            }}
            onCitation={() => {}}
          />
        </I18nProvider>
      </QueryClientProvider>,
    );
    await vi.waitFor(() => expect(listSpy).toHaveBeenCalled());
    const chip = await screen.findByRole("button", { name: "Citation 1" });
    fireEvent.focus(chip);
    expect(
      await screen.findByText("urban-cooling-2026.pdf"),
    ).toBeInTheDocument();
    cleanup();

    // NoteAutosave never writes "Untitled" when title is empty
    const createSpy = vi
      .spyOn(notesAPI, "create")
      .mockImplementation(async (_nb, text, title) => ({
        id: "note-1",
        title,
        text,
        base_version: 1,
        revision: "rev-1",
        metadata: {},
        provenance: "original",
        updated_at: new Date().toISOString(),
        status: "ready",
      }));
    const autosave = new NoteAutosave(
      "urban",
      {
        id: "",
        title: null,
        text: "",
        base_version: 0,
        revision: null,
        metadata: {},
        provenance: "original",
        updated_at: "",
        status: "pending",
      },
      () => {},
    );
    autosave.edit("Body without title", "");
    await autosave.flush();
    expect(createSpy).toHaveBeenCalledWith(
      "urban",
      "Body without title",
      null,
      "original",
      expect.any(String),
      false,
    );

    // QuoteSource never writes display fallback as note title
    vi.spyOn(sessionAPI, "get").mockResolvedValue({
      authenticated: true,
      auth_disabled: false,
      actor: "user:owner",
      scopes: ["read", "write"],
      notebook: null,
    });
    vi.spyOn(notesAPI, "list").mockResolvedValue({
      items: [],
      next_cursor: null,
    });
    vi.spyOn(notesAPI, "config").mockResolvedValue({ public_url: "" });
    vi.spyOn(notesAPI, "citing").mockResolvedValue({
      items: [],
    });
    createSpy.mockClear();
    const untitledUrlSource = makeSource(
      null as unknown as string,
      "url",
      "Quote text",
      {
        id: "src-url-1",
        title: null,
        origin_uri: "https://example.com/article",
      },
    );
    render(
      <QueryClientProvider client={qc}>
        <I18nProvider>
          <QuoteSource
            nb="urban"
            source={untitledUrlSource}
            passage={{
              source_id: "src-url-1",
              version: 1,
              start: 0,
              end: 10,
              text: "Quote text",
            }}
          />
        </I18nProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Quote in note" }),
    );
    const insertButton = await screen.findByRole("button", {
      name: "Insert quoted passage",
    });
    await vi.waitFor(() => {
      expect(insertButton).toBeEnabled();
    });
    fireEvent.click(insertButton);
    await vi.waitFor(() => {
      expect(createSpy).toHaveBeenCalledWith(
        "urban",
        expect.stringContaining("example.com/article"),
        null,
      );
    });
  });
});

describe("ErrorState translation and retry rules", () => {
  it.each(["en", "zh-Hant"])("preserves literal strings that collide with an error code in %s", (language) => {
    localStorage.setItem("glm.language", language);
    render(<I18nProvider><ErrorState error="database_error" /></I18nProvider>);
    expect(screen.getByText("database_error")).toBeInTheDocument();
  });
  it("renders string, known APIError, unknown APIError with detail, and plain Error in en and zh-Hant", async () => {
    vi.spyOn(sourceAPI, "get").mockResolvedValue(makeSource("Doc"));
    vi.spyOn(sourceAPI, "versions").mockResolvedValue({
      items: [
        {
          version: 1,
          content_sha256: "x",
          extractor: "test",
          char_count: 100,
          token_estimate: 10,
          created_at: "2026-01-01",
          is_current: true,
        },
      ],
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    // English: Viewer with unavailable citation passes a translated string to ErrorState
    localStorage.setItem("glm.language", "en");
    const { unmount: unmountViewerEn } = render(
      <QueryClientProvider client={client}>
        <I18nProvider>
          <Tooltip.Provider>
            <Viewer
              nb="test"
              id="x"
              citation={{ ...citation, available: false }}
              onClose={() => {}}
            />
          </Tooltip.Provider>
        </I18nProvider>
      </QueryClientProvider>,
    );
    expect(
      screen.getByText("This citation is no longer available"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Something went wrong while completing this request."),
    ).not.toBeInTheDocument();
    unmountViewerEn();

    const retry = vi.fn();
    const { rerender, unmount } = render(
      <I18nProvider>
        <ErrorState error="Page rendering timed out." retry={retry} />
      </I18nProvider>,
    );
    expect(screen.getByText("Page rendering timed out.")).toBeInTheDocument();

    // Known APIError in English (non-retryable 403, retryable 503)
    rerender(
      <I18nProvider>
        <ErrorState
          error={
            new APIError(
              403,
              "insufficient_scope",
              "A valid owner token is required",
            )
          }
          retry={retry}
        />
      </I18nProvider>,
    );
    expect(
      screen.getByText(
        "This session does not have permission for this action.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();

    rerender(
      <I18nProvider>
        <ErrorState
          error={
            new APIError(503, "database_unreachable", "ORA-12541: TNS:no listener")
          }
          retry={retry}
        />
      </I18nProvider>,
    );
    expect(
      screen.getByText(
        "The notebook database is currently unreachable.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("ORA-12541: TNS:no listener"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();

    // Unknown APIError in English
    rerender(
      <I18nProvider>
        <ErrorState
          error={
            new APIError(502, "brand_new_server_code", "Upstream gateway failed")
          }
          retry={retry}
        />
      </I18nProvider>,
    );
    expect(
      screen.getByText("Something went wrong while completing this request."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Upstream gateway failed")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();

    // Plain Error in English
    rerender(
      <I18nProvider>
        <ErrorState error={new Error("Local render failure")} retry={retry} />
      </I18nProvider>,
    );
    expect(screen.getByText("Local render failure")).toBeInTheDocument();
    unmount();

    // Traditional Chinese: string, known APIError, unknown APIError with detail, plain Error
    localStorage.setItem("glm.language", "zh-Hant");
    const { rerender: rerenderZh } = render(
      <I18nProvider>
        <ErrorState error="此引用已無法使用" retry={retry} />
      </I18nProvider>,
    );
    expect(
      screen.getByText("此引用已無法使用"),
    ).toBeInTheDocument();

    rerenderZh(
      <I18nProvider>
        <ErrorState
          error={
            new APIError(
              403,
              "insufficient_scope",
              "A valid owner token is required",
            )
          }
          retry={retry}
        />
      </I18nProvider>,
    );
    expect(
      screen.getByText("目前的工作階段沒有執行此操作的權限。"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("A valid owner token is required"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "重試" }),
    ).not.toBeInTheDocument();

    rerenderZh(
      <I18nProvider>
        <ErrorState
          error={
            new APIError(502, "brand_new_server_code", "Upstream gateway failed")
          }
          retry={retry}
        />
      </I18nProvider>,
    );
    expect(
      screen.getByText("處理此請求時發生問題。"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Upstream gateway failed")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重試" })).toBeInTheDocument();

    rerenderZh(
      <I18nProvider>
        <ErrorState error={new Error("本機繪製錯誤")} retry={retry} />
      </I18nProvider>,
    );
    expect(screen.getByText("本機繪製錯誤")).toBeInTheDocument();
  });
});

describe("ErrorBoundary panel containment", () => {
  it("isolates a crashed viewer from notes and other panels, preserves sibling caches on reload with the fault in place, resets on source change, and leaves a close escape hatch", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const badSource = makeSource("Corrupt Source", "text", "bad", {
      id: "src-bad",
      status: "ready",
      current_version: 1,
    });
    const goodSource = makeSource("Healthy Source", "text", "Good body text", {
      id: "src-good",
      status: "ready",
      current_version: 1,
    });
    vi.spyOn(sessionAPI, "get").mockResolvedValue({
      authenticated: true,
      auth_disabled: false,
      actor: "user:owner",
      scopes: ["read", "write"],
      notebook: null,
    });
    vi.spyOn(notebookAPI, "get").mockResolvedValue(data("urban").notebook);
    vi.spyOn(sourceAPI, "list").mockResolvedValue([badSource, goodSource]);
    vi.spyOn(sourceAPI, "get").mockImplementation(async (_nb, id) =>
      id === "src-bad" ? badSource : goodSource,
    );
    vi.spyOn(sourceAPI, "versions").mockResolvedValue({
      items: [
        {
          version: 1,
          content_sha256: "h",
          extractor: "text",
          char_count: 14,
          token_estimate: 5,
          created_at: "2026-01-01T00:00:00Z",
          is_current: true,
        },
      ],
    });
    const contentSpy = vi
      .spyOn(sourceAPI, "content")
      .mockImplementation(async (_nb, id) => {
        if (id === "src-bad") {
          return {
            source_id: "src-bad",
            version: 1,
            start: 0,
            end: 10,
            total_chars: 10,
            text: null as unknown as string,
            structure: null,
          };
        }
        return {
          source_id: "src-good",
          version: 1,
          start: 0,
          end: 14,
          total_chars: 14,
          text: "Good body text",
          structure: null,
        };
      });
    vi.spyOn(chatAPI, "threads").mockResolvedValue([]);
    vi.spyOn(chatAPI, "notebookModels").mockResolvedValue({
      items: [],
      defaults: {},
    });
    vi.spyOn(notesAPI, "list").mockResolvedValue({
      items: [],
      next_cursor: null,
    });
    vi.spyOn(notesAPI, "config").mockResolvedValue({ public_url: "" });

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <ThemeProvider>
          <I18nProvider>
            <Tooltip.Provider>
              <Workspace nb="urban" />
            </Tooltip.Provider>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );

    // Wait for Sources and Notes to populate their caches
    await screen.findByText("Corrupt Source");
    expect(qc.getQueryData(["sources", "urban"])).toBeDefined();
    expect(qc.getQueryData(["threads", "urban"])).toBeDefined();

    // Open the corrupt source whose data makes Viewer throw
    fireEvent.click(screen.getByText("Corrupt Source"));
    await screen.findByText("This panel encountered an unexpected error");

    // Leave the fault in place and press "Reload this panel"
    contentSpy.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Reload this panel" }));

    // Other panels' caches must NOT be wiped when reloading the Viewer panel
    expect(qc.getQueryData(["sources", "urban"])).toBeDefined();
    expect(qc.getQueryData(["threads", "urban"])).toBeDefined();
    await vi.waitFor(() => {
      expect(contentSpy).toHaveBeenCalledWith(
        "urban",
        "src-bad",
        1,
        0,
        14,
        expect.anything(),
      );
    });
    await screen.findByText("This panel encountered an unexpected error");

    // Choosing another source resets the boundary and renders the healthy source
    fireEvent.click(screen.getByText("Healthy Source"));
    await screen.findByText("Good body text");
    expect(
      screen.queryByText("This panel encountered an unexpected error"),
    ).not.toBeInTheDocument();

    // Re-open the corrupt source, press Reload with fault in place, then get out via Close button outside the crashed subtree
    fireEvent.click(screen.getByText("Corrupt Source"));
    await screen.findByText("This panel encountered an unexpected error");
    fireEvent.click(screen.getByRole("button", { name: "Reload this panel" }));
    await screen.findByText("This panel encountered an unexpected error");

    const closeBtn = screen.getByRole("button", { name: "Close" });
    fireEvent.click(closeBtn);
    expect(
      screen.queryByText("This panel encountered an unexpected error"),
    ).not.toBeInTheDocument();
    expect(location.search).not.toContain("source=src-bad");
    spy.mockRestore();
  });
});

describe("cancelled and failed answer cleanup", () => {
  it("retains old warning strings beside structured details without matching prose", () => {
    expect(formatAnswerWarnings({warnings: ["Older warning", "New warning"], warning_details: [{code: "invalid_metadata", detail: "New warning"}]}, key => key)).toEqual(["Older warning", "chat.warnInvalidMetadata"]);
    expect(formatAnswerWarnings({warnings: ["invalid_metadata"]}, key => key)).toEqual(["invalid_metadata"]);
    expect(formatAnswerWarnings({warning_details: [{code: "future_warning", detail: "Future detail 😀𠮷"}]}, key => key)).toEqual(["Future detail 😀𠮷"]);
  });
  function renderChatWithMessage(message: Message) {
    const d = data("test");
    const thread = {
      id: message.thread_id,
      title: "Thread",
      message_count: 1,
      created_at: message.created_at,
      updated_at: message.created_at,
      last_message_preview: null,
    };
    vi.spyOn(notebookAPI, "get").mockResolvedValue(d.notebook);
    vi.spyOn(sourceAPI, "list").mockResolvedValue([]);
    vi.spyOn(chatAPI, "threads").mockResolvedValue([thread]);
    vi.spyOn(chatAPI, "notebookModels").mockResolvedValue({
      items: [],
      defaults: {},
    });
    vi.spyOn(chatAPI, "messages").mockResolvedValue([message]);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <I18nProvider>
          <Tooltip.Provider>
            <Chat nb="test" openSource={() => {}} />
          </Tooltip.Provider>
        </I18nProvider>
      </QueryClientProvider>,
    );
  }

  it("hides evidence verdict, gap, and warnings on cancelled and failed answers with no text, preserves model-written ASCII gaps in zh-Hant, and translates warnings by code", async () => {
    localStorage.setItem("glm.language", "zh-Hant");
    renderChatWithMessage({
      ...makeMessage(""),
      status: "cancelled",
      evidence: "none",
      gap: "No matching passages",
      gap_code: "insufficient_evidence",
      warnings: ["Model did not return valid answer metadata"],
      warning_details: [
        {
          code: "invalid_metadata",
          detail: "Model did not return valid answer metadata",
        },
      ],
    } as never);
    await screen.findByText("已停止");
    expect(screen.queryByText("來源中找不到")).not.toBeInTheDocument();
    expect(screen.queryByText("No matching passages")).not.toBeInTheDocument();
    expect(
      screen.queryByText("原始來源不足以支持完整回答。"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("模型未傳回有效的回答中繼資料"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Model did not return valid answer metadata/),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "再次提問" }),
    ).toBeInTheDocument();
    cleanup();

    // Failed answer hides evidence verdict, gap, and warnings, and translates model_rate_limited with secondary detail
    renderChatWithMessage({
      ...makeMessage(""),
      status: "failed",
      evidence: "none",
      gap: "No matching passages",
      gap_code: "insufficient_evidence",
      warnings: ["Model did not return valid answer metadata"],
      warning_details: [
        {
          code: "invalid_metadata",
          detail: "Model did not return valid answer metadata",
        },
      ],
      error: {
        code: "model_rate_limited",
        detail: "Rate limit exceeded; retry after 30s",
      },
    } as never);
    await screen.findByText("模型已達速率限制，請稍後再試。");
    expect(
      screen.getByText("Rate limit exceeded; retry after 30s"),
    ).toBeInTheDocument();
    expect(screen.queryByText("來源中找不到")).not.toBeInTheDocument();
    expect(screen.queryByText("No matching passages")).not.toBeInTheDocument();
    expect(
      screen.queryByText("原始來源不足以支持完整回答。"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("模型未傳回有效的回答中繼資料"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Model did not return valid answer metadata/),
    ).not.toBeInTheDocument();
    cleanup();

    // Completed answer in zh-Hant keeps model-written ASCII gap as-is and translates all warning codes
    renderChatWithMessage({
      ...makeMessage("2023 revenue was $10M [1]."),
      status: "completed",
      evidence: "partial",
      gap: "The sources do not cover 2024 revenue.",
      warnings: [
        "Model output was truncated by its token limit",
        "Left invalid citation [9] as text",
        "Model did not return valid answer metadata",
      ],
      warning_details: [
        {
          code: "output_truncated",
          detail: "Model output was truncated by its token limit",
        },
        {
          code: "invalid_citation",
          detail: "Left invalid citation [9] as text",
          marker: 9,
        },
        {
          code: "invalid_metadata",
          detail: "Model did not return valid answer metadata",
        },
      ],
    } as never);
    await screen.findByText("The sources do not cover 2024 revenue.");
    expect(
      screen.queryByText("原始來源不足以支持完整回答。"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("回答因達到輸出上限而被截斷"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("已將無效的引用 [9] 保留為純文字"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("模型未傳回有效的回答中繼資料"),
    ).toBeInTheDocument();
    cleanup();

    // Pages translates warnings by code, keeps model-written ASCII gap, and hides verdict/gap/warnings/suggestions on cancelled or failed pages
    vi.spyOn(pagesAPI, "status").mockResolvedValue({
      available: true,
      reason: null,
      png_available: false,
    });
    vi.spyOn(pagesAPI, "list").mockResolvedValue([
      {
        id: "m-page",
        thread_id: "t-page",
        title: "Saved Revenue Page",
        created_at: "2026-01-01T00:00:00Z",
      },
      {
        id: "m-page-cancelled",
        thread_id: "t-page",
        title: "Cancelled Revenue Page",
        created_at: "2026-01-01T00:01:00Z",
      },
    ]);
    vi.spyOn(pagesAPI, "get").mockImplementation(async (_nb, id) => {
      if (id === "m-page-cancelled") {
        return {
          ...makeMessage("Stopped page body"),
          id: "m-page-cancelled",
          thread_id: "t-page",
          format: "markdown",
          status: "cancelled",
          evidence: "none",
          gap: "No matching passages",
          gap_code: "insufficient_evidence",
          suggestions: ["Follow-up question?"],
          warnings: ["Model did not return valid answer metadata"],
          warning_details: [
            {
              code: "invalid_metadata",
              detail: "Model did not return valid answer metadata",
            },
          ],
        } as never;
      }
      return {
        ...makeMessage("Plain fallback body"),
        id: "m-page",
        thread_id: "t-page",
        format: "markdown",
        status: "completed",
        evidence: "partial",
        gap: "The sources do not cover 2024 revenue.",
        warnings: ["Model did not return valid answer metadata"],
        warning_details: [
          {
            code: "invalid_metadata",
            detail: "Model did not return valid answer metadata",
          },
        ],
      } as never;
    });
    const qcPages = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qcPages}>
        <ThemeProvider>
          <I18nProvider>
            <Pages nb="test" />
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("Saved Revenue Page");
    fireEvent.change(screen.getByLabelText("已儲存的頁面"), {
      target: { value: "m-page" },
    });
    await screen.findByText("The sources do not cover 2024 revenue.");
    expect(
      screen.getByText("模型未傳回有效的回答中繼資料"),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("已儲存的頁面"), {
      target: { value: "m-page-cancelled" },
    });
    await screen.findByText("Stopped page body");
    expect(screen.getByText("已停止產生回答")).toBeInTheDocument();
    expect(screen.queryByText("來源中找不到")).not.toBeInTheDocument();
    expect(screen.queryByText("No matching passages")).not.toBeInTheDocument();
    expect(
      screen.queryByText("原始來源不足以支持完整回答。"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("模型未傳回有效的回答中繼資料"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Follow-up question?")).not.toBeInTheDocument();
    cleanup();

    vi.spyOn(jobAPI, "list").mockResolvedValue([
      {
        id: "job-1",
        kind: "source.ingest",
        state: "running",
        progress: { stage: "embed", fraction: 0.5 },
        last_error: "Worker lease expired",
        waiting_for_worker: false,
        created_at: "2026-01-01T00:00:00Z",
      } as never,
    ]);
    const qcJobs = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qcJobs}>
        <I18nProvider>
          <Activity nb="test" />
        </I18nProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("來源匯入");
    expect(screen.getByText("階段: 建立向量索引")).toBeInTheDocument();
    expect(screen.getByText("背景工作執行失敗")).toBeInTheDocument();
    expect(screen.getByText("Worker lease expired")).toBeInTheDocument();
    cleanup();

    // Every server @job_handler kind and progress stage has en and zh-Hant locale entries
    const enActivity = JSON.parse(
      fs.readFileSync(
        path.resolve(__dirname, "../src/features/activity/locales/en.json"),
        "utf-8",
      ),
    ) as Record<string, string>;
    const zhActivity = JSON.parse(
      fs.readFileSync(
        path.resolve(__dirname, "../src/features/activity/locales/zh-Hant.json"),
        "utf-8",
      ),
    ) as Record<string, string>;
    const serverJobKinds = new Set<string>(["channel.notify"]);
    const serverJobStages = new Set<string>(["complete"]);
    for (const dir of [
      path.resolve(__dirname, "../../server/src/glm/jobs/handlers"),
      path.resolve(__dirname, "../../server/src/glm/learn"),
    ]) {
      for (const entry of fs.readdirSync(dir)) {
        if (!entry.endsWith(".py")) continue;
        const py = fs.readFileSync(path.join(dir, entry), "utf-8");
        for (const m of py.matchAll(/@job_handler\("([^"]+)"\)/g)) {
          serverJobKinds.add(m[1]);
        }
        for (const m of py.matchAll(/"stage":\s*"([^"]+)"/g)) {
          serverJobStages.add(m[1]);
        }
      }
    }
    for (const kind of serverJobKinds) {
      expect(enActivity[`activity.kind.${kind}`]).toBeTruthy();
      expect(zhActivity[`activity.kind.${kind}`]).toBeTruthy();
    }
    for (const stage of serverJobStages) {
      expect(enActivity[`activity.stage.${stage}`]).toBeTruthy();
      expect(zhActivity[`activity.stage.${stage}`]).toBeTruthy();
    }

    render(
      <I18nProvider>
        <ErrorState error={new TypeError("Load failed")} retry={() => {}} />
      </I18nProvider>,
    );
    expect(
      screen.getByText("網路連線中斷，請檢查連線後重試。"),
    ).toBeInTheDocument();
  });
});

describe("failed source confirmation, fallback detail, and include switch", () => {
  it("keeps include switch for failed sources with a readable version, shows fallback detail when status_detail is null, and confirms before Remove", async () => {
    const neverIngested = {
      ...makeSource("Broken upload"),
      id: "src-failed-0",
      status: "failed" as const,
      status_detail: null,
      current_version: 0,
      stats: { char_count: 0, token_estimate: 0, chunk_count: 0, raw_bytes: 0 },
    };
    const refreshFailed = {
      ...makeSource("Refresh failed URL"),
      id: "src-failed-1",
      kind: "url" as const,
      status: "failed" as const,
      status_detail: "HTTP 503 · Service unavailable",
      current_version: 1,
      stats: {
        char_count: 420,
        token_estimate: 100,
        chunk_count: 2,
        raw_bytes: 512,
      },
    };
    vi.spyOn(sourceAPI, "list").mockResolvedValue([
      neverIngested,
      refreshFailed,
    ]);
    const deleteSpy = vi
      .spyOn(sourceAPI, "delete")
      .mockResolvedValue(undefined);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <I18nProvider>
          <Tooltip.Provider>
            <Sources nb="test" openSource={() => {}} />
          </Tooltip.Provider>
        </I18nProvider>
      </QueryClientProvider>,
    );

    await screen.findByText("Broken upload");
    // Null status_detail shows translated fallback
    expect(screen.getByText("Processing failed")).toBeInTheDocument();
    // Failed action buttons sit inside .source-body so they do not crush the title column
    expect(
      screen.getAllByRole("button", { name: "Remove" })[0].closest(".source-body"),
    ).not.toBeNull();
    // Failed source with readable version retains include switch
    expect(
      screen.getByRole("switch", {
        name: "Include Refresh failed URL in answers",
      }),
    ).toBeInTheDocument();

    // Clicking Remove opens confirmation dialog rather than deleting immediately
    const removeButtons = screen.getAllByRole("button", { name: "Remove" });
    fireEvent.click(removeButtons[0]);
    expect(deleteSpy).not.toHaveBeenCalled();
    expect(
      screen.getByText(
        "Archive this source? Existing citations retain their history.",
      ),
    ).toBeInTheDocument();

    // Cancel closes the dialog without deleting
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(deleteSpy).not.toHaveBeenCalled();

    // Remove + Confirm deletes
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[0]);
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(deleteSpy).toHaveBeenCalledWith("test", "src-failed-0", false);
  });
});

describe("fleet starting state reconciliation and failure display", () => {
  it("obeys a terminal server poll during a pending start and expires polling while STARTING remains", async () => {
    vi.spyOn(sessionAPI, "get").mockResolvedValue({ authenticated: true, auth_disabled: false, actor: "user:owner", notebook: null, scopes: ["read"] });
    vi.spyOn(notebookAPI, "storage").mockResolvedValue({});
    vi.spyOn(notebookAPI, "cloudProfiles").mockResolvedValue([]);
    const database = { slug: "field", title: "Field", state: "unreachable" as const, cloud_state: "STOPPED", counts: {}, schema_version: 0 };
    const list = vi.spyOn(notebookAPI, "list").mockResolvedValue([database]);
    let finish!: () => void;
    vi.spyOn(notebookAPI, "cloudStart").mockImplementation(() => new Promise((resolve) => { finish = () => resolve({} as never); }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(<QueryClientProvider client={client}><I18nProvider><Notebooks /></I18nProvider></QueryClientProvider>);
    await screen.findByRole("button", { name: "Start" });
    vi.useFakeTimers();
    try {
      fireEvent.click(screen.getByRole("button", { name: "Start" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(5001); });
      expect(list.mock.calls.length).toBeGreaterThan(1);
      expect(screen.getByRole("button", { name: "Start" })).toBeEnabled();
      expect(screen.getByText("Stopped")).toBeInTheDocument();
      const calls = list.mock.calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(15001); });
      expect(list.mock.calls.length).toBe(calls);
      await act(async () => { finish(); });
      view.unmount();
      client.clear();
    } finally { vi.useRealTimers(); }

    sessionStorage.clear();
    list.mockResolvedValue([{ ...database, cloud_state: "STARTING" }]);
    const client2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // The clock is replaced before the screen mounts: the expiry check is an interval created by
    // an effect, and one created on the real clock would never see the sixteen simulated minutes.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const view2 = render(<QueryClientProvider client={client2}><I18nProvider><Notebooks /></I18nProvider></QueryClientProvider>);
    try {
      await screen.findByText("Starting");
      for (let minute = 0; minute < 16; minute += 1) {
        await act(async () => { await vi.advanceTimersByTimeAsync(60 * 1000); });
      }
      expect(screen.getByText("Starting")).toBeInTheDocument();
      expect(screen.getByText("Cloud start timed out. Check the database state before retrying.")).toBeInTheDocument();
      const calls = list.mock.calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(30001); });
      expect(list.mock.calls.length).toBe(calls);
    } finally { view2.unmount(); client2.clear(); vi.useRealTimers(); }
  });

  it("reconciles server state after 504 timeout, reload during failed start, /cloud reaching AVAILABLE, and zh-Hant failed start", async () => {
    vi.spyOn(sessionAPI, "get").mockResolvedValue({
      authenticated: true,
      auth_disabled: false,
      actor: "user:owner",
      notebook: null,
      scopes: ["read", "write", "jobs", "tokens"],
    });
    vi.spyOn(notebookAPI, "storage").mockResolvedValue({});
    vi.spyOn(notebookAPI, "cloudProfiles").mockResolvedValue([
      {
        profile: "DEFAULT",
        tenancy_id: "ocid1.tenancy.oc1..x",
        tenancy_name: "demo",
        home_region: "ap-tokyo-1",
        eligible_26ai: true,
        eligibility_source: "service",
        free_used: 1,
        free_available: 1,
        free_limit: 2,
        error: null,
      },
    ]);

    // Scenario A: 504 cloud_start_timeout followed by server reverting to STOPPED
    let serverCloudState: string | null = "STOPPED";
    vi.spyOn(notebookAPI, "list").mockImplementation(async () => [
      {
        slug: "field",
        title: "Field study",
        icon: null,
        state: "unreachable" as const,
        schema_version: 0,
        error: "Database stopped",
        cloud_state: serverCloudState,
        cloud_notice: "Database stopped; run glm cloud start field",
      },
    ]);
    vi.spyOn(notebookAPI, "cloudStart").mockRejectedValueOnce(
      new APIError(
        504,
        "cloud_start_timeout",
        "Timed out waiting for AVAILABLE; check cloud status before retrying",
      ),
    );

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <I18nProvider>
          <Notebooks />
        </I18nProvider>
      </QueryClientProvider>,
    );

    const startBtn = await screen.findByRole("button", { name: "Start" });
    fireEvent.click(startBtn);

    // Server remained STOPPED after 504: show the localized timeout and re-enable Start.
    await screen.findByText(
      "Cloud start timed out. Check the database state before retrying.",
    );
    expect(
      screen.getByRole("button", { name: "Start" }),
    ).not.toBeDisabled();
    unmount();

    // A reload keeps a known command failure, without inferring it from registry prose.
    sessionStorage.clear();
    localStorage.setItem("glm.language", "zh-Hant");
    sessionStorage.setItem("glm.cloud.starting.field", String(Date.now()));
    sessionStorage.setItem("glm.cloud.error.field", JSON.stringify({ status: 409, code: "cloud_start_failed", message: "Cannot start a database in PROVISIONING", ts: Date.now() }));
    serverCloudState = "STOPPED";
    vi.spyOn(notebookAPI, "list").mockResolvedValue([
      {
        slug: "field",
        title: "Field study",
        icon: null,
        state: "unreachable" as const,
        schema_version: 0,
        error: "Cannot start a database in PROVISIONING",
        cloud_state: "STOPPED",
        cloud_notice: "Database stopped; run glm cloud start field",
      },
    ]);

    const client2 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: unmount2 } = render(
      <QueryClientProvider client={client2}>
        <I18nProvider>
          <Notebooks />
        </I18nProvider>
      </QueryClientProvider>,
    );

    await screen.findByRole("button", { name: "啟動" });
    expect(screen.getByText("無法啟動雲端資料庫。")).toBeInTheDocument();
    expect(
      screen.queryByText("Cannot start a database in PROVISIONING"),
    ).not.toBeInTheDocument();
    unmount2();

    // Scenario C: /cloud with stale startingSlugs when database is AVAILABLE
    localStorage.setItem("glm.language", "en");
    sessionStorage.setItem("glm.cloud.starting.field", String(Date.now()));
    vi.spyOn(notebookAPI, "cloudDatabases").mockResolvedValue([
      {
        id: "ocid1.autonomousdatabase.oc1..field",
        compartment_id: "ocid1.tenancy.oc1..x",
        display_name: "google-lm-field",
        db_name: "GLMFIELD",
        db_version: "26ai",
        lifecycle_state: "AVAILABLE",
        is_free_tier: true,
        tags: { "google-lm-slug": "field" },
        etag: "1",
        stops_at: null,
        deletes_at: null,
        maintenance_begin: null,
        maintenance_end: null,
        profile: "DEFAULT",
        region: "ap-tokyo-1",
        registered_slug: "field",
        storage_used_bytes: 104857600,
        storage_error: null,
        notices: [],
      },
    ]);

    const client3 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client3}>
        <I18nProvider>
          <CloudFleet />
        </I18nProvider>
      </QueryClientProvider>,
    );

    await screen.findByRole("link", { name: "Open" });
    expect(screen.getByText("Available")).toBeInTheDocument();
    expect(screen.queryByText("Starting")).not.toBeInTheDocument();
  });
});

describe("fleet unknown values, OCI lifecycle state labels, and cloud error states", () => {
  it("renders unknown slot/source counts, all OCI lifecycle states, structured stop reason, and distinct cloud errors in en and zh-Hant", async () => {
    vi.spyOn(sessionAPI, "get").mockResolvedValue({
      authenticated: true,
      auth_disabled: false,
      actor: "user:owner",
      notebook: null,
      scopes: ["read", "write", "jobs", "tokens"],
    });
    vi.spyOn(notebookAPI, "storage").mockResolvedValue({});
    vi.spyOn(notebookAPI, "list").mockResolvedValue([
      {
        slug: "archive",
        title: "Research archive",
        icon: null,
        state: "unreachable" as const,
        schema_version: 0,
        counts: {},
        error: "Database stopped",
        cloud_state: "STOPPED",
        cloud_notice: "",
        cloud_stop_reason: "manual",
        cloud_deletes_at: "2027-02-08T00:00:00Z",
      } as never,
    ]);
    vi.spyOn(notebookAPI, "cloudProfiles").mockResolvedValue([
      {
        profile: "unknown-slots",
        tenancy_id: "ocid1.tenancy.oc1..u",
        tenancy_name: "Lab U",
        home_region: "ap-tokyo-1",
        eligible_26ai: true,
        eligibility_source: "service",
        free_used: null,
        free_available: null,
        free_limit: 2,
        error: null,
      },
      {
        profile: "custom-limit",
        tenancy_id: "ocid1.tenancy.oc1..c",
        tenancy_name: "Lab C",
        home_region: "us-sanjose-1",
        eligible_26ai: true,
        eligibility_source: "service",
        free_used: 1,
        free_available: 3,
        free_limit: 4,
        error: null,
      } as never,
    ]);

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <I18nProvider>
          <Notebooks />
        </I18nProvider>
      </QueryClientProvider>,
    );

    await screen.findByText("Research archive");
    // Stopped database with unknown counts shows "Sources unknown", never "0 sources"
    expect(screen.getByText("Sources unknown")).toBeInTheDocument();
    expect(screen.queryByText("0 sources")).not.toBeInTheDocument();
    // Structured cloud_stop_reason="manual" shows manual stop message even when cloud_notice is empty
    expect(
      screen.getByText(/Stopped manually with glm cloud stop/),
    ).toBeInTheDocument();

    // Open Add a notebook modal to check null slots and server-provided slot limit
    fireEvent.click(screen.getByRole("button", { name: "Add a notebook" }));
    expect(
      screen.getByText(
        "unknown-slots (ap-tokyo-1): free slot count unavailable",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "custom-limit (us-sanjose-1): 3 free slot(s) available (1 of 4 used)",
      ),
    ).toBeInTheDocument();
    unmount();

    // /cloud lifecycle states, null slots, maintenance end, and storage_error_code
    vi.spyOn(notebookAPI, "cloudDatabases").mockImplementation(
      async (profile?: string) =>
        profile === "unknown-slots"
          ? [
              {
                id: "db-maint",
                compartment_id: "c",
                display_name: "google-lm-maint",
                db_name: "GLMMAINT",
                db_version: "26ai",
                lifecycle_state: "MAINTENANCE_IN_PROGRESS",
                is_free_tier: true,
                tags: {},
                etag: "1",
                stops_at: null,
                deletes_at: null,
                maintenance_begin: "2026-11-16T04:00:00Z",
                maintenance_end: "2026-11-16T06:00:00Z",
                profile: "unknown-slots",
                region: "ap-tokyo-1",
                registered_slug: null,
                storage_used_bytes: null,
                storage_error:
                  "Not registered; cloud API does not report free-tier storage use",
                storage_error_code: "unregistered",
                notices: [],
              } as never,
              {
                id: "db-attn",
                compartment_id: "c",
                display_name: "google-lm-attn",
                db_name: "GLMATTN",
                db_version: "26ai",
                lifecycle_state: "AVAILABLE_NEEDS_ATTENTION",
                is_free_tier: true,
                tags: {},
                etag: "2",
                stops_at: null,
                deletes_at: null,
                maintenance_begin: null,
                maintenance_end: null,
                profile: "unknown-slots",
                region: "ap-tokyo-1",
                registered_slug: "attn",
                storage_used_bytes: null,
                storage_error: "SQL storage statistics unavailable",
                storage_error_code: "unavailable",
                notices: [],
              } as never,
            ]
          : [],
    );

    const client2 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: unmount2 } = render(
      <QueryClientProvider client={client2}>
        <I18nProvider>
          <CloudFleet />
        </I18nProvider>
      </QueryClientProvider>,
    );

    await screen.findByText("google-lm-maint");
    expect(screen.getByText("Free slots unknown")).toBeInTheDocument();
    expect(
      screen.getByText("1 used · 3 of 4 free slots available"),
    ).toBeInTheDocument();
    expect(screen.getByText("Maintenance")).toBeInTheDocument();
    expect(screen.getByText("Needs attention")).toBeInTheDocument();
    expect(
      screen.queryByText(/state\.maintenance_in_progress/),
    ).not.toBeInTheDocument();
    unmount2();

    // Broken OCI config (503 cloud_config_invalid) renders ErrorState with retry, not "No cloud accounts configured"
    vi.spyOn(notebookAPI, "cloudProfiles").mockRejectedValueOnce(
      new APIError(
        503,
        "cloud_config_invalid",
        "Cannot parse OCI config; check its format and permissions",
      ),
    );
    const client3 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: unmount3 } = render(
      <QueryClientProvider client={client3}>
        <I18nProvider>
          <CloudFleet />
        </I18nProvider>
      </QueryClientProvider>,
    );
    await screen.findByText(
      "The Oracle Cloud configuration file on the server could not be read.",
    );
    expect(
      screen.queryByText("No cloud accounts configured"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
    unmount3();

    // Missing OCI SDK in zh-Hant shows translated SDK installation guidance
    localStorage.setItem("glm.language", "zh-Hant");
    vi.spyOn(notebookAPI, "cloudProfiles").mockRejectedValueOnce(
      new APIError(
        503,
        "cloud_sdk_missing",
        "Install cloud support: uv sync --extra cloud (or pip install google-lm[cloud])",
      ),
    );
    const client4 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client4}>
        <I18nProvider>
          <CloudFleet />
        </I18nProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("尚未安裝雲端 SDK");
    expect(screen.getByText(/uv sync --extra cloud/)).toBeInTheDocument();
  });
});

describe("session expiry on write, failed session check, and required read scope", () => {
  it("checks session once on a 401 write, shows SignIn while keeping unsaved note text, saves after re-auth, shows cannot reach server on failed session check, and locks read scope on token creation", async () => {
    // Load the real editor before timing the session and autosave interactions.
    await import("../src/features/notes-editor/NoteEditor");
    let authenticated = true;
    const sessionGetSpy = vi.spyOn(sessionAPI, "get").mockImplementation(async () => ({
      authenticated,
      auth_disabled: false,
      actor: authenticated ? "token:rw" : null,
      scopes: authenticated ? ["read", "write"] : [],
      notebook: authenticated ? "urban" : null,
    }));
    vi.spyOn(sessionAPI, "signIn").mockImplementation(async () => {
      authenticated = true;
      return {
        authenticated: true,
        auth_disabled: false,
        actor: "token:rw2",
        scopes: ["read", "write"],
        notebook: "urban",
      };
    });
    vi.spyOn(notebookAPI, "get").mockResolvedValue(data("urban").notebook);
    const existingNote = {
      id: "note-1",
      title: "Field Log",
      text: "Initial paragraph",
      base_version: 1,
      revision: "rev-1",
      metadata: {},
      provenance: "original" as const,
      updated_at: new Date().toISOString(),
      status: "ready",
    };
    vi.spyOn(notesAPI, "list").mockResolvedValue({
      items: [{ ...existingNote, current_version: 1 }],
      next_cursor: null,
    });
    vi.spyOn(notesAPI, "get").mockImplementation(async () => existingNote);
    const saveSpy = vi
      .spyOn(notesAPI, "save")
      .mockImplementation(async (_nb, _base, text, title) => {
        if (!authenticated) {
          throw await responseError(401, "unauthorized", "Token has been revoked");
        }
        existingNote.text = text;
        existingNote.title = title ?? "";
        existingNote.base_version += 1;
        existingNote.revision = `rev-${existingNote.base_version}`;
        return { ...existingNote };
      });

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount } = render(
      <QueryClientProvider client={qc}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <Notes nb="urban" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );

    // Open note and switch to Markdown mode to type directly
    fireEvent.click(await screen.findByText("Field Log"));
    fireEvent.click(
      await screen.findByRole("button", { name: /^Markdown$/ }),
    );
    const bodyInput = await screen.findByLabelText("Note content");

    // Revoke token while holder types
    authenticated = false;
    sessionGetSpy.mockClear();
    fireEvent.change(bodyInput, {
      target: { value: "Typed while token was revoked" },
    });

    // Wait for autosave 401 -> single session check -> SignIn form shown
    const tokenInput = await screen.findByLabelText(
      "Access token",
      {},
      { timeout: 3000 },
    );
    expect(sessionGetSpy).toHaveBeenCalledTimes(1);

    // Sign in again -> unsaved text is still in the note editor and gets saved
    fireEvent.change(tokenInput, { target: { value: "fresh-token" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    const restoredBody = await screen.findByLabelText(
      "Note content",
      {},
      { timeout: 3000 },
    );
    expect((restoredBody as HTMLTextAreaElement).value).toBe(
      "Typed while token was revoked",
    );
    await vi.waitFor(() => {
      expect(saveSpy).toHaveBeenCalledWith(
        "urban",
        expect.objectContaining({ id: "note-1" }),
        "Typed while token was revoked",
        "Field Log",
        expect.any(Boolean),
      );
      expect(existingNote.text).toBe("Typed while token was revoked");
    });
    unmount();

    // Failed session check after a 401 notebook read shows "Cannot reach the server" with retry, never "cannot be opened"
    let checkCall = 0;
    sessionGetSpy.mockImplementation(async () => {
      checkCall += 1;
      if (checkCall === 1) {
        return {
          authenticated: true,
          auth_disabled: false,
          actor: "token:rw",
          scopes: ["read", "write"],
          notebook: "urban",
        };
      }
      throw new TypeError("Failed to fetch");
    });
    vi.spyOn(notebookAPI, "get").mockImplementationOnce(async () => { throw await responseError(401, "unauthorized", "Token has been revoked"); });
    const qc2 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: unmount2 } = render(
      <QueryClientProvider client={qc2}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <div>Workspace body</div>
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText(
      /Cannot reach the server\. Check your connection and try again\./,
    );
    expect(
      screen.queryByText("This notebook cannot be opened from this session"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
    unmount2();

    // Token creation locks "read" scope on
    vi.spyOn(sessionAPI, "get").mockResolvedValue({
      authenticated: true,
      auth_disabled: false,
      actor: "user:owner",
      scopes: ["read", "write", "jobs", "tokens"],
      notebook: null,
    });
    vi.spyOn(notebookAPI, "stats").mockResolvedValue({
      total_bytes: 0,
      bytes_by_category: {},
      sources: {},
      chunks: 0,
      artifacts: 0,
      storage_bytes: 0,
      jobs: {},
    } as never);
    vi.spyOn(tokenAPI, "list").mockResolvedValue([]);
    const qc3 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc3}>
        <ThemeProvider>
          <I18nProvider>
            <Settings nb="urban" />
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Create token" }),
    );
    const readCheckbox = await screen.findByRole("checkbox", { name: "Read" });
    expect(readCheckbox).toBeChecked();
    expect(readCheckbox).toBeDisabled();
  });
});

describe("Studio progress codes", () => {
  it.each(["en", "zh-Hant"])("labels indexed map, compression, outline and section stages in %s", async (language) => {
    localStorage.setItem("glm.language", language);
    const stages = ["map:0:12", "compress:5", "outline", "section:4"];
    vi.spyOn(jobAPI, "list").mockResolvedValue(stages.map((stage, index) => ({
      id: `studio-${index}`, kind: "studio.generate", state: "running",
      progress: { stage }, attempts: 1, max_attempts: 3,
      created_at: "2026-06-01T10:00:00Z", updated_at: "2026-06-01T10:01:00Z",
    })) as never);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><I18nProvider><Activity nb="urban" /></I18nProvider></QueryClientProvider>);
    const labels = language === "en"
      ? ["Summarizing evidence", "Condensing source guides", "Planning the outline", "Writing section"]
      : ["彙整證據摘要", "精簡來源導讀", "規劃大綱", "撰寫章節內容"];
    for (const label of labels) expect(await screen.findByText(new RegExp(label))).toBeInTheDocument();
    for (const stage of stages.filter((value) => value.includes(":"))) expect(screen.queryByText(new RegExp(stage))).not.toBeInTheDocument();
  });
});

describe("server error code parity and retry rules", () => {
  it("matches every code the server and client transport can send, has no nonexistent codes, and offers retry only for transient failures", () => {
    const serverRoot = path.resolve(__dirname, "../../server/src/glm");
    const serverCodes = new Set<string>(JSON.parse(execFileSync("python3", [path.resolve(__dirname, "../scripts/server-error-codes.py"), serverRoot], {encoding: "utf-8"})));
    for (const code of ["http_error", "network_error", "upload_error", "upload_timeout", "stream_interrupted", "stream_unavailable"]) serverCodes.add(code);

    const enShell = JSON.parse(
      fs.readFileSync(
        path.resolve(__dirname, "../src/features/shell/locales/en.json"),
        "utf-8",
      ),
    ) as Record<string, string>;
    const zhShell = JSON.parse(
      fs.readFileSync(
        path.resolve(__dirname, "../src/features/shell/locales/zh-Hant.json"),
        "utf-8",
      ),
    ) as Record<string, string>;

    const clientMappedCodes = Object.keys(enShell)
      .filter((k) => k.startsWith("error.code."))
      .map((k) => k.slice("error.code.".length))
      .filter((code) => translateErrorCode(code, (k) => enShell[k] ?? "") !== null);

    expect(clientMappedCodes.sort()).toEqual([...serverCodes].sort());
    for (const code of serverCodes) {
      expect(translateErrorCode(code, (k) => enShell[k] ?? "")).toBeTruthy();
      expect(translateErrorCode(code, (k) => zhShell[k] ?? "")).toBeTruthy();
    }

    // Retry rules: retryable for network, 5xx, 429, 408/timeouts; non-retryable for 400, 401, 403, 404, 409, 413, 416, 422
    for (const status of [400, 401, 403, 404, 409, 413, 416, 422]) {
      expect(canRetryError(new APIError(status, "invalid_value", "Bad"))).toBe(
        false,
      );
    }
    for (const status of [0, 408, 429, 500, 502, 503, 504]) {
      expect(canRetryError(new APIError(status, "internal_error", "Err"))).toBe(
        true,
      );
    }
    expect(canRetryError(new TypeError("Load failed"))).toBe(true);
  });
});

describe("smaller things: token card stats failure, notes empty state, read-only page feedback, and CSS token check", () => {
  it("shows unknown and retry on a token card when stats fails, renders a single notes empty state for writers and readers, hides page feedback in read-only mode, and defines every --glm CSS token", async () => {
    // 1. Token session single card on / when stats fails
    vi.spyOn(sessionAPI, "get").mockResolvedValue({
      authenticated: true,
      auth_disabled: false,
      actor: "token:ro",
      scopes: ["read"],
      notebook: "urban",
    });
    vi.spyOn(notebookAPI, "get").mockResolvedValue(data("urban").notebook);
    const statsSpy = vi
      .spyOn(notebookAPI, "stats")
      .mockRejectedValueOnce(new APIError(503, "database_error", "Stats down"))
      .mockResolvedValue({
        bytes_by_category: {},
        total_bytes: 1048576,
        quota_bytes: 21474836480,
        sources_by_status: { ready: 4 },
        chunks: 12,
        vectors: 12,
        models: ["E5"],
      });

    const client1 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: unmount1 } = render(
      <QueryClientProvider client={client1}>
        <I18nProvider>
          <Notebooks />
        </I18nProvider>
      </QueryClientProvider>,
    );

    const card = (await screen.findByText("城市降溫 · Urban cooling")).closest(
      "article",
    )!;
    expect(card.textContent).toContain("Sources unknown");
    expect(card.textContent).toContain("Storage statistics unavailable");
    expect(card.textContent).not.toContain("0 sources");
    expect(card.textContent).not.toContain(
      "Storage available after initialization",
    );
    const cardRetry = card.querySelector("button");
    expect(cardRetry).not.toBeNull();
    expect(cardRetry?.textContent).toBe("Try again");
    fireEvent.click(cardRetry!);
    await screen.findByText("4 sources");
    expect(statsSpy).toHaveBeenCalledTimes(2);
    unmount1();

    // 2. Notes empty state: writer sees invitation once; reader sees reader empty state once
    vi.spyOn(notesAPI, "list").mockResolvedValue({
      items: [],
      next_cursor: null,
    });
    vi.spyOn(sessionAPI, "get").mockResolvedValue({
      authenticated: true,
      auth_disabled: false,
      actor: "token:rw",
      scopes: ["read", "write"],
      notebook: "urban",
    });
    const client2 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: unmount2 } = render(
      <QueryClientProvider client={client2}>
        <I18nProvider>
          <Notes nb="urban" />
        </I18nProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("A place for your thinking");
    expect(screen.getAllByText("A place for your thinking")).toHaveLength(1);
    unmount2();

    vi.spyOn(sessionAPI, "get").mockResolvedValue({
      authenticated: true,
      auth_disabled: false,
      actor: "token:ro",
      scopes: ["read"],
      notebook: "urban",
    });
    const client3 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    client3.setQueryData(["session"], {
      authenticated: true,
      auth_disabled: false,
      actor: "token:ro",
      scopes: ["read"],
      notebook: "urban",
    });
    const { unmount: unmount3 } = render(
      <QueryClientProvider client={client3}>
        <I18nProvider>
          <Notes nb="urban" />
        </I18nProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("No notes yet");
    expect(screen.queryByText("A place for your thinking")).not.toBeInTheDocument();
    expect(
      screen.getAllByText(
        "You can read and search notes here once they are added to this notebook.",
      ),
    ).toHaveLength(1);
    unmount3();

    // 3. Page block feedback omitted when feedback: false (read-only session)
    const renderedRo = renderPage({
      draft: "## Summary\nEvidence-backed point.",
      citations: {},
      options: {
        lang: "en",
        parentOrigin: "http://localhost:5173",
        feedback: false,
      },
    });
    expect(renderedRo.ok).toBe(true);
    if (renderedRo.ok) {
      expect(renderedRo.html).not.toContain('<div class="block-actions">');
      expect(renderedRo.html).not.toContain('data-feedback="useful"');
    }

    // 4. Every var(--glm-...) in web/src/**/*.css is defined in tokens.css
    const tokensText = fs.readFileSync(
      path.resolve(__dirname, "../src/styles/tokens.css"),
      "utf-8",
    );
    const definedTokens = new Set(
      [...tokensText.matchAll(/(--glm-[a-zA-Z0-9_-]+)\s*:/g)].map((m) => m[1]),
    );
    const undefinedTokens: string[] = [];
    const walkCss = (dir: string) => {
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) walkCss(full);
        else if (entry.name.endsWith(".css")) {
          const css = fs.readFileSync(full, "utf-8");
          for (const m of css.matchAll(/var\(\s*(--glm-[a-zA-Z0-9_-]+)/g)) {
            if (!definedTokens.has(m[1])) {
              undefinedTokens.push(`${path.basename(full)}:${m[1]}`);
            }
          }
        }
      }
    };
    walkCss(path.resolve(__dirname, "../src"));
    expect(undefinedTokens).toEqual([]);
  });
});

describe("startup timeout and cannot-start state", () => {
  it("shows a designed cannot-start state with retry when startup stalls instead of staying blank or loading forever", async () => {
    let calls = 0;
    vi.spyOn(sessionAPI, "get").mockImplementation(() => {
      calls += 1;
      if (calls === 1) {
        return new Promise(() => {});
      }
      return Promise.resolve({
        authenticated: false,
        auth_disabled: false,
        actor: null,
        scopes: [],
        notebook: null,
      });
    });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <I18nProvider>
          <ThemeProvider>
            <Tooltip.Provider>
              <Shell startupTimeoutMs={60} />
            </Tooltip.Provider>
          </ThemeProvider>
        </I18nProvider>
      </QueryClientProvider>,
    );

    await screen.findByText("Application could not start");
    const retryBtn = screen.getByRole("button", { name: "Try again" });
    fireEvent.click(retryBtn);
    await screen.findByLabelText("Access token");
    expect(calls).toBe(2);
  });
});

describe("archive, channels, and studio under round 3 rules", () => {
  const studioKinds = [
    { id: "briefing", label: "Briefing", view: "document", sections: ["s1"] },
    { id: "audio_overview", label: "Audio overview", view: "audio", sections: ["s1"] },
  ] as unknown as import("../src/features/studio/api").Kind[];
  it("shows designed token-scope states without sign-in prompts or remount loops on Archive, Channels, and Studio", async () => {
    const rwSession = {
      authenticated: true,
      auth_disabled: false,
      actor: "token:rw",
      scopes: ["read", "write"],
      notebook: "urban",
    };
    vi.spyOn(notebookAPI, "get").mockResolvedValue(data("urban").notebook);
    const archiveSpy = vi.spyOn(archiveAPI, "restoreState");
    const accountsSpy = vi.spyOn(channelAPI, "accounts");
    const bindingsSpy = vi.spyOn(channelAPI, "bindings");

    // 1. Archive with a non-owner rw token renders owner-only Empty state without calling restoreState or showing .error-state
    vi.spyOn(sessionAPI, "get").mockResolvedValue(rwSession);
    const qc1 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { container: c1, unmount: u1 } = render(
      <QueryClientProvider client={qc1}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <Archive nb="urban" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText(
      "Only the owner can download or restore archives. Sign in with the owner token.",
    );
    expect(c1.querySelector(".error-state")).toBeNull();
    expect(screen.queryByLabelText("Access token")).not.toBeInTheDocument();
    expect(archiveSpy).not.toHaveBeenCalled();
    u1();

    // 2. Channels with a non-owner rw token renders owner-only Empty state without calling accounts/bindings
    const qc2 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { container: c2, unmount: u2 } = render(
      <QueryClientProvider client={qc2}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <Channels nb="urban" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText(
      "Only the notebook owner can manage channels.",
    );
    expect(c2.querySelector(".error-state")).toBeNull();
    expect(screen.queryByLabelText("Access token")).not.toBeInTheDocument();
    expect(accountsSpy).not.toHaveBeenCalled();
    expect(bindingsSpy).not.toHaveBeenCalled();
    u2();

    // 3. Even if an owner-only endpoint returns 401 while the session is still authenticated, Shell does not unmount children in a loop
    let childMounts = 0;
    function OwnerGateProbe() {
      childMounts += 1;
      return <div data-testid="probe">Still mounted</div>;
    }
    const qc3 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u3 } = render(
      <QueryClientProvider client={qc3}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <OwnerGateProbe />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByTestId("probe");
    const mountsBefore = childMounts;
    // Simulate a 401 query error while sessionAPI.get still returns authenticated: true
    await qc3
      .fetchQuery({
        queryKey: ["owner-only-endpoint"],
        queryFn: async () => { throw await responseError(401, "unauthorized", "Owner session required"); },
      })
      .catch(() => {});
    expect(screen.getByTestId("probe")).toBeInTheDocument();
    expect(childMounts).toBe(mountsBefore);
    u3();

    const roSession = { ...rwSession, scopes: ["read"] };
    // 4. Studio with read-only token disables creation cards, shows Read-only access, and hides write/token actions in viewer
    const sampleAudio = {
      id: "01JSTUDIOAUDIO000000000001",
      kind: "audio_overview" as const,
      title: "Walk through evidence",
      language: "en" as const,
      state: "ready" as const,
      provenance: "derived" as const,
      parameters: {},
      source_ids: ["src1"],
      model_id: "fake",
      content: {
        sections: [
          {
            id: "s1",
            title: "Overview",
            units: [{ text: "Shade reduces street heat.", refs: [1] }],
          },
        ],
      },
      citations: [citation],
      schedules: [],
      created_at: "2026-06-01T10:00:00Z",
      updated_at: "2026-06-01T10:05:00Z",
    } as unknown as import("../src/features/studio/api").Artifact;
    vi.spyOn(studioAPI, "kinds").mockResolvedValue(studioKinds);
    vi.spyOn(studioAPI, "list").mockResolvedValue([sampleAudio]);
    vi.spyOn(studioAPI, "get").mockResolvedValue(sampleAudio);
    vi.spyOn(studioAPI, "schedules").mockResolvedValue([]);
    vi.spyOn(sessionAPI, "get").mockResolvedValue(roSession);
    const qc4 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u4 } = render(
      <QueryClientProvider client={qc4}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <Studio nb="urban" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText(
      "This session has read-only access to this notebook.",
    );
    const briefingCard = (
      await screen.findByRole("button", { name: /^Briefing/ })
    ).closest("button")!;
    expect(briefingCard).toBeDisabled();
    fireEvent.click(await screen.findByText("Walk through evidence"));
    await screen.findByText("Shade reduces street heat.");
    expect(
      screen.queryByRole("button", { name: "Save as note" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Regenerate" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Schedule" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Delete artifact" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Private podcast" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Export")).toBeInTheDocument();
    u4();

    // 5. Studio with rw token (write scope, no tokens scope) shows write actions but hides Private podcast
    vi.spyOn(sessionAPI, "get").mockResolvedValue(rwSession);
    const qc5 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u5 } = render(
      <QueryClientProvider client={qc5}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <Studio nb="urban" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByText("Walk through evidence"));
    await screen.findByRole("button", { name: "Save as note" });
    expect(
      screen.getByRole("button", { name: "Regenerate" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Schedule" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Delete artifact" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Private podcast" }),
    ).not.toBeInTheDocument();
    u5();
  });

  it("renders code/state-driven messages by code/state in Channels, ErrorState, Activity, and Studio", async () => {
    localStorage.setItem("glm.language", "zh-Hant");
    vi.spyOn(sessionAPI, "get").mockResolvedValue({
      authenticated: true,
      auth_disabled: false,
      actor: "user:owner",
      scopes: ["read", "write", "jobs", "tokens"],
      notebook: null,
    });
    vi.spyOn(notebookAPI, "get").mockResolvedValue(data("urban").notebook);

    // 1. Studio auto-paused schedule renders localized state sentence instead of English paused_reason, and string error code with onRetry works
    const pausedArtifact = {
      id: "01JSTUDIOPAUSED00000000001",
      kind: "briefing" as const,
      title: "排程簡報",
      language: "zh-Hant" as const,
      state: "failed" as const,
      last_error: "model_rate_limited",
      provenance: "derived" as const,
      parameters: {},
      source_ids: ["src1"],
      model_id: "fake",
      content: { sections: [] },
      citations: [],
      schedules: ["01JSCHED000000000000000001"],
      created_at: "2026-06-01T10:00:00Z",
      updated_at: "2026-06-01T10:05:00Z",
    } as unknown as import("../src/features/studio/api").Artifact;
    vi.spyOn(studioAPI, "kinds").mockResolvedValue(studioKinds);
    vi.spyOn(studioAPI, "list").mockResolvedValue([pausedArtifact]);
    vi.spyOn(studioAPI, "get").mockResolvedValue(pausedArtifact);
    vi.spyOn(studioAPI, "schedules").mockResolvedValue([
      {
        id: "01JSCHED000000000000000001",
        name: "sched-briefing",
        enabled: false,
        consecutive_failures: 3,
        paused_reason:
          "Paused after 3 consecutive failures: English server sentence",
        spec: { kind: "weekly", weekday: 1, hour: 9, minute: 0, timezone: "Asia/Taipei" },
        request: { kind: "briefing", title: "排程簡報", parameters: {} },
        changed_only: true,
        next_run_at: null,
        last_run_at: null,
        last_artifact: {
          id: "01JSTUDIOPAUSED00000000001",
          state: "failed",
          last_error: "model_rate_limited",
        },
      } as unknown as import("../src/features/studio/api").StudioSchedule,
    ]);

    const qc1 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u1 } = render(
      <QueryClientProvider client={qc1}>
        <ThemeProvider>
          <I18nProvider>
            <Studio nb="urban" />
            <ErrorState error={new APIError(429, "model_rate_limited", "")} onRetry={() => {}} />
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText(/連續失敗 3 次後已自動暫停/);
    expect(
      screen.queryByText(/English server sentence/),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "重試" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getAllByText("排程簡報")[0]);
    expect(
      await screen.findAllByText("模型已達速率限制，請稍後再試。"),
    ).not.toHaveLength(0);
    u1();

    // 2. Channels toast translates APIError code via t instead of showing English detail
    vi.spyOn(channelAPI, "accounts").mockResolvedValue({
      items: [
        {
          name: "telegram-main",
          channel: "telegram",
          mode: "polling",
          healthy: true,
          bot_name: "@glm_bot",
        },
      ],
      next_cursor: null,
    });
    vi.spyOn(channelAPI, "bindings").mockResolvedValue({
      items: [],
      next_cursor: null,
    });
    vi.spyOn(channelAPI, "bind").mockRejectedValueOnce(
      new APIError(404, "channel_not_found", "English channel not found detail from server"),
    );
    const qc2 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u2 } = render(
      <QueryClientProvider client={qc2}>
        <ThemeProvider>
          <I18nProvider>
            <Channels nb="urban" />
            <Notifications />
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "綁定聊天室 ID" }),
    );
    fireEvent.change(await screen.findByLabelText("聊天室 ID"), {
      target: { value: "C0123456" },
    });
    fireEvent.click(
      screen.getAllByRole("button", { name: "綁定聊天室 ID" }).at(-1)!,
    );
    await screen.findByText("找不到指定的通訊頻道或綁定。");
    expect(
      screen.queryByText("English channel not found detail from server"),
    ).not.toBeInTheDocument();
    u2();

    // 3. Activity translates all channel.* and studio.* job kinds and stages in zh-Hant
    vi.spyOn(jobAPI, "list").mockResolvedValue([
      {
        id: "01JJOB1",
        kind: "channel.inbound",
        state: "running",
        progress: { stage: "manifest", message: null },
        error: null,
        attempts: 1,
        max_attempts: 3,
        created_at: "2026-06-01T10:00:00Z",
        updated_at: "2026-06-01T10:01:00Z",
      },
      {
        id: "01JJOB2",
        kind: "studio.scheduled",
        state: "running",
        progress: { stage: "speech", message: null },
        error: null,
        attempts: 1,
        max_attempts: 3,
        created_at: "2026-06-01T10:00:00Z",
        updated_at: "2026-06-01T10:01:00Z",
      },
    ] as never);
    const qc3 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u3 } = render(
      <QueryClientProvider client={qc3}>
        <ThemeProvider>
          <I18nProvider>
            <Activity nb="urban" />
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("頻道收訊處理");
    expect(screen.getByText("排程工作室執行")).toBeInTheDocument();
    expect(screen.getByText(/建立證據清單/)).toBeInTheDocument();
    expect(screen.getByText(/合成語音內容/)).toBeInTheDocument();
    u3();
  });

  it("preserves in-progress typing across a real 401 session expiry on Archive, Channels, and Studio", async () => {
    type SessionRes = Awaited<ReturnType<typeof sessionAPI.get>>;
    const ownerSession: SessionRes = {
      authenticated: true,
      auth_disabled: false,
      actor: "user:owner",
      scopes: ["read", "write", "jobs", "tokens"],
      notebook: null,
    };
    const expiredSession: SessionRes = {
      authenticated: false,
      auth_disabled: false,
      actor: null,
      scopes: [],
      notebook: null,
    };
    vi.spyOn(notebookAPI, "get").mockResolvedValue(data("urban").notebook);
    vi.spyOn(sessionAPI, "signIn").mockResolvedValue(ownerSession);

    // 1. Archive preserves download passphrase and checkbox across 401 re-auth
    let sessionState: SessionRes = ownerSession;
    vi.spyOn(sessionAPI, "get").mockImplementation(async () => sessionState);
    vi.spyOn(archiveAPI, "restoreState").mockResolvedValue({
      notebook: {
        slug: "urban",
        state: "ready",
        empty: false,
        content: [],
      },
      restore: null,
    });

    const qc1 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u1 } = render(
      <QueryClientProvider client={qc1}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <Archive nb="urban" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    const dlPassInput = await screen.findByLabelText("Passphrase (optional)");
    fireEvent.change(dlPassInput, {
      target: { value: "keep-archive-passphrase-123" },
    });
    const withoutCreds = screen.getByRole("checkbox", {
      name: /Leave out access tokens and other credentials/i,
    });
    fireEvent.click(withoutCreds);
    expect(withoutCreds).toBeChecked();

    // Simulate a real 401 session expiry while on Archive
    sessionState = expiredSession;
    await qc1
      .fetchQuery({
        queryKey: ["trigger-401-archive"],
        queryFn: async () => { throw await responseError(401, "unauthorized", "Session expired"); },
      })
      .catch(() => {});

    const tokenInput1 = await screen.findByLabelText("Access token");
    sessionState = ownerSession;
    fireEvent.change(tokenInput1, { target: { value: "fresh-owner-token" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    const restoredPassInput = await screen.findByLabelText(
      "Passphrase (optional)",
    );
    expect(restoredPassInput).toHaveValue("keep-archive-passphrase-123");
    expect(
      screen.getByRole("checkbox", {
        name: /Leave out access tokens and other credentials/i,
      }),
    ).toBeChecked();
    u1();

    // 2. Channels preserves Bind chat modal draft (role + chat ID) across 401 re-auth
    sessionState = ownerSession;
    vi.spyOn(channelAPI, "accounts").mockResolvedValue({
      items: [
        {
          name: "telegram-main",
          channel: "telegram",
          mode: "polling",
          healthy: true,
          bot_name: "@glm_bot",
        },
      ],
      next_cursor: null,
    });
    vi.spyOn(channelAPI, "bindings").mockResolvedValue({
      items: [],
      next_cursor: null,
    });
    vi.spyOn(channelAPI, "bind").mockImplementationOnce(async () => {
      sessionState = expiredSession;
      throw await responseError(401, "unauthorized", "Session expired");
    });

    const qc2 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u2 } = render(
      <QueryClientProvider client={qc2}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <Channels nb="urban" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Bind chat ID" }),
    );
    fireEvent.change(await screen.findByLabelText("Chat ID"), {
      target: { value: "C0999KEEP" },
    });
    fireEvent.change(screen.getByLabelText("Access"), {
      target: { value: "writer" },
    });
    fireEvent.click(
      screen.getAllByRole("button", { name: "Bind chat ID" }).at(-1)!,
    );

    const tokenInput2 = await screen.findByLabelText("Access token");
    sessionState = ownerSession;
    fireEvent.change(tokenInput2, { target: { value: "fresh-owner-token" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByLabelText("Chat ID")).toHaveValue("C0999KEEP");
    expect(screen.getByLabelText("Access")).toHaveValue("writer");
    u2();

    // 3. Studio preserves ParametersSheet draft (title + focus) across 401 re-auth
    sessionState = ownerSession;
    vi.spyOn(studioAPI, "kinds").mockResolvedValue(studioKinds);
    vi.spyOn(studioAPI, "list").mockResolvedValue([]);
    vi.spyOn(studioAPI, "schedules").mockResolvedValue([]);
    vi.spyOn(studioAPI, "sources").mockResolvedValue([
      {
        id: "src1",
        title: "Tree canopy report",
        kind: "file",
        status: "ready",
        enabled: true,
      } as unknown as import("../src/features/studio/api").SourceOption,
    ]);
    vi.spyOn(studioAPI, "templates").mockResolvedValue([]);
    vi.spyOn(studioAPI, "estimate").mockResolvedValue({
      source_count: 1,
      passage_count: 4,
      source_tokens: 400,
      model: "fake",
      source_basis: "originals",
      map_calls: 0,
      estimated_calls: 2,
      estimated_input_tokens: 500,
      estimated_output_tokens: 400,
      estimated_total_tokens: 900,
      total_budget: 50000,
      within_budget: true,
      estimated_speech_characters: 0,
      estimated_speech_minutes: 0,
    } as unknown as import("../src/features/studio/api").Estimate);
    vi.spyOn(studioAPI, "make").mockImplementationOnce(async () => {
      sessionState = expiredSession;
      throw await responseError(401, "unauthorized", "Session expired");
    });

    const qc3 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u3 } = render(
      <QueryClientProvider client={qc3}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="urban">
              <Studio nb="urban" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: /^Briefing/ }));
    const titleInput = await screen.findByLabelText("Title (optional)");
    fireEvent.change(titleInput, {
      target: { value: "Draft briefing title" },
    });
    const focusInput = screen.getByLabelText("What should it focus on?");
    fireEvent.change(focusInput, {
      target: { value: "Focus on pedestrian shade corridors" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Generate" }));

    const tokenInput3 = await screen.findByLabelText("Access token");
    expect(screen.getAllByLabelText("Access token")).toHaveLength(1);
    sessionState = ownerSession;
    fireEvent.change(tokenInput3, { target: { value: "fresh-owner-token" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByLabelText("Title (optional)")).toHaveValue(
      "Draft briefing title",
    );
    expect(screen.getByLabelText("What should it focus on?")).toHaveValue(
      "Focus on pedestrian shade corridors",
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    u3();
  });
});

describe("unready notebook recovery across Shell, Settings, and Restore", () => {
  it("allows the owner to open Settings and recover uninitialized, needs_migration, and incomplete-restore notebooks while keeping non-Settings routes on ErrorState and hiding recovery controls from notebook tokens", async () => {
    const ownerSession = {
      authenticated: true,
      auth_disabled: false,
      actor: "user:owner",
      scopes: ["read", "write", "jobs", "tokens"],
      notebook: null,
    };
    const tokenSession = {
      authenticated: true,
      auth_disabled: false,
      actor: "token:rw",
      scopes: ["read", "write"],
      notebook: "reading",
    };

    // 1. Non-Settings route (/n/reading) for uninitialized notebook shows ErrorState and header navigation with Settings link for owner
    vi.spyOn(sessionAPI, "get").mockResolvedValue(ownerSession);
    vi.spyOn(notebookAPI, "get").mockRejectedValue(
      new APIError(
        409,
        "database_uninitialized",
        "Notebook database is not initialized; run glm db init",
      ),
    );
    history.replaceState(null, "", "/n/reading");
    const qc1 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u1 } = render(
      <QueryClientProvider client={qc1}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="reading">
              <div>Workspace should not render when uninitialized</div>
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("This notebook database has not been initialized yet.");
    expect(
      screen.queryByText("Workspace should not render when uninitialized"),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute(
      "href",
      "/n/reading/settings",
    );
    u1();

    // 2. Settings route (/n/reading/settings) for owner renders Archive recovery controls even when notebookAPI.get rejects with 409
    let readingInitialized = false;
    vi.spyOn(notebookAPI, "get").mockImplementation(async () => {
      if (!readingInitialized) {
        throw new APIError(
          409,
          "database_uninitialized",
          "Notebook database is not initialized; run glm db init",
        );
      }
      return data("reading").notebook;
    });
    vi.spyOn(notebookAPI, "stats").mockResolvedValue({
      total_bytes: 0,
      quota_bytes: 21474836480,
      bytes_by_category: {},
      sources_by_status: {},
      chunks: 0,
      vectors: 0,
      models: [],
    });
    vi.spyOn(tokenAPI, "list").mockResolvedValue([]);
    const initSpy = vi
      .spyOn(notebookAPI, "init")
      .mockImplementation(async (_nb, req) => {
        readingInitialized = true;
        return { ...data("reading").notebook, title: req.title };
      });
    vi.spyOn(archiveAPI, "restoreState").mockImplementation(async () => ({
      notebook: {
        slug: "reading",
        state: readingInitialized ? "ready" : "uninitialized",
        empty: readingInitialized ? true : null,
        content: [],
      },
      restore: null,
    }));

    history.replaceState(null, "", "/n/reading/settings");
    const qc2 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u2 } = render(
      <QueryClientProvider client={qc2}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="reading">
              <Settings nb="reading" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    const initBtn = await screen.findByRole("button", {
      name: "Initialize notebook",
    });
    fireEvent.click(initBtn);
    expect(
      await screen.findByRole("button", { name: "Choose file" }),
    ).toBeInTheDocument();
    expect(initSpy).toHaveBeenCalledTimes(1);
    u2();

    // 3. Needs-migration notebook on Settings route allows owner to apply migrations and then restore
    let migrated = false;
    vi.spyOn(notebookAPI, "get").mockImplementation(async () => {
      if (!migrated) {
        throw new APIError(
          409,
          "database_needs_migration",
          "Notebook database requires migrations",
        );
      }
      return data("urban").notebook;
    });
    const migrateSpy = vi
      .spyOn(notebookAPI, "migrate")
      .mockImplementation(async () => {
        migrated = true;
        return { applied: [96] };
      });
    vi.spyOn(archiveAPI, "restoreState").mockImplementation(async () => ({
      notebook: {
        slug: "outdated",
        state: migrated ? "ready" : "needs_migration",
        empty: migrated ? true : null,
        content: [],
      },
      restore: null,
    }));
    history.replaceState(null, "", "/n/outdated/settings");
    const qc3 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u3 } = render(
      <QueryClientProvider client={qc3}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="outdated">
              <Settings nb="outdated" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    const migrateBtn = await screen.findByRole("button", {
      name: "Apply migrations",
    });
    fireEvent.click(migrateBtn);
    expect(
      await screen.findByRole("button", { name: "Choose file" }),
    ).toBeInTheDocument();
    expect(migrateSpy).toHaveBeenCalledWith("outdated");
    u3();

    // 4. Incomplete restore on Settings route allows owner to invoke Clear restore mark (restore-clear)
    let markCleared = false;
    vi.spyOn(notebookAPI, "get").mockImplementation(async () => {
      if (!markCleared) {
        throw new APIError(
          409,
          "database_needs_migration",
          "Notebook database requires migrations",
        );
      }
      return data("urban").notebook;
    });
    const clearSpy = vi
      .spyOn(archiveAPI, "clearRestoreMark" as never)
      .mockImplementation((async () => {
        markCleared = true;
        return { slug: "interrupted", cleared: true };
      }) as never);
    vi.spyOn(archiveAPI, "restoreState").mockImplementation(async () => ({
      notebook: {
        slug: "interrupted",
        state: markCleared ? "ready" : "restoring",
        empty: markCleared ? false : null,
        content: markCleared ? [{ table: "sources", rows: 3 }] : [],
      },
      restore: markCleared
        ? null
        : {
            id: "01JINT",
            state: "incomplete",
            phase: "preparing",
            started_at: "2026-11-10T10:00:00Z",
            updated_at: "2026-11-10T10:01:00Z",
            finished_at: "2026-11-10T10:01:00Z",
            actor: "user:owner",
            archive: null,
            progress: {
              table: null,
              tables_done: 0,
              tables_total: 0,
              rows_done: 0,
              rows_total: 0,
              bytes_done: 0,
              bytes_total: 0,
            },
            verification: null,
            reembedding: null,
            error: { code: "restore_failed", detail: "stopped before drop" },
          },
    }));
    history.replaceState(null, "", "/n/interrupted/settings");
    const qc4 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u4 } = render(
      <QueryClientProvider client={qc4}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="interrupted">
              <Settings nb="interrupted" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    const clearBtn = await screen.findByRole("button", {
      name: "Clear restore mark",
    });
    fireEvent.click(clearBtn);
    await screen.findByText(/Restoring needs an empty notebook/);
    expect(clearSpy).toHaveBeenCalledWith("interrupted");
    u4();

    // 5. Notebook token session sees no recovery controls
    vi.spyOn(sessionAPI, "get").mockResolvedValue(tokenSession);
    vi.spyOn(notebookAPI, "get").mockRejectedValue(
      new APIError(
        409,
        "database_uninitialized",
        "Notebook database is not initialized",
      ),
    );
    history.replaceState(null, "", "/n/reading/settings");
    const qc5 = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: u5 } = render(
      <QueryClientProvider client={qc5}>
        <ThemeProvider>
          <I18nProvider>
            <Shell nb="reading">
              <Settings nb="reading" />
            </Shell>
          </I18nProvider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("This notebook database has not been initialized yet.");
    expect(
      screen.queryByRole("button", { name: "Initialize notebook" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Apply migrations" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Clear restore mark" }),
    ).not.toBeInTheDocument();
    u5();
    history.replaceState(null, "", "/");
  });
});

describe("round 3 item 12 terminology and CSS raw-value contract across all catalogs and stylesheets", () => {
  it("uses one Chinese term per concept (登錄, 帳號, 清單) across all zh-Hant.json catalogs and avoids raw 280px/64px/0.4/1.1 values in app.css", () => {
    const zhFiles: string[] = [];
    const walkLocales = (dir: string) => {
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) walkLocales(full);
        else if (entry.name === "zh-Hant.json") zhFiles.push(full);
      }
    };
    walkLocales(path.resolve(__dirname, "../src"));
    expect(zhFiles.length).toBeGreaterThanOrEqual(8);

    const violations: string[] = [];
    for (const file of zhFiles) {
      const data = JSON.parse(fs.readFileSync(file, "utf-8")) as Record<
        string,
        string
      >;
      for (const [k, v] of Object.entries(data)) {
        if (/(?:註冊|登記|帳戶|賬號|賬戶|列表)/.test(v)) {
          violations.push(
            `${path.relative(path.resolve(__dirname, ".."), file)}:${k}: ${v}`,
          );
        }
      }
    }
    expect(violations).toEqual([]);

    const appCss = fs.readFileSync(
      path.resolve(__dirname, "../src/styles/app.css"),
      "utf-8",
    );
    expect(appCss).not.toMatch(/minmax\(\s*280px\s*,\s*1fr\s*\)/);
    expect(appCss).not.toMatch(/min-width:\s*64px/);
    expect(appCss).not.toMatch(/opacity:\s*0\.4\s*;/);
    expect(appCss).not.toMatch(/line-height:\s*1\.1\s*;/);
  });
});







