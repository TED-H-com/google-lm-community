import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import {
  Empty,
  ErrorState,
  Loading,
  Evidence,
  Modal,
  errorText,
  formatAnswerGap,
  formatAnswerWarnings,
} from "../../components/ui";
import { APIError } from "../../api/client";
import { Viewer } from "../sources/Viewer";
import { usePermissions } from "../shell/api";
import type { Citation } from "../../api/types";
import { PageMessage, PlainPageMessage } from "./PageMessage";
import { pagesAPI } from "./api";
import type { Format, PageMessageData } from "./types";
import "./pages.css";
export function Pages({ nb }: { nb: string }) {
  const { t } = useI18n(),
    client = useQueryClient();
  const { canWrite } = usePermissions();
  const pages = useQuery({
    queryKey: ["pages", nb],
    queryFn: () => pagesAPI.list(nb),
  });
  const availability = useQuery({
    queryKey: ["pages-status", nb],
    queryFn: () => pagesAPI.status(nb),
  });
  const [selected, setSelected] = useState(""),
    [question, setQuestion] = useState(""),
    [format, setFormat] = useState<Format>("page");
  const [message, setMessage] = useState<PageMessageData>(),
    [streaming, setStreaming] = useState(false),
    [failure, setFailure] = useState<unknown>();
  const [lastQuestion, setLastQuestion] = useState("");
  const [composeOpen, setComposeOpen] = useState(true);
  const [citation, setCitation] = useState<Citation>();
  const controller = useRef<AbortController | null>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const saved = useQuery({
    queryKey: ["page", nb, selected],
    queryFn: () => pagesAPI.get(nb, selected),
    enabled: !!selected,
  });
  useEffect(() => () => controller.current?.abort(), [nb]);
  const shown = selected ? saved.data : message;
  function followup(text: string) {
    setComposeOpen(true);
    setQuestion(text);
    requestAnimationFrame(() => input.current?.focus());
  }
  async function send(asked = question) {
    if (!asked.trim() || streaming) return;
    const abort = new AbortController();
    controller.current = abort;
    const thread = shown?.thread_id;
    const preserveDraft = !!question.trim() && question !== asked;
    const previousFailure = failure;
    const previousQuestion = lastQuestion;
    const previousSelected = selected;
    const previousMessage = message;
    setStreaming(true);
    setFailure(undefined);
    setLastQuestion(asked);
    setSelected("");
    setMessage(undefined);
    let failed = false;
    let started = false;
    const keepQuestion = () => {
      // A newer draft wins; otherwise the failed question stays for retry.
      setQuestion((current) =>
        current.trim() && current !== asked ? current : asked,
      );
      setComposeOpen(true);
    };
    const restoreCleared = () => {
      if (previousFailure !== undefined) {
        setFailure(previousFailure);
        setLastQuestion(previousQuestion);
      }
      if (!started) setSelected(previousSelected);
      setMessage((m) => (m ? { ...m, status: "cancelled" } : previousMessage));
    };
    try {
      await pagesAPI.send(
        nb,
        asked,
        format,
        thread,
        (event) => {
          if (event.event === "message.started") {
            started = true;
            setMessage(event.data.assistant_message);
          }
          if (event.event === "page.context")
            setMessage((m) => (m ? { ...m, page: event.data.page } : m));
          if (event.event === "page.reset")
            setMessage((m) => (m ? { ...m, content: "" } : m));
          if (event.event === "delta")
            setMessage((m) =>
              m ? { ...m, content: m.content + (event.data.text ?? "") } : m,
            );
          if (event.event === "message.completed")
            setMessage(event.data.message);
          if (event.event === "error") {
            failed = true;
            setFailure(
              new APIError(
                event.data.status ?? 502,
                event.data.code ?? "page_failed",
                event.data.detail ?? "",
              ),
            );
            if (event.data.message) setMessage(event.data.message);
          }
        },
        abort.signal,
      );
      if (abort.signal.aborted) restoreCleared();
      else if (failed) keepQuestion();
      else {
        setQuestion((current) => (current === asked ? "" : current));
        if (!preserveDraft) setComposeOpen(false);
      }
    } catch (e) {
      if (abort.signal.aborted) {
        restoreCleared();
      } else {
        setFailure(errorText(e, t));
        keepQuestion();
        setMessage((m) => (m ? { ...m, status: "failed" } : m));
      }
    } finally {
      setStreaming(false);
      controller.current = null;
      await client.invalidateQueries({ queryKey: ["pages", nb] });
    }
  }
  return (
    <section className="pages-screen" aria-label={t("pages.title")}>
      <header className="pages-heading">
        <div>
          <h1>{t("pages.title")}</h1>
          <p className="muted">{t("pages.subtitle")}</p>
        </div>
        <label className="pages-library">
          {t("pages.saved")}
          <select
            aria-label={t("pages.saved")}
            value={selected}
            disabled={streaming}
            onChange={(e) => setSelected(e.target.value)}
          >
            <option value="">{t("pages.new")}</option>
            {pages.data?.map((p) => (
              <option key={p.id} value={p.id}>
                {p.title}
              </option>
            ))}
          </select>
        </label>
      </header>
      {pages.error && (
        <ErrorState error={errorText(pages.error, t)} retry={() => void pages.refetch()} />
      )}
      {availability.error && (
        <ErrorState
          error={errorText(availability.error, t)}
          retry={() => void availability.refetch()}
        />
      )}
      {availability.data && !availability.data.available && (
        <p role="status" className="notice">
          {t("pages.unavailable")}
        </p>
      )}
      {!canWrite ? (
        <p className="caption muted">{t("auth.readOnly")}</p>
      ) : (
        <details
          className="pages-composer-disclosure"
          open={composeOpen}
          onToggle={(e) => setComposeOpen(e.currentTarget.open)}
        >
          <summary>{t("pages.question")}</summary>
          <form
            className="pages-composer"
            onSubmit={(e) => {
              e.preventDefault();
              void send();
            }}
          >
            <label htmlFor="page-question">{t("pages.question")}</label>
            <textarea
              id="page-question"
              ref={input}
              value={question}
              rows={2}
              placeholder={t("pages.placeholder")}
              onChange={(e) => setQuestion(e.target.value)}
              disabled={streaming}
            />
            <div className="pages-composer-footer">
              <label className="inline-label">
                {t("pages.format")}
                <select
                  aria-label={t("pages.format")}
                  value={format}
                  onChange={(e) => setFormat(e.target.value as Format)}
                  disabled={streaming}
                >
                  <option value="markdown">{t("pages.plain")}</option>
                  <option value="page">{t("pages.page")}</option>
                  <option value="auto">{t("pages.auto")}</option>
                </select>
              </label>
              {streaming ? (
                <button
                  type="button"
                  onClick={() => controller.current?.abort()}
                >
                  {t("chat.stop")}
                </button>
              ) : (
                <button
                  className="primary"
                  disabled={
                    !question.trim() ||
                    availability.isPending ||
                    !!availability.error
                  }
                >
                  {t("pages.ask")}
                </button>
              )}
            </div>
          </form>
        </details>
      )}
      {failure != null && (
        <ErrorState
          error={errorText(failure, t)}
          retry={!streaming && canWrite ? () => void send(lastQuestion) : undefined}
        />
      )}
      {selected && saved.isPending ? (
        <Loading />
      ) : saved.error && selected ? (
        <ErrorState error={errorText(saved.error, t)} retry={() => void saved.refetch()} />
      ) : shown ? (
        <article className="pages-answer">
          <div className="pages-answer-meta">
            {shown.status !== "cancelled" && shown.status !== "failed" && (
              streaming ? <span className="caption muted" role="status">{t("pages.generating")}</span> : <Evidence state={shown.evidence ?? "none"} />
            )}
            {shown.status === "cancelled" && (
              <span>{t("pages.cancelled")}</span>
            )}
          </div>
          {shown.format === "page" ? (
            <PageMessage
              message={shown}
              notebook={nb}
              onCitation={setCitation}
              onFollowup={canWrite ? followup : undefined}
            />
          ) : (
            <PlainPageMessage
              message={shown}
              notebook={nb}
              onCitation={setCitation}
            />
          )}
          {shown.status === "completed" &&
            formatAnswerGap(shown, t) && (
              <p className="notice">{formatAnswerGap(shown, t)}</p>
            )}
          {shown.status === "completed" &&
            formatAnswerWarnings(shown, t).map((w, i) => (
              <p className="caption muted" key={i}>
                {w}
              </p>
            ))}
          {canWrite &&
            !streaming &&
            shown.status !== "cancelled" &&
            shown.status !== "failed" && (
              <div className="suggestions">
                {(shown.suggestions ?? []).map((s) => (
                  <button key={s} onClick={() => followup(s)}>
                    {s}
                  </button>
                ))}
              </div>
            )}
        </article>
      ) : (
        <Empty title={t("pages.empty")} detail={t("pages.emptyDetail")} />
      )}
      <Modal
        title={t("workspace.viewer")}
        open={!!citation}
        onOpenChange={(open) => {
          if (!open) setCitation(undefined);
        }}
      >
        {citation && (
          <div className="pages-source">
            <Viewer
              nb={nb}
              id={citation.source_id}
              citation={citation}
            />
          </div>
        )}
      </Modal>
    </section>
  );
}
