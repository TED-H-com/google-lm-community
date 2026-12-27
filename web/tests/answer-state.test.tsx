import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, waitFor, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as Tooltip from "@radix-ui/react-tooltip";
import { I18nProvider } from "../src/app/i18n";
import { ERROR_CODE_KEYS } from "../src/components/ui";
import { Chat } from "../src/features/chat/Chat";
import {
  AnswerActivity,
  RetrievedPassages,
} from "../src/features/chat/AnswerActivity";
import { chatAPI } from "../src/features/chat/api";
import { notebookAPI } from "../src/features/notebooks/api";
import { sourceAPI } from "../src/features/sources/api";
import { data, makeMessage } from "../src/mocks/data";
import type { Message } from "../src/api/types";
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.removeItem("glm.language");
});
function setup(message: Message) {
  const d = data("test");
  const thread = {
    id: message.thread_id,
    title: "Existing thread",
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
  const read = vi.spyOn(chatAPI, "messages").mockResolvedValue([message]);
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
  return read;
}
describe("honest answer states", () => {
  it("registers the writer input limit error", () => {
    expect(ERROR_CODE_KEYS.model_input_too_large).toBe("error.code.model_input_too_large");
  });
  it.each([
    ["en", "Original sources cited", "Open a citation to check which details the source supports."],
    ["zh-Hant", "已引用原始來源", "點開引用，查看原文支持哪些細節。"],
  ])("describes original citations without a fact-check claim in %s", async (lang, label, hint) => {
    localStorage.setItem("glm.language", lang);
    setup(makeMessage("Example answer. [1]"));
    const badge = await screen.findByText(label);
    expect(badge).toHaveAttribute("title", hint);
    expect(screen.queryByText("Grounded in sources")).not.toBeInTheDocument();
    expect(screen.queryByText("有來源依據")).not.toBeInTheDocument();
  });
  it.each([
    ["en", "The input for this answer exceeds the selected model’s limit."],
    ["zh-Hant", "這次回答需要的輸入超出所選模型的上限。"],
  ])("explains the writer input limit in %s", async (lang, explanation) => {
    localStorage.setItem("glm.language", lang);
    setup({
      ...makeMessage(""),
      status: "failed",
      citations: [],
      evidence: null,
      error: { code: "model_input_too_large", detail: "Request too large" },
    });
    expect(await screen.findByText(explanation, { exact: false })).toBeVisible();
  });
  it("polls an answer written elsewhere until the server reports interruption", async () => {
    const message = { ...makeMessage(""), status: "streaming" as const };
    const read = setup(message);
    await screen.findByText(
      "Still being written elsewhere. This answer updates automatically.",
    );
    expect(
      screen.queryByRole("button", { name: "Copy" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Save as note" }),
    ).not.toBeInTheDocument();
    read.mockResolvedValue([
      {
        ...message,
        status: "failed",
        error: {
          code: "interrupted",
          detail: "The server stopped before finishing.",
        },
      },
    ]);
    await screen.findByText(
      "The server stopped before finishing.",
      {},
      { timeout: 2500 },
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled(),
    );
    expect(
      screen.queryByText(/Still being written elsewhere/),
    ).not.toBeInTheDocument();
  });
  it("keeps cancelled partial text with ask-again, without finished-answer actions", async () => {
    setup({ ...makeMessage("Partial 🌿𠮷 answer"), status: "cancelled" });
    await screen.findByText("Partial 🌿𠮷 answer");
    expect(screen.getByRole("button", { name: "Ask again" })).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Copy" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Save as note" }),
    ).not.toBeInTheDocument();
  });
  it("uses neutral elapsed-time wording until a known progress stage arrives", () => {
    const started = Date.now() - 12000;
    const view = render(
      <I18nProvider>
        <AnswerActivity started={started} />
      </I18nProvider>,
    );
    expect(screen.getByRole("status")).toHaveTextContent("Working…");
    view.rerender(
      <I18nProvider>
        <AnswerActivity
          started={started}
          progress={{ stage: "writing", elapsed_ms: 12000 }}
        />
      </I18nProvider>,
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Writing the answer… · 12 s",
    );
  });
  it("discloses both retrieval queries and labels derived evidence", () => {
    render(
      <I18nProvider>
        <RetrievedPassages
          retrieval={{
            mode: "retrieval",
            query: "shade",
            queries: ["shade", "遮蔭"],
            passages: [
              {
                marker: 1,
                chunk_id: "x",
                source: {
                  id: "s",
                  title: "Model summary",
                  kind: "note",
                  provenance: "derived",
                  approved: false,
                  origin_uri: null,
                  media_type: "text/markdown",
                },
                heading_path: null,
                page_from: null,
                preview: "quote",
                score: 1,
              },
            ],
          }}
        />
      </I18nProvider>,
    );
    expect(
      screen.getByText("Read 1 passage from 1 source"),
    ).toBeInTheDocument();
    expect(screen.getByText("shade")).toBeInTheDocument();
    expect(screen.getByText("遮蔭")).toBeInTheDocument();
    expect(screen.getByText("Derived")).toBeInTheDocument();
  });
});
