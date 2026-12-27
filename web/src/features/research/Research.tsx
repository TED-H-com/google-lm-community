import { useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowLeftSmallIcon,
  ArrowUpSmallIcon,
  PlusIcon,
} from "@blocksuite/icons/rc";
import { useI18n } from "../../app/i18n";
import { select, selection } from "../../app/selection";
import { APIError, checked } from "../../api/client";
import type { DatabaseInfo, Message, StreamEvent } from "../../api/types";
import {
  Confirm,
  Empty,
  ErrorState,
  Loading,
  Modal,
  errorText,
} from "../../components/ui";
import { toast } from "../../components/toasts";
import { chatAPI } from "../chat/api";
import { notebookAPI } from "../notebooks/api";
import { usePermissions } from "../shell/api";
import { researchAPI, type Selection } from "./api";
import { Transcript, type Activity } from "./Transcript";
import "./research.css";

// Browser downloads bypass the development service worker. Fetch the demo
// export through MSW, leaving normal links to stream directly from Oracle.
const demo =
  import.meta.env.DEV && (import.meta.env.VITE_MOCK_API ?? "off") !== "off";
async function downloadDemo(href: string, id: string) {
  const response = await checked(await fetch(href));
  const link = document.createElement("a");
  link.href = URL.createObjectURL(await response.blob());
  link.download = "research-" + id + ".md";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

export default function Research() {
  const { isOwner, session, notebook } = usePermissions();
  const { t } = useI18n();
  const allowed = !!session && isOwner && !notebook;
  const books = useQuery({
    queryKey: ["notebooks", null],
    queryFn: notebookAPI.list,
    enabled: allowed,
  });
  if (!allowed)
    return (
      <Empty title={t("error.code.insufficient_scope")}>
        <Link to="/">{t("app.notebooks")}</Link>
      </Empty>
    );
  if (books.error)
    return (
      <ErrorState
        error={errorText(books.error, t)}
        retry={() => void books.refetch()}
      />
    );
  if (!books.data) return <Loading />;
  return <Workspace books={books.data} />;
}

const historyKey = (store: string, id: string) => [
  "research-messages",
  store,
  id,
];
function Workspace({ books }: { books: DatabaseInfo[] }) {
  const { t } = useI18n();
  const client = useQueryClient();
  const [store, setStore] = useState(() => selection().get("store") ?? "");
  const [id, setId] = useState(() => selection().get("research") ?? "");
  const [custom, setCustom] = useState<Selection>();
  const [model, setModel] = useState("");
  const [input, setInput] = useState("");
  const [options, setOptions] = useState(false);
  const [rename, setRename] = useState(false);
  const [active, setActive] = useState<Activity>();
  const [draft, setDraft] = useState<Message[]>([]);
  const [error, setError] = useState<unknown>();
  const controller = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      controller.current?.abort();
      controller.current = null;
    },
    [],
  );
  const ready = books.filter((b) => b.state === "ready" && !b.duplicate_of);
  const models = useQuery({
    queryKey: ["research-models"],
    queryFn: chatAPI.models,
  });
  const chosenModel = model || models.data?.defaults.chat || "";
  const available = models.data?.items.some(
    (m) => m.available && m.name === chosenModel,
  );
  const threads = useQuery({
    queryKey: ["research-threads", store],
    enabled: !!store,
    queryFn: () => researchAPI.threads(store),
  });
  const current = threads.data?.find((row) => row.id === id);
  const history = useQuery({
    queryKey: historyKey(store, id),
    enabled: !!store && !!id && !active,
    queryFn: ({ signal }) => researchAPI.messages(store, id, signal),
    refetchInterval: (q) =>
      q.state.data?.some((m) => m.status === "streaming") ? 1500 : false,
    gcTime: 0,
  });
  const messages = active || !store ? draft : (history.data ?? []);
  const busy = !!active || messages.some((m) => m.status === "streaming");
  const defaults = ready
    .filter((b) => b.federation !== "on_request")
    .slice(0, 64)
    .map((b) => b.slug);
  const settings = custom ??
    current?.selection ?? {
      notebooks: defaults,
      scope: "default",
      include_derived: false,
      include_curated: true,
      k: 12,
    };
  // A null list follows the registry, including offline entries and other
  // connections with the same notebook ID. Only explicit lists have a size cap.
  const selected =
    settings.notebooks ??
    books
      .filter(
        (book) => settings.scope === "all" || book.federation !== "on_request",
      )
      .map((book) => book.slug);
  const overLimit = settings.notebooks != null && selected.length > 64;
  const locked =
    busy ||
    !!(
      store &&
      (threads.isPending ||
        threads.error ||
        (id && (!current || !history.data || history.error)))
    );
  const canSend = !locked && available && selected.length > 0 && !overLimit;
  function choose(nextStore: string, nextThread = "") {
    if (controller.current) return;
    setStore(nextStore);
    setId(nextThread);
    setDraft([]);
    // Changing storage must never silently expand a hand-picked search.
    const switching = store !== nextStore && !nextThread;
    setCustom(switching ? settings : undefined);
    setError(undefined);
    if (!switching) setInput("");
    select({
      store: nextStore || undefined,
      research: nextThread || undefined,
    });
  }
  async function refresh() {
    await client.invalidateQueries({ queryKey: ["research-threads", store] });
  }
  async function send() {
    const question = input.trim();
    if (!question || !canSend || controller.current) return;
    const abort = new AbortController();
    controller.current = abort;
    let target = id;
    let turn: Message[] = [];
    let started = false;
    const startedAt = Date.now();
    setDraft(messages);
    setActive({ started: startedAt });
    setError(undefined);
    setInput("");
    function receive(event: StreamEvent) {
      if (abort.signal.aborted) return;
      switch (event.event) {
        case "progress":
          setActive({ started: startedAt, progress: event.data });
          return;
        case "message.started":
          started = true;
          turn = [event.data.user_message, event.data.assistant_message];
          break;
        case "delta":
          turn[1] = { ...turn[1], content: turn[1].content + event.data.text };
          break;
        case "message.completed":
          turn[1] = event.data.message;
          break;
        case "error":
          if (event.data.message) turn[1] = event.data.message;
          else
            throw new APIError(
              event.data.status,
              event.data.code,
              event.data.detail,
            );
          break;
        default:
          return;
      }
      setDraft([...messages, ...turn]);
    }
    try {
      if (store && !target) {
        const row = await researchAPI.create(
          store,
          Array.from(question).slice(0, 80).join(""),
          settings,
          abort.signal,
        );
        target = row.id;
        if (controller.current === abort) {
          setId(target);
          select({ store, research: target });
        }
        // A 201 can arrive in the same tick as Stop. Keep the thread for
        // retry, and route the unsent question through the recovery below.
        abort.signal.throwIfAborted();
        void refresh();
      }
      if (store)
        await client.cancelQueries({ queryKey: historyKey(store, target) });
      await researchAPI.send(
        store,
        target,
        question,
        chosenModel,
        settings,
        messages,
        receive,
        abort.signal,
      );
    } catch (e) {
      if (!started) setInput((draft) => draft || question);
      if (!abort.signal.aborted) setError(e);
      if (turn[1]?.status === "streaming") {
        turn[1] = {
          ...turn[1],
          status: abort.signal.aborted ? "cancelled" : "failed",
        };
        setDraft([...messages, ...turn]);
      }
    } finally {
      if (store && target) {
        const key = historyKey(store, target);
        if (started && !abort.signal.aborted)
          client.setQueryData(key, [...messages, ...turn]);
        void client.invalidateQueries({ queryKey: key });
      }
      // An aborted request might have committed even if we never got its ID.
      if (store) void refresh();
      controller.current = null;
      setActive(undefined);
    }
  }

  const sidebar = (
    <div className="research-options">
      <label>
        {t("research.storage")}
        <select
          disabled={!!active}
          value={store}
          onChange={(e) => choose(e.target.value)}
        >
          <option value="">{t("research.temporary")}</option>
          {store && !ready.some((b) => b.slug === store) && (
            <option value={store}>{store}</option>
          )}
          {ready.map((b) => (
            <option key={b.slug} value={b.slug}>
              {b.title || b.slug} · {b.slug}
            </option>
          ))}
        </select>
      </label>
      <p className="caption muted">
        {t(store ? "research.retention" : "research.ephemeral")}
      </p>
      {store && (
        <>
          <label>
            {t("research.saved")}
            <select
              value={id}
              disabled={!!active || threads.isPending}
              onChange={(e) => choose(store, e.target.value)}
            >
              <option value="">{t("chat.new")}</option>
              {threads.data?.map((row) => (
                <option key={row.id} value={row.id}>
                  {row.title}
                </option>
              ))}
            </select>
          </label>
          {threads.error && (
            <ErrorState
              error={errorText(threads.error, t)}
              retry={() => void threads.refetch()}
            />
          )}
          {current && (
            <div className="page-actions">
              <button disabled={busy} onClick={() => setRename(true)}>
                {t("common.rename")}
              </button>
              <a
                className="button"
                download
                href={researchAPI.download(store, id)}
                onClick={
                  demo
                    ? (event) => {
                        event.preventDefault();
                        void downloadDemo(event.currentTarget.href, id).catch(
                          setError,
                        );
                      }
                    : undefined
                }
              >
                {t("research.export")}
              </a>
              <Confirm
                title={t("common.delete")}
                description={t("research.delete")}
                onConfirm={async () => {
                  await researchAPI.remove(store, id);
                  client.removeQueries({ queryKey: historyKey(store, id) });
                  choose(store);
                  await refresh();
                }}
              >
                <button disabled={busy}>{t("common.delete")}</button>
              </Confirm>
            </div>
          )}
        </>
      )}
      <fieldset disabled={busy}>
        <legend>{t("research.search")}</legend>
        {books.map((book) => (
          <label key={book.slug} className="research-check">
            <input
              type="checkbox"
              checked={selected.includes(book.slug)}
              disabled={selected.length >= 64 && !selected.includes(book.slug)}
              onChange={(e) =>
                setCustom({
                  ...settings,
                  notebooks: e.target.checked
                    ? [...selected, book.slug]
                    : selected.filter((s) => s !== book.slug),
                })
              }
            />
            <span>
              {book.title || book.slug}
              <span className="caption muted">
                {book.slug}
                {book.state !== "ready" &&
                  " · " + t("research.unavailableBook")}
                {book.federation === "on_request" &&
                  " · " + t("research.onRequest")}
              </span>
            </span>
          </label>
        ))}
        {selected
          .filter((slug) => !books.some((b) => b.slug === slug))
          .map((slug) => (
            <label key={slug} className="research-check">
              <input
                type="checkbox"
                checked
                onChange={() =>
                  setCustom({
                    ...settings,
                    notebooks: selected.filter((s) => s !== slug),
                  })
                }
              />
              {slug} · {t("research.unavailableBook")}
            </label>
          ))}
        {overLimit && (
          <p role="alert" className="caption text-danger">
            {t("research.limit")}
          </p>
        )}
        {!selected.length && (
          <p className="caption muted">{t("research.select")}</p>
        )}
      </fieldset>
      <label className="research-check">
        <input
          type="checkbox"
          checked={settings.include_derived || settings.include_curated}
          disabled={busy || settings.include_derived}
          onChange={(e) =>
            setCustom({ ...settings, include_curated: e.target.checked })
          }
        />
        {t("research.curated")}
      </label>
      <label className="research-check">
        <input
          type="checkbox"
          checked={settings.include_derived}
          disabled={busy}
          onChange={(e) =>
            setCustom({ ...settings, include_derived: e.target.checked })
          }
        />
        {t("research.derived")}
      </label>
      <label>
        {t("chat.model")}
        <select
          value={chosenModel}
          disabled={busy}
          onChange={(e) => setModel(e.target.value)}
        >
          <option value="" disabled>
            {t(models.isPending ? "common.loading" : "chat.noModels")}
          </option>
          {models.data?.items.map((m) => (
            <option value={m.name} key={m.name} disabled={!m.available}>
              {m.label || m.name}
            </option>
          ))}
        </select>
      </label>
      {models.error && (
        <ErrorState
          error={errorText(models.error, t)}
          retry={() => void models.refetch()}
        />
      )}
    </div>
  );

  return (
    <div className="research">
      <header className="panel-header">
        <Link to="/" className="back-link" aria-label={t("app.notebooks")}>
          <ArrowLeftSmallIcon />
          <span>{t("app.notebooks")}</span>
        </Link>
        <h1 className="truncate">{t("research.title")}</h1>
        <button className="research-mobile" onClick={() => setOptions(true)}>
          {t("research.options")}
        </button>
        <button
          className="plain"
          disabled={!!active}
          onClick={() => choose(store)}
          aria-label={t("chat.new")}
          title={t("chat.new")}
        >
          <PlusIcon />
          <span>{t("chat.new")}</span>
        </button>
      </header>
      <div className="research-body">
        <aside className="panel-scroll">{sidebar}</aside>
        <section>
          {current && (
            <div className="research-title truncate">{current.title}</div>
          )}
          {store && id && history.isPending && !active ? (
            <Loading />
          ) : history.error && store && id && !active ? (
            <ErrorState
              error={errorText(history.error, t)}
              retry={() => void history.refetch()}
            />
          ) : (
            <Transcript
              key={store + ":" + id}
              messages={messages}
              active={active}
            />
          )}
          <div className="composer-area">
            {!!error && <ErrorState error={errorText(error, t)} />}
            <form
              className="composer"
              onSubmit={(e) => {
                e.preventDefault();
                void send();
              }}
            >
              <textarea
                aria-label={t("research.ask")}
                placeholder={t("research.ask")}
                rows={2}
                maxLength={16000}
                value={input}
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
                  {t("research.count", { count: selected.length })} ·{" "}
                  {store
                    ? t("research.saving", { store })
                    : t("research.temporary")}
                </span>
                {active ? (
                  <button
                    type="button"
                    onClick={() => controller.current?.abort()}
                  >
                    {t("chat.stop")}
                  </button>
                ) : (
                  <button
                    className="primary"
                    disabled={!canSend || !input.trim()}
                  >
                    <ArrowUpSmallIcon />
                    {t("chat.send")}
                  </button>
                )}
              </div>
            </form>
          </div>
        </section>
      </div>
      <Modal
        title={t("research.options")}
        open={options}
        onOpenChange={setOptions}
      >
        {sidebar}
        <div className="dialog-actions">
          <button onClick={() => setOptions(false)}>
            {t("research.done")}
          </button>
        </div>
      </Modal>
      <Modal title={t("common.rename")} open={rename} onOpenChange={setRename}>
        <form
          className="form"
          onSubmit={async (e) => {
            e.preventDefault();
            const title = String(
              new FormData(e.currentTarget).get("title"),
            ).trim();
            if (!title) return;
            try {
              await researchAPI.rename(store, id, title);
              setRename(false);
              await refresh();
            } catch (err) {
              toast.error(errorText(err, t));
            }
          }}
        >
          <label>
            {t("research.name")}
            <input
              name="title"
              required
              maxLength={400}
              defaultValue={current?.title}
            />
          </label>
          <div className="dialog-actions">
            <button className="primary">{t("common.save")}</button>
          </div>
        </form>
      </Modal>
    </div>
  );
}
