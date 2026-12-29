import { lazy, Suspense, useCallback, useRef, useState } from "react";
import {
  useInfiniteQuery,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import {
  Empty,
  Loading,
  ErrorState,
  Derived,
  sourceTitle,
  errorText,
} from "../../components/ui";
import { usePermissions } from "../shell/api";
import { notesAPI, type NoteSnapshot } from "./api";
const NoteEditor = lazy(() =>
  import("./NoteEditor").then((module) => ({ default: module.NoteEditor })),
);
import "./notes.css";
export function Notes({
  nb,
  compact = false,
}: {
  nb: string;
  compact?: boolean;
}) {
  const { t } = useI18n();
  const { canWrite } = usePermissions();
  const client = useQueryClient();
  const selectedKey = ["editor-selected", nb, compact ? "compact" : "page"];
  const [selected, setSelectedState] = useState<string | null>(
    () =>
      client.getQueryData<string | null>(selectedKey) ??
      (compact ? null : new URLSearchParams(location.search).get("note")),
  );
  const setSelected = useCallback(
    (id: string | null) => {
      client.setQueryData(selectedKey, id);
      setSelectedState(id);
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [client, nb, compact],
  );
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState("updated");
  const leaveGuard = useRef<(() => Promise<boolean>) | null>(null);
  const [pinError, setPinError] = useState<unknown>();
  const refresh = useCallback(() => {
    void client.invalidateQueries({ queryKey: ["editor-notes", nb] });
    void client.invalidateQueries({ queryKey: ["sources", nb] });
  }, [client, nb]);
  const notes = useInfiniteQuery({
    queryKey: ["editor-notes", nb, search, sort],
    initialPageParam: "",
    queryFn: ({ pageParam }) => notesAPI.list(nb, search, sort, pageParam),
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  const items = notes.data?.pages.flatMap((page) => page.items) ?? [];
  const content = useQuery({
    queryKey: ["editor-snapshot", nb, selected],
    queryFn: () => notesAPI.get(nb, selected!),
    enabled: !!selected && selected !== "new",
    staleTime: 0,
  });
  const select = async (id: string | null) => {
    if (leaveGuard.current && !(await leaveGuard.current())) return;
    if (id && id !== "new")
      void client.removeQueries({ queryKey: ["editor-snapshot", nb, id] });
    setSelected(id);
  };
  const fresh: NoteSnapshot = {
    id: "",
    title: null,
    text: "",
    base_version: 0,
    revision: null,
    metadata: {},
    provenance: "original",
    updated_at: "",
    status: "pending",
  };
  const list = (
    <aside className="note-library">
      <header className="panel-header">
        <h2>{t("editor.title")}</h2>
        {canWrite && (
          <button
            className={compact || selected ? "secondary" : "primary"}
            onClick={() => void select("new")}
          >
            {t("editor.new")}
          </button>
        )}
      </header>
      <div className="note-list-filters">
        <input
          aria-label={t("editor.search")}
          placeholder={t("editor.search")}
          value={search}
          onChange={(e) => {
            setSearch(e.target.value);
          }}
        />
        <select
          aria-label={t("editor.sort")}
          value={sort}
          onChange={(e) => {
            setSort(e.target.value);
          }}
        >
          <option value="updated">{t("editor.updated")}</option>
          <option value="title">{t("editor.alphabetical")}</option>
          <option value="oldest">{t("editor.oldest")}</option>
        </select>
      </div>
      <div className="note-list-scroll">
        {!!pinError && <ErrorState error={errorText(pinError, t)} />}
        {notes.isPending ? (
          <Loading />
        ) : notes.error ? (
          <ErrorState error={errorText(notes.error, t)} retry={() => void notes.refetch()} />
        ) : !items.length ? (
          !compact && !search ? null : (
            <Empty
              title={t(
                search
                  ? "editor.noResults"
                  : canWrite
                    ? "editor.empty"
                    : "editor.emptyReadOnly",
              )}
              detail={
                search
                  ? undefined
                  : t(
                      canWrite ? "editor.emptyHelp" : "editor.emptyReadOnlyHelp",
                    )
              }
            />
          )
        ) : (
          items.map((note) => (
            <div
              className={`note-list-item ${selected === note.id ? "selected" : ""}`}
              key={note.id}
            >
              <button className="note-row" onClick={() => void select(note.id)}>
                <span>
                  <strong>{sourceTitle(note, t)}</strong>
                  <span className="row wrap caption muted">
                    {note.metadata.notes_pinned === true && (
                      <span>{t("editor.pinned")}</span>
                    )}
                    {note.provenance === "derived" && <Derived />}
                    {!!note.metadata.managed_by && (
                      <span>{String(note.metadata.managed_by)}</span>
                    )}
                  </span>
                </span>
              </button>
              {canWrite && (
                <button
                  className="plain note-pin"
                  aria-label={t(
                    note.metadata.notes_pinned ? "editor.unpin" : "editor.pin",
                  )}
                  onClick={async () => {
                    try {
                      await notesAPI.pin(
                        nb,
                        note.id,
                        !note.metadata.notes_pinned,
                      );
                      refresh();
                    } catch (error) {
                      setPinError(error);
                    }
                  }}
                >
                  {note.metadata.notes_pinned ? "◆" : "◇"}
                </button>
              )}
            </div>
          ))
        )}
        {notes.hasNextPage && (
          <button
            disabled={notes.isFetchingNextPage}
            onClick={() => void notes.fetchNextPage()}
          >
            {t("editor.more")}
          </button>
        )}
      </div>
      {compact && (
        <a
          className="note-open-page"
          href={`/n/${encodeURIComponent(nb)}/notes`}
        >
          {t("editor.open")}
        </a>
      )}
    </aside>
  );
  const isEmpty =
    !notes.isPending && !notes.error && !items.length && !search;
  return (
    <div
      className={`notes-screen ${compact ? "notes-compact" : ""} ${selected ? "has-note" : ""} ${isEmpty ? "is-empty" : ""}`}
    >
      {(!compact || !selected) && list}
      {selected ? (
        selected === "new" || content.data ? (
          <Suspense fallback={<Loading />}>
            <NoteEditor
              key={selected}
              nb={nb}
              note={selected === "new" ? fresh : content.data!}
              onSaved={refresh}
              leaveGuard={leaveGuard}
              onClose={() => {
                void select(null);
                refresh();
              }}
            />
          </Suspense>
        ) : content.error ? (
          <ErrorState
            error={errorText(content.error, t)}
            retry={() => void content.refetch()}
          />
        ) : (
          <Loading />
        )
      ) : (
        !compact && (
          <section className="note-welcome" aria-label={t("editor.title")}>
            <Empty
              title={t(
                !isEmpty
                  ? "editor.selectNote"
                  : canWrite
                    ? "editor.empty"
                    : "editor.emptyReadOnly",
              )}
              detail={t(
                !isEmpty
                  ? "editor.selectNoteHelp"
                  : canWrite
                    ? "editor.emptyHelp"
                    : "editor.emptyReadOnlyHelp",
              )}
            >
              {canWrite && (
                <button onClick={() => void select("new")}>
                  {t("editor.new")}
                </button>
              )}
            </Empty>
          </section>
        )
      )}
    </div>
  );
}
