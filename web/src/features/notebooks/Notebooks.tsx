import { StatusChip } from "../../components/ui";
import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { BookPanelIcon, PlusIcon } from "@blocksuite/icons/rc";
import { APIError } from "../../api/client";
import { useI18n } from "../../app/i18n";
import { notebookAPI } from "./api";
import { sessionAPI, usePermissions } from "../shell/api";
import {
  Loading,
  ErrorState,
  Empty,
  Status,
  Modal,
  Confirm,
  bytes,
  errorText,
} from "../../components/ui";
import type {
  CloudDatabase,
  DatabaseInfo,
  InitRequest,
  ProfileInfo,
} from "../../api/types";

const STARTING_PREFIX = "glm.cloud.starting.";
const START_ERROR_PREFIX = "glm.cloud.error.";
const STARTING_TTL_MS = 15 * 60 * 1000;

function isPaidStartRefusal(error: unknown): boolean {
  if (
    !(error instanceof APIError) ||
    error.status !== 409 ||
    error.code !== "cloud_start_failed"
  ) {
    return false;
  }
  if (error.problemType && error.problemType !== "about:blank") {
    return error.problemType === "urn:google-lm:cloud:paid-start-refused";
  }
  // Older servers and saved errors have no specific problem type.
  return /not always free/i.test(error.message);
}
export const CLOUD_POLL_MS = 5000;

function readStartingSlugs(): Set<string> {
  const out = new Set<string>();
  try {
    const toRemove: string[] = [];
    for (let i = 0; i < sessionStorage.length; i++) {
      const key = sessionStorage.key(i);
      if (key && key.startsWith(STARTING_PREFIX)) {
        const slug = key.slice(STARTING_PREFIX.length);
        const ts = Number(sessionStorage.getItem(key) ?? "0");
        if (ts > 0) {
          out.add(slug);
        } else {
          toRemove.push(key);
        }
      }
    }
    for (const key of toRemove) sessionStorage.removeItem(key);
  } catch {
    // Ignore storage access errors
  }
  return out;
}

function writeStartingSlug(slug: string, active: boolean) {
  try {
    if (active) {
      if (!sessionStorage.getItem(`${STARTING_PREFIX}${slug}`))
        sessionStorage.setItem(`${STARTING_PREFIX}${slug}`, String(Date.now()));
      sessionStorage.removeItem(`${START_ERROR_PREFIX}${slug}`);
    } else {
      sessionStorage.removeItem(`${STARTING_PREFIX}${slug}`);
    }
  } catch {
    // Ignore storage access errors
  }
}

function readStartErrors(): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  try {
    const now = Date.now();
    const toRemove: string[] = [];
    for (let i = 0; i < sessionStorage.length; i++) {
      const key = sessionStorage.key(i);
      if (key && key.startsWith(START_ERROR_PREFIX)) {
        const slug = key.slice(START_ERROR_PREFIX.length);
        const raw = sessionStorage.getItem(key);
        if (!raw) continue;
        try {
          const parsed = JSON.parse(raw) as {
            status?: number;
            code?: string;
            message?: string;
            problemType?: string;
            ts?: number;
          };
          if (parsed.ts && now - parsed.ts < STARTING_TTL_MS) {
            out[slug] = new APIError(
              parsed.status ?? 409,
              parsed.code ?? "cloud_start_failed",
              parsed.message ?? "",
              parsed.problemType,
            );
          } else {
            toRemove.push(key);
          }
        } catch {
          toRemove.push(key);
        }
      }
    }
    for (const key of toRemove) sessionStorage.removeItem(key);
  } catch {
    // Ignore storage access errors
  }
  return out;
}

function writeStartError(slug: string, err: unknown | null) {
  try {
    const key = `${START_ERROR_PREFIX}${slug}`;
    if (err == null) {
      sessionStorage.removeItem(key);
      return;
    }
    const status = err instanceof APIError ? err.status : 409;
    const code = err instanceof APIError ? err.code : "cloud_start_failed";
    const message = err instanceof Error ? err.message : String(err);
    const problemType = err instanceof APIError ? err.problemType : undefined;
    sessionStorage.setItem(
      key,
      JSON.stringify({ status, code, message, problemType, ts: Date.now() }),
    );
  } catch {
    // Ignore storage access errors
  }
}

