import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { I18nProvider } from "../src/app/i18n";
import { NoteEditor } from "../src/features/notes-editor/NoteEditor";
import { notesAPI, type NoteSnapshot } from "../src/features/notes-editor/api";

vi.mock("@tanstack/react-router", () => ({
  useBlocker: () => ({ status: "idle" }),
}));
vi.mock("../src/features/shell/api", () => ({
  usePermissions: () => ({ canWrite: true }),
}));
vi.mock("../src/features/notes-editor/crepe", () => ({
  createNoteEditor: async ({
    root,
    text,
  }: {
    root: HTMLElement;
    text: string;
  }) => {
    const input = document.createElement("textarea");
    input.setAttribute("aria-label", "Engine text");
    input.value = text;
    root.appendChild(input);
    // Model the engine's latest text before its debounced change notification.
    // Keep the real BlockEditor lifecycle and the real NoteAutosave queue.
    return {
      read: () => input.value,
      insert: () => {},
      destroy: async () => {},
    };
  },
}));

afterEach(() => vi.restoreAllMocks());

const note: NoteSnapshot = {
  id: "note-one",
  title: "Note",
  text: "Original text",
  metadata: {},
  provenance: "original",
  base_version: 1,
  revision: null,
  updated_at: "2026-11-12T00:00:00Z",
  status: "ready",
};

it.each(["navigation", "close", "notebook"])(
  "saves the latest engine text immediately before unmount (%s)",
  async (reason) => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const saved = vi
      .spyOn(notesAPI, "save")
      .mockImplementation(async (_nb, base, text, title) => ({
        ...base,
        text,
        title,
      }));
    const leaveGuard = { current: null };
    const content = (nb: string | null) => (
      <QueryClientProvider client={client}>
        <I18nProvider>
          {nb ? (
            <NoteEditor
              key={nb}
              nb={nb}
              note={note}
              leaveGuard={leaveGuard}
              onClose={() => {}}
              onSaved={() => {}}
            />
          ) : (
            <p>{reason}</p>
          )}
        </I18nProvider>
      </QueryClientProvider>
    );
    const view = render(content("first"));
    try {
      const editor = await screen.findByRole("textbox", {
        name: "Engine text",
      });
      expect(saved).not.toHaveBeenCalled();
      fireEvent.change(editor, {
        target: { value: "Last keystroke 最新內容 😀" },
      });
      // No timer advance or save notification between typing and teardown.
      if (reason === "close") view.unmount();
      else view.rerender(content(reason === "notebook" ? "second" : null));
      await waitFor(() =>
        expect(saved).toHaveBeenCalledWith(
          "first",
          note,
          "Last keystroke 最新內容 😀",
          "Note",
          true,
        ),
      );
      expect(saved).toHaveBeenCalledTimes(1);
    } finally {
      view.unmount();
      client.clear();
    }
  },
);
