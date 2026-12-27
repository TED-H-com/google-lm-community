import { useQuery } from "@tanstack/react-query";
import type { Citation } from "../../api/types";
import { useI18n } from "../../app/i18n";
import { Derived, Modal, sourceTitle } from "../../components/ui";
import { researchAPI } from "./api";

export function Passage({
  citation: c,
  close,
}: {
  citation: Citation;
  close: () => void;
}) {
  const { t } = useI18n();
  // Always check the cited notebook under the current session. Never reuse
  // an earlier live read when a citation is reopened.
  const live = useQuery({
    queryKey: [
      "research-live",
      c.notebook_id,
      c.notebook,
      c.source_id,
      c.version,
      c.char_start,
      c.char_end,
    ],
    queryFn: ({ signal }) => researchAPI.passage(c, signal),
    retry: false,
    gcTime: 0,
    refetchOnMount: "always",
  });
  return (
    <Modal
      title={sourceTitle({ title: c.source_title }, t)}
      open
      onOpenChange={(open) => {
        if (!open) close();
      }}
    >
      <div className="research-passage">
        <div className="caption muted">
          {c.notebook} · {t("viewer.versionNumber", { number: c.version })} ·{" "}
          {t("research.range", { start: c.char_start, end: c.char_end })}
          {c.page_from && <> · {t("viewer.page", { page: c.page_from })}</>}
          {c.heading_path && <> · {c.heading_path}</>}
        </div>
        {c.provenance === "derived" && (
          <>
            <Derived /> {c.approved && t("research.approved")}
          </>
        )}
        <h3>{t("research.snapshot")}</h3>
        <blockquote>{c.quote}</blockquote>
        {live.isFetching ? (
          <p role="status">{t("research.checking")}</p>
        ) : live.error || !live.data ? (
          <p role="status">{t("research.unavailable")}</p>
        ) : (
          <>
            <h3>{t("research.live")}</h3>
            <p>
              {live.data.before}
              <mark data-testid="citation-highlight">{c.quote}</mark>
              {live.data.after}
            </p>
          </>
        )}
      </div>
    </Modal>
  );
}