function useCloudStarter() {
  const client = useQueryClient();
  const requestStartedAt = useRef(new Map<string, number>());
  const [inFlightSlugs, setInFlightSlugs] = useState<Set<string>>(
    () => new Set(),
  );
  const [startingSlugs, setStartingSlugs] = useState<Set<string>>(() =>
    readStartingSlugs(),
  );
  const [startErrors, setStartErrors] = useState<Record<string, unknown>>(() =>
    readStartErrors(),
  );

  const markStarting = useCallback((slug: string) => {
    let began = requestStartedAt.current.get(slug) ?? Date.now();
    try { began = Number(sessionStorage.getItem(`${STARTING_PREFIX}${slug}`)) || began; } catch { /* Storage is optional. */ }
    requestStartedAt.current.set(slug, began);
    writeStartingSlug(slug, true);
    setStartingSlugs((prev) => {
      if (prev.has(slug)) return prev;
      return new Set(prev).add(slug);
    });
  }, []);

  const clearStarting = useCallback((slug: string) => {
    writeStartingSlug(slug, false);
    setStartingSlugs((prev) => {
      if (!prev.has(slug)) return prev;
      const next = new Set(prev);
      next.delete(slug);
      return next;
    });
  }, []);

  const setStartError = useCallback((slug: string, err: unknown | null) => {
    writeStartError(slug, err);
    setStartErrors((prev) => {
      if (err == null) {
        if (!(slug in prev)) return prev;
        const next = { ...prev };
        delete next[slug];
        return next;
      }
      return { ...prev, [slug]: err };
    });
  }, []);

  useEffect(() => {
    if (!startingSlugs.size) return;
    const expire = () => {
      for (const slug of startingSlugs) {
        let began = requestStartedAt.current.get(slug) ?? 0;
        try { began = Number(sessionStorage.getItem(`${STARTING_PREFIX}${slug}`)) || began; } catch { /* Storage is optional. */ }
        if (began > 0 && Date.now() - began >= STARTING_TTL_MS) {
          clearStarting(slug);
          setInFlightSlugs((previous) => {
            const next = new Set(previous);
            next.delete(slug);
            return next;
          });
          setStartError(slug, new APIError(504, "cloud_start_timeout", ""));
        }
      }
    };
    expire();
    const timer = window.setInterval(expire, 1000);
    return () => window.clearInterval(timer);
  }, [startingSlugs, clearStarting, setStartError]);

  const reconcileSlug = useCallback(
    (slug: string, serverState: string | null | undefined, serverReady: boolean, observedAt: number) => {
      // Cached data from before the command can bridge the request. Every new
      // server observation is authoritative, even while the POST is still pending.
      if (inFlightSlugs.has(slug)) {
        if (observedAt <= (requestStartedAt.current.get(slug) ?? 0)) return;
        setInFlightSlugs((previous) => {
          const next = new Set(previous);
          next.delete(slug);
          return next;
        });
      }
      if (serverReady || serverState === "AVAILABLE") {
        clearStarting(slug);
        setStartError(slug, null);
      } else if (serverState === "STARTING") {
        if (!(slug in startErrors)) markStarting(slug);
      } else if (startingSlugs.has(slug)) {
        clearStarting(slug);
        if (!(slug in startErrors)) setStartError(slug, new APIError(409, "cloud_start_failed", ""));
      }
    },
    [clearStarting, inFlightSlugs, markStarting, setStartError, startErrors, startingSlugs],
  );

  const startCloud = async (slug: string) => {
    requestStartedAt.current.set(slug, Date.now());
    writeStartingSlug(slug, false);
    markStarting(slug);
    setInFlightSlugs((prev) => new Set(prev).add(slug));
    setStartError(slug, null);
    const pollTimer = window.setTimeout(() => {
      void client.invalidateQueries({ queryKey: ["notebooks"] });
      void client.invalidateQueries({ queryKey: ["cloud-databases"] });
    }, 60);
    try {
      await notebookAPI.cloudStart(slug);
      clearStarting(slug);
      setStartError(slug, null);
    } catch (err) {
      clearStarting(slug);
      setStartError(slug, err);
    } finally {
      window.clearTimeout(pollTimer);
      setInFlightSlugs((prev) => {
        if (!prev.has(slug)) return prev;
        const next = new Set(prev);
        next.delete(slug);
        return next;
      });
      void client.invalidateQueries({ queryKey: ["notebooks"] });
      void client.invalidateQueries({ queryKey: ["notebook-storage"] });
      void client.invalidateQueries({ queryKey: ["cloud-databases"] });
    }
  };

  return {
    inFlightSlugs,
    startingSlugs,
    clearStarting,
    reconcileSlug,
    startErrors,
    startCloud,
  };
}

