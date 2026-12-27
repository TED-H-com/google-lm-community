import fs from "node:fs";
import path from "node:path";
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as Tooltip from "@radix-ui/react-tooltip";
import { I18nProvider } from "../src/app/i18n";
import { ThemeProvider } from "../src/app/theme";
import { Workspace } from "../src/features/workspace/Workspace";
import { notebookAPI } from "../src/features/notebooks/api";
import { sourceAPI } from "../src/features/sources/api";
import { chatAPI } from "../src/features/chat/api";
const root = path.resolve(__dirname, "..");
const css = [
  "src/styles/tokens.css",
  "src/styles/app.css",
]
  .map((file) => fs.readFileSync(path.join(root, file), "utf-8"))
  .join("\n");
const desktop = 1440;
function matchesWidth(query: string, width: number) {
  const mins = [...query.matchAll(/min-width:\s*(\d+)px/g)].map((match) =>
    Number(match[1]),
  );
  const maxes = [...query.matchAll(/max-width:\s*(\d+)px/g)].map((match) =>
    Number(match[1]),
  );
  return mins.every((value) => width >= value) && maxes.every((value) => width <= value);
}
function visit(rules: CSSRuleList, width: number, apply: (rule: CSSStyleRule) => void, active = true) {
  for (const rule of rules) {
    if (rule instanceof CSSStyleRule) {
      if (active) apply(rule);
    } else if (rule instanceof CSSMediaRule) {
      visit(
        rule.cssRules,
        width,
        apply,
        matchesWidth(rule.media.mediaText, width),
      );
    }
  }
}
function declared(element: Element, property: string) {
  let winner: { value: string; rank: number[] } | undefined;
  let order = 0;
  const consider = (selector: string, value: string) => {
    if (!value || !element.matches(selector)) return;
    order += 1;
    const classes = selector.match(/\.[\w-]+|\[[^\]]+\]/g)?.length ?? 0;
    const elements =
      selector.replace(/\.[\w-]+|\[[^\]]+\]/g, "").match(/[a-zA-Z][\w-]*/g)
        ?.length ?? 0;
    const rank = [classes, elements, order];
    if (
      !winner ||
      rank[0] > winner.rank[0] ||
      (rank[0] === winner.rank[0] && rank[1] > winner.rank[1]) ||
      (rank[0] === winner.rank[0] &&
        rank[1] === winner.rank[1] &&
        rank[2] > winner.rank[2])
    )
      winner = { value: value.trim(), rank };
  };
  for (const sheet of document.styleSheets) {
    visit(sheet.cssRules, desktop, (rule) => {
      for (const selector of rule.selectorText.split(","))
        consider(selector.trim(), rule.style.getPropertyValue(property));
    });
  }
  return winner?.value ?? "";
}
function custom(element: Element, name: string): string {
  for (let node: Element | null = element; node; node = node.parentElement) {
    if (!(node instanceof HTMLElement)) continue;
    const inline = node.style.getPropertyValue(name).trim();
    if (inline) return inline;
  }
  let value = "";
  for (const sheet of document.styleSheets) {
    visit(sheet.cssRules, desktop, (rule) => {
      if (rule.selectorText.split(",").some((selector) => selector.trim() === ":root")) {
        const next = rule.style.getPropertyValue(name).trim();
        if (next) value = next;
      }
    });
  }
  return value;
}
function resolve(value: string, element: Element): string {
  const match = value.match(/^var\(\s*(--[\w-]+)\s*(?:,\s*(.+))?\)$/);
  if (!match) return value;
  return custom(element, match[1]) || (match[2] ? resolve(match[2].trim(), element) : "");
}
function usedWidth(element: Element) {
  return resolve(declared(element, "width"), element);
}
function setViewportWidth(width: number) {
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    writable: true,
    value: width,
  });
  fireEvent(window, new Event("resize"));
}
function mount(theme: "light" | "dark", language: "en" | "zh-Hant" = "en", width = desktop) {
  setViewportWidth(width);
  document.documentElement.dataset.theme = theme;
  const style = document.createElement("style");
  style.dataset.workspaceWidths = "true";
  style.textContent = css;
  document.head.appendChild(style);
  localStorage.setItem("glm.language", language);
  vi.spyOn(notebookAPI, "get").mockResolvedValue({
    slug: "urban",
    title: "Urban cooling",
    language,
  } as never);
  vi.spyOn(sourceAPI, "list").mockResolvedValue([]);
  vi.spyOn(chatAPI, "threads").mockResolvedValue([]);
  vi.spyOn(chatAPI, "notebookModels").mockResolvedValue({
    items: [],
    defaults: {},
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider>
        <I18nProvider>
          <Tooltip.Provider>
            <Workspace nb="urban" />
          </Tooltip.Provider>
        </I18nProvider>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}
function press(separator: HTMLElement, key: string, times: number) {
  for (let step = 0; step < times; step += 1)
    fireEvent.keyDown(separator, { key });
}
afterEach(() => {
  cleanup();
  document.head.querySelector("[data-workspace-widths]")?.remove();
  delete document.documentElement.dataset.theme;
  localStorage.clear();
  vi.restoreAllMocks();
});
const labels = {
  en: {
    toggleSources: "Toggle sources",
    resizeSources: "Resize panel Sources",
    resizeNotes: "Resize panel Notes",
    ask: "Ask",
  },
  "zh-Hant": {
    toggleSources: "切換來源面板",
    resizeSources: "調整面板寬度 來源",
    resizeNotes: "調整面板寬度 筆記",
    ask: "提問",
  },
} as const;
describe("workspace panel widths", () => {
  it.each(["light", "dark"] as const)(
    "follows the resize controls at desktop width (%s)",
    async (theme) => {
      mount(theme);
      fireEvent.click(screen.getByRole("button", { name: "Toggle sources" }));
      const sources = await screen.findByRole("separator", {
        name: "Resize panel Sources",
      });
      const notes = screen.getByRole("separator", {
        name: "Resize panel Notes",
      });
      const sourcesPane = sources.closest(".sources-pane");
      const notesPane = notes.closest(".right-pane");
      expect(sourcesPane).not.toBeNull();
      expect(notesPane).not.toBeNull();
      expect(usedWidth(sourcesPane!)).toBe("280px");
      expect(usedWidth(notesPane!)).toBe("360px");
      press(sources, "ArrowRight", 13);
      press(notes, "ArrowLeft", 18);
      expect(sources).toHaveAttribute("aria-valuenow", "480");
      expect(notes).toHaveAttribute("aria-valuenow", "640");
      expect(sources.closest(".workspace")).toHaveStyle({
        "--source-width": "480px",
        "--right-width": "640px",
      });
      expect({
        sources: usedWidth(sourcesPane!),
        notes: usedWidth(notesPane!),
      }).toEqual({ sources: "480px", notes: "640px" });
    },
  );
  it.each([
    ["light", "en"],
    ["dark", "en"],
    ["light", "zh-Hant"],
    ["dark", "zh-Hant"],
  ] as const)(
    "leaves the chat pane at least 320px wide when maximized side panels narrow to 1280px (%s, %s)",
    async (theme, language) => {
      const copy = labels[language];
      mount(theme, language, 1440);
      fireEvent.click(screen.getByRole("button", { name: copy.toggleSources }));
      const sources = await screen.findByRole("separator", {
        name: copy.resizeSources,
      });
      const notes = screen.getByRole("separator", {
        name: copy.resizeNotes,
      });
      const sourcesPane = sources.closest(".sources-pane")!;
      const notesPane = notes.closest(".right-pane")!;
      const chatPane = document.querySelector(".chat-pane")!;
      press(sources, "ArrowRight", 13);
      press(notes, "ArrowLeft", 18);
      expect(usedWidth(sourcesPane)).toBe("480px");
      expect(usedWidth(notesPane)).toBe("640px");
      setViewportWidth(1280);
      const leftPx = Number.parseInt(usedWidth(sourcesPane), 10);
      const rightPx = Number.parseInt(usedWidth(notesPane), 10);
      expect(leftPx).toBeGreaterThanOrEqual(248);
      expect(rightPx).toBeGreaterThanOrEqual(320);
      expect(1280 - leftPx - rightPx).toBeGreaterThanOrEqual(320);
      press(sources, "ArrowRight", 5);
      press(notes, "ArrowLeft", 5);
      const afterLeftPx = Number.parseInt(usedWidth(sourcesPane), 10);
      const afterRightPx = Number.parseInt(usedWidth(notesPane), 10);
      expect(1280 - afterLeftPx - afterRightPx).toBeGreaterThanOrEqual(320);
      expect(resolve(declared(chatPane, "min-width"), chatPane)).toBe("320px");
      expect(
        screen.getByRole("button", { name: copy.ask }).closest(".composer"),
      ).not.toBeNull();
    },
  );
});
