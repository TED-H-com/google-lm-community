import { transferableAbortController } from "node:util";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  expect,
  it,
  vi,
} from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { I18nProvider } from "../src/app/i18n";
import Research from "../src/features/research/Research";
import { researchAPI as api } from "../src/features/research/api";
import { sessionAPI } from "../src/features/shell/api";
import { databases, makeMessage, reset } from "../src/mocks/data";
import { handlers } from "../src/mocks/handlers";

vi.mock("@tanstack/react-router", () => ({ Link: () => null }));
const server = setupServer(...handlers("on"));
beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterAll(() => server.close());
beforeEach(() => {
  // Use Node signals with the native fetch behind MSW in jsdom.
  vi.stubGlobal("AbortController", transferableAbortController);
  reset();
  localStorage.setItem("glm.language", "en");
});
afterEach(() => {
  server.resetHandlers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
  history.replaceState(null, "", "/");
});

const question = "樹蔭 shade?";
async function mount(hash = "") {
  history.replaceState(null, "", "/research" + hash);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["session"], await sessionAPI.signIn("demo"));
  render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <Research />
      </I18nProvider>
    </QueryClientProvider>,
  );
  const input = await screen.findByPlaceholderText(
    "Ask about the selected notebooks…",
  );
  fireEvent.change(input, { target: { value: question } });
  return input;
}
const send = () => screen.getByRole("button", { name: "Ask" });
async function submit() {
  await waitFor(() => expect(send()).toBeEnabled());
  fireEvent.click(send());
}

it("restores an unsent prompt and reuses the just-created thread after Stop", async () => {
  const create = api.create;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  let saved: string | undefined;
  const calls = vi.spyOn(api, "create").mockImplementation(async (...args) => {
    const row = await create(...args);
    saved = row.id;
    await gate;
    return row;
  });
  const input = await mount("#store=urban");
  await submit();
  await waitFor(() => expect(saved).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Stop" }));
  release();
  await waitFor(() => expect(input).toHaveValue(question));
  expect(location.hash).toContain("research=" + saved);
  await submit();
  await waitFor(() =>
    expect(
      document.querySelector('.message-assistant[data-status="completed"]'),
    ).toBeTruthy(),
  );
  expect(calls).toHaveBeenCalledOnce();
  expect(await api.threads("urban")).toMatchObject([
    { id: saved, message_count: 2 },
  ]);
});

it("fails a truncated stateless turn and accepts a new question", async () => {
  const started = {
    user_message: makeMessage(question, "user", ""),
    assistant_message: {
      ...makeMessage("", "assistant", ""),
      status: "streaming",
      citations: [],
    },
  };
  server.use(
    http.post(
      "*/api/v1/ask",
      () =>
        new HttpResponse(
          "event: message.started\ndata: " +
            JSON.stringify(started) +
            '\n\nevent: delta\ndata: {"text":"partial"}\n\n',
          { headers: { "Content-Type": "text/event-stream" } },
        ),
      { once: true },
    ),
  );
  const input = await mount();
  await submit();
  await waitFor(() =>
    expect(
      document.querySelector('.message-assistant[data-status="failed"]'),
    ).toHaveTextContent("partial"),
  );
  fireEvent.change(input, { target: { value: "Again?" } });
  await submit();
  await waitFor(() =>
    expect(
      document.querySelector('.message-assistant[data-status="completed"]'),
    ).toBeTruthy(),
  );
});

it.each(["default", "all"] as const)(
  "matches implicit %s scope until the user changes individual checkboxes",
  async (scope) => {
    databases[1].federation = "on_request";
    databases.push({ ...databases[0], slug: "alias", duplicate_of: "urban" });
    if (scope === "all") {
      for (let i = 0; i < 62; i++)
        databases.push({ ...databases[2], title: null, slug: "offline-" + i });
    }
    const row = await api.create(
      "urban",
      "Saved",
      {
        scope,
        notebooks: null,
        k: 12,
        include_derived: false,
        include_curated: true,
      },
      new AbortController().signal,
    );
    const calls = vi.spyOn(api, "send");
    const input = await mount("#store=urban&research=" + row.id);
    const box = (name: RegExp) => screen.getByRole("checkbox", { name });
    await waitFor(() => expect(box(/archive/)).toBeChecked());
    expect(box(/alias/)).toBeChecked();
    expect(box(/alias/)).not.toHaveAccessibleName(/Unavailable/);
    expect(box(/reading/)).toHaveProperty("checked", scope === "all");
    expect(document.querySelector(".composer-footer")).toHaveTextContent(
      scope === "all" ? "66 notebooks" : "3 notebooks",
    );
    await submit();
    await waitFor(() => expect(calls).toHaveBeenCalledTimes(1));
    expect(calls.mock.calls[0][4].notebooks).toBeNull();
    await waitFor(() =>
      expect(
        document.querySelector('.message-assistant[data-status="completed"]'),
      ).toBeTruthy(),
    );
    await waitFor(() => expect(box(/alias/)).toBeEnabled());
    fireEvent.click(box(/alias/));
    expect(box(/archive/)).toBeChecked();
    fireEvent.change(input, { target: { value: "More?" } });
    if (scope === "all") {
      expect(send()).toBeDisabled();
      expect(screen.getByText(/Choose up to 64/)).toBeVisible();
    } else {
      await submit();
      await waitFor(() => expect(calls).toHaveBeenCalledTimes(2));
      expect(calls.mock.calls[1][4].notebooks).toEqual(["urban", "archive"]);
      await waitFor(() =>
        expect(
          document.querySelectorAll(
            '.message-assistant[data-status="completed"]',
          ),
        ).toHaveLength(2),
      );
    }
  },
);
