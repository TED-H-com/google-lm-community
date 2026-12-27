import fs from "node:fs";
import path from "node:path";
import { describe, it, expect, afterEach } from "vitest";
import { render, screen, cleanup } from "@testing-library/react";
const root = path.resolve(__dirname, "..");
const css = [
  "src/styles/tokens.css",
  "node_modules/@milkdown/crepe/lib/theme/common/code-mirror.css",
  "node_modules/@milkdown/crepe/lib/theme/common/link-tooltip.css",
  "src/features/notes-editor/editor.css",
]
  .map((file) => fs.readFileSync(path.join(root, file), "utf-8"))
  .join("\n");
function splitSelectors(selector: string) {
  const parts: string[] = [];
  let current = "";
  let depth = 0;
  for (const char of selector) {
    if (char === "(") depth += 1;
    else if (char === ")") depth -= 1;
    if (char === "," && depth === 0) {
      parts.push(current.trim());
      current = "";
    } else current += char;
  }
  if (current.trim()) parts.push(current.trim());
  return parts;
}
function specificity(selector: string): [number, number, number] {
  const ids = selector.match(/#[\w-]+/g)?.length ?? 0;
  const classes =
    selector.match(/\.[\w-]+|\[[^\]]+\]|:(?![:])[\w-]+(?:\([^)]*\))?/g)
      ?.length ?? 0;
  const stripped = selector
    .replace(/#[\w-]+/g, "")
    .replace(/\.[\w-]+|\[[^\]]+\]|:(?![:])[\w-]+(?:\([^)]*\))?/g, "")
    .replace(/::[\w-]+/g, " ");
  const elements = stripped.match(/[a-zA-Z][\w-]*/g)?.length ?? 0;
  return [ids, classes, elements];
}
function declared(element: Element, property: string, shorthand?: string) {
  let winner: { value: string; rank: [number, number, number, number] } | undefined;
  let order = 0;
  for (const sheet of document.styleSheets) {
    for (const rule of sheet.cssRules) {
      if (!(rule instanceof CSSStyleRule)) continue;
      for (const selector of splitSelectors(rule.selectorText)) {
        if (!element.matches(selector)) continue;
        const value =
          rule.style.getPropertyValue(property) ||
          (shorthand ? rule.style.getPropertyValue(shorthand) : "");
        if (!value) continue;
        order += 1;
        const spec = specificity(selector);
        const rank: [number, number, number, number] = [...spec, order];
        if (
          !winner ||
          rank[0] > winner.rank[0] ||
          (rank[0] === winner.rank[0] && rank[1] > winner.rank[1]) ||
          (rank[0] === winner.rank[0] &&
            rank[1] === winner.rank[1] &&
            rank[2] > winner.rank[2]) ||
          (rank[0] === winner.rank[0] &&
            rank[1] === winner.rank[1] &&
            rank[2] === winner.rank[2] &&
            rank[3] > winner.rank[3])
        ) {
          winner = { value: value.trim(), rank };
        }
      }
    }
  }
  return winner?.value ?? "";
}
function mount(theme: "light" | "dark") {
  document.head.insertAdjacentHTML("beforeend", `<style>${css}</style>`);
  document.documentElement.dataset.theme = theme;
  render(
    <div className="note-block-editor">
      <div className="milkdown">
        <div className="milkdown-code-block">
          <div className="tools">
            <button type="button" className="language-button">
              Python
            </button>
            <div className="tools-button-group">
              <button type="button" className="copy-button">
                Copy
              </button>
            </div>
          </div>
          <div className="preview-panel">
            <div className="preview-label">Preview</div>
          </div>
        </div>
        <div className="milkdown-link-edit">
          <div className="link-edit">
            <div className="button">Edit link</div>
          </div>
        </div>
      </div>
    </div>,
  );
}
afterEach(() => {
  cleanup();
  document.head.querySelector("style")?.remove();
  delete document.documentElement.dataset.theme;
});
describe("code block control tokens", () => {
  it.each(["light", "dark"] as const)(
    "keeps language and copy controls on the caption size and token radius (%s)",
    (theme) => {
      expect(css).toContain("--glm-reading: 15px");
      expect(css).toContain("--crepe-base-font-size: var(--glm-reading)");
      mount(theme);
      const language = screen.getByRole("button", { name: "Python" });
      const copy = screen.getByRole("button", { name: "Copy" });
      const preview = screen.getByText("Preview");
      const link = screen.getByText("Edit link");
      const problems: string[] = [];
      const font = (name: string, element: Element) => {
        const value = declared(element, "font-size");
        if (value !== "var(--glm-caption)")
          problems.push(
            `${name} font-size is ${value}; 0.75 × 15px is 11.25px, outside the type scale`,
          );
      };
      font("language", language);
      font("copy", copy);
      font("preview", preview);
      font("link", link);
      for (const corner of [
        "border-top-left-radius",
        "border-top-right-radius",
        "border-bottom-right-radius",
        "border-bottom-left-radius",
      ]) {
        const value = declared(copy, corner, "border-radius");
        if (value !== "var(--glm-r1)")
          problems.push(`copy ${corner} is ${value}, outside the radius scale`);
      }
      expect(problems).toEqual([]);
    },
  );
});
