import { createRef } from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { I18nProvider } from "../src/app/i18n";
import BlockEditor, { type BlockHandle } from "../src/features/notes-editor/BlockEditor";

beforeAll(() => {
  class VisibleObserver {
    constructor(private callback: IntersectionObserverCallback) {}
    observe(target: Element) {
      this.callback(
        [{ isIntersecting: true, target } as IntersectionObserverEntry],
        this as unknown as IntersectionObserver,
      );
    }
    disconnect() {}
    unobserve() {}
    takeRecords() {
      return [];
    }
  }
  vi.stubGlobal("IntersectionObserver", VisibleObserver);
});

const fence = "```python\nprint('shade')\n```\n";
const copy = { en: "Copy", "zh-Hant": "複製" } as const;
const fieldName = { en: "Code editor", "zh-Hant": "程式碼編輯器" } as const;

function mount(language: keyof typeof fieldName) {
  localStorage.setItem("glm.language", language);
  const handle = createRef<BlockHandle>();
  render(
    <I18nProvider>
      <BlockEditor
        text={fence}
        handle={handle}
        onChange={() => {}}
        onComposition={() => {}}
        onAction={() => {}}
        onUpload={async () => ""}
        onPassage={() => {}}
        onFailure={() => {
          throw new Error("editor failed to mount");
        }}
      />
    </I18nProvider>,
  );
}

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("code editor name", () => {
  it.each(["en", "zh-Hant"] as const)(
    "names the editable code field (%s)",
    async (language) => {
      mount(language);
      expect(
        await screen.findByRole("button", { name: copy[language] }),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /python/i })).toBeInTheDocument();
      const field = document.querySelector<HTMLElement>(".cm-content");
      expect(field?.getAttribute("contenteditable")).toBe("true");
      expect(field).toHaveAttribute("aria-label", fieldName[language]);
    },
    20000,
  );
});
