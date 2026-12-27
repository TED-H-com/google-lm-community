import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { APIError } from "../src/api/client";
import { Sources } from "../src/features/sources/Sources";
import { useSources } from "../src/features/sources/hooks";
import { sourceAPI } from "../src/features/sources/api";
import { toast } from "../src/components/toasts";
import { makeSource } from "../src/mocks/data";
import type { Source } from "../src/api/types";
const copy = {
  en: {
    all: "Include all sources",
    one: (title: string) => `Include ${title} in answers`,
    refused: "Please check the entered information and try again.",
  },
  "zh-Hant": {
    all: "納入所有來源",
    one: (title: string) => `回答時納入「${title}」`,
    refused: "請檢查輸入的內容後再試一次。",
  },
} as const;
const dropped = makeSource("Dropped source", "text", "a", {
  id: "src-dropped",
  enabled: true,
});
const kept = makeSource("Kept source", "text", "b", {
  id: "src-kept",
  enabled: true,
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
function Selection({ nb }: { nb: string }) {
  const sources = useSources(nb);
  const ids = (sources.data ?? [])
    .filter((source) => source.enabled && source.status === "ready")
    .map((source) => source.id)
    .join(" ");
  return <p aria-label="answer sources">{ids}</p>;
}
function mount(language: keyof typeof copy, list: () => Promise<Source[]>) {
  localStorage.setItem("glm.language", language);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  vi.spyOn(sourceAPI, "list").mockImplementation(list);
  render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <Selection nb="test" />
        <Sources nb="test" openSource={() => {}} />
      </I18nProvider>
    </QueryClientProvider>,
  );
}
describe("bulk source inclusion", () => {
  it.each(["en", "zh-Hant"] as const)(
    "refreshes the cached selection when one bulk write is refused (%s)",
    async (language) => {
      const text = copy[language];
      let listCalls = 0;
      let patched = false;
      let releaseDropped: () => void = () => {};
      const errorToast = vi.spyOn(toast, "error").mockImplementation(() => "");
      const patch = vi.spyOn(sourceAPI, "patch").mockImplementation(async (_nb, id) => {
        if (id === dropped.id) {
          await new Promise<void>((resolve) => {
            releaseDropped = resolve;
          });
          patched = true;
          return { ...dropped, enabled: false };
        }
        throw new APIError(422, "validation_error", "refused");
      });
      mount(language, async () => {
        listCalls += 1;
        return patched ? [{ ...dropped, enabled: false }, kept] : [dropped, kept];
      });
      await screen.findByRole("switch", { name: text.one(dropped.title!) });
      const includeAll = screen.getByRole("switch", { name: text.all });
      expect(includeAll).toHaveAttribute("aria-checked", "true");
      expect(screen.getByLabelText("answer sources")).toHaveTextContent(
        "src-dropped src-kept",
      );
      fireEvent.click(includeAll);
      await waitFor(() => expect(patch).toHaveBeenCalledTimes(2));
      expect(listCalls).toBe(1);
      releaseDropped();
      await waitFor(() => {
        const selected = screen.getByLabelText("answer sources").textContent;
        const droppedSwitch = screen.getByRole("switch", {
          name: text.one(dropped.title!),
        });
        const keptSwitch = screen.getByRole("switch", {
          name: text.one(kept.title!),
        });
        if (
          listCalls < 2 ||
          selected !== kept.id ||
          droppedSwitch.getAttribute("aria-checked") !== "false" ||
          keptSwitch.getAttribute("aria-checked") !== "true"
        ) {
          throw new Error(
            `lists=${listCalls} selected=${selected} dropped=${droppedSwitch.getAttribute("aria-checked")} kept=${keptSwitch.getAttribute("aria-checked")}`,
          );
        }
      });
      expect(errorToast).toHaveBeenCalledWith(text.refused);
    },
  );
  it("refreshes after every bulk write succeeds", async () => {
    localStorage.setItem("glm.language", "en");
    let listCalls = 0;
    const written: string[] = [];
    vi.spyOn(toast, "error").mockImplementation(() => "");
    vi.spyOn(sourceAPI, "patch").mockImplementation(async (_nb, id, value) => {
      written.push(id);
      const source = id === dropped.id ? dropped : kept;
      return { ...source, enabled: value.enabled ?? source.enabled };
    });
    mount("en", async () => {
      listCalls += 1;
      return written.length < 2
        ? [dropped, kept]
        : [
            { ...dropped, enabled: false },
            { ...kept, enabled: false },
          ];
    });
    await screen.findByRole("switch", { name: copy.en.one(dropped.title!) });
    fireEvent.click(screen.getByRole("switch", { name: copy.en.all }));
    await waitFor(() => {
      expect(listCalls).toBeGreaterThanOrEqual(2);
      expect(screen.getByLabelText("answer sources").textContent).toBe("");
    });
    expect(toast.error).not.toHaveBeenCalled();
  });
});
