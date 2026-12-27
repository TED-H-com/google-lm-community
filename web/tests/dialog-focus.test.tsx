import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { I18nProvider } from "../src/app/i18n";
import { NoteEditor } from "../src/features/notes-editor/NoteEditor";
import { notesAPI, type NoteSnapshot } from "../src/features/notes-editor/api";

const permissions = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@tanstack/react-router", () => ({
  useBlocker: () => ({ status: "idle" }),
}));
vi.mock("../src/features/shell/api", () => ({
  usePermissions: () => ({ canWrite: permissions.canWrite }),
}));
vi.mock("../src/features/notes-editor/crepe", () => ({
  createNoteEditor: async ({
    root,
    text,
  }: {
    root: HTMLElement;
    text: string;
  }) => {
    const input = document.createElement("textarea");
    input.setAttribute("aria-label", "Engine text");
    input.value = text;
    root.appendChild(input);
    return {
      read: () => input.value,
      insert: () => {},
      destroy: async () => {},
    };
  },
}));

const note: NoteSnapshot = {
  id: "note-one",
  title: "Note",
  text: "Original text",
  metadata: {},
  provenance: "original",
  base_version: 1,
  revision: null,
  updated_at: "2026-11-12T00:00:00Z",
  status: "ready",
};

function tabbables() {
  return [
    ...document.querySelectorAll<HTMLElement>(
      "a[href], button:not([disabled]), input:not([disabled]):not([type='hidden']), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])",
    ),
  ].filter((element) => {
    if (element.hasAttribute("data-radix-focus-guard")) return false;
    if (element.closest("[hidden], [aria-hidden='true']")) return false;
    const style = getComputedStyle(element);
    return style.display !== "none" && style.visibility !== "hidden";
  });
}

function nextTab(from: Element | null) {
  const items = tabbables();
  if (!from || from === document.body || from === document.documentElement)
    return items[0] ?? null;
  const index = items.indexOf(from as HTMLElement);
  return items[index + 1] ?? null;
}

function focusName(element: Element | null) {
  if (!element || element === document.body) return "body";
  if (element === document.documentElement) return "document";
  return (
    element.getAttribute("aria-label") ||
    element.textContent?.trim() ||
    element.tagName
  );
}

const labels = {
  en: {
    citation: "Insert citation",
    ask: "Ask the notebook here",
    blocks: "Blocks",
    title: "Title",
  },
  "zh-Hant": {
    citation: "插入引用",
    ask: "在此詢問筆記本",
    blocks: "區塊",
    title: "標題",
  },
} as const;

function mount(language: "en" | "zh-Hant" = "en") {
  localStorage.setItem("glm.language", language);
  permissions.canWrite = true;
  vi.spyOn(notesAPI, "save").mockImplementation(async (_nb, base) => base);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const leaveGuard = { current: null };
  const view = render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <a href="/">google-lm</a>
        <NoteEditor
          nb="urban"
          note={note}
          leaveGuard={leaveGuard}
          onClose={() => {}}
          onSaved={() => {}}
        />
      </I18nProvider>
    </QueryClientProvider>,
  );
  return { view, client };
}

// jsdom does not run a button's activation behaviour for Enter. Dispatch
// Enter, then click when the dialog is still closed, which is what the
// browser does for that key.
async function openCitation(language: "en" | "zh-Hant" = "en") {
  const name = labels[language].citation;
  const citation = await screen.findByRole("button", { name });
  citation.focus();
  const down = new KeyboardEvent("keydown", {
    key: "Enter",
    bubbles: true,
    cancelable: true,
  });
  citation.dispatchEvent(down);
  if (!screen.queryByRole("dialog", { name }))
    fireEvent.click(citation);
  await screen.findByRole("dialog", { name });
  return citation;
}

afterEach(() => {
  permissions.canWrite = true;
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("dialog focus", () => {
  it("returns keyboard focus to Insert citation after Escape", async () => {
    const { view, client } = mount();
    try {
      const citation = await openCitation();
      fireEvent.keyDown(document, { key: "Escape" });
      await waitFor(() =>
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
      );
      await waitFor(() => {
        const focused = document.activeElement;
        expect({
          focused: focusName(focused),
          next: focusName(nextTab(focused)),
        }).toEqual({ focused: "Insert citation", next: "Ask the notebook here" });
      });
      expect(document.activeElement).toBe(citation);
    } finally {
      view.unmount();
      client.clear();
    }
  });

  it("moves focus to the nearest remaining control when the opener is gone", async () => {
    const { view, client } = mount();
    try {
      await openCitation();
      permissions.canWrite = false;
      view.rerender(
        <QueryClientProvider client={client}>
          <I18nProvider>
            <a href="/">google-lm</a>
            <NoteEditor
              nb="urban"
              note={note}
              leaveGuard={{ current: null }}
              onClose={() => {}}
              onSaved={() => {}}
            />
          </I18nProvider>
        </QueryClientProvider>,
      );
      expect(
        screen.queryByRole("button", { name: "Insert citation" }),
      ).toBeNull();
      fireEvent.keyDown(document, { key: "Escape" });
      await waitFor(() =>
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
      );
      await waitFor(() => expect(focusName(document.activeElement)).toBe("Title"));
    } finally {
      view.unmount();
      client.clear();
    }
  });

  it.each(["en", "zh-Hant"] as const)(
    "skips an opener hidden by an ancestor and restores focus to a visible control (%s)",
    async (language) => {
      const { view, client } = mount(language);
      try {
        const citation = await openCitation(language);
        citation.style.display = "flex";
        const ancestor = citation.closest<HTMLElement>(".note-tools")!;
        ancestor.style.display = "none";
        const origFocus = HTMLElement.prototype.focus;
        const hiddenByAncestor = (el: HTMLElement) => {
          for (
            let node: HTMLElement | null = el;
            node;
            node = node.parentElement
          ) {
            if (getComputedStyle(node).display === "none") return true;
          }
          return false;
        };
        vi.spyOn(HTMLElement.prototype, "focus").mockImplementation(function (
          this: HTMLElement,
          options?: FocusOptions,
        ) {
          if (hiddenByAncestor(this)) return;
          origFocus.call(this, options);
        });
        fireEvent.keyDown(document, { key: "Escape" });
        await waitFor(() =>
          expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
        );
        await waitFor(() =>
          expect(focusName(document.activeElement)).toBe(labels[language].title),
        );
      } finally {
        view.unmount();
        client.clear();
      }
    },
  );

  it.each(["en", "zh-Hant"] as const)(
    "falls back to a visible control when focusing the opener does not land (%s)",
    async (language) => {
      const { view, client } = mount(language);
      try {
        const markdown = await screen.findByRole("button", { name: "Markdown" });
        const citation = await openCitation(language);
        vi.spyOn(citation, "focus").mockImplementation(() => {});
        vi.spyOn(markdown, "focus").mockImplementation(() => {});
        fireEvent.keyDown(document, { key: "Escape" });
        await waitFor(() =>
          expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
        );
        await waitFor(() =>
          expect(focusName(document.activeElement)).toBe(labels[language].blocks),
        );
      } finally {
        view.unmount();
        client.clear();
      }
    },
  );
});
