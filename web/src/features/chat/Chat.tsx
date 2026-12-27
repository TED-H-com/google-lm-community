import { useEffect, useId, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { PlusIcon, CopyIcon, ArrowUpSmallIcon } from "@blocksuite/icons/rc";
import { toast } from "../../components/toasts";
import { useI18n } from "../../app/i18n";
import { messageRenderers, type PanelProps } from "../../app/features";
import { selection, select } from "../../app/selection";
import { chatAPI } from "./api";
import { notebookAPI } from "../notebooks/api";
import { notebookModel } from "../../api/notebook-models";
import { useSources, useRefreshSources } from "../sources/hooks";
import { usePermissions } from "../shell/api";
import { Evidence } from "../../components/ui";
import { lazyView } from "../../components/lazyView";
const Markdown = lazyView(() => import("../../components/Markdown").then(m => ({ default: m.Markdown })));
import {
  Empty,
  ErrorState,
  Loading,
  IconButton,
  errorText,
  formatAnswerGap,
  formatAnswerWarnings,
  translateErrorCode,
  Modal,
  Actions,
} from "../../components/ui";
import { AnswerActivity, RetrievedPassages } from "./AnswerActivity";
import type {
  Message,
  Citation,
  Thread,
  Retrieval,
  AnswerProgress,
} from "../../api/types";
type Active = {
  id?: string;
  started: number;
  retrieval?: Retrieval;
  progress?: AnswerProgress;
};
type Unsent = { id: number; content: string; error: string };
export function Chat({ nb, openSource }: PanelProps) {
  const { t } = useI18n();
  const modelHelp = useId();
  const { canWrite } = usePermissions();
  const client = useQueryClient();
  const sources = useSources(nb);
  const notebook = useQuery({
    queryKey: ["notebook", nb],
    queryFn: () => notebookAPI.get(nb),
  });
  const refreshSources = useRefreshSources(nb);
  const threads = useQuery({
    queryKey: ["threads", nb],
    queryFn: () => chatAPI.threads(nb),
  });
  const models = useQuery({
    queryKey: ["models", nb],
    queryFn: () => chatAPI.notebookModels(nb),
  });
  const [chosen, setChosen] = useState<string | undefined>(
    () => selection().get("thread") ?? undefined,
  );
  const thread = chosen ?? threads.data?.[0]?.id;
  const [streaming, setStreaming] = useState(false);
  const controller = useRef<AbortController | null>(null);
  const messages = useQuery({
    queryKey: ["messages", nb, thread],
    queryFn: () => chatAPI.messages(nb, thread!),
    enabled: !!thread,
    refetchOnWindowFocus: !streaming,
    refetchInterval: (query) =>
      !streaming && query.state.data?.some((m) => m.status === "streaming")
        ? 1000
        : false,
  });
  const elsewhere =
    !streaming && !!messages.data?.some((m) => m.status === "streaming");
  const busy = streaming || elsewhere;
  const [model, setModel] = useState("");
  const defaultModel =
    notebookModel(notebook.data, "chat") || models.data?.defaults.chat || "";
  const selectedModel = model || defaultModel;
  const [input, setInput] = useState("");
  const [active, setActive] = useState<Active>();
  const unsentKey = ["chat-unsent", nb];
  const { data: unsent } = useQuery<Unsent[]>({
    queryKey: unsentKey,
    queryFn: () => [],
    enabled: false,
    initialData: [],
    gcTime: Infinity,
  });
  const setUnsent = (update: (old: Unsent[]) => Unsent[]) => {
    client.setQueryData<Unsent[]>(unsentKey, (old) => update(old ?? []));
  };
  const [last, setLast] = useState("");
  const [rename, setRename] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [title, setTitle] = useState("");
  const [mutating, setMutating] = useState(false);
  const bottom = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const feed = useRef<HTMLDivElement>(null);
  useEffect(() => () => controller.current?.abort(), [nb]);
  useEffect(() => {
    if (follow.current) bottom.current?.scrollIntoView({ block: "end" });
  }, [messages.data, streaming]);
  const selected = (sources.data ?? []).filter(
    (s) => s.enabled && s.status === "ready",
  );
  const derived = selected.filter((s) => s.provenance === "derived").length;
  const invalidate = () =>
    client.invalidateQueries({ queryKey: ["threads", nb] });
  function choose(id: string | undefined) {
    setChosen(id);
    select({ thread: id });
    follow.current = true;
  }
  async function newThread() {
    try {
      const result = await chatAPI.create(nb);
      choose(result.id);
      await invalidate();
    } catch (e) {
      toast.error(errorText(e, t));
    }
  }
  async function send(content = input, retryId?: number) {
    if (!content.trim() || busy) return;
    setUnsent((old) => {
      const index = old.findIndex((item) =>
        retryId === undefined
          ? input === content && item.content === content
          : item.id === retryId,
      );
      return index < 0 ? old : old.filter((_, i) => i !== index);
    });
    const abort = new AbortController();
    controller.current = abort;
    setStreaming(true);
    setActive({ started: Date.now() });
    setLast(content);
    setInput((draft) => (draft === content ? "" : draft));
    follow.current = true;
    let current = thread,
      assistantId: string | undefined,
      completed = false,
      offered = false;
    const offerUnsent = (error: string) => {
      if (offered) return;
      offered = true;
      setInput((draft) => (draft.trim() ? draft : content));
      setUnsent((old) => [
        ...old,
        {
          id: old.reduce((max, item) => Math.max(max, item.id), 0) + 1,
          content,
          error,
        },
      ]);
    };
    try {
      if (!current) {
        const created = await chatAPI.create(nb);
        current = created.id;
      }
      choose(current);
      const key = ["messages", nb, current];
      // Prevent an in-flight history read from replacing the first streamed text.
      await client.cancelQueries({ queryKey: key });
      await chatAPI.send(
        nb,
        current,
        {
          content,
          model: selectedModel || undefined,
          source_ids: selected.map((s) => s.id),
          stream: true,
        },
        (event) => {
          if (event.event === "message.started") {
            assistantId = event.data.assistant_message.id;
            setActive((old) => ({
              started: old?.started ?? Date.now(),
              id: assistantId,
            }));
            client.setQueryData<Message[]>(key, (old) => [
              ...(old ?? []).filter(
                (m) =>
                  ![assistantId, event.data.user_message.id].includes(m.id),
              ),
              event.data.user_message,
              event.data.assistant_message,
            ]);
          } else if (event.event === "retrieval") {
            setActive((old) => ({ ...old!, retrieval: event.data }));
          } else if (event.event === "progress") {
            setActive((old) => ({ ...old!, progress: event.data }));
          } else if (event.event === "delta") {
            setActive((old) => ({
              ...old!,
              progress: {
                stage: "writing",
                elapsed_ms: Date.now() - (old?.started ?? Date.now()),
              },
            }));
            client.setQueryData<Message[]>(key, (old) =>
              old?.map((m) =>
                m.id === assistantId
                  ? { ...m, content: m.content + event.data.text }
                  : m,
              ),
            );
          } else if (event.event === "message.completed") {
            completed = true;
            client.setQueryData<Message[]>(key, (old) =>
              old?.map((m) =>
                m.id === event.data.message.id ? event.data.message : m,
              ),
            );
            setStreaming(false);
          } else if (event.event === "thread.updated") {
            client.setQueryData<Thread[]>(["threads", nb], (old) => [
              event.data.thread,
              ...(old ?? []).filter((item) => item.id !== event.data.thread.id),
            ]);
          } else if (event.event === "error") {
            client.setQueryData<Message[]>(key, (old) =>
              old?.map((m) =>
                m.id === assistantId
                  ? {
                      ...m,
                      ...event.data.message,
                      status: "failed",
                      error: {
                        code: event.data.code,
                        detail: event.data.detail,
                      },
                    }
                  : m,
              ),
            );
            if (!assistantId)
              offerUnsent(
                translateErrorCode(event.data.code, t) ?? t("error.unknown"),
              );
          }
        },
        abort.signal,
      );
    } catch (e) {
      if (!completed) {
        const cancelled = abort.signal.aborted;
        if (current && assistantId)
          client.setQueryData<Message[]>(["messages", nb, current], (old) =>
            old?.map((m) =>
              m.id === assistantId
                ? {
                    ...m,
                    status: cancelled ? "cancelled" : "failed",
                    error: cancelled
                      ? null
                      : { code: "interrupted", detail: t("chat.interrupted") },
                  }
                : m,
            ),
          );
        else {
          offerUnsent(cancelled ? t("chat.unsent") : errorText(e, t));
        }
      }
    } finally {
      if (controller.current === abort) {
        setStreaming(false);
        controller.current = null;
      }
      await invalidate();
    }
  }
  const onCitation = (citation: Citation) =>
    openSource(citation.source_id, citation);
  return (
    <>
      <h2 className="sr-only">{t("workspace.chat")}</h2>
      <div className="thread-toolbar">
        <select
          aria-label={t("chat.threads")}
          value={thread ?? ""}
          disabled={streaming}
          onChange={(e) => choose(e.target.value)}
        >
          <option value="" disabled>
            {t("chat.new")}
          </option>
          {threads.data?.map((item) => (
            <option key={item.id} value={item.id}>
              {item.title || t("chat.new")}
            </option>
          ))}
        </select>
        {canWrite && (
          <>
            <select
              className="model-select"
              aria-label={t("chat.model")}
              aria-describedby={modelHelp}
              value={selectedModel}
              onChange={(e) => setModel(e.target.value)}
              disabled={busy}
            >
              <option value="" disabled>
                {t("chat.noModels")}
              </option>
              {models.data?.items.map((m) => (
                <option key={m.name} value={m.name} disabled={!m.available}>
                  {m.label} · {m.model}
                  {m.name === defaultModel
                    ? ` · ${t("chat.defaultModel")}`
                    : ""}
                  {!m.available ? ` · ${t("chat.modelUnavailable")}` : ""}
                </option>
              ))}
            </select>
            <IconButton
              label={t("chat.new")}
              disabled={streaming}
              onClick={() => void newThread()}
            >
              <PlusIcon />
            </IconButton>
            {thread && (
              <Actions
                label={t("chat.actions")}
                disabled={busy}
                items={[
                  {
                    label: t("common.rename"),
                    action: () => {
                      setTitle(
                        threads.data?.find((x) => x.id === thread)?.title ?? "",
                      );
                      setRename(true);
                    },
                  },
                  {
                    label: t("common.delete"),
                    danger: true,
                    action: () => setDeleting(true),
                  },
                ]}
              />
            )}
          </>
        )}
      </div>
      {canWrite && (
        <p id={modelHelp} className="chat-model-help caption muted">
          {t("chat.modelHelp")}
        </p>
      )}
      <div
        className="conversation panel-scroll"
        ref={feed}
        onScroll={() => {
          const el = feed.current!;
          follow.current =
            el.scrollHeight - el.scrollTop - el.clientHeight < 80;
        }}
      >
        <div className="reading-column">
          {threads.isPending || (thread && messages.isPending) ? (
            <Loading />
          ) : threads.error || messages.error ? (
            <ErrorState
              error={errorText(threads.error ?? messages.error, t)}
              retry={() => {
                void threads.refetch();
                void messages.refetch();
              }}
            />
          ) : !messages.data?.length ? (
            <Empty
              title={t("chat.empty")}
              detail={t(canWrite ? "chat.emptyHelp" : "auth.readOnly")}
            />
          ) : (
            messages.data.map((message, index) => {
              const Renderer = messageRenderers.find(
                (r) => r.format === message.format,
              )?.component;
              const own = streaming && active?.id === message.id;
              const retry = () =>
                void send(
                  messages.data
                    ?.slice(0, index)
                    .reverse()
                    .find((m) => m.role === "user")?.content ?? last,
                );
              const isCompleted = message.status === "completed";
              const translatedGap = isCompleted
                ? formatAnswerGap(message, t)
                : null;
              const translatedWarnings = isCompleted
                ? formatAnswerWarnings(message, t)
                : [];
              const failedPrimary =
                message.status === "failed"
                  ? (translateErrorCode(message.error?.code, t) ??
                    t("error.unknown"))
                  : null;
              const failedDetail =
                message.status === "failed" &&
                translateErrorCode(message.error?.code, t) &&
                message.error?.detail &&
                message.error.detail !== failedPrimary
                  ? message.error.detail
                  : null;
              return (
                <article
                  className={`message message-${message.role}`}
                  key={message.id}
                  data-message-id={message.id}
                  data-status={message.status}
                >
                  <div className="message-label">
                    {t(message.role === "user" ? "chat.you" : "chat.answer")}
                  </div>
                  {message.content &&
                    (Renderer ? (
                      <Renderer
                        message={message}
                        notebook={nb}
                        sources={sources.data}
                        onCitation={onCitation}
                      />
                    ) : (
                      <Markdown
                        text={message.content}
                        streaming={
                          message.role === "assistant" &&
                          message.status === "streaming"
                        }
                        citations={
                          message.role === "assistant"
                            ? message.citations
                            : undefined
                        }
                        markers={
                          message.role === "assistant" &&
                          message.status !== "streaming"
                            ? (message.markers ?? [])
                            : undefined
                        }
                        sources={sources.data}
                        onCitation={onCitation}
                      />
                    ))}
                  {message.role === "assistant" && (
                    <>
                      {message.status === "streaming" &&
                        (own ? (
                          <AnswerActivity
                            started={active.started}
                            progress={active.progress}
                          />
                        ) : (
                          <p className="stream-phase" role="status">
                            {t("chat.elsewhere")}
                          </p>
                        ))}
                      {active?.id === message.id && active.retrieval && (
                        <RetrievedPassages retrieval={active.retrieval} />
                      )}
                      {message.status === "cancelled" && (
                        <p className="caption muted">
                          {t(
                            message.content.trim()
                              ? "chat.cancelled"
                              : "chat.stopped",
                          )}
                        </p>
                      )}
                      {message.status === "failed" && (
                        <>
                          <p className="text-danger" role="alert">
                            {failedPrimary}
                          </p>
                          {failedDetail && (
                            <p className="caption muted">{failedDetail}</p>
                          )}
                        </>
                      )}
                      {isCompleted && !message.content.trim() && (
                        <p className="muted">{t("chat.emptyAnswer")}</p>
                      )}
                      {isCompleted && message.evidence && (
                        <Evidence state={message.evidence} />
                      )}
                      {translatedGap && (
                        <p className="muted">{translatedGap}</p>
                      )}
                      {translatedWarnings.map((warning, i) => (
                        <p className="caption muted" key={i}>
                          {warning}
                        </p>
                      ))}
                      {canWrite &&
                        isCompleted &&
                        !!message.suggestions?.length && (
                          <div className="suggestions">
                            {message.suggestions.map((s) => (
                              <button
                                key={s}
                                disabled={busy}
                                onClick={() => void send(s)}
                              >
                                {s}
                              </button>
                            ))}
                          </div>
                        )}
                      {isCompleted && !!message.content.trim() && (
                        <div className="message-actions">
                          <IconButton
                            label={t("common.copy")}
                            onClick={() =>
                              void navigator.clipboard
                                .writeText(message.content)
                                .then(() => toast.success(t("common.copied")))
                                .catch((e) => toast.error(errorText(e, t)))
                            }
                          >
                            <CopyIcon />
                          </IconButton>
                          {canWrite && (
                            <button
                              className="plain"
                              onClick={() =>
                                void chatAPI
                                  .note(nb, message.id)
                                  .then(async () => {
                                    await refreshSources();
                                    toast.success(t("chat.savedNote"));
                                  })
                                  .catch((e) => toast.error(errorText(e, t)))
                              }
                            >
                              {t("chat.saveNote")}
                            </button>
                          )}
                        </div>
                      )}
                      {canWrite &&
                        (message.status === "cancelled" ||
                          message.status === "failed") && (
                          <button
                            className="plain"
                            disabled={busy}
                            onClick={retry}
                          >
                            {t(
                              message.status === "cancelled"
                                ? "chat.askAgain"
                                : "common.retry",
                            )}
                          </button>
                        )}
                      {message.status !== "streaming" && message.model && (
                        <p
                          className="model-caption caption muted"
                          title={`${message.model.provider} · ${message.model.profile}`}
                        >
                          {models.data?.items.find(
                            (m) => m.name === message.model?.profile,
                          )?.label ?? message.model.profile}{" "}
                          · {message.model.model}
                        </p>
                      )}
                    </>
                  )}
                </article>
              );
            })
          )}
          {streaming && !active?.id && active && (
            <AnswerActivity
              started={active.started}
              progress={active.progress}
            />
          )}
          {unsent.map((item) => (
            <div key={item.id} data-unsent-question>
              <div className="message message-user">
                <div className="message-label">{t("chat.you")}</div>
                <p>{item.content}</p>
              </div>
              <ErrorState
                error={item.error}
                retry={
                  canWrite && !busy
                    ? () => void send(item.content, item.id)
                    : undefined
                }
              />
              <button
                className="plain"
                onClick={() =>
                  setUnsent((old) => old.filter((entry) => entry.id !== item.id))
                }
              >
                {t("chat.dismissQuestion")}
              </button>
            </div>
          ))}
          <div ref={bottom} />
        </div>
      </div>
      <div className="composer-area">
        {models.error && (
          <ErrorState
            error={errorText(models.error, t)}
            retry={() => void models.refetch()}
          />
        )}
        {canWrite ? (
          <form
            className="composer"
            onSubmit={(e) => {
              e.preventDefault();
              void send();
            }}
          >
            <textarea
              aria-label={t("chat.ask")}
              placeholder={t("chat.ask")}
              value={input}
              rows={2}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (
                  e.key === "Enter" &&
                  !e.shiftKey &&
                  !e.nativeEvent.isComposing
                ) {
                  e.preventDefault();
                  void send();
                }
              }}
            />
            <div className="composer-footer">
              <span className="caption muted">
                {t("chat.scope", { count: selected.length })}
                {derived > 0 &&
                  ` · ${t("chat.derivedScope", { count: derived })}`}
              </span>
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
                    elsewhere ||
                    !input.trim() ||
                    !models.data?.items.some(
                      (m) => m.available && m.name === selectedModel,
                    )
                  }
                >
                  <ArrowUpSmallIcon />
                  {t("chat.send")}
                </button>
              )}
            </div>
          </form>
        ) : (
          <p className="caption muted">{t("auth.readOnly")}</p>
        )}
      </div>
      <Modal title={t("common.rename")} open={rename} onOpenChange={setRename}>
        <form
          className="form"
          onSubmit={async (e) => {
            e.preventDefault();
            try {
              await chatAPI.rename(nb, thread!, title);
              setRename(false);
              await invalidate();
            } catch (error) {
              toast.error(errorText(error, t));
            }
          }}
        >
          <label>
            {t("common.title")}
            <input
              required
              maxLength={400}
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
          </label>
          <div className="dialog-actions">
            <button className="primary">{t("common.save")}</button>
          </div>
        </form>
      </Modal>
      <Modal
        title={t("common.delete")}
        description={t("chat.deleteHelp")}
        open={deleting}
        onOpenChange={(open) => {
          if (!mutating) setDeleting(open);
        }}
      >
        <div className="dialog-actions">
          <button disabled={mutating} onClick={() => setDeleting(false)}>
            {t("common.cancel")}
          </button>
          <button
            className="danger"
            disabled={mutating}
            onClick={async () => {
              setMutating(true);
              try {
                await chatAPI.delete(nb, thread!);
                choose(undefined);
                setDeleting(false);
                await invalidate();
              } catch (e) {
                toast.error(errorText(e, t));
              } finally {
                setMutating(false);
              }
            }}
          >
            {t("common.confirm")}
          </button>
        </div>
      </Modal>
    </>
  );
}
