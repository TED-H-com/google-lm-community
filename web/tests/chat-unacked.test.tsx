import { Activity, useState } from "react";
import { describe, it, expect, vi, afterEach } from "vitest";
import { act, render, screen, fireEvent, waitFor, cleanup, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { catalogs } from "../src/app/i18n";
import { Chat } from "../src/features/chat/Chat";
import { chatAPI } from "../src/features/chat/api";
import { notebookAPI } from "../src/features/notebooks/api";
import { sourceAPI } from "../src/features/sources/api";
import { data, makeMessage } from "../src/mocks/data";
const copy = {
  en: {
    ask: "Ask a question about your sources…",
    send: "Ask",
    retry: "Try again",
    unsent: "This question was not sent",
    dismiss: "Dismiss",
  },
  "zh-Hant": {
    ask: "針對來源提出問題…",
    send: "提問",
    retry: "重試",
    unsent: "這個問題尚未送出",
    dismiss: "捨棄",
  },
} as const;
const question = "Why does continuous shade matter?";
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  history.replaceState(null, "", location.pathname);
});
function mount(language: keyof typeof copy = "en") {
  localStorage.setItem("glm.language", language);
  const d = data("test");
  vi.spyOn(notebookAPI, "get").mockResolvedValue(d.notebook);
  vi.spyOn(sourceAPI, "list").mockResolvedValue([]);
  vi.spyOn(chatAPI, "threads").mockResolvedValue([
    {
      id: d.threads[0].id,
      title: "Existing thread",
      message_count: 0,
      created_at: d.threads[0].created_at,
      updated_at: d.threads[0].updated_at,
      last_message_preview: null,
    },
  ]);
  vi.spyOn(chatAPI, "messages").mockResolvedValue([]);
  vi.spyOn(chatAPI, "notebookModels").mockResolvedValue({
    items: [
      {
        name: "chat",
        provider: "demo",
        model: "research",
        label: "Research",
        available: true,
        reason: null,
        streaming: true,
      },
      {
        name: "local",
        provider: "openai_compat",
        model: "local-test",
        label: "Local",
        available: true,
        reason: null,
        streaming: true,
      },
    ],
    defaults: { chat: "chat", fast: "chat" },
  });
  const sent: string[] = [];
  const send = vi.spyOn(chatAPI, "send").mockImplementation(
    (_nb, _id, value, _receive, signal) => {
      sent.push(value.content);
      return new Promise((_resolve, reject) => {
        signal.addEventListener("abort", () => {
          reject(new DOMException("Aborted", "AbortError"));
        });
      });
    },
  );
  function Harness() {
    const [hidden, setHidden] = useState(false);
    return (
      <>
        <button type="button" onClick={() => setHidden((value) => !value)}>
          Suspend session
        </button>
        <Activity mode={hidden ? "hidden" : "visible"}>
          <Chat nb="test" openSource={() => {}} />
        </Activity>
      </>
    );
  }
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const remount = () => render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <Harness />
      </I18nProvider>
    </QueryClientProvider>,
  );
  const view = remount();
  return { send, sent, unmount: view.unmount, remount };
}
async function askQuestion(language: keyof typeof copy = "en") {
  const text = copy[language];
  const box = await screen.findByLabelText(text.ask);
  fireEvent.change(box, { target: { value: question } });
  const button = screen.getByRole("button", { name: text.send });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  await waitFor(() => expect(box).toHaveValue(""));
}
async function suspend() {
  fireEvent.click(screen.getByRole("button", { name: "Suspend session" }));
  fireEvent.click(screen.getByRole("button", { name: "Suspend session" }));
}
describe("answer model picker", () => {
  it.each([
    ["en", "Answer model", "Search planning and conversation titles may use the notebook’s Fast model."],
    ["zh-Hant", "回答模型", "搜尋規劃與對話標題可能使用筆記本的「快速模型」。"],
  ] as const)("explains the separate Fast model and selects only the writer (%s)", async (language, label, help) => {
    const { send } = mount(language);
    const picker = await screen.findByRole("combobox", { name: label });
    expect(screen.getByText(help)).toBeVisible();
    expect(picker).toHaveAccessibleDescription(help);
    await within(picker).findByRole("option", { name: "Local · local-test" });
    fireEvent.change(picker, { target: { value: "local" } });
    await askQuestion(language);
    expect(send.mock.calls[0][2]).toMatchObject({ model: "local" });
  });
});

