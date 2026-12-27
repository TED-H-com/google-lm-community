import type { CSSProperties } from "react";
import type { StorageStats } from "../../api/types";
import { useI18n } from "../../app/i18n";
import { bytes } from "../../components/ui";
export function Storage({ stats }: { stats: StorageStats }) {
  const { t, language } = useI18n();
  return (
    <>
      <h3 className="storage-total">
        {t("notebooks.storage", {
          used: bytes(stats.total_bytes, language),
          quota: bytes(stats.quota_bytes, language),
        })}
      </h3>
      <div className="storage-bar" aria-label={t("settings.storage")}>
        {Object.entries(stats.bytes_by_category).map(([category, size]) => (
          <span
            key={category}
            className={`usage-${category}`}
            style={
              {
                width: `${Math.min(100, (size / stats.quota_bytes) * 100)}%`,
              } as CSSProperties
            }
          />
        ))}
      </div>
      <div className="storage-legend">
        {Object.entries(stats.bytes_by_category).map(([category, size]) => (
          <div key={category}>
            <span className={`legend-dot usage-${category}`} />
            <span>{t(`storage.${category}`)}</span>
            <span>{bytes(size, language)}</span>
            <span className="muted">
              {((size / stats.quota_bytes) * 100).toFixed(1)}%
            </span>
          </div>
        ))}
      </div>
      <p className="caption muted">{t("settings.storageHelp")}</p>
    </>
  );
}
