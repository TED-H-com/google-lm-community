import { useState, type ReactNode } from "react";
import { InvisibleIcon, ViewIcon } from "@blocksuite/icons/rc";
import { useI18n, type Language } from "../../app/i18n";
import { bytes, IconButton, StatusChip } from "../../components/ui";
import type { ArchiveInfo, RestoreStatus } from "./api";
import { errorKey, type Problem } from "./errors";

/** A passphrase input with a show/hide toggle and one line of help under it. */
export function PassphraseField({
  id,
  label,
  help,
  value,
  onChange,
  disabled = false,
  invalid = false,
  autoComplete,
}: {
  id: string;
  label: string;
  help: string;
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  invalid?: boolean;
  autoComplete: string;
}) {
  const { t } = useI18n();
  const [visible, setVisible] = useState(false);
  return (
    <div>
      <label htmlFor={id}>{label}</label>
      <div className="archive-secret">
        <input
          id={id}
          type={visible ? "text" : "password"}
          autoComplete={autoComplete}
          spellCheck={false}
          value={value}
          disabled={disabled}
          aria-invalid={invalid || undefined}
          aria-describedby={`${id}-help`}
          onChange={(e) => onChange(e.target.value)}
        />
        <IconButton
          type="button"
          label={t(
            visible
              ? "archive.download.hidePassphrase"
              : "archive.download.showPassphrase",
          )}
          aria-pressed={visible}
          onClick={() => setVisible((v) => !v)}
        >
          {visible ? <InvisibleIcon /> : <ViewIcon />}
        </IconButton>
      </div>
      <p id={`${id}-help`} className="archive-help">
        {help}
      </p>
    </div>
  );
}

const clientCodes = new Set([
  "network_error",
  "download_interrupted",
  "upload_interrupted",
  "events_lost",
  "save_failed",
  "unauthorized",
  "unknown",
]);

export const locale = (language: Language) =>
  language === "zh-Hant" ? "zh-Hant-TW" : "en";

export function useFormat() {
  const { language } = useI18n();
  const number = new Intl.NumberFormat(locale(language));
  const date = new Intl.DateTimeFormat(locale(language), {
    dateStyle: "medium",
    timeStyle: "short",
  });
  return {
    number: (n: number) => number.format(n),
    date: (iso: string) => {
      const d = new Date(iso);
      return Number.isNaN(d.getTime()) ? iso : date.format(d);
    },
    bytes: (n: number) =>
      n < 1024
        ? new Intl.NumberFormat(locale(language), {
            style: "unit",
            unit: "byte",
            unitDisplay: "short",
          }).format(n)
        : bytes(n, locale(language)),
    list: (items: string[]) =>
      new Intl.ListFormat(locale(language), { type: "conjunction" }).format(
        items,
      ),
  };
}

/** A failure as one sentence a person can act on, with the server's own words underneath. */
export function ProblemAlert({
  problem,
  children,
}: {
  problem: Problem;
  children?: ReactNode;
}) {
  const { t } = useI18n();
  const detail = problem.detail.trim();
  return (
    <div className="error-state archive-alert" role="alert">
      <p>{t(errorKey(problem.code))}</p>
      {detail && !clientCodes.has(problem.code) && (
        <p className="archive-detail">{t("archive.detail", { detail })}</p>
      )}
      {children}
    </div>
  );
}

export function StateChip({ state }: { state: RestoreStatus["state"] }) {
  const { t } = useI18n();
  const tone =
    state === "succeeded"
      ? "succeeded"
      : state === "running"
        ? "running"
        : "failed";
  return (
    <StatusChip state={tone}>
      {t(`archive.state.${state}`)}
    </StatusChip>
  );
}

export function ArchiveSummary({ archive }: { archive: ArchiveInfo }) {
  const { t } = useI18n();
  const f = useFormat();
  const parts = [
    archive.notebook_title
      ? t("archive.summary.title", { title: archive.notebook_title })
      : t("archive.summary.untitled"),
    t("archive.summary.made", { date: f.date(archive.created_at) }),
    f.bytes(archive.bytes),
  ];
  if (archive.encrypted) parts.push(t("archive.summary.encrypted"));
  if (archive.without_credentials)
    parts.push(t("archive.summary.withoutCredentials"));
  return <p className="archive-meta">{parts.join(" · ")}</p>;
}

