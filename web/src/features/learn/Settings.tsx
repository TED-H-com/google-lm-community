import "./learn.css";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { PageProps } from "../../app/features";
import { useI18n } from "../../app/i18n";
import { ErrorState, Loading, errorText } from "../../components/ui";
import { toast } from "../../components/toasts";
import { learnAPI, type BacklogSummary, type Policy } from "./api";
export function LearningSettings({ nb }: PageProps) {
  const { t } = useI18n();
  const query = useQuery({
    queryKey: ["learn", nb, "status"],
    queryFn: () => learnAPI.status(nb),
  });
  return (
    <section className="settings-section learn-settings">
      <h2>{t("learn.settings")}</h2>
      <p className="muted">{t("learn.settingsHelp")}</p>
      {query.isPending ? (
        <Loading />
      ) : query.error ? (
        <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />
      ) : (
        <PolicyForm
          nb={nb}
          initial={query.data.settings}
          scheduled={query.data.scheduled}
          pauseReason={
            query.data.schedule?.paused
              ? query.data.schedule.last_error
              : undefined
          }
          backlog={query.data.backlog}
        />
      )}
    </section>
  );
}
function PolicyForm({
  nb,
  initial,
  scheduled,
  backlog,
  pauseReason,
}: PageProps & {
  initial: Policy;
  scheduled?: boolean;
  backlog?: BacklogSummary;
  pauseReason?: string | null;
}) {
  const { t, language } = useI18n();
  const browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const [value, setValue] = useState<Policy>(() => ({
    ...initial,
    timezone:
      !scheduled && initial.timezone === "UTC" ? browserTz : initial.timezone,
  }));
  const cache = useQueryClient();
  const save = useMutation({
    mutationFn: () => learnAPI.configure(nb, value),
    onSuccess: () => {
      toast.success(t("learn.saved"));
      void cache.invalidateQueries({ queryKey: ["learn", nb] });
    },
    onError: (e) => toast.error(e.message),
  });
  const numeric = [
    "model_calls",
    "model_tokens",
    "pages_fetched",
    "new_sources",
    "megabytes",
    "inbox_days",
    "retention_days",
  ] as const;
  const estCalls = backlog?.estimated_calls ?? 0;
  const estTokens = backlog?.estimated_tokens ?? 0;
  const blocked =
    !value.guides ||
    value.model_calls === 0 ||
    value.model_tokens < (backlog?.minimum_daily_tokens ?? 1);
  const estDays =
    estCalls > 0
      ? Math.max(
          Math.ceil(estCalls / Math.max(1, value.model_calls)),
          Math.ceil(estTokens / Math.max(1, value.model_tokens)),
        )
      : 0;
  return (
    <form
      className="learn-form"
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate();
      }}
    >
      <label className="row">
        <input
          type="checkbox"
          checked={value.enabled}
          onChange={(e) => setValue({ ...value, enabled: e.target.checked })}
        />
        {t("learn.dailyEnabled")}
      </label>
      <p className="caption muted">
        {t(scheduled ? "learn.scheduleActive" : "learn.scheduleOff")}
      </p>
      {pauseReason && (
        <p role="status" className="learn-alert">
          {t("learn.schedulePaused", { reason: pauseReason })}
        </p>
      )}
      <div className="learn-summary-line">
        <span>
          {t("learn.maxDailyCost", {
            calls: value.model_calls.toLocaleString(language),
            tokens: value.model_tokens.toLocaleString(language),
          })}
        </span>
        {backlog && (
          <span>
            {t(
              blocked && estCalls > 0
                ? "learn.backlogBlocked"
                : "learn.backlogWaiting",
              {
                pending: backlog.guides_pending,
                total: backlog.sources_total,
                days: estDays,
                count: estDays,
              },
            )}
          </span>
        )}
      </div>
      <div className="learn-form-grid">
        <label>
          {t("learn.dailyAt")}
          <input
            type="time"
            required
            value={value.daily_at}
            onChange={(e) => setValue({ ...value, daily_at: e.target.value })}
          />
        </label>
        <label>
          {t("learn.timezone")}
          <input
            required
            value={value.timezone}
            onChange={(e) => setValue({ ...value, timezone: e.target.value })}
          />
        </label>
        <label>
          {t("learn.language")}
          <select
            value={value.language}
            onChange={(e) =>
              setValue({
                ...value,
                language: e.target.value as Policy["language"],
              })
            }
          >
            <option value="zh-Hant">{t("learn.traditionalChinese")}</option>
            <option value="en">{t("learn.english")}</option>
          </select>
        </label>
        <label>
          {t("learn.profile")}
          <input
            value={value.model_profile ?? ""}
            placeholder={t("learn.fastDefault")}
            onChange={(e) =>
              setValue({ ...value, model_profile: e.target.value || null })
            }
          />
        </label>
      </div>
      <fieldset>
        <legend>{t("learn.features")}</legend>
        <div className="learn-toggles">
          {(
            [
              "watches",
              "gaps",
              "guides",
              "overview",
              "quality",
              "digest",
              "notifications",
            ] as const
          ).map((key) => (
            <label className="row" key={key}>
              <input
                type="checkbox"
                checked={value[key]}
                onChange={(e) =>
                  setValue({ ...value, [key]: e.target.checked })
                }
              />
              {t(`learn.feature.${key}`)}
            </label>
          ))}
        </div>
      </fieldset>
      <h3>{t("learn.dailyBudget")}</h3>
      <p className="caption muted">{t("learn.budgetHelp")}</p>
      <div className="learn-form-grid">
        {numeric.map((key) => (
          <label key={key}>
            {t(`learn.resource.${key}`)}
            <input
              type="number"
              min={key.endsWith("days") ? 1 : 0}
              step={key === "megabytes" ? 0.1 : 1}
              required
              value={value[key]}
              onChange={(e) =>
                setValue({ ...value, [key]: Number(e.target.value) })
              }
            />
          </label>
        ))}
      </div>
      <div className="row">
        <button disabled={save.isPending}>
          {t(save.isPending ? "common.working" : "learn.saveSettings")}
        </button>
      </div>
    </form>
  );
}
