import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { catalogs, I18nProvider } from "../src/app/i18n";
import { ErrorState, errorText } from "../src/components/ui";
import { APIError } from "../src/api/client";
import { Pages } from "../src/features/pages/Pages";
import { pagesAPI } from "../src/features/pages/api";
import { sourceAPI } from "../src/features/sources/api";
const codes = ["stream_interrupted", "stream_unavailable"] as const;
const question = "Which streets should gain shade first?";
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
describe("stream error codes", () => {
  it.each(["en", "zh-Hant"] as const)(
    "uses the generic sentence without unknown API details (%s)",
    (language) => {
      localStorage.setItem("glm.language", language);
      const { rerender } = render(
        <I18nProvider><ErrorState error={new APIError(502, "future_code", "future_code")} /></I18nProvider>,
      );
      expect(screen.getByRole("alert")).toHaveTextContent(catalogs[language]["error.unknown"]);
      expect(screen.getByRole("alert")).not.toHaveTextContent("future_code");
      rerender(
        <I18nProvider><ErrorState error={new APIError(502, "future_code", "English server detail")} /></I18nProvider>,
      );
      expect(screen.getByRole("alert")).toHaveTextContent(catalogs[language]["error.unknown"]);
      expect(screen.getByRole("alert")).not.toHaveTextContent("English server detail");
    },
  );
  it.each(["en", "zh-Hant"] as const)(
    "recognizes a catalogued stream code in an API error (%s)",
    (language) => {
      localStorage.setItem("glm.language", language);
      render(<I18nProvider><ErrorState error={new APIError(502, "stream_unavailable", "")} /></I18nProvider>);
      expect(screen.getByRole("alert")).toHaveTextContent(catalogs[language]["error.code.stream_unavailable"]);
    },
  );
  it("fails when a stream code has no text in either catalogue", () => {
    for (const code of codes) {
      for (const language of ["en", "zh-Hant"] as const) {
        const text = catalogs[language][`error.code.${code}`];
        expect(text, `${language} ${code}`).toBeTruthy();
        expect(text).not.toBe(code);
      }
    }
  });
  it("translates a known stream code and hides an unknown code behind the generic sentence", () => {
    const t = (key: string) => catalogs.en[key] ?? key;
    expect(errorText(new Error("stream_interrupted"), t)).toBe(
      catalogs.en["error.code.stream_interrupted"],
    );
    expect(errorText(new Error("not_a_real_code"), t)).toBe(
      catalogs.en["error.unknown"],
    );
    expect(errorText("database_error", t)).toBe("database_error");
    expect(errorText(new Error("Notebook unavailable"), t)).toBe(
      "Notebook unavailable",
    );
  });
  it.each(["en", "zh-Hant"] as const)(
    "shows the localized interruption on a page instead of the raw code (%s)",
    async (language) => {
      localStorage.setItem("glm.language", language);
      vi.spyOn(sourceAPI, "list").mockResolvedValue([]);
      vi.spyOn(pagesAPI, "list").mockResolvedValue([]);
      vi.spyOn(pagesAPI, "status").mockResolvedValue({
        available: true,
        reason: null,
        png_available: false,
      });
      vi.spyOn(pagesAPI, "send").mockRejectedValue(new Error("stream_interrupted"));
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
      const label = language === "en" ? "Your question" : "你的問題";
      const ask = language === "en" ? "Ask notebook" : "詢問筆記本";
      const box = await screen.findByLabelText(label);
      fireEvent.change(box, { target: { value: question } });
      const button = screen.getByRole("button", { name: ask });
      await waitFor(() => expect(button).toBeEnabled());
      fireEvent.click(button);
      const alert = await screen.findByRole("alert");
      expect(alert).not.toHaveTextContent("stream_interrupted");
      expect(alert).toHaveTextContent(
        catalogs[language]["error.code.stream_interrupted"],
      );
    },
  );
});
