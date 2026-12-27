import { useEffect, useRef, useState } from "react";
import { useI18n } from "../../app/i18n";
import { Loading, ErrorState } from "../../components/ui";
import { parsePassageLink } from "./links";
import { createNoteEditor, type InsertAction } from "./crepe";
import "@milkdown/crepe/theme/common/style.css";
import "./editor.css";
export interface BlockHandle {
  insert: (markdown: string) => void;
  read: () => string;
}
export default function BlockEditor(props: {
  text: string;
  onChange: (text: string) => void;
  onComposition: (v: boolean) => void;
  onAction: (action: InsertAction) => void;
  onUpload: (file: File) => Promise<string>;
  onPassage: (url: string) => void;
  resolveUrl?: (url: string) => string;
  handle: React.RefObject<BlockHandle | null>;
  onFailure: () => void;
}) {
  const { t, language } = useI18n();
  const host = useRef<HTMLDivElement>(null);
  const callbacks = useRef(props);
  callbacks.current = props;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>();
  useEffect(() => {
    let cancelled = false;
    let editor: Awaited<ReturnType<typeof createNoteEditor>> | undefined;
    setLoading(true);
    const mount = document.createElement("div");
    host.current!.appendChild(mount);
    void createNoteEditor({
      root: mount,
      text: callbacks.current.text,
      t,
      changed: (text) => callbacks.current.onChange(text),
      composing: (active) => callbacks.current.onComposition(active),
      action: (action) => callbacks.current.onAction(action),
      upload: (file) => callbacks.current.onUpload(file),
      openPassage: (url) => callbacks.current.onPassage(url),
      resolveUrl: (url) => callbacks.current.resolveUrl?.(url) ?? url,
    })
      .then(async (value) => {
        if (cancelled) {
          await value.destroy();
          return;
        }
        editor = value;
        callbacks.current.handle.current = value;
        setLoading(false);
      })
      .catch((error) => {
        if (!cancelled) {
          setError(error);
          setLoading(false);
          callbacks.current.onFailure();
        }
      });
    return () => {
      cancelled = true;
      mount.remove();
      callbacks.current.handle.current = null;
      if (editor) void editor.destroy();
    };
    // A language change rebuilds labels from the current in-memory draft, without saving it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [language]);
  return (
    <div
      className="note-block-editor"
      onPasteCapture={(event) => {
        const text = event.clipboardData.getData("text/plain");
        if (
          text.trimStart().startsWith(">") &&
          Array.from(text.matchAll(/\]\(([^\s)]+)\)/g)).some((match) =>
            parsePassageLink(match[1].replace(/\\&/g, "&")),
          )
        ) {
          event.preventDefault();
          event.stopPropagation();
          props.handle.current?.insert(text);
        }
      }}
      onClickCapture={(event) => {
        const link = (event.target as HTMLElement).closest(
          "a[data-note-citation]",
        );
        if (link) {
          event.preventDefault();
          event.stopPropagation();
          props.onPassage(link.getAttribute("href")!);
        }
      }}
    >
      {loading && <Loading />}
      {!!error && <ErrorState error={error} />}
      <div ref={host} />
    </div>
  );
}
