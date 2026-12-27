import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as Tooltip from "@radix-ui/react-tooltip";
import { I18nProvider } from "../src/app/i18n";
import { APIError } from "../src/api/client";
import { Archive } from "../src/features/archive/Archive";
import { Download } from "../src/features/archive/Download";
import * as archiveTransport from "../src/features/archive/api";
import { archiveAPI, type RestoreState } from "../src/features/archive/api";

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    <I18nProvider>
      <Tooltip.Provider>{children}</Tooltip.Provider>
    </I18nProvider>
  </QueryClientProvider>
);
const state = (patch: Partial<RestoreState["notebook"]>): RestoreState => ({
  notebook: { slug: "nb", state: "ready", empty: true, content: [], ...patch },
  restore: null,
});
afterEach(() => vi.restoreAllMocks());

describe("backup and move states", () => {
  it("shows a loading state while the restore state is pending", () => {
    localStorage.setItem("glm.language", "en");
    vi.spyOn(archiveAPI, "restoreState").mockImplementation(
      () => new Promise(() => {}),
    );
    render(<Archive nb="nb" />, { wrapper });
    expect(document.querySelector("#archive .loading")).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Download archive" }),
    ).toBeEnabled();
  });
  it("explains an unreachable notebook and blocks the download", async () => {
    vi.spyOn(archiveAPI, "restoreState").mockResolvedValue(
      state({ state: "unreachable", empty: null }),
    );
    render(<Archive nb="nb" />, { wrapper });
    expect(
      await screen.findByText(
        "The notebook database cannot be reached right now. Check its connection, then try again.",
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Download archive" }),
    ).toBeDisabled();
  });
  it("turns a failed state request into a sentence with retry", async () => {
    vi.spyOn(archiveAPI, "restoreState").mockRejectedValue(
      new APIError(404, "notebook_not_found", "Unknown notebook nb"),
    );
    render(<Archive nb="nb" />, { wrapper });
    expect(
      await screen.findByText(
        "This notebook is not registered on the server. Check the notebook list.",
      ),
    ).toBeVisible();
    expect(screen.getByText("Details: Unknown notebook nb")).toBeVisible();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
  });
  it("offers the upload only for an empty notebook", async () => {
    vi.spyOn(archiveAPI, "restoreState").mockResolvedValue(state({}));
    render(<Archive nb="nb" />, { wrapper });
    expect(
      await screen.findByRole("button", { name: "Choose file" }),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Restore" })).toBeDisabled();
    const credBox = screen.getByRole("checkbox", {
      name: "This is my own backup: bring its access tokens and channel credentials",
    });
    expect(credBox).not.toBeChecked();
    expect(
      screen.getByText(
        /Credentials are included only when a passphrase is set/,
      ),
    ).toBeVisible();
  });
  it("shows an incomplete restore when notebook.state is restoring and offers the form again without polling", async () => {
    const spy = vi.spyOn(archiveAPI, "restoreState").mockResolvedValue({
      notebook: { slug: "nb", state: "restoring", empty: null, content: [] },
      restore: {
        id: "01JRESTORE0000000000000001",
        state: "incomplete",
        phase: "loading",
        archive: {
          notebook_title: "城市降溫 · Urban cooling",
          notebook_id: "01JARCHIVENOTEBOOK00000000",
          created_at: "2026-11-09T22:15:00Z",
          without_credentials: true,
          encrypted: false,
          bytes: 4096,
        },
        progress: {
          table: "chunks",
          tables_done: 4,
          tables_total: 11,
          rows_done: 11,
          rows_total: 246,
          bytes_done: 2048,
          bytes_total: 4096,
        },
        verification: null,
        reembedding: null,
        error: {
          code: "restore_failed",
          detail: "The server stopped while loading table chunks.",
        },
        started_at: "2026-11-10T08:02:00Z",
        finished_at: "2026-11-10T08:03:10Z",
        actor: "user:owner",
      },
    });
    render(<Archive nb="nb" />, { wrapper });
    expect(await screen.findByText("Incomplete")).toBeVisible();
    expect(
      screen.getByText(
        "Details: The server stopped while loading table chunks.",
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Choose file" })).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Restore again" }),
    ).toBeDisabled();
    expect(
      screen.getByText(
        "A restore into this notebook did not finish, so an archive would be partial. Run the restore again first.",
      ),
    ).toBeVisible();
    expect(spy).toHaveBeenCalledTimes(1);
  });
  it("clears the passphrase after a download completes", async () => {
    localStorage.setItem("glm.language", "en");
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        new ReadableStream<Uint8Array>({
          start(c) {
            c.enqueue(new Uint8Array([1, 2, 3, 4]));
            c.close();
          },
        }),
        {
          status: 200,
          headers: {
            "Content-Disposition":
              'attachment; filename="nb-20261110T000000Z.glma"',
          },
        },
      ),
    );
    URL.createObjectURL = vi.fn(() => "blob:mock");
    URL.revokeObjectURL = vi.fn();
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    render(<Download nb="nb" blocked={null} />, { wrapper });
    const passInput = screen.getByLabelText(
      "Passphrase (optional)",
    ) as HTMLInputElement;
    fireEvent.change(passInput, { target: { value: "my-secret-passphrase" } });
    expect(passInput.value).toBe("my-secret-passphrase");

    fireEvent.click(screen.getByRole("button", { name: "Download archive" }));
    expect(
      await screen.findByText(/Saved nb-20261110T000000Z\.glma/),
    ).toBeVisible();
    expect(passInput.value).toBe("");
  });
  it("clears the passphrase after download failure", async () => {
    localStorage.setItem("glm.language", "en");
    vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("offline"));
    render(<Download nb="nb" blocked={null} />, { wrapper });
    const field = screen.getByLabelText("Passphrase (optional)");
    fireEvent.change(field, { target: { value: "秘密備份密碼很長" } });
    fireEvent.click(screen.getByRole("button", { name: "Download archive" }));
    await screen.findByRole("alert");
    expect(field).toHaveValue("");
  });
  it("clears the passphrase after rejected upload", async () => {
    localStorage.setItem("glm.language", "en");
    vi.spyOn(archiveAPI, "restoreState").mockResolvedValue(state({}));
    vi.spyOn(archiveTransport, "uploadRestore").mockRejectedValue(
      new APIError(422, "archive_wrong_passphrase", "Wrong secret"),
    );
    render(<Archive nb="nb" />, { wrapper });
    await screen.findByRole("button", { name: "Choose file" });
    const field = screen.getByLabelText("Passphrase", { exact: true });
    fireEvent.change(field, { target: { value: "秘密備份密碼很長" } });
    fireEvent.change(document.querySelector("input[type=file]")!, {
      target: { files: [new File(["x"], "test.glma")] },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Restore" }),
    );
    await screen.findByRole("alert");
    await waitFor(() =>
      expect(screen.getByLabelText("Passphrase", { exact: true })).toHaveValue(
        "",
      ),
    );
  });
  it("refuses in-memory fallback downloads above maxFallbackBytes and points to glm archive export", async () => {
    localStorage.setItem("glm.language", "en");
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        new ReadableStream<Uint8Array>({
          start(c) {
            c.enqueue(new Uint8Array(32));
            c.close();
          },
        }),
        {
          status: 200,
          headers: {
            "Content-Disposition":
              'attachment; filename="nb-20261110T000000Z.glma"',
          },
        },
      ),
    );

    render(<Download nb="nb" blocked={null} maxFallbackBytes={16} />, {
      wrapper,
    });
    fireEvent.click(screen.getByRole("button", { name: "Download archive" }));
    expect(await screen.findByText(/glm archive export/)).toBeVisible();
  });
});
