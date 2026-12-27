import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { I18nProvider } from "../src/app/i18n";
import { Archive } from "../src/features/archive/Archive";
import * as archive from "../src/features/archive/api";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("refreshes the displayed notebook title on a terminal restore event before the stream closes", async () => {
  let title = "Before restore";
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  client.setQueryData(["session"], {
    authenticated: true,
    auth_disabled: true,
    notebook: null,
  });
  client.setQueryData(["notebook", "test"], title);
  const running: archive.RestoreStatus = {
    id: "restore",
    state: "running",
    phase: "loading",
    archive: null,
    progress: {
      table: null,
      tables_done: 0,
      tables_total: 0,
      rows_done: 0,
      rows_total: 0,
      bytes_done: 0,
      bytes_total: 0,
    },
    verification: null,
    reembedding: null,
    error: null,
    started_at: new Date().toISOString(),
    finished_at: null,
    actor: "user:owner",
  };
  vi.spyOn(archive.archiveAPI, "restoreState").mockResolvedValue({
    notebook: { slug: "test", state: "restoring", empty: null, content: [] },
    restore: running,
  });
  let send!: Parameters<typeof archive.followRestore>[1];
  vi.spyOn(archive, "followRestore").mockImplementation(
    async (_nb, onEvent, signal) => {
      send = onEvent;
      return new Promise<boolean>((resolve) =>
        signal?.addEventListener("abort", () => resolve(false), { once: true }),
      );
    },
  );
  function NotebookTitle() {
    const query = useQuery({
      queryKey: ["notebook", "test"],
      queryFn: async () => title,
    });
    return <h1>{query.data}</h1>;
  }
  const { unmount } = render(
    <QueryClientProvider client={client}>
      <I18nProvider>
        <NotebookTitle />
        <Archive nb="test" />
      </I18nProvider>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(archive.followRestore).toHaveBeenCalled());
  await act(async () => {
    title = "Restored notebook";
    send("done", {
      ...running,
      state: "succeeded",
      phase: "done",
      finished_at: new Date().toISOString(),
    });
  });
  await screen.findByRole("heading", { name: "Restored notebook" });
  unmount();
  client.clear();
});
