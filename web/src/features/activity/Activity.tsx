import { useQuery } from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import type { PageProps } from "../../app/features";
import { usePermissions } from "../shell/api";
import { jobAPI } from "./api";
import {
  Confirm,
  Empty,
  ErrorState,
  Loading,
  Status,
  errorText,
} from "../../components/ui";
export function Activity({ nb }: PageProps) {
  const { t, language } = useI18n();
  const { canJobs } = usePermissions();
  const jobs = useQuery({
    queryKey: ["jobs", nb],
    queryFn: () => jobAPI.list(nb),
    refetchInterval: 3000,
  });
  return (
    <div className="page activity-page">
      <div className="page-heading">
        <div>
          <h1>{t("activity.title")}</h1>
          <p className="muted">{t("activity.detail")}</p>
        </div>
      </div>
      {jobs.isPending ? (
        <Loading />
      ) : jobs.error ? (
        <ErrorState error={errorText(jobs.error, t)} retry={() => void jobs.refetch()} />
      ) : !jobs.data.length ? (
        <Empty title={t("activity.empty")} />
      ) : (
        <div className="job-list">
          {jobs.data.map((job) => {
            const fraction =
              typeof job.progress.fraction === "number"
                ? job.progress.fraction
                : typeof job.progress.completed === "number" &&
                    typeof job.progress.total === "number"
                  ? job.progress.completed / job.progress.total
                  : undefined;
            const kindKey = `activity.kind.${job.kind}`;
            const kindLabel =
              t(kindKey) !== kindKey ? t(kindKey) : t("activity.kind.other");
            const rawStage =
              typeof job.progress.stage === "string"
                ? job.progress.stage
                : null;
            const stageCode = job.kind.startsWith("studio.")
              ? rawStage?.split(":")[0] ?? null
              : rawStage;
            const stageKey = stageCode ? `activity.stage.${stageCode}` : "";
            const stageLabel = stageCode
              ? t(stageKey) !== stageKey
                ? t(stageKey)
                : t("activity.stage.unknown")
              : "";
            return (
              <article
                className="job-row"
                key={job.id}
                data-job-id={job.id}
                data-job-state={job.state}
              >
                <div className="job-main">
                  <div className="row wrap">
                    <strong>{kindLabel}</strong>
                    <Status state={job.state} />
                  </div>
                  <span className="caption muted">
                    {new Date(job.created_at).toLocaleString(language)}
                  </span>
                  {job.waiting_for_worker && <p>{t("activity.waiting")}</p>}
                  {job.last_error && (
                    <>
                      <p className="text-danger">{t("activity.failed")}</p>
                      <p className="caption muted">{job.last_error}</p>
                    </>
                  )}
                  {fraction !== undefined && (
                    <div className="job-progress">
                      <progress max={1} value={fraction} />
                      <span className="caption muted">
                        {t("activity.progress")} · {Math.round(fraction * 100)}%
                      </span>
                    </div>
                  )}
                  {stageLabel && (
                    <div className="caption muted">
                      {t("activity.stage")}: {stageLabel}
                    </div>
                  )}
                </div>
                {canJobs && ["queued", "running"].includes(job.state) && (
                  <Confirm
                    title={t("activity.cancel")}
                    description={t("activity.cancelHelp")}
                    onConfirm={async () => {
                      await jobAPI.cancel(nb, job.id);
                      await jobs.refetch();
                    }}
                  >
                    <button>{t("activity.cancel")}</button>
                  </Confirm>
                )}
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