function fraction(status: RestoreStatus) {
  const p = status.progress;
  if (status.phase === "verifying" && p.bytes_total > 0)
    return p.bytes_done / p.bytes_total;
  if (status.phase === "preparing") return 0;
  if (p.rows_total > 0) return p.rows_done / p.rows_total;
  if (p.tables_total > 0) return p.tables_done / p.tables_total;
  return null;
}

export function RestoreProgressView({ status }: { status: RestoreStatus }) {
  const { t } = useI18n();
  const f = useFormat();
  const p = status.progress;
  const share = fraction(status);
  const percent =
    share === null ? null : Math.max(0, Math.min(100, Math.floor(share * 100)));
  const counts: string[] = [];
  if (status.phase === "verifying" && p.bytes_total > 0)
    counts.push(
      t("archive.progress.bytes", {
        done: f.bytes(p.bytes_done),
        total: f.bytes(p.bytes_total),
      }),
    );
  else {
    if (p.table && (status.phase === "loading" || status.phase === "checking"))
      counts.push(t("archive.progress.table", { table: p.table }));
    if (p.tables_total > 0)
      counts.push(
        t("archive.progress.tables", {
          done: f.number(p.tables_done),
          total: f.number(p.tables_total),
        }),
      );
    if (p.rows_total > 0)
      counts.push(
        t("archive.progress.rows", {
          done: f.number(p.rows_done),
          total: f.number(p.rows_total),
        }),
      );
  }
  return (
    <div className="archive-progress" role="status" aria-live="polite">
      <div className="archive-progress-head">
        <StateChip state="running" />
        <strong>{t(`archive.phase.${status.phase}`)}</strong>
        {percent !== null && (
          <span className="archive-number">
            {t("archive.percent", { percent })}
          </span>
        )}
      </div>
      <progress
        max={100}
        value={percent ?? undefined}
        aria-label={t("archive.progress.label")}
      />
      {counts.length > 0 && (
        <p className="archive-number archive-counts">{counts.join(" · ")}</p>
      )}
      {status.archive && <ArchiveSummary archive={status.archive} />}
      <p className="archive-help">{t("archive.progress.continues")}</p>
    </div>
  );
}

export function Verification({
  verification,
}: {
  verification: NonNullable<RestoreStatus["verification"]>;
}) {
  const { t } = useI18n();
  const f = useFormat();
  if (verification.ok) {
    const rows = verification.tables.reduce((sum, x) => sum + x.rows, 0);
    return (
      <p>
        {t("archive.verify.ok", {
          tables: f.number(verification.tables.length),
          rows: f.number(rows),
        })}
      </p>
    );
  }
  const differing = verification.tables.filter((x) => !x.ok);
  return (
    <div className="archive-verify">
      <p>{t("archive.verify.differs")}</p>
      <ul>
        {differing.map((x) => (
          <li key={x.table}>
            <code>{x.table}</code>
            <span className="archive-detail">
              {x.detail ?? t("archive.verify.rows", { rows: f.number(x.rows) })}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function RestoreResult({ status }: { status: RestoreStatus }) {
  const { t } = useI18n();
  const f = useFormat();
  const when = status.finished_at ?? status.started_at;
  const detail = status.error?.detail.trim();
  return (
    <div className={`archive-result archive-result-${status.state}`}>
      <div className="archive-progress-head">
        <StateChip state={status.state} />
        <strong>{t(`archive.result.${status.state}`)}</strong>
        <span className="archive-number">{f.date(when)}</span>
      </div>
      {status.archive && <ArchiveSummary archive={status.archive} />}
      {status.verification && (
        <Verification verification={status.verification} />
      )}
      {status.state === "incomplete" ? (
        <div className="archive-warning" role="alert">
          <p>{t("archive.restore.incomplete")}</p>
          {detail && (
            <p className="archive-detail">{t("archive.detail", { detail })}</p>
          )}
        </div>
      ) : (
        status.error && <ProblemAlert problem={status.error} />
      )}
      {status.reembedding && (
        <p className="archive-help">{t("archive.result.reembedding")}</p>
      )}
    </div>
  );
}