export function Notebooks() {
  const { t, language } = useI18n();
  const client = useQueryClient();
  const session = useQuery({ queryKey: ["session"], queryFn: sessionAPI.get });
  const perms = usePermissions();
  const restricted = session.data?.notebook ?? null;
  const isOwner = perms.isOwner && !restricted;
  const {
    inFlightSlugs,
    startingSlugs,
    reconcileSlug,
    startErrors,
    startCloud,
  } = useCloudStarter();

  const list = useQuery({
    queryKey: ["notebooks", restricted],
    enabled: session.isSuccess,
    queryFn: async (): Promise<DatabaseInfo[]> => {
      if (restricted) {
        const nb = await notebookAPI.get(restricted);
        return [
          {
            slug: restricted,
            state: "ready" as const,
            ...nb,
            counts: {},
            schema_version: 1,
          },
        ];
      }
      return notebookAPI.list();
    },
    refetchInterval: (q) => {
      const items = q.state.data ?? [];
      if (
        inFlightSlugs.size > 0 ||
        items.some((d) => d.cloud_state === "STARTING" && !startErrors[d.slug])
      ) {
        return CLOUD_POLL_MS;
      }
      return false;
    },
  });

  useEffect(() => {
    if (!list.data) return;
    for (const db of list.data) {
      const wasStarting = startingSlugs.has(db.slug);
      const serverReady =
        db.state === "ready" || db.cloud_state === "AVAILABLE";
      reconcileSlug(
        db.slug,
        db.cloud_state,
        serverReady,
        list.dataUpdatedAt,
      );
      if (wasStarting && serverReady) {
        void client.invalidateQueries({ queryKey: ["notebook-storage"] });
      }
    }
  }, [list.data, list.dataUpdatedAt, startingSlugs, reconcileSlug, client]);

  const storage = useQuery({
    queryKey: ["notebook-storage", restricted],
    enabled: session.isSuccess,
    queryFn: () =>
      restricted
        ? notebookAPI.stats(restricted).then((s) => ({ [restricted]: s }))
        : notebookAPI.storage(),
  });

  const cloudProfiles = useQuery({
    queryKey: ["cloud-profiles"],
    queryFn: () => notebookAPI.cloudProfiles(),
    enabled: session.isSuccess && isOwner,
    retry: false,
  });

  const [add, setAdd] = useState(false);
  const [init, setInit] = useState<DatabaseInfo | null>(null);
  const [title, setTitle] = useState("");
  const [embedding, setEmbedding] =
    useState<InitRequest["embedding"]>("oracle_onnx");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();

  const refresh = () => {
    void client.invalidateQueries({ queryKey: ["notebooks"] });
    void client.invalidateQueries({ queryKey: ["notebook-storage"] });
  };

  const sdkMissingInProfiles =
    Boolean(cloudProfiles.data?.length) &&
    cloudProfiles.data!.every((p) => p.error_code === "cloud_sdk_missing");
  const hasCloudAccounts =
    isOwner &&
    (cloudProfiles.data?.length ?? 0) > 0 &&
    !cloudProfiles.error &&
    !sdkMissingInProfiles;
  const sampleProfile = cloudProfiles.data?.[0]?.profile ?? "DEFAULT";

  return (
    <div className="page notebook-page">
      <div className="page-heading">
        <div>
          <h1>{t("notebooks.title")}</h1>
          <p className="muted">{t("notebooks.detail")}</p>
        </div>
        {isOwner && (
          <div className="page-actions">
            <Link className="button" to="/research">
              {t("research.title")}
            </Link>
            {hasCloudAccounts && (
              <Link className="button" to="/cloud">
                {t("cloud.title")}
              </Link>
            )}
            <button onClick={() => setAdd(true)}>
              <PlusIcon />
              {t("notebooks.add")}
            </button>
          </div>
        )}
      </div>
      {session.isPending || list.isPending ? (
        <Loading />
      ) : list.error ? (
        <ErrorState error={errorText(list.error, t)} retry={() => void list.refetch()} />
      ) : !list.data.length ? (
        <Empty title={t("notebooks.empty")} />
      ) : (
        <div className="notebook-grid">
          {list.data.map((db) => {
            const stats = storage.data?.[db.slug];
            const sourceCount =
              typeof db.counts?.sources === "number"
                ? db.counts.sources
                : stats?.sources_by_status
                  ? Object.values(stats.sources_by_status).reduce(
                      (acc, n) => acc + n,
                      0,
                    )
                  : undefined;
            const serverReady =
              db.state === "ready" || db.cloud_state === "AVAILABLE";
            const isStarting =
              !serverReady &&
              (db.cloud_state === "STARTING" || inFlightSlugs.has(db.slug));
            const isStopped = !isStarting && db.cloud_state === "STOPPED";
            const badgeState = isStarting
              ? "starting"
              : isStopped
                ? "stopped"
                : db.state;
            const startErr = startErrors[db.slug];
            const stopsDate = formatShortDate(db.cloud_stops_at, language);
            const deletesDate = formatShortDate(db.cloud_deletes_at, language);
            return (
              <article className="notebook-card" key={db.slug}>
                <div className="card-icon">{db.icon || <BookPanelIcon />}</div>
                <div className="notebook-card-title">
                  <h2>{db.title ?? db.slug}</h2>
                  <span className="caption muted">{db.slug}</span>
                </div>
                <Status state={badgeState} />
                <div className="card-storage">
                  {stats ? (
                    <>
                      <div className="usage-track">
                        <span
                          style={{
                            width: `${Math.min(100, (stats.total_bytes / stats.quota_bytes) * 100)}%`,
                          }}
                        />
                      </div>
                      <span className="caption muted">
                        {t("notebooks.storage", {
                          used: bytes(stats.total_bytes, language),
                          quota: bytes(stats.quota_bytes, language),
                        })}
                      </span>
                    </>
                  ) : isStarting ? (
                    <p className="caption muted" role="status">
                      {t("notebooks.cloudStarting")}
                    </p>
                  ) : isStopped ? (
                    <>
                      <p className="caption muted">
                        {db.cloud_stop_reason === "manual"
                          ? t("notebooks.cloudStoppedManual")
                          : t("notebooks.cloudStoppedIdle")}
                      </p>
                      {deletesDate && (
                        <p className="caption muted">
                          {t("cloud.deletesAt", { date: deletesDate })}
                        </p>
                      )}
                    </>
                  ) : db.state === "unreachable" ? (
                    <>
                      <p className="caption muted">
                        {t("notebooks.unreachable")}
                      </p>
                      {db.error && (
                        <p className="caption muted">{db.error}</p>
                      )}
                    </>
                  ) : db.state === "ready" ? (
                    <>
                      <p className="caption muted">
                        {t("notebooks.storageUnknown")}
                      </p>
                      {storage.isError && (
                        <button onClick={refresh}>{t("common.retry")}</button>
                      )}
                    </>
                  ) : (
                    <p className="caption muted">{t("notebooks.noStorage")}</p>
                  )}
                  {stopsDate && (
                    <p className="caption muted">
                      {t("cloud.stopsAt", { date: stopsDate })}
                    </p>
                  )}
                  {startErr != null && !serverReady && (
                    <>
                      <ErrorState error={errorText(startErr, t)} />
                      <p className="caption muted">
                        {isPaidStartRefusal(startErr)
                          ? t("notebooks.cloudStartPaid", { slug: db.slug })
                          : t("notebooks.cloudStartHint", { slug: db.slug })}
                      </p>
                    </>
                  )}
                </div>
                <footer>
                  <span className="caption muted">
                    {typeof sourceCount === "number"
                      ? t("notebooks.sources", { count: sourceCount })
                      : t("notebooks.sourcesUnknown")}
                  </span>
                  {db.state === "ready" ? (
                    <Link
                      className="button"
                      to="/n/$nb"
                      params={{ nb: db.slug }}
                    >
                      {t("common.open")}
                    </Link>
                  ) : isStarting ? (
                    startErr ? <button onClick={refresh}>{t("common.retry")}</button> :
                    <button disabled>{t("notebooks.cloudStartingBtn")}</button>
                  ) : isStopped && isOwner ? (
                    <button onClick={() => void startCloud(db.slug)}>
                      {t("notebooks.cloudStart")}
                    </button>
                  ) : db.state === "uninitialized" && isOwner ? (
                    <div className="row">
                      <Link
                        className="button"
                        to="/n/$nb/settings"
                        params={{ nb: db.slug }}
                      >
                        {t("workspace.settings")}
                      </Link>
                      <button
                        onClick={() => {
                          setInit(db);
                          setTitle(db.title ?? db.slug);
                          setError(undefined);
                        }}
                      >
                        {t("notebooks.init")}
                      </button>
                    </div>
                  ) : db.state === "needs_migration" && isOwner ? (
                    <div className="row">
                      <Link
                        className="button"
                        to="/n/$nb/settings"
                        params={{ nb: db.slug }}
                      >
                        {t("workspace.settings")}
                      </Link>
                      <Confirm
                        title={t("notebooks.migrate")}
                        description={t("notebooks.migrateHelp")}
                        danger={false}
                        onConfirm={async () => {
                          await notebookAPI.migrate(db.slug);
                          refresh();
                        }}
                      >
                        <button>{t("notebooks.migrate")}</button>
                      </Confirm>
                    </div>
                  ) : isOwner ? (
                    <button onClick={refresh}>{t("common.retry")}</button>
                  ) : null}
                </footer>
              </article>
            );
          })}
        </div>
      )}
      {storage.error && !restricted && (
        <ErrorState error={errorText(storage.error, t)} retry={refresh} />
      )}
      <Modal
        title={t("notebooks.add")}
        description={t("notebooks.register")}
        open={add}
        onOpenChange={setAdd}
      >
        <div className="add-way-section">
          <h3>{t("notebooks.addExistingTitle")}</h3>
          <p className="caption muted">{t("notebooks.addExistingHelp")}</p>
          <pre className="code-block">{`[databases.research]\ndsn = "host:port/service"\nuser = "GLM_RESEARCH"\npassword_env = "GLM_RESEARCH_PASSWORD"\nquota_gb = 20\n\nuv run glm db bootstrap research --admin-user ADMIN --admin-password-env GLM_ADMIN_PASSWORD\nuv run glm db init research --title 'Research notes' --embedding oracle_onnx`}</pre>
        </div>
        <div className="add-way-section">
          <h3>{t("notebooks.addCloudTitle")}</h3>
          <p className="caption muted">{t("notebooks.addCloudHelp")}</p>
          <pre className="code-block">
            {(cloudProfiles.data && cloudProfiles.data.length > 0
              ? cloudProfiles.data.map((p) => p.profile)
              : [sampleProfile]
            )
              .map(
                (prof) =>
                  `uv run glm cloud create research --profile ${prof} --title 'Research notes'`,
              )
              .join("\n")}
          </pre>
          {cloudProfiles.data &&
            cloudProfiles.data.length > 0 &&
            !sdkMissingInProfiles && (
              <div className="cloud-slots-list">
                <strong className="caption">
                  {t("notebooks.addCloudSlotsTitle")}
                </strong>
                {cloudProfiles.data.map((p) => {
                  const limit =
p.free_limit;
                  return (
                    <span key={p.profile} className="caption muted">
                      {p.error
                        ? t("notebooks.addCloudSlotError", {
                            profile: p.profile,
                          })
                        : !p.eligible_26ai
                          ? t("notebooks.addCloudSlotIneligible", {
                              profile: p.profile,
                              region: p.home_region,
                            })
                          : p.free_available == null || p.free_used == null || limit == null
                            ? t("notebooks.addCloudSlotUnknown", {
                                profile: p.profile,
                                region: p.home_region,
                              })
                            : t("notebooks.addCloudSlotLine", {
                                profile: p.profile,
                                region: p.home_region,
                                available: p.free_available,
                                used: p.free_used,
                                limit,
                              })}
                    </span>
                  );
                })}
              </div>
            )}
        </div>
        <div className="dialog-actions">
          {hasCloudAccounts && (
            <Link
              className="button"
              to="/cloud"
              onClick={() => setAdd(false)}
            >
              {t("cloud.title")}
            </Link>
          )}
          <button
            onClick={() => {
              refresh();
              setAdd(false);
            }}
          >
            {t("notebooks.refresh")}
          </button>
        </div>
      </Modal>
      <Modal
        title={t("notebooks.init")}
        description={t("notebooks.initHelp")}
        open={!!init}
        onOpenChange={(v) => {
          if (!v && !busy) setInit(null);
        }}
      >
        <form
          className="form"
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            try {
              await notebookAPI.init(init!.slug, { title, embedding });
              setInit(null);
              refresh();
            } catch (err) {
              setError(err);
            } finally {
              setBusy(false);
            }
          }}
        >
          <label>
            {t("common.title")}
            <input
              required
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
          </label>
          <label>
            {t("notebooks.embedding")}
            <select
              value={embedding}
              onChange={(e) =>
                setEmbedding(e.target.value as InitRequest["embedding"])
              }
            >
              <option value="oracle_onnx">{t("notebooks.oracle")}</option>
              <option value="fake">{t("notebooks.fake")}</option>
            </select>
          </label>
          {error != null && <ErrorState error={errorText(error, t)} />}
          <div className="dialog-actions">
            <button className="primary" disabled={busy}>
              {busy ? t("common.working") : t("notebooks.init")}
            </button>
          </div>
        </form>
      </Modal>
    </div>
  );
}