describe("unacknowledged chat questions", () => {
  it.each(["en", "zh-Hant"] as const)(
    "keeps an offered question when the chat is opened again (%s)",
    async (language) => {
      const text = copy[language];
      const { send, unmount, remount } = mount(language);
      await askQuestion(language);
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      suspend();
      expect(await screen.findByRole("button", { name: text.retry })).toBeEnabled();
      unmount();
      remount();
      expect(await screen.findByText(question)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
      expect(send.mock.calls[1][2].content).toBe(question);
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "offers a question aborted by leaving the chat (%s)",
    async (language) => {
      const text = copy[language];
      const { send, unmount, remount } = mount(language);
      await askQuestion(language);
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      await act(async () => unmount());
      remount();
      expect(await screen.findByText(question)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: text.retry })).toBeEnabled();
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "uses a generic fallback for an unknown error before acknowledgement (%s)",
    async (language) => {
      const { send } = mount(language);
      let fail!: () => void;
      send.mockImplementationOnce((_nb, _id, _value, receive) => new Promise((resolve) => {
        fail = () => {
          receive({ event: "error", data: { status: 502, code: "future_code", detail: "English server detail" } });
          resolve();
        };
      }));
      await askQuestion(language);
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      await act(async () => fail());
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(catalogs[language]["error.unknown"]);
      expect(alert).not.toHaveTextContent("English server detail");
      expect(alert).not.toHaveTextContent("future_code");
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "uses a generic fallback without unknown details after acknowledgement (%s)",
    async (language) => {
      const { send } = mount(language);
      let fail!: () => void;
      send.mockImplementationOnce((_nb, id, value, receive) => new Promise((resolve) => {
        fail = () => {
          const user = makeMessage(value.content, "user", id);
          const assistant = { ...makeMessage("Partial answer", "assistant", id), status: "streaming" as const };
          receive({ event: "message.started", data: { user_message: user, assistant_message: assistant } });
          receive({ event: "error", data: { status: 502, code: "future_code", detail: "English server detail" } });
          resolve();
        };
      }));
      await askQuestion(language);
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      await act(async () => fail());
      expect(await screen.findByRole("alert")).toHaveTextContent(catalogs[language]["error.unknown"]);
      expect(document.body).not.toHaveTextContent("English server detail");
      expect(document.body).not.toHaveTextContent("future_code");
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "restores the question and offers retry when suspension aborts the send before acknowledgement (%s)",
    async (language) => {
      const text = copy[language];
      const { send } = mount(language);
      await askQuestion(language);
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      suspend();
      expect(await screen.findByLabelText(text.ask)).toHaveValue(question);
      expect(screen.getByRole("button", { name: text.retry })).toBeEnabled();
      expect(screen.getByRole("alert")).toHaveTextContent(text.unsent);
    },
  );
  it("keeps a newer draft and still retries the unacknowledged question", async () => {
    const { send, sent } = mount();
    await askQuestion();
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    fireEvent.change(screen.getByLabelText(copy.en.ask), {
      target: { value: "A newer draft" },
    });
    suspend();
    expect(await screen.findByLabelText(copy.en.ask)).toHaveValue(
      "A newer draft",
    );
    fireEvent.click(screen.getByRole("button", { name: copy.en.retry }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
    expect(sent[1]).toBe(question);
    expect(screen.getByLabelText(copy.en.ask)).toHaveValue("A newer draft");
  });
  it.each(["en", "zh-Hant"] as const)(
    "restores an error before acknowledgement and retains it after another send (%s)",
    async (language) => {
      const text = copy[language];
      const { send } = mount(language);
      let fail!: () => void;
      send.mockImplementationOnce((_nb, _id, _value, receive) => new Promise((resolve) => {
        fail = () => {
          receive({ event: "error", data: { status: 502, code: "model_timeout", detail: "Timed out" } });
          resolve();
        };
      }));
      await askQuestion(language);
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      await act(async () => fail());
      await waitFor(() => expect(screen.getByLabelText(text.ask)).toHaveValue(question));
      expect(screen.getByRole("button", { name: text.retry })).toBeEnabled();
      send.mockImplementationOnce(async (_nb, id, value, receive) => {
        const user = makeMessage(value.content, "user", id);
        const assistant = makeMessage("Answer", "assistant", id);
        receive({ event: "message.started", data: { user_message: user, assistant_message: assistant } });
        receive({ event: "message.completed", data: { message: assistant } });
      });
      fireEvent.change(screen.getByLabelText(text.ask), { target: { value: "New question B" } });
      fireEvent.click(screen.getByRole("button", { name: text.send }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
      expect(await screen.findByText(question)).toBeInTheDocument();
      fireEvent.change(screen.getByLabelText(text.ask), { target: { value: "Draft C" } });
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(3));
      expect(send.mock.calls[2][2].content).toBe(question);
      expect(screen.getByLabelText(text.ask)).toHaveValue("Draft C");
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "retains a suspended question when a newer question is sent (%s)",
    async (language) => {
      const text = copy[language];
      const { send } = mount(language);
      await askQuestion(language);
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      fireEvent.change(screen.getByLabelText(text.ask), { target: { value: "New question B" } });
      suspend();
      expect(await screen.findByRole("button", { name: text.retry })).toBeEnabled();
      expect(screen.getByLabelText(text.ask)).toHaveValue("New question B");
      send.mockImplementationOnce(async (_nb, id, value, receive) => {
        const user = makeMessage(value.content, "user", id);
        const assistant = makeMessage("Answer", "assistant", id);
        receive({ event: "message.started", data: { user_message: user, assistant_message: assistant } });
        receive({ event: "message.completed", data: { message: assistant } });
      });
      fireEvent.click(screen.getByRole("button", { name: text.send }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
      expect(await screen.findByText(question)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: text.retry }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(3));
      expect(send.mock.calls[2][2].content).toBe(question);
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "keeps each failed question separately and allows dismissal (%s)",
    async (language) => {
      const text = copy[language];
      const { send } = mount(language);
      let failFirst!: () => void;
      send.mockImplementationOnce((_nb, _id, _value, receive) => new Promise((resolve) => {
        failFirst = () => {
          receive({ event: "error", data: { status: 502, code: "model_timeout", detail: "Timed out" } });
          resolve();
        };
      }));
      send.mockImplementationOnce(async (_nb, _id, _value, receive) => {
        receive({ event: "error", data: { status: 502, code: "model_timeout", detail: "Timed out" } });
      });
      await askQuestion(language);
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      fireEvent.change(screen.getByLabelText(text.ask), { target: { value: "Question B" } });
      await act(async () => failFirst());
      expect(screen.getByLabelText(text.ask)).toHaveValue("Question B");
      fireEvent.click(screen.getByRole("button", { name: text.send }));
      await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
      const first = await screen.findByText(question);
      const second = await screen.findByText("Question B", { selector: "p" });
      expect(first).toBeInTheDocument();
      expect(second).toBeInTheDocument();
      const firstOffer = first.closest("[data-unsent-question]")!;
      fireEvent.click(within(firstOffer as HTMLElement).getByRole("button", { name: text.dismiss }));
      await waitFor(() => expect(screen.queryByText(question)).not.toBeInTheDocument());
      expect(screen.getByText("Question B", { selector: "p" })).toBeInTheDocument();
    },
  );
});
