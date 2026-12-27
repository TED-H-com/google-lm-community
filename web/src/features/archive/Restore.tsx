import { StatusChip } from "../../components/ui";
import { useEffect, useId, useRef, useState } from "react";
import { useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { APIError } from "../../api/client";
import type { InitRequest } from "../../api/types";
import { useI18n } from "../../app/i18n";
import { Loading } from "../../components/ui";
import { notebookAPI } from "../notebooks/api";
import { usePermissions } from "../shell/api";
import { archiveDraftKey, type ArchiveDraft } from "./Archive";
import {
  archiveAPI,
  followRestore,
  uploadRestore,
  type RestoreState,
  type RestoreStatus,
} from "./api";
import { problemFrom, type Problem } from "./errors";
import {
  PassphraseField,
  ProblemAlert,
  RestoreProgressView,
  RestoreResult,
  useFormat,
} from "./parts";

const wait = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve) => {
    const timer = setTimeout(resolve, ms);
    signal.addEventListener(
      "abort",
      () => {
        clearTimeout(timer);
        resolve();
      },
      { once: true },
    );
  });

export const restoreKey = (nb: string) => ["archive", "restore", nb] as const;

export function Restore({
  nb,
  query,
}: {
  nb: string;
  query: UseQueryResult<RestoreState>;
}) {
  const { t } = useI18n();
  const f = useFormat();
  const id = useId();
  const client = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const uploadAbort = useRef<AbortController | null>(null);
  const followRun = useRef(0);
  const initialDraft = client.getQueryData<ArchiveDraft>(archiveDraftKey(nb));
  const [file, setFile] = useState<File | null>(
    () => initialDraft?.file ?? null,
  );
  const [passphrase, setPassphrase] = useState(
    () => initialDraft?.restorePassphrase ?? "",
  );
  const [withCredentials, setWithCredentials] = useState(
    () => initialDraft?.withCredentials ?? false,
  );
  useEffect(() => {
    client.setQueryData<ArchiveDraft>(archiveDraftKey(nb), (prev) => ({
      ...prev,
      file,
      restorePassphrase: passphrase,
      withCredentials,
    }));
  }, [client, nb, file, passphrase, withCredentials]);
  const [upload, setUpload] = useState<{ sent: number; total: number } | null>(
    null,
  );
  const [live, setLive] = useState<RestoreStatus | null>(null);
  const [problem, setProblem] = useState<Problem | null>(null);
  const [follow, setFollow] = useState(false);
  const [followHeld, setFollowHeld] = useState(false);
  const { isOwner } = usePermissions();
  const [initTitle, setInitTitle] = useState(nb);
  const [initEmbedding, setInitEmbedding] =
    useState<InitRequest["embedding"]>("oracle_onnx");
  const [prepBusy, setPrepBusy] = useState(false);

  const data = query.data;
  const known = live ?? data?.restore ?? null;
  const runningOnServer = data?.restore?.state === "running";

  // Attach to a restore that is already running (for example after the browser was reopened).
  useEffect(() => {
    if (runningOnServer && !followHeld) setFollow(true);
  }, [runningOnServer, query.dataUpdatedAt, followHeld]);

  useEffect(() => {
    if (!follow) return;
    const run = ++followRun.current;
    const abort = new AbortController();
    const signal = abort.signal;
    void (async () => {
      let failures = 0;
      let last: RestoreStatus | null = null;
      let stopFollowing = false;
      while (!signal.aborted) {
        try {
          const finished = await followRestore(
            nb,
            (_event, status) => {
              failures = 0;
              last = status;
              if (status) {
                setLive(status);
                if (status.state !== "running") {
                  void client.invalidateQueries({
                    predicate: (q) => q.queryKey[0] !== "archive",
                  });
                }
              }
            },
            signal,
          );
          if (finished) {
            void client.invalidateQueries({
              predicate: (q) => q.queryKey[0] !== "archive",
            });
            // The stream reported an outcome; confirm it with a fresh state before letting go.
            await client.invalidateQueries({ queryKey: restoreKey(nb) });
            if (signal.aborted) return;
            const fresh = client.getQueryData<RestoreState>(restoreKey(nb));
            const still = fresh?.restore?.state === "running";
            if (!still) break;
            await wait(1000, signal);
            continue;
          }
        } catch (e) {
          if (signal.aborted) return;
          const p = problemFrom(e);
          if (p.code !== "events_lost" && p.code !== "network_error") {
            setProblem(p);
            stopFollowing = true;
            break;
          }
        }
        failures += 1;
        if (failures > 5) {
          setProblem({ code: "events_lost", detail: "" });
          stopFollowing = true;
          break;
        }
        await wait(Math.min(500 * 2 ** failures, 8000), signal);
      }
      if (signal.aborted) return;
      const ended = last as RestoreStatus | null;
      if (stopFollowing) setFollowHeld(true);
      setFollow(false);
      await client.invalidateQueries({ queryKey: restoreKey(nb) });
      if (followRun.current !== run) return;
      const fresh = client.getQueryData<RestoreState>(restoreKey(nb));
      if (
        (fresh || !stopFollowing) &&
        (!ended || ended.state === "running")
      ) {
        setLive(null);
      }
      if (fresh && fresh.restore?.state !== "running") {
        if (fresh.restore?.state) setProblem(null);
        setFollowHeld(false);
      }
      // A finished restore changes everything the notebook shows.
      void client.invalidateQueries({
        predicate: (q) => q.queryKey[0] !== "archive",
      });
    })();
    return () => abort.abort();
  }, [follow, nb, client]);

  async function start() {
    if (!file) return;
    const abort = new AbortController();
    uploadAbort.current = abort;
    setProblem(null);
    setLive(null);
    setUpload({ sent: 0, total: file.size });
    let keepPassphrase = false;
    try {
      const status = await uploadRestore(
        nb,
        file,
        passphrase,
        (sent, total) => setUpload({ sent, total }),
        abort.signal,
        withCredentials,
      );
      setLive(status);
      setFollow(true);
    } catch (e) {
      if (e instanceof APIError && e.status === 401) {
        keepPassphrase = true;
      } else {
        if (!abort.signal.aborted) setProblem(problemFrom(e));
        if (problemFrom(e).code === "restore_running")
          void client.invalidateQueries({ queryKey: restoreKey(nb) });
      }
    } finally {
      if (!keepPassphrase) setPassphrase("");
      uploadAbort.current = null;
      setUpload(null);
    }
  }

  async function initNotebook() {
    setPrepBusy(true);
    setProblem(null);
    try {
      await notebookAPI.init(nb, {
        title: initTitle.trim() || nb,
        embedding: initEmbedding,
      });
      await client.invalidateQueries({ queryKey: restoreKey(nb) });
      await client.invalidateQueries({ queryKey: ["notebook", nb] });
      await client.invalidateQueries({ queryKey: ["notebooks"] });
    } catch (e) {
      setProblem(problemFrom(e));
    } finally {
      setPrepBusy(false);
    }
  }

  async function migrateNotebook() {
    setPrepBusy(true);
    setProblem(null);
    try {
      await notebookAPI.migrate(nb);
      await client.invalidateQueries({ queryKey: restoreKey(nb) });
      await client.invalidateQueries({ queryKey: ["notebook", nb] });
      await client.invalidateQueries({ queryKey: ["notebooks"] });
    } catch (e) {
      setProblem(problemFrom(e));
    } finally {
      setPrepBusy(false);
    }
  }

  async function clearMark() {
    setPrepBusy(true);
    setProblem(null);
    try {
      await archiveAPI.clearRestoreMark(nb);
      setLive(null);
      await client.invalidateQueries({ queryKey: restoreKey(nb) });
      await client.invalidateQueries({ queryKey: ["notebook", nb] });
      await client.invalidateQueries({ queryKey: ["notebooks"] });
    } catch (e) {
      setProblem(problemFrom(e));
    } finally {
      setPrepBusy(false);
    }
  }

  if (query.isPending) return <Loading />;
  if (query.error || !data)
    return (
      <ProblemAlert problem={problemFrom(query.error)}>
        <button type="button" onClick={() => void query.refetch()}>
          {t("common.retry")}
        </button>
      </ProblemAlert>
    );

  if (upload) {
    const percent = upload.total
      ? Math.floor((upload.sent / upload.total) * 100)
      : 0;
    return (
      <div className="archive-progress" role="status" aria-live="polite">
        <div className="archive-progress-head">
          <StatusChip state="running">
            {t("archive.state.running")}
          </StatusChip>
          <strong>{t("archive.upload.title")}</strong>
          <span className="archive-number">
            {t("archive.percent", { percent })}
          </span>
        </div>
        <progress
          max={100}
          value={percent}
          aria-label={t("archive.upload.title")}
        />
        <div className="archive-actions">
          <span className="archive-number archive-counts">
            {t("archive.upload.sent", {
              sent: f.bytes(upload.sent),
              total: f.bytes(upload.total),
            })}
          </span>
          <button
            type="button"
            className="plain"
            onClick={() => uploadAbort.current?.abort()}
          >
            {t("archive.upload.cancel")}
          </button>
        </div>
      </div>
    );
  }

  const streamFailure = problem ? (
    <ProblemAlert problem={problem}>
      <button
        type="button"
        onClick={() => {
          setProblem(null);
          setFollowHeld(false);
          setFollow(true);
        }}
      >
        {t("common.retry")}
      </button>
    </ProblemAlert>
  ) : null;

  if (known?.state === "running" || runningOnServer)
    return known && known.state === "running" ? (
      <>
        <RestoreProgressView status={known} />
        {streamFailure}
      </>
    ) : (
      <>
        <div className="archive-progress" role="status">
          <div className="archive-progress-head">
            <StatusChip state="running">
              {t("archive.state.running")}
            </StatusChip>
            <strong>{t("archive.restore.attaching")}</strong>
          </div>
        </div>
        {streamFailure}
      </>
    );

  const nbState = data.notebook.state;
  const incomplete =
    known?.state === "incomplete" ||
    data.restore?.state === "incomplete" ||
    nbState === "restoring" ||
    (known?.state === "failed" && data.notebook.empty !== false);
  const offer =
    !follow &&
    (incomplete || (nbState === "ready" && data.notebook.empty === true));

  let explanation = null;
  if (nbState === "uninitialized")
    explanation = (
      <div className="archive-note">
        <p>{t("archive.restore.uninitialized")}</p>
        <pre className="archive-code">
          <code>{`glm db init ${nb} --title "…"`}</code>
        </pre>
        {isOwner && (
          <form
            className="archive-form"
            onSubmit={(e) => {
              e.preventDefault();
              void initNotebook();
            }}
          >
            <div className="form-grid">
              <label>
                {t("common.title")}
                <input
                  required
                  value={initTitle}
                  onChange={(e) => setInitTitle(e.target.value)}
                />
              </label>
              <label>
                {t("notebooks.embedding")}
                <select
                  aria-label={t("notebooks.embedding")}
                  value={initEmbedding}
                  onChange={(e) =>
                    setInitEmbedding(e.target.value as InitRequest["embedding"])
                  }
                >
                  <option value="oracle_onnx">{t("notebooks.oracle")}</option>
                  <option value="fake">{t("notebooks.fake")}</option>
                </select>
              </label>
            </div>
            <div className="archive-actions">
              <button disabled={prepBusy}>
                {t(prepBusy ? "common.working" : "notebooks.init")}
              </button>
            </div>
          </form>
        )}
      </div>
    );
  else if (nbState === "needs_migration")
    explanation = (
      <div className="archive-note">
        <p>{t("archive.restore.needsMigration")}</p>
        <pre className="archive-code">
          <code>{`glm db migrate ${nb}`}</code>
        </pre>
        {isOwner && (
          <div className="archive-actions">
            <button
              type="button"
              disabled={prepBusy}
              onClick={() => void migrateNotebook()}
            >
              {t(prepBusy ? "common.working" : "notebooks.migrate")}
            </button>
          </div>
        )}
      </div>
    );
  else if (nbState === "unreachable")
    explanation = (
      <ProblemAlert problem={{ code: "database_unreachable", detail: "" }}>
        <button type="button" onClick={() => void query.refetch()}>
          {t("common.retry")}
        </button>
      </ProblemAlert>
    );
  else if (
    !offer &&
    data.notebook.empty === false &&
    known?.state === "succeeded"
  )
    explanation = (
      <p className="archive-help">{t("archive.restore.nextNeedsEmpty")}</p>
    );
  else if (!offer && data.notebook.empty === false)
    explanation = (
      <div className="archive-note">
        <p>
          {data.notebook.content.length
            ? t("archive.restore.notEmpty", {
                content: f.list(
                  data.notebook.content.map((c) =>
                    t("archive.restore.contentItem", {
                      table: t(`archive.table.${c.table.toLowerCase()}`) === `archive.table.${c.table.toLowerCase()}`
                        ? t("archive.table.other") : t(`archive.table.${c.table.toLowerCase()}`),
                      rows: f.number(c.rows),
                    }),
                  ),
                ),
              })
            : t("archive.restore.notEmptyPlain")}
        </p>
        <p className="archive-help">{t("archive.restore.newNotebook")}</p>
        <pre className="archive-code">
          <code>
            {
              'glm db bootstrap NEW \\\n  --admin-user ADMIN \\\n  --admin-password-env PASSWORD_VAR\nglm db init NEW --title "…"'
            }
          </code>
        </pre>
        <p className="archive-help">{t("archive.restore.replace")}</p>
        <pre className="archive-code">
          <code>{`glm archive import FILE.glma --into ${nb} --replace`}</code>
        </pre>
      </div>
    );
  else if (!offer && !follow)
    explanation = (
      <p className="archive-help">{t("archive.restore.unknownEmpty")}</p>
    );

  return (
    <>
      {known && <RestoreResult status={known} />}
      {problem && !offer && <ProblemAlert problem={problem} />}
      {explanation}
      {offer && (
        <form
          className="archive-form"
          onSubmit={(e) => {
            e.preventDefault();
            void start();
          }}
        >
          {!incomplete && (
            <p className="archive-help">{t("archive.restore.intro")}</p>
          )}
          <div>
            <span className="archive-label" id={`${id}-file-label`}>
              {t("archive.restore.file")}
            </span>
            <div className="archive-file">
              <input
                ref={input}
                id={`${id}-file`}
                className="sr-only"
                type="file"
                accept=".glma,application/octet-stream"
                aria-labelledby={`${id}-file-label`}
                tabIndex={-1}
                onChange={(e) => {
                  setFile(e.target.files?.[0] ?? null);
                  setProblem(null);
                }}
              />
              <button
                type="button"
                aria-describedby={`${id}-file-name`}
                onClick={() => input.current?.click()}
              >
                {t(
                  file ? "archive.restore.otherFile" : "archive.restore.choose",
                )}
              </button>
              <span id={`${id}-file-name`} className="archive-file-name">
                {file
                  ? t("archive.restore.chosen", {
                      name: file.name,
                      bytes: f.bytes(file.size),
                    })
                  : t("archive.restore.noFile")}
              </span>
            </div>
          </div>
          <PassphraseField
            id={`${id}-passphrase`}
            label={t("archive.restore.passphrase")}
            help={t("archive.restore.passphraseHelp")}
            autoComplete="off"
            value={passphrase}
            onChange={setPassphrase}
          />
          <div>
            <label className="checkbox-label archive-check">
              <input
                type="checkbox"
                checked={withCredentials}
                onChange={(e) => setWithCredentials(e.target.checked)}
              />
              {t("archive.restore.withCredentials")}
            </label>
          </div>
          <div className="archive-actions">
            <button disabled={!file}>
              {t(
                incomplete ? "archive.restore.again" : "archive.restore.start",
              )}
            </button>
            {incomplete && isOwner && (
              <button
                type="button"
                disabled={prepBusy}
                onClick={() => void clearMark()}
              >
                {t(
                  prepBusy
                    ? "archive.restore.clearing"
                    : "archive.restore.clear",
                )}
              </button>
            )}
          </div>
          {problem && <ProblemAlert problem={problem} />}
        </form>
      )}
    </>
  );
}
