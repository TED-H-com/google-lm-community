import { useEffect, useState } from "react";
import { useI18n } from "../../app/i18n";
import { Derived, sourceTitle } from "../../components/ui";
import type { AnswerProgress, Retrieval } from "../../api/types";
export function AnswerActivity({
  started,
  progress,
}: {
  started: number;
  progress?: AnswerProgress;
}) {
  const { t } = useI18n();
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [started]);
  const stage =
    progress && ["planning", "searching", "writing"].includes(progress.stage)
      ? progress.stage
      : "working";
  return (
    <p className="stream-phase" role="status">
      {t(`chat.stage.${stage}`)} ·{" "}
      {t("chat.elapsed", {
        seconds: Math.max(
          Math.floor((now - started) / 1000),
          Math.floor((progress?.elapsed_ms ?? 0) / 1000),
          0,
        ),
      })}
      <span className="stream-cursor" />
    </p>
  );
}
export function RetrievedPassages({ retrieval }: { retrieval: Retrieval }) {
  const { t } = useI18n();
  const sources = [
    ...new Map(retrieval.passages.map((p) => [p.source.id, p.source])).values(),
  ];
  return (
    <details className="retrieved-passages">
      <summary>
        {t("chat.readPassages", {
          passages: t(
            retrieval.passages.length === 1
              ? "chat.onePassage"
              : "chat.passageCount",
            { count: retrieval.passages.length },
          ),
          sources: t(
            sources.length === 1 ? "chat.oneSource" : "chat.sourceCount",
            { count: sources.length },
          ),
        })}
      </summary>
      <div className="retrieval-queries">
        <span className="caption muted">{t("chat.queries")}</span>
        {(retrieval.queries ?? [retrieval.query]).map((query) => (
          <p key={query}>{query}</p>
        ))}
      </div>
      <ul>
        {sources.map((source) => (
          <li key={source.id}>
            {sourceTitle(source, t)}
            {source.provenance === "derived" && (
              <>
                {" "}
                <Derived />
              </>
            )}
          </li>
        ))}
      </ul>
    </details>
  );
}
