import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { Pages } from "../src/features/pages/Pages";
import { pagesAPI } from "../src/features/pages/api";
import { sourceAPI } from "../src/features/sources/api";
import { makeMessage } from "../src/mocks/data";
import type { PageEvent, PageMessageData } from "../src/features/pages/types";
const question = "Which streets should gain shade first?";
const copy = {
  en: {
    question: "Your question",
    ask: "Ask notebook",
    stop: "Stop",
    retry: "Try again",
    timeout: "The language model took too long to respond.",
  },
  "zh-Hant": {
    question: "你的問題",
    ask: "詢問筆記本",
    stop: "停止",
    retry: "重試",
    timeout: "語言模型回應逾時。",
  },
} as const;
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
function mount(
  language: keyof typeof copy,
  respond: (receive: (event: PageEvent) => void) => void,
) {
  localStorage.setItem("glm.language", language);
  vi.spyOn(sourceAPI, "list").mockResolvedValue([]);
  vi.spyOn(pagesAPI, "list").mockResolvedValue([]);
  vi.spyOn(pagesAPI, "status").mockResolvedValue({
    available: true,
    reason: null,
    png_available: false,
  });
  const send = vi.spyOn(pagesAPI, "send").mockImplementation(
    async (_nb, _question, _format, _thread, receive) => {
      respond(receive);
    },
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <Pages nb="test" />
      </I18nProvider>
    </QueryClientProvider>,
  );
  return send;
}
function errorEvents(receive: (event: PageEvent) => void) {
  const started = {
    ...makeMessage(""),
    status: "streaming" as const,
    citations: [],
    suggestions: [],
  } as PageMessageData;
  receive({
    event: "message.started",
    data: { assistant_message: started },
  });
  receive({
    event: "error",
    data: {
      status: 502,
      code: "model_timeout",
      detail: "Model generation exceeded its time limit.",
      message: {
        ...started,
        status: "failed",
        error: {
          code: "model_timeout",
          detail: "Model generation exceeded its time limit.",
        },
      },
    },
  });
}
async function submit(language: keyof typeof copy) {
  const text = copy[language];
  const box = await screen.findByLabelText(text.question);
  fireEvent.change(box, { target: { value: question } });
  const button = screen.getByRole("button", { name: text.ask });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  return box;
}
describe("page question kept when the stream fails", () => {
  it.each(["en", "zh-Hant"] as const)(
    "restores the error, alert, and retry for the failed question when a retry is stopped while keeping a different draft (%s)",
    async (language) => {
      const text = copy[language];
      let count = 0;
      const send = mount(language, () => {});
      send.mockImplementation(
        async (_nb, _asked, _format, _thread, receive, signal) => {
          const step = count++;
          if (step === 0) {
            errorEvents(receive);
            return;
          }
          if (step === 1) {
            await new Promise((_resolve, reject) => {
              signal.addEventListener("abort", () => {
                reject(new DOMException("Aborted", "AbortError"));
              });
            });
            return;
          }
          const message = {
            ...makeMessage("Page retry completed"),
            citations: [],
          } as PageMessageData;
          receive({
            event: "message.started",
            data: { assistant_message: { ...message, status: "streaming" } },
          });
          receive({ event: "message.completed", data: { message } });
        },
      );
      const box = await submit(language);
      expect(await screen.findByRole("alert")).toHaveTextContent(text.timeout);
      fireEvent.change(box, { target: { value: "New page question B" } });
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
      expect(send.mock.calls[1][1]).toBe(question);
      fireEvent.click(screen.getByRole("button", { name: text.stop }));
      await waitFor(() =>
        expect(screen.queryByRole("button", { name: text.stop })).not.toBeInTheDocument(),
      );
      expect(box).toHaveValue("New page question B");
      expect(box.closest("details")).toHaveAttribute("open");
      expect(await screen.findByRole("alert")).toHaveTextContent(text.timeout);
      const retry = screen.getByRole("button", { name: text.retry });
      expect(retry).toBeEnabled();
      fireEvent.click(retry);
      await waitFor(() => expect(send).toHaveBeenCalledTimes(3));
      expect(send.mock.calls[2][1]).toBe(question);
      await screen.findByText("Page retry completed");
      expect(box).toHaveValue("New page question B");
      expect(box.closest("details")).toHaveAttribute("open");
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "retries the failed question and preserves a different draft after completion (%s)",
    async (language) => {
      let count = 0;
      const send = mount(language, (receive) => {
        if (count++ === 0) {
          errorEvents(receive);
        } else {
          const message = { ...makeMessage("Page retry completed"), citations: [] } as PageMessageData;
          receive({ event: "message.started", data: { assistant_message: { ...message, status: "streaming" } } });
          receive({ event: "message.completed", data: { message } });
        }
      });
      const box = await submit(language);
      expect(await screen.findByRole("alert")).toHaveTextContent(copy[language].timeout);
      fireEvent.change(box, { target: { value: "New page question B" } });
      fireEvent.click(screen.getByRole("button", { name: copy[language].retry }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
      expect(send.mock.calls[1][1]).toBe(question);
      await screen.findByText("Page retry completed");
      expect(box).toHaveValue("New page question B");
      expect(box.closest("details")).toHaveAttribute("open");
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "retries the original question after a thrown stream error (%s)",
    async (language) => {
      const send = mount(language, () => {});
      send.mockRejectedValueOnce(new Error("stream_interrupted"));
      const box = await submit(language);
      await screen.findByRole("alert");
      fireEvent.change(box, { target: { value: "New page question B" } });
      fireEvent.click(screen.getByRole("button", { name: copy[language].retry }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
      expect(send.mock.calls[1][1]).toBe(question);
      expect(box).toHaveValue("New page question B");
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "keeps the question, the open composer, and a retry after model_timeout (%s)",
    async (language) => {
      const text = copy[language];
      const send = mount(language, errorEvents);
      await submit(language);
      expect(await screen.findByRole("alert")).toHaveTextContent(text.timeout);
      const box = screen.getByLabelText(text.question);
      expect(box).toHaveValue(question);
      expect(box.closest("details")).toHaveAttribute("open");
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
      expect(send.mock.calls[1]?.[1]).toBe(question);
      expect(screen.getByLabelText(text.question)).toHaveValue(
        question,
      );
    },
  );
  it("clears the question and closes the composer after a completed page", async () => {
    const send = mount("en", (receive) => {
      const message = {
        ...makeMessage("A completed page"),
        citations: [],
      } as PageMessageData;
      receive({ event: "message.started", data: { assistant_message: { ...message, status: "streaming" } } });
      receive({ event: "message.completed", data: { message } });
    });
    await submit("en");
    await screen.findByText("A completed page");
    expect(send).toHaveBeenCalledTimes(1);
    const box = screen.getByLabelText(copy.en.question);
    expect(box).toHaveValue("");
    expect(box.closest("details")).not.toHaveAttribute("open");
  });
});

it.each(["en", "zh-Hant"] as const)(
  "names the pages region inside the shell's main landmark (%s)",
  async (language) => {
    mount(language, () => {});
    expect(screen.queryByRole("main")).not.toBeInTheDocument();
    const name = language === "en" ? "Pages" : "回答頁面";
    expect(await screen.findByRole("region", { name })).toBeVisible();
  },
);
