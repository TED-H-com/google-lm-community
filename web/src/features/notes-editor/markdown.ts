import { $ctx, $node, $remark } from "@milkdown/kit/utils";
import type { Node as ProseNode } from "@milkdown/kit/prose/model";
import type { MarkdownNode } from "@milkdown/kit/transformer";
import { parsePassageLink } from "./links";

type Ast = MarkdownNode & {
  position?: { start: { offset?: number }; end: { offset?: number } };
};
const known = new Set([
  "root",
  "paragraph",
  "text",
  "heading",
  "emphasis",
  "strong",
  "delete",
  "link",
  "image",
  "inlineCode",
  "code",
  "break",
  "thematicBreak",
  "blockquote",
  "list",
  "listItem",
  "table",
  "tableRow",
  "tableCell",
  "math",
  "inlineMath",
  "citation",
  "passage",
]);
const unsupported = (node: Ast): boolean =>
  !known.has(node.type) || !!node.children?.some(unsupported);

export const noteLinkResolver = $ctx((url: string) => url, "noteLinkResolver");
export const citationNode = $node("citation", (ctx) => ({
  group: "inline",
  inline: true,
  atom: true,
  attrs: { href: {}, label: {} },
  parseDOM: [
    {
      tag: "a[data-note-citation]",
      getAttrs: (dom) => ({
        href: (dom as HTMLElement).getAttribute("href"),
        label: (dom as HTMLElement).textContent,
      }),
    },
  ],
  toDOM: (node) => [
    "a",
    {
      href: ctx.isInjected(noteLinkResolver.key)
        ? ctx.get(noteLinkResolver.key)(node.attrs.href)
        : node.attrs.href,
      "data-note-citation": "",
      class: "note-citation",
      contenteditable: "false",
    },
    node.attrs.label,
  ],
  parseMarkdown: {
    match: (node) => node.type === "citation",
    runner: (state, node, type) =>
      state.addNode(type, { href: node.url, label: node.value }),
  },
  toMarkdown: {
    match: (node) => node.type.name === "citation",
    runner: (state, node) =>
      state.addNode(
        "link",
        [{ type: "text", value: node.attrs.label }],
        undefined,
        { url: node.attrs.href },
      ),
  },
}));
export const passageNode = $node("passage", () => ({
  group: "block",
  content: "block+",
  defining: true,
  parseDOM: [{ tag: "blockquote[data-note-passage]" }],
  toDOM: () => [
    "blockquote",
    { "data-note-passage": "", class: "note-passage" },
    0,
  ],
  parseMarkdown: {
    match: (node) => node.type === "passage",
    runner: (state, node, type) =>
      state.openNode(type).next(node.children).closeNode(),
  },
  toMarkdown: {
    match: (node) => node.type.name === "passage",
    runner: (state, node) =>
      state.openNode("blockquote").next(node.content).closeNode(),
  },
}));
export const literalNode = $node("literal_markdown", () => ({
  group: "block",
  atom: true,
  attrs: { value: {} },
  toDOM: (node) =>
    node.attrs.value === "<!-- glm:derived -->"
      ? ["span", { hidden: "true", "data-model-stamp": "" }]
      : [
          "pre",
          { class: "note-literal", "data-literal-markdown": "" },
          ["code", node.attrs.value],
        ],
  parseMarkdown: {
    match: (node) => node.type === "literal_markdown",
    runner: (state, node, type) => state.addNode(type, { value: node.value }),
  },
  toMarkdown: {
    match: (node) => node.type.name === "literal_markdown",
    runner: (state, node) => state.addNode("html", undefined, node.attrs.value),
  },
}));

/** Preserve unknown constructs as inert literal blocks. Never execute imported HTML. */
export function markdownExtensions(onParse: (raw: string[]) => void) {
  return $remark("notes-markdown", () => () => (root, file) => {
    const tree = root as unknown as Ast;
    const source = String(file.value);
    const children = tree.children ?? [];
    onParse(
      children.map((node, index) =>
        source.slice(
          index === 0 ? 0 : (node as Ast).position?.start.offset,
          (children[index + 1] as Ast | undefined)?.position?.start.offset ??
            source.length,
        ),
      ),
    );
    const visit = (node: Ast) => {
      node.children?.forEach(visit);
      if (node.type === "link" && parsePassageLink(String(node.url))) {
        node.type = "citation";
        node.value = node.children?.map((c) => c.value ?? "").join("") ?? "";
        delete node.children;
      }
      if (node.type === "blockquote") {
        const last = node.children?.at(-1)?.children?.at(-1);
        if (last?.type === "citation") node.type = "passage";
      }
    };
    tree.children = children.map((node) => {
      if (unsupported(node))
        return {
          type: "literal_markdown",
          value: source.slice(
            (node as Ast).position?.start.offset,
            (node as Ast).position?.end.offset,
          ),
        };
      visit(node);
      return node;
    });
  });
}

/** Reuse exact bytes for unchanged top-level blocks; serialize edited blocks only. */
export class MarkdownDraft {
  private blocks: { node: ProseNode; raw: string }[] = [];
  constructor(
    private original: string,
    private initial: ProseNode,
    raw: string[],
  ) {
    initial.forEach((node, _offset, index) =>
      this.blocks.push({ node, raw: raw[index] ?? "" }),
    );
    if (
      initial.childCount !== raw.length &&
      !(raw.length === 0 && initial.textContent === "")
    ) {
      throw new Error("Cannot safely map Markdown blocks. Use Markdown mode.");
    }
  }
  serialize(doc: ProseNode, serialize: (doc: ProseNode) => string): string {
    if (doc.eq(this.initial)) return this.original;
    const used = new Set<number>();
    const result: string[] = [];
    doc.forEach((node) => {
      const index = this.blocks.findIndex(
        (block, i) => !used.has(i) && block.node.eq(node),
      );
      if (index >= 0) {
        used.add(index);
        result.push(this.blocks[index].raw);
      } else {
        result.push(serialize(doc.type.create(null, node)));
      }
    });
    return result
      .map((block, i) =>
        i < result.length - 1 && !block.endsWith("\n\n")
          ? `${block.replace(/\n?$/, "")}\n\n`
          : block,
      )
      .join("");
  }
}