const FREE_QUOTA_BYTES = 20 * 1024 * 1024 * 1024;

function formatShortDate(iso: string | null | undefined, language: string) {
  if (!iso) return null;
  try {
    return new Intl.DateTimeFormat(language, {
      dateStyle: "medium",
      timeStyle: "short",
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}

function CloudAccountDatabases({
  profile,
  inFlightSlugs,
  reconcileSlug,
  onStart,
  startErrors,
}: {
  profile: ProfileInfo;
  inFlightSlugs: Set<string>;
  reconcileSlug: (
    slug: string,
    serverState: string | null | undefined,
    serverReady: boolean,
    observedAt: number,
  ) => void;
  onStart: (slug: string) => Promise<void>;
  startErrors: Record<string, unknown>;
}) {
  const { t, language } = useI18n();
  const dbs = useQuery({
    queryKey: ["cloud-databases", profile.profile],
    queryFn: () => notebookAPI.cloudDatabases(profile.profile),
    retry: false,
    refetchInterval: (q) => {
      const items = q.state.data ?? [];
      if (
        items.some(
          (d) =>
            (d.lifecycle_state === "STARTING" && !startErrors[d.registered_slug ?? d.id]) ||
            (d.registered_slug != null &&
              inFlightSlugs.has(d.registered_slug)),
        )
      ) {
        return CLOUD_POLL_MS;
      }
      return false;
    },
  });

  useEffect(() => {
    if (!dbs.data) return;
    for (const db of dbs.data) {
      reconcileSlug(db.registered_slug ?? db.id, db.lifecycle_state,
        db.lifecycle_state === "AVAILABLE", dbs.dataUpdatedAt);
    }
  }, [dbs.data, dbs.dataUpdatedAt, reconcileSlug]);

  if (dbs.isPending) return <Loading />;
  if (dbs.error) {
    return <ErrorState error={errorText(dbs.error, t)} retry={() => void dbs.refetch()} />;
  }
  if (!dbs.data.length) {
    return <p className="caption muted">{t("cloud.noDatabases")}</p>;
  }

  return (
    <div className="cloud-db-grid">
      {dbs.data.map((db: CloudDatabase) => {
        const slug = db.registered_slug ?? null;
        const serverReady = db.lifecycle_state === "AVAILABLE";
        const isStarting =
          !serverReady &&
          (db.lifecycle_state === "STARTING" ||
            (slug != null && inFlightSlugs.has(slug)));
        const isStopped = !isStarting && db.lifecycle_state === "STOPPED";
        const stateLabel = isStarting
          ? "starting"
          : isStopped
            ? "stopped"
            : db.lifecycle_state.toLowerCase();
        const stopsDate = formatShortDate(db.stops_at, language);
        const deletesDate = formatShortDate(db.deletes_at, language);
        const maintBegin = formatShortDate(db.maintenance_begin, language);
        const maintEnd = formatShortDate(db.maintenance_end, language);
        const startErr = startErrors[slug ?? db.id];
        const storageMsg =
          db.storage_error_code === "unregistered"
            ? t("cloud.storageUnregistered")
            : db.storage_error_code === "not_available"
              ? t("cloud.storageNotRunning")
              : db.storage_error_code === "unavailable"
                ? t("cloud.storageQueryFailed")
                : t("cloud.storageUnavailable");

        return (
          <article className="cloud-db-card" key={db.id}>
            <div className="row spread">
              <div>
                <strong>{db.display_name}</strong>
                <div className="caption muted">
                  {db.db_name} · {db.db_version}
                </div>
              </div>
              <Status state={stateLabel} />
            </div>
            <div>
              {db.storage_used_bytes != null ? (
                <>
                  <div className="usage-track">
                    <span
                      style={{
                        width: `${Math.min(100, (db.storage_used_bytes / FREE_QUOTA_BYTES) * 100)}%`,
                      }}
                    />
                  </div>
                  <span className="caption muted">
                    {t("notebooks.storage", {
                      used: bytes(db.storage_used_bytes, language),
                      quota: bytes(FREE_QUOTA_BYTES, language),
                    })}
                  </span>
                </>
              ) : (
                <p className="caption muted">{storageMsg}</p>
              )}
            </div>
            <div className="cloud-db-meta caption muted">
              {isStopped && db.stop_reason && (
                <span>
                  {db.stop_reason === "manual"
                    ? t("notebooks.cloudStoppedManual")
                    : t("notebooks.cloudStoppedIdle")}
                </span>
              )}
              <span>
                {stopsDate
                  ? t("cloud.stopsAt", { date: stopsDate })
                  : t("cloud.noStopScheduled")}
              </span>
              {deletesDate && (
                <span>{t("cloud.deletesAt", { date: deletesDate })}</span>
              )}
              {maintBegin && maintEnd ? (
                <span>
                  {t("cloud.maintenanceRange", {
                    start: maintBegin,
                    end: maintEnd,
                  })}
                </span>
              ) : maintBegin ? (
                <span>{t("cloud.maintenance", { date: maintBegin })}</span>
              ) : null}
            </div>
            {startErr != null && !serverReady && (
              <>
                <ErrorState error={errorText(startErr, t)} />
                {isPaidStartRefusal(startErr) && slug ? (
                  <p className="caption muted">
                    {t("notebooks.cloudStartPaid", { slug })}
                  </p>
                ) : null}
              </>
            )}
            <footer className="cloud-db-footer">
              <span className="caption muted">
                {slug
                  ? t("cloud.registeredAs", { slug })
                  : t("cloud.notRegistered")}
              </span>
              {slug && db.lifecycle_state === "AVAILABLE" ? (
                <Link
                  className="button"
                  to="/n/$nb"
                  params={{ nb: slug }}
                >
                  {t("common.open")}
                </Link>
              ) : isStarting && startErr ? (
                <button onClick={() => void dbs.refetch()}>{t("common.retry")}</button>
              ) : slug && isStarting ? (
                <button disabled>{t("notebooks.cloudStartingBtn")}</button>
              ) : slug && isStopped ? (
                <button onClick={() => void onStart(slug)}>
                  {t("notebooks.cloudStart")}
                </button>
              ) : null}
            </footer>
          </article>
        );
      })}
    </div>
  );
}

function CloudAccountSection({
  initialProfile,
  inFlightSlugs,
  reconcileSlug,
  onStart,
  startErrors,
}: {
  initialProfile: ProfileInfo;
  inFlightSlugs: Set<string>;
  reconcileSlug: (
    slug: string,
    serverState: string | null | undefined,
    serverReady: boolean,
    observedAt: number,
  ) => void;
  onStart: (slug: string) => Promise<void>;
  startErrors: Record<string, unknown>;
}) {
  const { t } = useI18n();
  const isHydrated = Boolean(
    initialProfile.home_region ||
      initialProfile.tenancy_id ||
      initialProfile.error,
  );
  const detailQuery = useQuery({
    queryKey: ["cloud-profile", initialProfile.profile],
    queryFn: () =>
      notebookAPI
        .cloudProfiles({ profile: initialProfile.profile })
        .then((items) => items[0] ?? initialProfile),
    initialData: isHydrated ? initialProfile : undefined,
    enabled: !isHydrated,
    retry: false,
  });
  const profile = detailQuery.data ?? initialProfile;
  const limit =
profile.free_limit;

  return (
    <section className="cloud-account-card">
      <div className="cloud-account-header">
        <div>
          <h2>{profile.profile}</h2>
          <p className="caption muted">
            {profile.tenancy_name
              ? `${profile.tenancy_name} · ${t("cloud.region", { region: profile.home_region })}`
              : profile.home_region
                ? t("cloud.region", { region: profile.home_region })
                : null}
          </p>
        </div>
        {!detailQuery.isPending && !detailQuery.error && !profile.error && (
          <div className="cloud-badges">
            <StatusChip state={profile.eligible_26ai ? "ready" : "unreachable"}>
              {profile.eligible_26ai
                ? t("cloud.eligible26ai")
                : t("cloud.notEligible26ai")}
            </StatusChip>
            <StatusChip state="info">
              {profile.free_used == null || profile.free_available == null || limit == null
                ? t("cloud.freeSlotsUnknown")
                : t("cloud.freeSlots", {
                    used: profile.free_used,
                    available: profile.free_available,
                    limit,
                  })}
            </StatusChip>
          </div>
        )}
      </div>
      {detailQuery.isPending ? (
        <Loading />
      ) : detailQuery.error ? (
        <ErrorState
          error={errorText(detailQuery.error, t)}
          retry={() => void detailQuery.refetch()}
        />
      ) : profile.error ? (
        <ErrorState
          error={
            errorText(new APIError(
              503,
              profile.error_code ?? "cloud_query_failed",
              profile.error,
            ), t)
          }
          retry={() => void detailQuery.refetch()}
        />
      ) : (
        <CloudAccountDatabases
          profile={profile}
          inFlightSlugs={inFlightSlugs}
          reconcileSlug={reconcileSlug}
          onStart={onStart}
          startErrors={startErrors}
        />
      )}
    </section>
  );
}

export function CloudFleet() {
  const { t } = useI18n();
  const session = useQuery({ queryKey: ["session"], queryFn: sessionAPI.get });
  const perms = usePermissions();
  const restricted = session.data?.notebook ?? null;
  const isOwner = perms.isOwner && !restricted;
  const { inFlightSlugs, reconcileSlug, startErrors, startCloud } =
    useCloudStarter();

  const profiles = useQuery({
    queryKey: ["cloud-profiles", "names"],
    queryFn: () => notebookAPI.cloudProfiles({ namesOnly: true }),
    enabled: session.isSuccess && isOwner,
    retry: false,
  });

  if (session.isPending) return <Loading />;

  if (!isOwner) {
    return (
      <div className="page">
        <Empty
          title={t("auth.notebookInaccessibleTitle")}
          detail={t("auth.notebookInaccessibleDetail")}
        >
          {restricted ? (
            <Link
              className="button primary"
              to="/n/$nb"
              params={{ nb: restricted }}
            >
              {t("auth.returnToNotebook")}
            </Link>
          ) : (
            <Link className="button primary" to="/">
              {t("auth.returnToNotebooks")}
            </Link>
          )}
        </Empty>
      </div>
    );
  }

  const isSdkMissing =
    (profiles.error instanceof APIError &&
      profiles.error.code === "cloud_sdk_missing") ||
    (Boolean(profiles.data?.length) &&
      profiles.data!.every((p) => p.error_code === "cloud_sdk_missing"));

  const isUnavailable =
    profiles.error instanceof APIError &&
    profiles.error.code === "cloud_unavailable";

  return (
    <div className="page cloud-page">
      <div className="page-heading">
        <div>
          <h1>{t("cloud.title")}</h1>
          <p className="muted">{t("cloud.subtitle")}</p>
        </div>
        <Link className="button" to="/">
          {t("auth.returnToNotebooks")}
        </Link>
      </div>
      {profiles.isPending ? (
        <Loading />
      ) : isSdkMissing ? (
        <Empty
          title={t("cloud.sdkMissingTitle")}
          detail={t("cloud.sdkMissingHelp")}
        />
      ) : isUnavailable || (profiles.data && profiles.data.length === 0) ? (
        <Empty
          title={t("cloud.unconfiguredTitle")}
          detail={t("cloud.unconfiguredHelp")}
        />
      ) : profiles.error ? (
        <ErrorState
          error={errorText(profiles.error, t)}
          retry={() => void profiles.refetch()}
        />
      ) : (
        <div className="cloud-accounts">
          {profiles.data.map((profile) => (
            <CloudAccountSection
              key={profile.profile}
              initialProfile={profile}
              inFlightSlugs={inFlightSlugs}
              reconcileSlug={reconcileSlug}
              onStart={startCloud}
              startErrors={startErrors}
            />
          ))}
        </div>
      )}
    </div>
  );
}
