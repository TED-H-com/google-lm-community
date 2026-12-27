import { useState } from "react";
import { useI18n } from "../../app/i18n";
import { Modal, ErrorState, Derived, sourceTitle, errorText } from "../../components/ui";
import { notesAPI, type PassageHit } from "./api";
import { markdownLabel, quoteMarkdown } from "./links";
import type { InsertAction } from "./crepe";
export function InsertDialog({
  nb,
  action,
  onClose,
  onInsert,
}: {
  nb: string;
  action: InsertAction;
  onClose: () => void;
  onInsert: (text: string) => void;
}) {
  const { t } = useI18n();
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<PassageHit[]>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  return (
    <Modal
      title={t(`editor.${action}`)}
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setError(undefined);
          try {
            if (action === "ask") {
              onInsert((await notesAPI.ask(nb, query)).markdown);
              onClose();
            } else setHits((await notesAPI.passages(nb, query)).items);
          } catch (error) {
            setError(error);
          } finally {
            setBusy(false);
          }
        }}
      >
        <label>
          {t(action === "ask" ? "editor.question" : "editor.findPassage")}
          <input
            autoFocus
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </label>
        <div className="dialog-actions">
          <button className="primary" disabled={busy || !query.trim()}>
            {t(
              busy
                ? "common.working"
                : action === "ask"
                  ? "editor.ask"
                  : "editor.find",
            )}
          </button>
        </div>
      </form>
      {!!error && <ErrorState error={errorText(error, t)} />}
      <div className="note-passage-results">
        {hits?.length === 0 && (
          <p className="muted">{t("editor.noPassages")}</p>
        )}
        {hits?.map((hit, index) => (
          <button
            key={hit.chunk.id}
            className="note-passage-result"
            onClick={() => {
              // URL and PDF sources have no title until a person names them.
              const title = sourceTitle(hit.source, t);
              const text =
                action === "quote"
                  ? quoteMarkdown(hit.chunk.text, title, hit.url)
                  : `[${action === "sourceLink" ? markdownLabel(title) : index + 1}](${hit.url})`;
              onInsert(
                (action === "quote" && hit.source.provenance === "derived"
                  ? "<!-- glm:derived -->\n\n"
                  : "") + text,
              );
              onClose();
            }}
          >
            <strong>{sourceTitle(hit.source, t)}</strong>
            {hit.source.provenance === "derived" && <Derived />}
            <span>{hit.chunk.text}</span>
          </button>
        ))}
      </div>
    </Modal>
  );
}
