import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useI18n } from "../../app/i18n";
import type { PageProps } from "../../app/features";
import type { Citation } from "../../api/types";
import {
  Derived,
  Empty,
  ErrorState,
  Loading,
  errorText,
  translateErrorCode,
} from "../../components/ui";
import { APIError, endpoint } from "../../api/client";
import { toast } from "../../components/toasts";
import { usePermissions } from "../shell/api";
import { studioAPI, root, type Artifact, type KindId, type Summary } from "./api";
import { ParametersSheet } from "./Parameters";
import { ArtifactViewer } from "./Viewer";
import "./studio.css";

function hasActiveJob(a: Summary | undefined) {
  return a?.progress != null && ["queued", "running"].includes(a.state);
}

export function StudioPage({ nb }: PageProps) {
  const navigate = useNavigate();
  return (
    <div className="studio-page">
      <Studio
        nb={nb}
        openSource={(id, citation) => {
          void navigate({
            to: "/n/$nb/passage",
            params: { nb },
            search: {
              source: id,
              version: citation?.version ?? 1,
              start: citation?.char_start ?? 0,
              end: citation?.char_end ?? 1,
              ...(citation?.page_from ? { page: citation.page_from } : {}),
            } as never,
          });
        }}
      />
    </div>
  );
}

export function Studio({
  nb,
  openSource,
  panel = false,
}: {
  nb: string;
  openSource?: (id: string, citation?: Citation) => void;
  panel?: boolean;
}) {
  const { t } = useI18n();
  const { canWrite } = usePermissions();
  const client = useQueryClient();
  const [selected, setSelected] = useState<string | null>(() =>
    new URLSearchParams(window.location.search).get("artifact"),
  );
  const [make, setMake] = useState<KindId | null>(null);
  const [regenerate, setRegenerate] = useState<Artifact>();
  const handleCitation = (c: Citation) => {
    if (openSource) {
      openSource(c.source_id, c);
      return;
    }
    const query = new URLSearchParams({
      source: c.source_id,
      version: String(c.version),
      start: String(c.char_start),
      end: String(c.char_end),
      ...(c.page_from ? { page: String(c.page_from) } : {}),
    });
    window.location.assign(
      `/n/${encodeURIComponent(nb)}/passage?${query.toString()}`,
    );
  };
  const kinds = useQuery({
    queryKey: ["studio-kinds", nb],
    queryFn: () => studioAPI.kinds(nb),
  });
  const list = useQuery({
    queryKey: ["studio-list", nb],
    queryFn: () => studioAPI.list(nb),
    staleTime: 0,
    refetchInterval: (q) =>
      q.state.data?.some(hasActiveJob) ? 1500 : false,
  });
  const schedules = useQuery({
    queryKey: ["studio-schedules", nb],
    queryFn: () => studioAPI.schedules(nb),
    staleTime: 0,
  });
  const artifact = useQuery({
    queryKey: ["studio-artifact", nb, selected],
    queryFn: () => studioAPI.get(nb, selected!),
    enabled: !!selected,
    staleTime: 0,
    refetchInterval: (q) => (hasActiveJob(q.state.data) ? 1500 : false),
  });
  const active = hasActiveJob(artifact.data);
  useEffect(() => {
    if (!selected || !active) return;
    const events = new EventSource(endpoint(`${root(nb)}/${selected}/events`));
    const update = () => {
      void client.invalidateQueries({
        queryKey: ["studio-artifact", nb, selected],
      });
    };
    events.addEventListener("artifact.progress", update);
    return () => events.close();
  }, [nb, selected, active, client]);
  const refresh = () => {
    void client.invalidateQueries({ queryKey: ["studio-list", nb] });
    void client.invalidateQueries({ queryKey: ["studio-artifact", nb] });
    void client.invalidateQueries({ queryKey: ["studio-schedules", nb] });
  };
  return (
    <div className="studio">
      <div className="panel-header">
        <h2>{t("studio.title")}</h2>
        <Derived />
        {selected && (
          <button className="plain" onClick={() => setSelected(null)}>
            {t("studio.library")}
          </button>
        )}
      </div>
      <div className="panel-scroll studio-body">
        {selected ? (
          artifact.isPending ? (
            <Loading />
          ) : artifact.error ? (
            <ErrorState
              error={errorText(artifact.error, t)}
              retry={() => void artifact.refetch()}
            />
          ) : (
            artifact.data && (
              <ArtifactViewer
                panel={panel}
                key={artifact.data.id}
                nb={nb}
                artifact={artifact.data}
                onCitation={handleCitation}
                onRefresh={refresh}
                onDelete={() => {
                  setSelected(null);
                  refresh();
                }}
                onRegenerate={() => {
                  setRegenerate(artifact.data);
                  setMake(artifact.data.kind);
                }}
              />
            )
          )
        ) : (
          <>
            <p className="muted studio-intro">{t("studio.intro")}</p>
            {!canWrite && (
              <p className="caption muted" role="status">
                {t("auth.readOnly")}
              </p>
            )}
            {kinds.isPending ? (
              <Loading />
            ) : kinds.error ? (
              <ErrorState
                error={errorText(kinds.error, t)}
                retry={() => void kinds.refetch()}
              />
            ) : (
              <div className="studio-tiles">
                {kinds.data?.map((kind) => (
                  <button
                    className="studio-tile"
                    disabled={!canWrite}
                    key={kind.id}
                    onClick={() => {
                      setRegenerate(undefined);
                      setMake(kind.id);
                    }}
                  >
                    <strong>{t(`studio.kind.${kind.id}`)}</strong>
                    <span className="caption muted">
                      {t(`studio.hint.${kind.id}`)}
                    </span>
                  </button>
                ))}
              </div>
            )}
            <div className="studio-section-heading">
              <h3>{t("studio.generated")}</h3>
              <span className="caption muted">{list.data?.length ?? 0}</span>
            </div>
            {list.isPending ? (
              <Loading />
            ) : list.error ? (
              <ErrorState
                error={errorText(list.error, t)}
                retry={() => void list.refetch()}
              />
            ) : !list.data?.length ? (
              <Empty title={t("studio.empty")} detail={t("studio.emptyHelp")} />
            ) : (
              <div className="studio-list">
                {[...list.data].reverse().map((a) => (
                  <button
                    key={a.id}
                    className="studio-row"
                    onClick={() => setSelected(a.id)}
                  >
                    <span className="studio-row-main">
                      <strong>{a.title}</strong>
                      <span className="caption muted">
                        {t(`studio.kind.${a.kind}`)}
                      </span>
                    </span>
                    <span className="studio-row-state">
                      <Derived />
                      <span className="caption">
                        {t(`studio.state.${a.state}`)}
                      </span>
                      {hasActiveJob(a) && (
                        <progress
                          aria-label={t("studio.progress")}
                          value={a.progress?.fraction ?? 0}
                          max={1}
                        />
                      )}
                    </span>
                  </button>
                ))}
              </div>
            )}
            {(schedules.isPending ||
              schedules.isError ||
              !!schedules.data?.length) && (
              <section data-testid="studio-schedules">
                <div className="studio-section-heading">
                  <h3>{t("studio.schedulesTitle")}</h3>
                  {!!schedules.data?.length && (
                    <span className="caption muted">
                      {schedules.data.length}
                    </span>
                  )}
                </div>
                {schedules.isPending ? (
                  <Loading />
                ) : schedules.isError ? (
                  <ErrorState
                    error={errorText(schedules.error, t)}
                    retry={() => void schedules.refetch()}
                  />
                ) : (
                <div className="studio-list">
                  {schedules.data?.map((s) => (
                    <div
                      key={s.id}
                      className="studio-row studio-schedule-row"
                      data-testid={`studio-schedule-${s.name}`}
                    >
                      <span className="studio-row-main">
                        <strong>
                          {s.request.title ||
                            t(`studio.kind.${s.request.kind ?? "briefing"}`)}
                        </strong>
                        <span className="caption muted">
                          {s.enabled
                            ? t("studio.scheduleActive")
                            : t("studio.schedulePaused")}
                          {" · "}
                          {t("studio.scheduleNext", {
                            next: s.next_run_at ?? "—",
                          })}
                          {s.last_run_at
                            ? ` · ${t("studio.scheduleLast", {
                                last: s.last_run_at,
                              })}`
                            : ""}
                          {s.last_artifact?.accounting?.budget_tokens != null
                            ? ` · ${t("studio.scheduleCost", {
                                tokens:
                                  s.last_artifact.accounting.budget_tokens,
                              })}`
                            : ""}
                        </span>
                        {!s.enabled && (s.consecutive_failures ?? 0) > 0 ? (
                          <span className="caption text-danger">
                            {t("studio.scheduleAutoPaused", {
                              count: s.consecutive_failures ?? 0,
                            })}
                            {s.last_artifact?.last_error
                              ? `: ${
                                  translateErrorCode(
                                    s.last_artifact.last_error,
                                    t,
                                  ) ?? s.last_artifact.last_error
                                }`
                              : ""}
                          </span>
                        ) : s.paused_reason ? (
                          <span className="caption text-danger">
                            {translateErrorCode(s.paused_reason, t) ??
                              s.paused_reason}
                          </span>
                        ) : s.last_artifact?.last_error ? (
                          <span className="caption text-danger">
                            {translateErrorCode(
                              s.last_artifact.last_error,
                              t,
                            ) ?? s.last_artifact.last_error}
                          </span>
                        ) : null}
                      </span>
                      {canWrite && (
                        <span className="row wrap">
                          <button
                            onClick={async () => {
                              try {
                                await studioAPI.updateSchedule(
                                  nb,
                                  s.id,
                                  !s.enabled,
                                );
                                refresh();
                              } catch (err) {
                                if (!(
                                  err instanceof APIError && err.status === 401
                                )) {
                                  toast.error(errorText(err, t));
                                }
                              }
                            }}
                          >
                            {t(
                              s.enabled
                                ? "studio.pauseSchedule"
                                : "studio.resumeSchedule",
                            )}
                          </button>
                          <button
                            className="plain text-danger"
                            onClick={async () => {
                              try {
                                await studioAPI.removeSchedule(nb, s.id);
                                refresh();
                              } catch (err) {
                                if (!(
                                  err instanceof APIError && err.status === 401
                                )) {
                                  toast.error(errorText(err, t));
                                }
                              }
                            }}
                          >
                            {t("studio.deleteSchedule")}
                          </button>
                        </span>
                      )}
                    </div>
                  ))}
                </div>
                )}
              </section>
            )}
          </>
        )}
      </div>
      {make && canWrite && (
        <ParametersSheet
          nb={nb}
          kind={make}
          previous={regenerate}
          onClose={() => setMake(null)}
          onCreated={(a) => {
            setMake(null);
            setSelected(a.id);
            refresh();
          }}
        />
      )}
    </div>
  );
}
