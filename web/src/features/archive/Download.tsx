import { useEffect, useId, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import { APIError } from "../../api/client";
import { archiveDraftKey, type ArchiveDraft } from "./Archive";
import { MIN_PASSPHRASE, openDownload, readBody } from "./api";
import { problemFrom, type Problem } from "./errors";
import { PassphraseField, ProblemAlert, useFormat } from "./parts";

interface Writable {
  write(chunk: Uint8Array): Promise<void>;
  close(): Promise<void>;
  abort(): Promise<void>;
}
type SavePicker = (options: {
  suggestedName: string;
  types: { description: string; accept: Record<string, string[]> }[];
}) => Promise<{ createWritable(): Promise<Writable> }>;

type State =
  | { kind: "idle" }
  | { kind: "starting" }
  | { kind: "receiving"; bytes: number }
  | { kind: "done"; filename: string; bytes: number }
  | { kind: "error"; problem: Problem };

function saveBlob(chunks: Uint8Array[], filename: string) {
  const url = URL.createObjectURL(
    new Blob(chunks as BlobPart[], { type: "application/octet-stream" }),
  );
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.rel = "noopener";
  link.style.display = "none";
  document.body.append(link);
  link.click();
  link.remove();
  // Give the browser time to hand the bytes to its download manager.
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

const isAbort = (e: unknown) =>
  e instanceof DOMException && e.name === "AbortError";

/** Pick where to save. Null means "fall back to a browser download"; "cancelled" means the person backed out. */
async function pickTarget(
  filename: string,
  description: string,
): Promise<Writable | null | "cancelled"> {
  const picker = (window as unknown as { showSaveFilePicker?: SavePicker })
    .showSaveFilePicker;
  if (typeof picker !== "function") return null;
  try {
    const handle = await picker.call(window, {
      suggestedName: filename,
      types: [
        { description, accept: { "application/octet-stream": [".glma"] } },
      ],
    });
    return await handle.createWritable();
  } catch (e) {
    // A lapsed user gesture or a blocked picker still gets the file through the browser.
    return isAbort(e) ? "cancelled" : null;
  }
}

export const MAX_FALLBACK_DOWNLOAD_BYTES = 512 * 1024 * 1024;

export function Download({
  nb,
  blocked,
  maxFallbackBytes = MAX_FALLBACK_DOWNLOAD_BYTES,
}: {
  nb: string;
  blocked: string | null;
  maxFallbackBytes?: number;
}) {
  const { t } = useI18n();
  const f = useFormat();
  const id = useId();
  const client = useQueryClient();
  const initialDraft = client.getQueryData<ArchiveDraft>(archiveDraftKey(nb));
  const [withoutCredentials, setWithoutCredentials] = useState(
    () => initialDraft?.withoutCredentials ?? false,
  );
  const [passphrase, setPassphrase] = useState(
    () => initialDraft?.downloadPassphrase ?? "",
  );
  const [state, setState] = useState<State>({ kind: "idle" });
  const controller = useRef<AbortController | null>(null);
  useEffect(() => {
    client.setQueryData<ArchiveDraft>(archiveDraftKey(nb), (prev) => ({
      ...prev,
      withoutCredentials,
      downloadPassphrase: passphrase,
    }));
  }, [client, nb, withoutCredentials, passphrase]);
  const busy = state.kind === "starting" || state.kind === "receiving";
  const tooShort =
    passphrase.length > 0 && Array.from(passphrase).length < MIN_PASSPHRASE;

  async function start() {
    if (tooShort) {
      setState({
        kind: "error",
        problem: { code: "passphrase_too_short", detail: "" },
      });
      return;
    }
    const abort = new AbortController();
    controller.current = abort;
    setState({ kind: "starting" });
    let keepPassphrase = false;
    try {
      const { body, filename } = await openDownload(nb, {
        withoutCredentials: withoutCredentials || !passphrase,
        passphrase,
        signal: abort.signal,
      });
      const target = await pickTarget(filename, t("archive.fileType"));
      if (target === "cancelled") {
        await body.cancel().catch(() => {});
        setState({ kind: "idle" });
        return;
      }
      const chunks: Uint8Array[] = [];
      let shown = 0;
      try {
        const total = await readBody(
          body,
          async (chunk, received) => {
            if (target) {
              try {
                await target.write(chunk);
              } catch (e) {
                throw new APIError(
                  0,
                  "save_failed",
                  e instanceof Error ? e.message : "",
                );
              }
            } else {
              if (received > maxFallbackBytes) {
                throw new APIError(0, "download_too_large", "");
              }
              chunks.push(chunk);
            }
            const now = performance.now();
            if (now - shown > 100) {
              shown = now;
              setState({ kind: "receiving", bytes: received });
            }
          },
          abort.signal,
        );
        if (target) await target.close();
        else saveBlob(chunks, filename);
        setState({ kind: "done", filename, bytes: total });
      } catch (e) {
        await target?.abort().catch(() => {});
        throw e;
      }
    } catch (e) {
      if (e instanceof APIError && e.status === 401) {
        keepPassphrase = true;
        setState({ kind: "idle" });
      } else if (abort.signal.aborted || isAbort(e)) {
        setState({ kind: "idle" });
      } else {
        setState({ kind: "error", problem: problemFrom(e) });
      }
    } finally {
      if (!keepPassphrase) setPassphrase("");
      if (controller.current === abort) controller.current = null;
    }
  }

  return (
    <div className="archive-part" aria-labelledby={`${id}-title`} role="group">
      <h3 id={`${id}-title`}>{t("archive.download.title")}</h3>
      <form
        className="archive-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (!busy && !blocked) void start();
        }}
      >
        <div>
          <label className="checkbox-label archive-check">
            <input
              type="checkbox"
              checked={withoutCredentials}
              disabled={busy}
              aria-describedby={`${id}-credentials`}
              onChange={(e) => setWithoutCredentials(e.target.checked)}
            />
            {t("archive.download.withoutCredentials")}
          </label>
          <p id={`${id}-credentials`} className="archive-help">
            {t("archive.download.credentialsHelp")}
          </p>
        </div>
        <PassphraseField
          id={`${id}-passphrase`}
          label={t("archive.download.passphrase")}
          help={t("archive.download.passphraseHelp", { min: MIN_PASSPHRASE })}
          autoComplete="new-password"
          value={passphrase}
          disabled={busy}
          invalid={tooShort}
          onChange={(value) => {
            setPassphrase(value);
            if (state.kind === "error") setState({ kind: "idle" });
          }}
        />
        {blocked && <p className="archive-blocked">{t(blocked)}</p>}
        <div className="archive-actions">
          <button className="primary" disabled={busy || !!blocked}>
            {t(busy ? "archive.download.working" : "archive.download.start")}
          </button>
          {busy && (
            <>
              <span className="archive-number" role="status">
                {state.kind === "receiving"
                  ? t("archive.download.received", {
                      bytes: f.bytes(state.bytes),
                    })
                  : t("archive.download.preparing")}
              </span>
              <button
                type="button"
                className="plain"
                onClick={() => controller.current?.abort()}
              >
                {t("common.cancel")}
              </button>
            </>
          )}
          {state.kind === "done" && (
            <span className="archive-number" role="status">
              {t("archive.download.done", {
                file: state.filename,
                bytes: f.bytes(state.bytes),
              })}
            </span>
          )}
        </div>
        {state.kind === "error" && <ProblemAlert problem={state.problem} />}
      </form>
    </div>
  );
}
