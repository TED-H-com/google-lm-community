import { useEffect, useRef, useState } from "react";
import type { AnswerProgress, Citation, Message } from "../../api/types";
import { useI18n } from "../../app/i18n";
import { Markdown } from "../../components/Markdown";
import {
  Empty,
  Evidence,
  formatAnswerGap,
  formatAnswerWarnings,
  translateErrorCode,
} from "../../components/ui";
import { AnswerActivity } from "../chat/AnswerActivity";
import { Passage } from "./Passage";

export type Activity = { started: number; progress?: AnswerProgress };

function Verdict({ message: m }: { message: Message }) {
  const { t } = useI18n();
  const gap = formatAnswerGap(m, t);
  const coverage = m.coverage;
  const warnings = formatAnswerWarnings(m, t);
  return (
    <>
      {m.evidence && <Evidence state={m.evidence} />}
      {gap && <p className="muted">{gap}</p>}
      {m.status === "cancelled" && (
        <p className="muted">
          {t(m.content ? "chat.cancelled" : "chat.stopped")}
        </p>
      )}
      {m.status === "failed" && (
        <p role="alert" className="text-danger">
          {translateErrorCode(m.error?.code, t) ?? t("error.unknown")}
        </p>
      )}
      {warnings.map((warning, i) =>
        m.warning_details?.[i]?.code === "incomplete_coverage" ? null : (
          <p className="caption muted" key={i}>
            {warning}
          </p>
        ),
      )}
      {coverage && (
        <div className="research-coverage caption">
          {coverage.partial && <strong>{t("research.partial")} </strong>}
          <span className="muted">
            {coverage.notebooks
              .map(
                (n) =>
                  `${n.notebook} · ${n.status === "ok" ? t("research.hits", { count: n.hits ?? 0 }) : t(n.status === "unavailable" ? "research.unavailableBook" : "research." + n.status)}`,
              )
              .join("   /   ")}
          </span>
          {coverage.unchecked > 0 && (
            <span>
              {" "}
              · {t("research.unchecked", { count: coverage.unchecked })}
            </span>
          )}
        </div>
      )}
    </>
  );
}

export function Transcript({
  messages,
  active,
}: {
  messages: Message[];
  active?: Activity;
}) {
  const { t } = useI18n();
  const [citation, setCitation] = useState<Citation>();
  const scroll = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  useEffect(() => {
    if (scroll.current && follow.current)
      scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [messages, active]);
  return (
    <div
      className="conversation panel-scroll"
      ref={scroll}
      onScroll={(e) => {
        const el = e.currentTarget;
        follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
      }}
    >
      <div className="reading-column">
        {!messages.length && !active && (
          <Empty title={t("chat.empty")} detail={t("research.help")} />
        )}
        {messages.map((m) => (
          <article
            key={m.id}
            className={`message message-${m.role}`}
            data-status={m.status}
          >
            <div className="message-label">
              {t(m.role === "user" ? "chat.you" : "chat.answer")}
            </div>
            <Markdown
              text={m.content}
              citations={m.role === "assistant" ? m.citations : undefined}
              streaming={m.status === "streaming"}
              markers={
                m.role === "assistant" && m.status !== "streaming"
                  ? m.markers
                  : undefined
              }
              onCitation={setCitation}
            />
            {m.role === "assistant" &&
              (m.status === "streaming" ? (
                !active && (
                  <p className="muted" role="status">
                    {t("chat.elsewhere")}
                  </p>
                )
              ) : (
                <Verdict message={m} />
              ))}
          </article>
        ))}
        {active && <AnswerActivity {...active} />}
        {citation && (
          <Passage citation={citation} close={() => setCitation(undefined)} />
        )}
      </div>
    </div>
  );
}
