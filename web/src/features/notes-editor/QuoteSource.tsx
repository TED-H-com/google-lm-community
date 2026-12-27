import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { Source } from "../../api/types";
import { useI18n } from "../../app/i18n";
import { Modal, Loading, ErrorState, sourceTitle, errorText } from "../../components/ui";
import { toast } from "../../components/toasts";
import { usePermissions } from "../shell/api";
import { notesAPI } from "./api";
import { passageLink, quoteMarkdown } from "./links";
async function readAll<T>(
  load: (
    cursor: string,
  ) => Promise<{ items: T[]; next_cursor: string | null }>,
): Promise<{ items: T[]; next_cursor: null }> {
  const items: T[] = [];
  const seen = new Set<string>();
  let cursor = "";
  for (;;) {
    const page = await load(cursor);
    items.push(...page.items);
    const next = page.next_cursor ?? "";
    if (!next || seen.has(next)) return { items, next_cursor: null };
    seen.add(next);
    cursor = next;
  }
}
type SelectedPassage = {
  source_id: string;
  version: number;
  start: number;
  end: number;
  text: string;
};
export function QuoteSource({
  nb,
  source,
  passage,
}: {
  nb: string;
  source: Source;
  passage?: SelectedPassage;
}) {
  const { t } = useI18n();
  const { canWrite } = usePermissions();
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState<SelectedPassage | undefined>(
    passage,
  );
  const [noteId, setNoteId] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const notes = useQuery({
    queryKey: ["editor-notes", nb],
    queryFn: () =>
      readAll((cursor) => notesAPI.list(nb, "", "updated", cursor)),
    enabled: open,
  });
  const passages = useQuery({
    queryKey: ["editor-source-chunks", nb, source.id],
    queryFn: () => readAll((cursor) => notesAPI.chunks(nb, source.id, cursor)),
    enabled: open && !passage,
  });
  const config = useQuery({
    queryKey: ["notes-config", nb],
    queryFn: () => notesAPI.config(nb),
  });
  const backlinks = useQuery({
    queryKey: ["note-backlinks", nb, source.id],
    queryFn: () => notesAPI.citing(nb, source.id),
  });
  const markdown = selected
    ? (source.provenance === "derived" ? "<!-- glm:derived -->\n\n" : "") +
      quoteMarkdown(
        selected.text,
        sourceTitle(source, t),
        (config.data?.public_url ?? "") +
          passageLink({
            nb,
            source: source.id,
            version: selected.version,
            start: selected.start,
            end: selected.end,
          }),
      )
    : "";
  return (
    <section className="note-source-tools">
      {canWrite && (
        <button
          onClick={() => setOpen(true)}
          disabled={!source.current_version}
        >
          {t("editor.quote")}
        </button>
      )}
      <h3>{t("editor.backlinks")}</h3>
      {backlinks.isPending ? (
        <Loading />
      ) : backlinks.error ? (
        <ErrorState error={errorText(backlinks.error, t)} retry={() => void backlinks.refetch()} />
      ) : backlinks.data.items.length ? (
        backlinks.data.items.map((note) => (
          <a
            key={note.id}
            href={`/n/${encodeURIComponent(nb)}/notes?note=${note.id}`}
          >
            {sourceTitle(note, t)}
          </a>
        ))
      ) : (
        <p className="caption muted">{t("editor.noBacklinks")}</p>
      )}
      <Modal title={t("editor.quote")} open={open} onOpenChange={setOpen}>
        {!!error && <ErrorState error={errorText(error, t)} />}
        {!passage && (
          <label>
            {t("editor.passage")}
            <select
              value={selected?.start ?? ""}
              onChange={(e) => {
                const chunk = passages.data?.items.find(
                  (c) => c.char_start === Number(e.target.value),
                );
                if (chunk)
                  setSelected({
                    source_id: source.id,
                    version: chunk.version,
                    start: chunk.char_start,
                    end: chunk.char_end,
                    text: chunk.text,
                  });
              }}
            >
              <option value="" disabled>
                {t("editor.passage")}
              </option>
              {passages.data?.items.map((c) => (
                <option key={c.id} value={c.char_start}>
                  {Array.from(c.text).slice(0, 70).join("")}
                </option>
              ))}
            </select>
          </label>
        )}
        {passages.error && <ErrorState error={errorText(passages.error, t)} retry={() => void passages.refetch()} />}
        {selected && (
          <blockquote className="note-quote-preview">
            {selected.text}
          </blockquote>
        )}
        <label>
          {t("editor.chooseNote")}
          <select
            value={noteId}
            disabled={!notes.isSuccess}
            onChange={(e) => setNoteId(e.target.value)}
          >
            <option value="">{t("editor.new")}</option>
            {notes.data?.items
              .filter((n) => !n.metadata.managed_by)
              .map((n) => (
                <option value={n.id} key={n.id}>
                  {sourceTitle(n, t)}
                </option>
              ))}
          </select>
        </label>
        {notes.isPending && <Loading />}
        {notes.error && <ErrorState error={errorText(notes.error, t)} retry={() => void notes.refetch()} />}
        <div className="dialog-actions">
          <button
            disabled={!selected}
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(markdown);
                toast.success(t("editor.copied"));
              } catch (error) {
                setError(error);
              }
            }}
          >
            {t("editor.quoteCopy")}
          </button>
          <button
            className="primary"
            disabled={!selected || !notes.isSuccess || busy}
            onClick={async () => {
              if (!selected || !notes.isSuccess || busy) return;
              setBusy(true);
              setError(undefined);
              try {
                if (noteId) {
                  const note = await notesAPI.get(nb, noteId);
                  await notesAPI.save(
                    nb,
                    note,
                    `${note.text}\n\n${markdown}`,
                    note.title,
                  );
                } else
                  await notesAPI.create(
                    nb,
                    markdown,
                    source.title?.trim() ? source.title.trim() : null,
                  );
                setOpen(false);
                toast.success(t("common.saved"));
              } catch (error) {
                setError(error);
              } finally {
                setBusy(false);
              }
            }}
          >
            {t(busy ? "common.working" : "editor.insertQuote")}
          </button>
        </div>
      </Modal>
    </section>
  );
}
