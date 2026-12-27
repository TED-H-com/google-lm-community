import type { CSSProperties } from "react";
import { useQuery } from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import type { PageProps } from "../../app/features";
import { Empty, ErrorState, Loading, bytes, StatusChip, errorText } from "../../components/ui";
import { sessionAPI } from "../shell/api";
import { systemAPI, type CheckStatus, type DoctorCheck } from "./api";
import "./system.css";


function worstStatus(checks: DoctorCheck[]): CheckStatus {
  if (checks.some((c) => c.status === "failure")) return "failure";
  if (checks.some((c) => c.status === "warning")) return "warning";
  return "ok";
}

function formatFailures(
  counts: Record<string, unknown> | undefined,
  emptyLabel: string,
  t: (key: string) => string,
): string {
  if (!counts || typeof counts !== "object") return emptyLabel;
  const entries = Object.entries(counts).filter(
    ([, n]) => typeof n === "number" && n > 0,
  );
  if (!entries.length) return emptyLabel;
  return entries.map(([kind, n]) => {
    const key = `activity.kind.${kind}`;
    const label = t(key);
    return `${label === key ? t("activity.kind.other") : label} (${String(n)})`;
  }).join(", ");
}

export function System(_props: PageProps) {
  const { t, language } = useI18n();
  const session = useQuery({ queryKey: ["session"], queryFn: sessionAPI.get });
  const isOwner = Boolean(
    session.data?.authenticated && !session.data.notebook,
  );
  const doctor = useQuery({
    queryKey: ["system-doctor"],
    queryFn: () => systemAPI.doctor(),
    enabled: isOwner,
  });
  if (session.isPending || !isOwner) return null;
  const data = doctor.data;
  const notebooks = Array.from(
    new Set(
      (data?.checks ?? [])
        .map((c) => c.notebook)
        .filter((n): n is string => Boolean(n)),
    ),
  );
  const issues = (data?.checks ?? []).filter((c) => c.status !== "ok");
  const hostChecks = (data?.checks ?? []).filter((c) => !c.notebook);

  return (
    <section
      id="system"
      className="settings-section system-section"
      aria-labelledby="system-title"
    >
      <div className="section-heading">
        <h2 id="system-title">{t("system.title")}</h2>
        <button
          disabled={doctor.isFetching}
          onClick={() => void doctor.refetch()}
        >
          {t(doctor.isFetching ? "common.working" : "system.checkAgain")}
        </button>
      </div>
      <p className="muted">{t("system.intro")}</p>
      {doctor.isPending ? (
        <Loading />
      ) : doctor.error ? (
        <ErrorState error={errorText(doctor.error, t)} retry={() => void doctor.refetch()} />
      ) : !data || !data.checks.length ? (
        <Empty title={t("system.empty")} />
      ) : (
        <>
          <div className="system-meta">
            <StatusChip state={worstStatus(data.checks)}>
              {t(data.ok ? "system.statusOk" : "system.statusAttention")}
            </StatusChip>
            <span className="caption muted">
              {t("system.versionInfo", {
                version: data.version.version,
                commit: data.version.commit.slice(0, 7),
              })}
            </span>
            {data.version.web_built_at && (
              <span className="caption muted">
                {t("system.webBuild", {
                  builtAt: new Date(data.version.web_built_at).toLocaleString(
                    language,
                  ),
                })}
              </span>
            )}
            <span className="caption muted">
              {t("system.duration", { ms: Math.round(data.duration_ms) })}
            </span>
          </div>

          {issues.length > 0 && (
            <div className="system-group" data-testid="system-issues">
              <h3>{t("system.issuesTitle")}</h3>
              <div className="system-checks">
                {issues.map((check, index) => {
                  const key = check.notebook
                    ? `${check.notebook}/${check.id}`
                    : check.id;
                  return (
                    <div
                      key={`${key}:${index}`}
                      className="system-check-row"
                      data-check-id={key}
                    >
                      <div className="system-check-main">
                        <StatusChip state={check.status}>
                          {t(`system.state.${check.status}`)}
                        </StatusChip>
                        <strong className="system-check-id">{key}</strong>
                        <span className="system-check-msg">
                          {check.message[language]}
                        </span>
                      </div>
                      {check.action && (
                        <p className="system-action">
                          {check.action[language]}
                        </p>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {notebooks.length > 0 && (
            <div className="system-group">
              <h3>{t("system.notebooksTitle")}</h3>
              {notebooks.map((slug) => {
                const nbChecks = data.checks.filter((c) => c.notebook === slug);
                const find = (id: string) => nbChecks.find((c) => c.id === id);
                const conn = find("database.connection");
                const schema = find("database.schema");
                const storage = find("database.storage");
                const sessions = find("database.sessions");
                const worker = find("work.worker");
                const failed = find("work.failed");
                const unreachable = conn?.status === "failure";
                const connReason = conn?.message[language] ?? "";
                const hasStorage =
                  !unreachable &&
                  storage != null &&
                  typeof storage.metrics.used_bytes === "number";
                const usedBytes = hasStorage
                  ? Number(storage.metrics.used_bytes)
                  : 0;
                const quotaBytes = Number(
                  storage?.metrics.quota_bytes ?? 21474836480,
                );
                const percent =
                  hasStorage && quotaBytes > 0
                    ? Math.min(100, (usedBytes / quotaBytes) * 100)
                    : 0;
                const storageReason =
                  (unreachable ? connReason : storage?.message[language]) ||
                  connReason;
                const hasSessions =
                  !unreachable &&
                  sessions != null &&
                  typeof sessions.metrics.used === "number";
                const sessionsReason =
                  (unreachable ? connReason : sessions?.message[language]) ||
                  connReason;
                const hasSchema =
                  schema != null && typeof schema.metrics.current === "number";
                const currentVer = hasSchema
                  ? Number(schema.metrics.current)
                  : 0;
                const expectedVer = hasSchema
                  ? Number(schema.metrics.expected ?? 0)
                  : 0;
                const pendingList = Array.isArray(schema?.metrics.pending)
                  ? (schema.metrics.pending as number[])
                  : [];

                return (
                  <div
                    key={slug}
                    className="system-card"
                    data-notebook={slug}
                  >
                    <div className="system-card-header">
                      <strong>{slug}</strong>
                      <StatusChip state={worstStatus(nbChecks)}>
                        {t(`system.state.${worstStatus(nbChecks)}`)}
                      </StatusChip>
                    </div>
                    <div className="system-grid">
                      <div className="system-field">
                        <span className="caption muted">
                          {t("system.database")}
                        </span>
                        <span>{conn?.message[language] ?? "—"}</span>
                        {conn && conn.status !== "ok" && conn.action && (
                          <p className="system-action">
                            {conn.action[language]}
                          </p>
                        )}
                      </div>
                      <div className="system-field">
                        <span className="caption muted">
                          {t("system.schema")}
                        </span>
                        <span>
                          {!hasSchema
                            ? connReason
                              ? t("system.unknownWithReason", {
                                  reason: connReason,
                                })
                              : t("system.unknown")
                            : pendingList.length > 0
                              ? t("system.schemaPending", {
                                  current: currentVer,
                                  pending: pendingList.join(", "),
                                })
                              : t("system.schemaVersion", {
                                  current: currentVer,
                                  expected: expectedVer,
                                })}
                        </span>
                        {schema && schema.status !== "ok" && schema.action && (
                          <p className="system-action">
                            {schema.action[language]}
                          </p>
                        )}
                      </div>
                      <div className="system-field">
                        <span className="caption muted">
                          {t("system.sessions")}
                        </span>
                        <span>
                          {hasSessions
                            ? t("system.sessionsCount", {
                                used: String(sessions.metrics.used),
                                limit: String(sessions.metrics.limit ?? 30),
                              })
                            : sessionsReason
                              ? t("system.unknownWithReason", {
                                  reason: sessionsReason,
                                })
                              : t("system.unknown")}
                        </span>
                      </div>
                      <div className="system-field">
                        <span className="caption muted">
                          {t("system.worker")}
                        </span>
                        <span>{worker?.message[language] ?? "—"}</span>
                        {worker && worker.status !== "ok" && worker.action && (
                          <p className="system-action">
                            {worker.action[language]}
                          </p>
                        )}
                      </div>
                      <div className="system-field">
                        <span className="caption muted">
                          {t("system.failures")}
                        </span>
                        <span>
                          {formatFailures(
                            failed?.metrics.count as
                              | Record<string, unknown>
                              | undefined,
                            t("system.noFailures"),
                            t,
                          )}
                        </span>
                        {failed && failed.status !== "ok" && failed.action && (
                          <p className="system-action">
                            {failed.action[language]}
                          </p>
                        )}
                      </div>
                    </div>
                    <div className="system-storage">
                      <div className="system-storage-header caption">
                        <span className="muted">{t("system.storage")}</span>
                        <span>
                          {hasStorage
                            ? t("notebooks.storage", {
                                used: bytes(usedBytes, language),
                                quota: bytes(quotaBytes, language),
                              })
                            : storageReason
                              ? t("system.unknownWithReason", {
                                  reason: storageReason,
                                })
                              : t("system.unknown")}
                        </span>
                      </div>
                      {hasStorage && (
                        <div
                          className="usage-track"
                          aria-label={t("system.storage")}
                        >
                          <span
                            style={
                              { width: `${percent.toFixed(1)}%` } as CSSProperties
                            }
                          />
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {hostChecks.length > 0 && (
            <div className="system-group">
              <h3>{t("system.serviceTitle")}</h3>
              <div className="system-checks">
                {hostChecks.map((check, index) => (
                  <div
                    key={`${check.id}:${index}`}
                    className="system-check-row"
                    data-check-id={check.id}
                  >
                    <div className="system-check-main">
                      <StatusChip state={check.status}>
                        {t(`system.state.${check.status}`)}
                      </StatusChip>
                      <strong className="system-check-id">{check.id}</strong>
                      <span className="system-check-msg">
                        {check.message[language]}
                      </span>
                    </div>
                    {check.status !== "ok" && check.action && (
                      <p className="system-action">{check.action[language]}</p>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}
