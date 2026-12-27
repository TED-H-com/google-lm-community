import { EditorState } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { Crepe } from "@milkdown/crepe";
import {
  editorViewCtx,
  editorViewOptionsCtx,
  serializerCtx,
} from "@milkdown/kit/core";
import { insert, callCommand, $prose } from "@milkdown/kit/utils";
import { clearTextInCurrentBlockCommand, linkSchema } from "@milkdown/kit/preset/commonmark";
import { Plugin } from "@milkdown/kit/prose/state";
import { trailing } from "@milkdown/kit/plugin/trailing";
import {
  citationNode,
  noteLinkResolver,
  passageNode,
  literalNode,
  markdownExtensions,
  MarkdownDraft,
} from "./markdown";
import { parsePassageLink } from "./links";
export type InsertAction = "citation" | "quote" | "ask" | "sourceLink";
export interface EditorOptions {
  root: HTMLElement;
  text: string;
  t: (key: string) => string;
  changed: (text: string) => void;
  composing: (active: boolean) => void;
  action: (action: InsertAction) => void;
  upload: (file: File) => Promise<string>;
  openPassage: (url: string) => void;
  resolveUrl?: (url: string) => string;
}
export async function createNoteEditor(options: EditorOptions) {
  const { t } = options;
  const resolveUrl = options.resolveUrl ?? ((url: string) => url);
  let raw: string[] = [];
  let draft: MarkdownDraft | undefined;
  let composing = false;
  const guardComposition = (event: KeyboardEvent) => {
    if (composing || event.isComposing) event.stopPropagation();
  };
  options.root.addEventListener("keydown", guardComposition, true);
  const icon = (name: string, symbol: string) =>
    `<span title="${t(name)}" aria-label="${t(name)}">${symbol}</span>`;
  const crepe = new Crepe({
    root: options.root,
    defaultValue: options.text,
    features: { [Crepe.Feature.AI]: false, [Crepe.Feature.TopBar]: false },
    featureConfigs: {
      [Crepe.Feature.Placeholder]: { text: t("editor.placeholder") },
      [Crepe.Feature.BlockEdit]: {
        handleAddIcon: icon("editor.addBlock", "+"),
        handleDragIcon: icon("editor.dragBlock", "⋮⋮"),
        textGroup: {
          label: t("editor.text"),
          text: { label: t("editor.text") },
          h1: { label: t("editor.heading1") },
          h2: { label: t("editor.heading2") },
          h3: { label: t("editor.heading3") },
          h4: { label: t("editor.heading4") },
          h5: { label: t("editor.heading5") },
          h6: { label: t("editor.heading6") },
          quote: { label: t("editor.blockquote") },
          divider: { label: t("editor.divider") },
        },
        listGroup: {
          label: t("editor.list"),
          bulletList: { label: t("editor.bullets") },
          orderedList: { label: t("editor.numbered") },
          taskList: { label: t("editor.todo") },
        },
        advancedGroup: {
          label: t("editor.advanced"),
          image: { label: t("editor.image") },
          codeBlock: { label: t("editor.code") },
          table: { label: t("editor.table") },
          math: { label: t("editor.math") },
        },
        buildMenu: (builder) => {
          const group = builder.addGroup("research", t("editor.research"));
          (["citation", "quote", "ask", "sourceLink"] as const).forEach(
            (action) =>
              group.addItem(action, {
                label: t(`editor.${action}`),
                icon: "",
                onRun: (ctx) => {
                  callCommand(clearTextInCurrentBlockCommand.key)(ctx);
                  options.action(action);
                },
              }),
          );
        },
      },
      [Crepe.Feature.Toolbar]: {
        boldLabel: t("editor.bold"),
        italicLabel: t("editor.italic"),
        strikethroughLabel: t("editor.strike"),
        codeLabel: t("editor.inlineCode"),
        linkLabel: t("editor.link"),
        latexLabel: t("editor.inlineMath"),
      },
      [Crepe.Feature.LinkTooltip]: {
        inputPlaceholder: t("editor.pasteLink"),
        linkIcon: t("editor.copy"),
        editButton: t("common.edit"),
        removeButton: t("editor.remove"),
        confirmButton: t("common.confirm"),
      },
      [Crepe.Feature.CodeMirror]: {
        extensions: [
          EditorView.contentAttributes.of({
            "aria-label": t("editor.codeField"),
          }),
          EditorState.phrases.of(
            Object.fromEntries(
              [
                "Find",
                "Replace",
                "next",
                "previous",
                "all",
                "match case",
                "regexp",
                "by word",
                "replace",
                "replace all",
                "close",
                "Go to line",
                "go",
                "Fold line",
                "Unfold line",
                "Folded lines",
                "Unfolded lines",
                "folded code",
                "unfold",
                "to",
                "Completions",
                "Control character",
                "Diagnostics",
                "No diagnostics",
                "Selection deleted",
                "current match",
                "on line",
                "replaced $ matches",
                "replaced match on line $",
              ].map((phrase) => [phrase, t(`editor.cm.${phrase}`)]),
            ),
          ),
        ],
        copyText: t("editor.copy"),
        searchPlaceholder: t("editor.language"),
        noResultText: t("editor.noLanguage"),
        renderLanguage: (language) => language || t("editor.plainText"),
        previewToggleText: (visible) =>
          t(visible ? "common.edit" : "editor.hide"),
        previewLabel: t("editor.preview"),
        previewLoading: t("common.loading"),
      },
      [Crepe.Feature.ImageBlock]: {
        onUpload: options.upload,
        inlineUploadButton: t("editor.upload"),
        inlineUploadPlaceholderText: t("editor.pasteLink"),
        inlineConfirmButton: t("common.confirm"),
        blockUploadButton: t("editor.upload"),
        blockUploadPlaceholderText: t("editor.pasteLink"),
        blockCaptionPlaceholderText: t("editor.imageCaption"),
        blockConfirmButton: t("common.confirm"),
        proxyDomURL: (url) => {
          const resolved = resolveUrl(url);
          return /^(https?:\/\/|\/(?!\/))/.test(resolved) ? resolved : "";
        },
      },
      [Crepe.Feature.Latex]: {
        katexOptions: { errorColor: "var(--glm-danger)" },
        inlineEditConfirm: t("common.confirm"),
      },
      [Crepe.Feature.Table]: {
        addRowIcon: icon("editor.addRow", "+"),
        addColIcon: icon("editor.addColumn", "+"),
        deleteRowIcon: icon("editor.deleteRow", "−"),
        deleteColIcon: icon("editor.deleteColumn", "−"),
        alignLeftIcon: icon("editor.alignLeft", "⇤"),
        alignCenterIcon: icon("editor.alignCenter", "↔"),
        alignRightIcon: icon("editor.alignRight", "⇥"),
        rowDragHandleIcon: icon("editor.moveRow", "⋮⋮"),
        colDragHandleIcon: icon("editor.moveColumn", "⋮⋮"),
      },
    },
  });
  await crepe.editor.remove(trailing);
  crepe.editor
    .use(noteLinkResolver)
    .use(citationNode)
    .use(passageNode)
    .use(literalNode)
    .use(
      markdownExtensions((value) => {
        raw = value;
      }),
    );
  crepe.editor.config((ctx) => {
    ctx.set(noteLinkResolver.key, resolveUrl);
    ctx.update(linkSchema.key, (previous) => (ctx) => ({
      ...previous(ctx),
      toDOM: (mark) => ["a", { ...mark.attrs, href: resolveUrl(mark.attrs.href) }, 0],
    }));
  });
  crepe.editor.config((ctx) =>
    ctx.update(editorViewOptionsCtx, (prev) => ({
      ...prev,
      attributes: {
        "aria-label": t("editor.body"),
        role: "textbox",
        "aria-multiline": "true",
      },
      handleDOMEvents: {
        compositionstart: () => {
          composing = true;
          options.root.classList.add("note-composing");
          options.composing(true);
          return false;
        },
        compositionend: () => {
          composing = false;
          options.root.classList.remove("note-composing");
          options.composing(false);
          return false;
        },
      },
      handleClick: (_view, _pos, event) => {
        const link = (event.target as HTMLElement).closest(
          "a[data-note-citation]",
        );
        const href = link?.getAttribute("href");
        if (!href || !parsePassageLink(href)) return false;
        event.preventDefault();
        options.openPassage(resolveUrl(href));
        return true;
      },
    })),
  );
  crepe.editor.use(
    $prose(
      (ctx) =>
        new Plugin({
          view: () => ({
            update: (view, previous) => {
              if (draft && !view.state.doc.eq(previous.doc)) {
                options.changed(
                  draft.serialize(view.state.doc, ctx.get(serializerCtx)),
                );
              }
            },
          }),
        }),
    ),
  );
  await crepe.create();
  try {
    crepe.editor.action((ctx) => {
      draft = new MarkdownDraft(
        options.text,
        ctx.get(editorViewCtx).state.doc,
        raw,
      );
    });
  } catch (error) {
    await crepe.destroy();
    throw error;
  }
  return {
    insert: (markdown: string) => crepe.editor.action(insert(markdown)),
    read: () =>
      crepe.editor.action((ctx) =>
        draft!.serialize(
          ctx.get(editorViewCtx).state.doc,
          ctx.get(serializerCtx),
        ),
      ),
    destroy: () => {
      options.root.removeEventListener("keydown", guardComposition, true);
      return crepe.destroy();
    },
  };
}
