import {
  lazy,
  Suspense,
  useEffect,
  useRef,
  useState,
  type RefObject,
} from "react";
import { useBlocker } from "@tanstack/react-router";
import { useI18n } from "../../app/i18n";
import { Loading, ErrorState, Derived, Modal, errorText } from "../../components/ui";
import { Markdown } from "../../components/Markdown";
import { useQueryClient } from "@tanstack/react-query";
import { usePermissions } from "../shell/api";
import { openDraft, retainDraft } from "./drafts";
import { notesAPI, type NoteSnapshot } from "./api";
import type { BlockHandle } from "./BlockEditor";
import type { InsertAction } from "./crepe";
import { InsertDialog } from "./InsertDialog";
import { References } from "./References";
import { Passage } from "./Passage";
import { markdownLabel, parsePassageLink } from "./links";
const BlockEditor = lazy(() => import("./BlockEditor"));
export function NoteEditor({
  nb,
  note,
  onClose,
  onSaved,
  leaveGuard,
}: {
  nb: string;
  note: NoteSnapshot;
  onClose: () => void;
  onSaved: () => void;
  leaveGuard: RefObject<(() => Promise<boolean>) | null>;
}) {
  const { t } = useI18n();
  const { canWrite } = usePermissions();
  const [, render] = useState(0);
  const client = useQueryClient();
  const [save] = useState(() =>
    openDraft(client, nb, note, () => render((n) => n + 1)),
  );
  const [mode, setModeState] = useState<"blocks" | "markdown">(
    () => save.mode,
  );
  const setMode = (next: "blocks" | "markdown") => {
    save.mode = next;
    setModeState(next);
  };
  const [generation, setGeneration] = useState(0);
  const [action, setAction] = useState<InsertAction>();
  const [passage, setPassage] = useState<string>();
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<unknown>();
  const [closeBlocked, setCloseBlocked] = useState(false);
  const handle = useRef<BlockHandle | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const managed = save.base.metadata.managed_by;
  const readOnly = !!managed || !canWrite;
  const resolveUrl = (url: string) => save.base.resolved_links?.[url] ?? url;
  const blocker = useBlocker({
    shouldBlockFn: () => save.dirty || uploading,
    enableBeforeUnload: () => save.dirty || uploading,
    withResolver: true,
  });
  useEffect(() => {
    save.subscribe(() => render((n) => n + 1));
    save.activate();
    const hidden = () => {
      if (document.visibilityState === "hidden") {
        if (handle.current) save.edit(handle.current.read());
        void save.flush(true);
      }
    };
    const close = () => {
      if (handle.current) save.edit(handle.current.read());
      void save.flush(true);
    };
    const online = () => {
      void save.flush();
    };
    document.addEventListener("visibilitychange", hidden);
    window.addEventListener("pagehide", close);
    window.addEventListener("beforeunload", close);
    window.addEventListener("online", online);
    return () => {
      document.removeEventListener("visibilitychange", hidden);
      window.removeEventListener("pagehide", close);
      window.removeEventListener("beforeunload", close);
      window.removeEventListener("online", online);
      // The engine is created/replaced after this effect starts. Read its latest
      // handle at unmount so the final keystrokes are saved, not an earlier snapshot.
      // eslint-disable-next-line react-hooks/exhaustive-deps
      if (handle.current) save.edit(handle.current.read());
      retainDraft(client, nb, note.id, save);
      save.dispose();
      if (save.state !== "offline") void save.flush(true);
    };
  }, [save, client, nb, note.id]);
  useEffect(() => {
    if (save.state === "saved") onSaved();
  }, [save.state, save.base, onSaved]);
  useEffect(() => {
    leaveGuard.current = async () => {
      if (uploading) return false;
      if (handle.current) save.edit(handle.current.read());
      await save.flush();
      if (save.dirty && save.state !== "conflict") setCloseBlocked(true);
      return !save.dirty;
    };
    return () => {
      leaveGuard.current = null;
    };
  }, [leaveGuard, save, uploading]);
  const synchronize = () => {
    if (handle.current) save.edit(handle.current.read());
  };
  const insert = (text: string) => {
    if (mode === "blocks" && handle.current) handle.current.insert(text);
    else save.edit(`${save.text}\n\n${text}`);
  };
  const upload = async (file: File) => {
    setUploading(true);
    setError(undefined);
    try {
      return await notesAPI.attachment(nb, file);
    } catch (error) {
      setError(error);
      throw error;
    } finally {
      setUploading(false);
    }
  };
  const attach = async (files: File[]) => {
    for (const file of files) {
      try {
        const result = await upload(file);
        insert(
          `${result.media_type.startsWith("image/") ? "!" : ""}[${markdownLabel(result.filename)}](${result.url})`,
        );
        await save.flush();
      } catch {
        return;
      }
    }
  };
  const headings = save.text.split("\n").flatMap((line, index) => {
    const match = line.match(/^(#{1,6})\s+(.+)/);
    return match ? [{ index, level: match[1].length, text: match[2] }] : [];
  });
  const links = Array.from(
    save.text.matchAll(/\[([^\]\n]+)\]\(([^\s)]+)\)/g),
  ).flatMap((match) =>
    parsePassageLink(match[2].replace(/\\&/g, "&"))
      ? [{ label: match[1], url: resolveUrl(match[2].replace(/\\&/g, "&")) }]
      : [],
  );
  return (
    <section className="note-editor-view">
      <header className="panel-header">
        <button
          className="plain"
          disabled={uploading}
          onClick={async () => {
            synchronize();
            await save.flush();
            if (save.dirty && save.state !== "conflict") setCloseBlocked(true);
            else onClose();
          }}
        >
          {t("common.back")}
        </button>
        <span className="note-save-status" role="status">
          {readOnly ? t("editor.readOnly") : t(`editor.${save.state}`)}
        </span>
        {save.base.provenance === "derived" && <Derived />}
        {save.base.base_version > 0 && (
          <span className="caption muted">
            {t("editor.version", { number: save.base.base_version })}
          </span>
        )}
      </header>
      <div className="note-editor-scroll">
        <div className="note-title-row">
          <label>
            <span className="sr-only">{t("common.title")}</span>
            <input
              className="note-title"
              aria-label={t("common.title")}
              placeholder={t("editor.untitled")}
              value={save.title}
              readOnly={readOnly}
              onChange={(e) => save.edit(save.text, e.target.value)}
            />
          </label>
        </div>
        {!!managed && (
          <p className="managed-note">
            {t(
              managed === "joplin" ? "editor.managedJoplin" : "editor.managed",
              { app: String(managed) },
            )}
          </p>
        )}
        {!managed && !canWrite && (
          <p className="managed-note">{t("auth.readOnly")}</p>
        )}
        {!readOnly && (
          <div className="note-tools">
            <div className="tabs">
              <button
                aria-pressed={mode === "blocks"}
                onClick={() => {
                  setMode("blocks");
                  setGeneration((n) => n + 1);
                }}
              >
                {t("editor.blocks")}
              </button>
              <button
                aria-pressed={mode === "markdown"}
                onClick={() => {
                  synchronize();
                  setMode("markdown");
                }}
              >
                {t("editor.markdown")}
              </button>
            </div>
            <div className="row wrap">
              <button onClick={() => setAction("citation")}>
                {t("editor.citation")}
              </button>
              <button onClick={() => setAction("ask")}>
                {t("editor.ask")}
              </button>
              <button
                onClick={() => fileInput.current?.click()}
                disabled={uploading}
              >
                {t(uploading ? "editor.uploading" : "editor.attachment")}
              </button>
              <input
                className="sr-only"
                type="file"
                multiple
                ref={fileInput}
                aria-label={t("editor.attachment")}
                onChange={(e) => {
                  void attach(Array.from(e.target.files ?? []));
                  e.target.value = "";
                }}
              />
            </div>
          </div>
        )}
        {!!error && <ErrorState error={errorText(error, t)} />}
        {save.state === "offline" && (
          <ErrorState error={errorText(save.error, t)} retry={() => void save.flush()} />
        )}
        <div className="note-writing-layout">
          <div
            className="note-writing"
            onDropCapture={(e) => {
              if (!readOnly && e.dataTransfer.files.length) {
                e.preventDefault();
                e.stopPropagation();
                void attach(Array.from(e.dataTransfer.files));
              }
            }}
            onPasteCapture={(e) => {
              if (!readOnly && e.clipboardData.files.length) {
                e.preventDefault();
                e.stopPropagation();
                void attach(Array.from(e.clipboardData.files));
              }
            }}
          >
            {readOnly ? (
              <Markdown text={save.text} resolveUrl={resolveUrl} />
            ) : mode === "markdown" ? (
              <textarea
                className="note-markdown"
                aria-label={t("editor.body")}
                value={save.text}
                onChange={(e) => save.edit(e.target.value)}
                onCompositionStart={() => {
                  save.composing = true;
                }}
                onCompositionEnd={() => {
                  save.composing = false;
                  save.schedule();
                }}
              />
            ) : (
              <Suspense fallback={<Loading />}>
                <BlockEditor
                  key={generation}
                  text={save.text}
                  handle={handle}
                  onChange={(text) => save.edit(text)}
                  onComposition={(active) => {
                    save.composing = active;
                    if (!active) save.schedule();
                  }}
                  onAction={setAction}
                  onUpload={async (file) => (await upload(file)).url}
                  onPassage={setPassage}
                  resolveUrl={resolveUrl}
                  onFailure={() => setMode("markdown")}
                />
              </Suspense>
            )}
          </div>
          <aside className="note-context">
            <details open>
              <summary>{t("editor.outline")}</summary>
              {headings.length ? (
                headings.map((h, index) => (
                  <button
                    className="plain"
                    key={h.index}
                    onClick={() =>
                      document
                        .querySelectorAll(
                          ".note-writing :is(h1,h2,h3,h4,h5,h6)",
                        )
                        .item(index)
                        ?.scrollIntoView({
                          block: "center",
                          behavior: "smooth",
                        })
                    }
                  >
                    {h.text}
                  </button>
                ))
              ) : (
                <p className="caption muted">{t("editor.noHeadings")}</p>
              )}
            </details>
            <details open>
              <summary>{t("editor.cited")}</summary>
              <References
                nb={nb}
                urls={links.map((link) => link.url)}
                onOpen={setPassage}
              />
            </details>
          </aside>
        </div>
      </div>
      {!readOnly && (
        <footer className="panel-footer">
          <span className="caption muted">{t("editor.placeholder")}</span>
          <button
            className="primary"
            disabled={uploading || save.state === "saving" || !save.dirty}
            onClick={async () => {
              synchronize();
              await save.flush();
              if (!save.dirty) onClose();
            }}
          >
            {t("common.save")}
          </button>
        </footer>
      )}
      {action && (
        <InsertDialog
          nb={nb}
          action={action}
          onClose={() => setAction(undefined)}
          onInsert={insert}
        />
      )}
      <Modal
        title={t("editor.conflict")}
        description={t("editor.conflictHelp")}
        open={save.state === "conflict"}
        onOpenChange={() => {}}
      >
        <div className="note-conflict-preview">
          <h3>{t("editor.yourVersion")}</h3>
          <pre>{save.text}</pre>
          <h3>{t("editor.theirVersion")}</h3>
          <pre>{save.theirs?.text}</pre>
        </div>
        <div className="dialog-actions">
          {(["mine", "theirs", "both"] as const).map((choice) => (
            <button
              key={choice}
              onClick={async () => {
                try {
                  await save.resolve(choice);
                  setGeneration((n) => n + 1);
                } catch (error) {
                  setError(error);
                }
              }}
            >
              {t(`editor.${choice}`)}
            </button>
          ))}
        </div>
      </Modal>
      <Modal
        title={t("editor.jump")}
        open={!!passage}
        onOpenChange={(open) => {
          if (!open) setPassage(undefined);
        }}
      >
        {passage && <Passage nb={nb} url={passage} />}
      </Modal>
      <Modal
        title={t("editor.closeHelp")}
        open={closeBlocked || blocker.status === "blocked"}
        onOpenChange={(open) => {
          setCloseBlocked(open);
          if (!open) blocker.reset?.();
        }}
      >
        <div className="dialog-actions">
          <button
            onClick={() => {
              setCloseBlocked(false);
              blocker.reset?.();
            }}
          >
            {t("common.cancel")}
          </button>
          <button
            onClick={async () => {
              synchronize();
              await save.flush();
              if (!save.dirty) {
                setCloseBlocked(false);
                if (blocker.status === "blocked") blocker.proceed();
                else onClose();
              }
            }}
          >
            {t("common.save")}
          </button>
        </div>
      </Modal>
    </section>
  );
}
