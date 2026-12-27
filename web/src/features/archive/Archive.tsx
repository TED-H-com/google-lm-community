import { useQuery } from "@tanstack/react-query";
import { APIError } from "../../api/client";
import { useI18n } from "../../app/i18n";
import type { PageProps } from "../../app/features";
import { Empty } from "../../components/ui";
import { usePermissions } from "../shell/api";
import { archiveAPI, type RestoreState } from "./api";
import { Download } from "./Download";
import { Restore, restoreKey } from "./Restore";
import "./archive.css";

export interface ArchiveDraft {
  withoutCredentials?: boolean;
  downloadPassphrase?: string;
  file?: File | null;
  restorePassphrase?: string;
  withCredentials?: boolean;
}

export const archiveDraftKey = (nb: string) => ["archive-draft", nb] as const;

/** Why a download cannot start right now, as a catalogue key (null when it can). */
function downloadBlocked(data: RestoreState | undefined): string | null {
  if (!data) return null;
  const state = data.notebook.state;
  if (data.restore?.state === "running")
    return "archive.download.blockedRunning";
  if (data.restore?.state === "incomplete" || state === "restoring")
    return "archive.download.blockedIncomplete";
  if (state === "uninitialized") return "archive.download.blockedUninitialized";
  if (state === "needs_migration") return "archive.download.blockedMigration";
  if (state === "unreachable") return "archive.download.blockedUnreachable";
  return null;
}

export function Archive({ nb }: PageProps) {
  const { t } = useI18n();
  const { isOwner } = usePermissions();
  const query = useQuery({
    queryKey: restoreKey(nb),
    queryFn: () => archiveAPI.restoreState(nb),
    enabled: isOwner,
    retry: false,
  });
  const denied =
    !isOwner ||
    (query.error instanceof APIError &&
      (query.error.status === 401 || query.error.status === 403));
  if (denied) {
    return (
      <section
        id="archive"
        className="settings-section archive-section"
        aria-labelledby="archive-title"
      >
        <h2 id="archive-title">{t("archive.title")}</h2>
        <p className="muted archive-intro">{t("archive.intro")}</p>
        <Empty title={t("archive.error.forbidden")} />
      </section>
    );
  }
  return (
    <section
      id="archive"
      className="settings-section archive-section"
      aria-labelledby="archive-title"
    >
      <h2 id="archive-title">{t("archive.title")}</h2>
      <p className="muted archive-intro">{t("archive.intro")}</p>
      <Download nb={nb} blocked={downloadBlocked(query.data)} />
      <div
        className="archive-part"
        role="group"
        aria-labelledby="archive-restore-title"
      >
        <h3 id="archive-restore-title">{t("archive.restore.title")}</h3>
        <Restore nb={nb} query={query} />
      </div>
    </section>
  );
}
