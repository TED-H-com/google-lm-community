import type { QueryClient } from "@tanstack/react-query";
import { NoteAutosave } from "./autosave";
import type { NoteSnapshot } from "./api";

const prefix = "editor-unsaved";
const guards = new WeakSet<QueryClient>();
/** In-memory recovery when the workspace temporarily replaces its notes panel.
 * The session's query cache is cleared on sign-out. Nothing goes to browser storage.
 */
export function openDraft(
  client: QueryClient,
  nb: string,
  note: NoteSnapshot,
  changed: () => void,
) {
  if (!guards.has(client)) {
    guards.add(client);
    client.setQueryDefaults([prefix], { gcTime: Infinity });
    const drafts = () =>
      client
        .getQueriesData<NoteAutosave>({ queryKey: [prefix] })
        .flatMap(([, draft]) => (draft?.dirty ? [draft] : []));
    window.addEventListener("beforeunload", (event) => {
      if (drafts().length) {
        event.preventDefault();
        event.returnValue = "";
        drafts().forEach((draft) => void draft.flush(true));
      }
    });
    window.addEventListener("online", () =>
      drafts().forEach((draft) => void draft.flush()),
    );
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden")
        drafts().forEach((draft) => void draft.flush(true));
    });
  }
  const key = [prefix, nb, note.id];
  const retained = client.getQueryData<NoteAutosave>(key);
  const draft = retained?.dirty
    ? retained
    : new NoteAutosave(nb, note, changed);
  draft.subscribe(changed);
  return draft;
}
export function retainDraft(
  client: QueryClient,
  nb: string,
  openedId: string,
  draft: NoteAutosave,
) {
  draft.subscribe(() => {});
  if (draft.dirty) client.setQueryData([prefix, nb, openedId], draft);
  else client.removeQueries({ queryKey: [prefix, nb, openedId], exact: true });
}
