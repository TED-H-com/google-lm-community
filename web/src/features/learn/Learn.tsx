import "./learn.css";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useRouter } from "@tanstack/react-router";
import { useInfiniteQuery, useMutation, useQuery } from "@tanstack/react-query";
import type { PageProps, PanelProps } from "../../app/features";
import type { Source } from "../../api/types";
import { useI18n } from "../../app/i18n";
import {
  Confirm,
  Derived,
  Empty,
  ErrorState,
  Loading,
  StatusChip,
  Modal,
  bytes,
  safeURL,
  errorText,
} from "../../components/ui";
import { toast } from "../../components/toasts";
import { Markdown } from "../../components/Markdown";
import { useRefreshSources } from "../sources/hooks";
import {
  learnAPI,
  type Candidate,
  type Gap,
  type Quality,
  type Watch,
  type WatchConfig,
} from "./api";

const tabs = [
  ["learn.overview", "/n/$nb/learn"],
  ["learn.inbox", "/n/$nb/learn/inbox"],
  ["learn.gaps", "/n/$nb/learn/gaps"],
  ["learn.watches", "/n/$nb/learn/watches"],
  ["learn.quality", "/n/$nb/learn/quality"],
] as const;
function Frame({
  nb,
  title,
  detail,
  action,
  children,
}: PageProps & {
  title: string;
  detail: string;
  action?: ReactNode;
  children: ReactNode;
}) {
  const { t } = useI18n();
  return (
    <div className="page learn-page">
      <nav className="learn-tabs" aria-label={t("learn.navigation")}>
        {tabs.map(([label, path]) => (
          <Link
            key={path}
            to={path}
            params={{ nb }}
            activeOptions={{ exact: true }}
            activeProps={{ className: "active" }}
          >
            {t(label)}
          </Link>
        ))}
      </nav>
      <div className="page-heading">
        <div>
          <h1>{t(title)}</h1>
          <p className="muted">{t(detail)}</p>
        </div>
        {action}
      </div>
      {children}
    </div>
  );
}
function useAction(nb: string) {
  const refreshSources = useRefreshSources(nb);
  return useMutation({
    mutationFn: (action: () => Promise<unknown>) => action(),
    onSuccess: async () => {
      await refreshSources();
      window.setTimeout(() => void refreshSources(), 700);
      window.setTimeout(() => void refreshSources(), 2000);
    },
    onError: (e) => toast.error(e.message),
  });
}
function useList<T>(nb: string, path: string) {
  return useInfiniteQuery({
    queryKey: ["learn", nb, path],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam }) => learnAPI.list<T>(nb, path, pageParam),
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
}
function More({
  hasNextPage,
  isFetchingNextPage,
  fetchNextPage,
}: {
  hasNextPage: boolean;
  isFetchingNextPage: boolean;
  fetchNextPage: () => unknown;
}) {
  const { t } = useI18n();
  return hasNextPage ? (
    <button disabled={isFetchingNextPage} onClick={() => void fetchNextPage()}>
      {t("learn.more")}
    </button>
  ) : null;
}
function RunButton({ nb }: PageProps) {
  const { t } = useI18n();
  const action = useAction(nb);
  return (
    <button
      className="primary"
      disabled={action.isPending}
      onClick={() => action.mutate(() => learnAPI.run(nb))}
    >
      {t(action.isPending ? "common.working" : "learn.run")}
    </button>
  );
}
export function OverviewPage({ nb }: PageProps) {
  const { t, language } = useI18n();
  const data = useQuery({
    queryKey: ["learn", nb, "status"],
    queryFn: () => learnAPI.status(nb),
    refetchInterval: 5000,
  });
  const overview = useQuery({
    queryKey: ["learn", nb, "overview"],
    queryFn: () => learnAPI.overview(nb),
  });
  const latest = data.data?.runs.items[0];
  return (
    <Frame
      nb={nb}
      title="learn.overview"
      detail="learn.overviewHelp"
      action={<RunButton nb={nb} />}
    >
      {data.isPending || overview.isPending ? (
        <Loading />
      ) : data.error || overview.error ? (
        <ErrorState
          error={errorText(data.error || overview.error, t)}
          retry={() => {
            void data.refetch();
            void overview.refetch();
          }}
        />
      ) : (
        <>
          <div className="learn-summary-line">
            <span>
              {t("learn.schedule", {
                time: data.data.settings.daily_at,
                timezone: data.data.settings.timezone,
              })}
            </span>
            <span>
              {t(data.data.settings.enabled ? "learn.enabled" : "learn.paused")}
            </span>
          </div>
          {overview.data?.overview ? (
            <section className="learn-section">
              <div className="row wrap">
                <h2>{t("learn.coverage")}</h2>
                <Derived />
              </div>
              <p className="learn-prose">
                {overview.data.overview.body.summary}
              </p>
              <div className="learn-topics">
                {overview.data.overview.body.topics.map((topic, i) => (
                  <div key={i}>
                    <strong>{topic.name}</strong>
                    <span className="caption muted">
                      {t("learn.sourceCount", {
                        count: topic.source_ids.length,
                      })}
                    </span>
                  </div>
                ))}
              </div>
              <h3>{t("learn.starters")}</h3>
              <ul>
                {overview.data.overview.body.questions.map((q, i) => (
                  <li key={i}>{q}</li>
                ))}
              </ul>
              <p className="caption muted">
                {t("learn.coverageLimit", {
                  count: overview.data.overview.body.coverage_limit,
                })}
              </p>
            </section>
          ) : (
            <Empty
              title={t("learn.overviewEmpty")}
              detail={t("learn.overviewEmptyHelp")}
            />
          )}
          {latest && (
            <section className="learn-section">
              <h2>{t("learn.latest")}</h2>
              <div className="row wrap">
                <StatusChip state={latest.state}>{t(`learn.state.${latest.state}`)}</StatusChip>
                <span className="muted">
                  {new Date(latest.started_at).toLocaleString(language)}
                </span>
              </div>
              <p>
                {t("learn.runCounts", {
                  checked: latest.report.checked ?? 0,
                  candidates:
                    (latest.report.candidates ?? 0) +
                    (latest.report.gap_candidates ?? 0),
                })}
              </p>
              {latest.report.budget && (
                <p className="learn-alert">
                  {t("learn.budgetReached", {
                    resource: t(`learn.resource.${latest.report.budget}`),
                  })}
                </p>
              )}
              {latest.report.errors?.map((e, i) => (
                <p className="text-danger" key={i}>
                  {e}
                </p>
              ))}
              {latest.report.fatal_error && (
                <p className="text-danger">{latest.report.fatal_error}</p>
              )}
              {latest.report.storage && (
                <p className="muted">
                  {t("learn.storage", {
                    used: bytes(latest.report.storage.bytes, language),
                    free: bytes(latest.report.storage.headroom_bytes, language),
                  })}
                </p>
              )}
              {latest.digest_source_id && (
                <Digest nb={nb} id={latest.digest_source_id} />
              )}
            </section>
          )}
          <section className="learn-section">
            <h2>{t("learn.dailyBudget")}</h2>
            <dl className="learn-budget">
              {(
                [
                  "model_calls",
                  "model_tokens",
                  "pages_fetched",
                  "new_sources",
                ] as const
              ).map((key) => (
                <div key={key}>
                  <dt>{t(`learn.resource.${key}`)}</dt>
                  <dd>
                    {(data.data.usage[key] ?? 0).toLocaleString(language)} /{" "}
                    {data.data.settings[key].toLocaleString(language)}
                  </dd>
                </div>
              ))}
            </dl>
            <Link to="/n/$nb/settings" params={{ nb }}>
              {t("learn.configure")}
            </Link>
          </section>
        </>
      )}
    </Frame>
  );
}
function Digest({ nb, id }: PageProps & { id: string }) {
  const { t } = useI18n();
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const query = useQuery({
    queryKey: ["learn", nb, "digest", id],
    queryFn: () => learnAPI.digest(nb, id),
    enabled: open,
  });
  return (
    <>
      <button onClick={() => setOpen(true)}>{t("learn.readDigest")}</button>
      <Modal
        title={query.data?.title ?? t("learn.feature.digest")}
        open={open}
        onOpenChange={setOpen}
      >
        <Derived />
        {query.isPending ? (
          <Loading />
        ) : query.error ? (
          <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />
        ) : query.data.text ? (
          <div
            onClick={(e) => {
              const anchor = (e.target as HTMLElement).closest("a");
              const href = anchor?.getAttribute("href");
              if (
                href?.startsWith("/n/") &&
                !e.metaKey &&
                !e.ctrlKey &&
                !e.shiftKey &&
                !e.altKey
              ) {
                e.preventDefault();
                setOpen(false);
                router.history.push(href);
              }
            }}
          >
            <Markdown text={query.data.text} />
          </div>
        ) : (
          <p>{t("learn.digestProcessing")}</p>
        )}
      </Modal>
    </>
  );
}
export function LegacySourceRedirect({ nb }: PageProps) {
  const router = useRouter();
  useEffect(() => {
    router.history.replace(
      `/n/${encodeURIComponent(nb)}/passage${window.location.search}`,
    );
  }, [nb, router]);
  return <Loading />;
}
export function InboxPage({ nb }: PageProps) {
  const { t } = useI18n();
  const [state, setState] = useState("new");
  const query = useList<Candidate>(nb, `inbox?state=${state}`);
  const action = useAction(nb);
  const rows = query.data?.pages.flatMap((p) => p.items) ?? [];
  const refs = useRef(new Map<string, HTMLElement>());
  const decide = (id: string, choice: "accept" | "reject") =>
    action.mutate(() => learnAPI.decide(nb, id, choice));
  return (
    <Frame nb={nb} title="learn.inbox" detail="learn.inboxHelp">
      <div className="learn-toolbar">
        <label>
          {t("learn.filter")}
          <select
            aria-label={t("learn.filter")}
            value={state}
            onChange={(e) => setState(e.target.value)}
          >
            {["new", "accepted", "rejected", "expired"].map((s) => (
              <option key={s} value={s}>
                {t(`learn.state.${s}`)}
              </option>
            ))}
          </select>
        </label>
        <span className="caption muted">{t("learn.shortcuts")}</span>
      </div>
      {query.isPending ? (
        <Loading />
      ) : query.error ? (
        <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />
      ) : rows.length === 0 ? (
        <Empty
          title={t("learn.inboxEmpty")}
          detail={t("learn.inboxEmptyHelp")}
        />
      ) : (
        <div className="learn-list">
          {rows.map((item, index) => (
            <article
              key={item.id}
              className="learn-item"
              tabIndex={0}
              ref={(node) => {
                if (node) refs.current.set(item.id, node);
                else refs.current.delete(item.id);
              }}
              aria-label={item.title || item.url}
              onKeyDown={(e) => {
                if (
                  e.target !== e.currentTarget ||
                  action.isPending ||
                  e.ctrlKey ||
                  e.metaKey ||
                  e.altKey
                )
                  return;
                const key = e.key.toLowerCase();
                if (["j", "k", "a", "r"].includes(key)) e.preventDefault();
                if (key === "j" || key === "k")
                  refs.current
                    .get(
                      rows[
                        Math.max(
                          0,
                          Math.min(
                            rows.length - 1,
                            index + (key === "j" ? 1 : -1),
                          ),
                        )
                      ].id,
                    )
                    ?.focus();
                if (state === "new" && (key === "a" || key === "r"))
                  decide(item.id, key === "a" ? "accept" : "reject");
              }}
            >
              <div className="learn-item-main">
                <a
                  className="learn-item-title"
                  href={safeURL(item.url)}
                  target="_blank"
                  rel="noreferrer"
                >
                  {item.title || item.url}
                </a>
                <span className="caption muted learn-url">
                  {new URL(item.url).hostname}
                </span>
                <p>{item.snippet || t("learn.noPreview")}</p>
                <div className="row wrap caption muted">
                  <span>{t(`learn.reason.${item.reason}`)}</span>
                  <span>
                    {t("learn.relevance", {
                      raw: item.relevance.toFixed(2),
                      score: Math.round(item.relevance * 100),
                    })}
                  </span>
                  {item.gap_id && (
                    <Link to="/n/$nb/learn/gaps" params={{ nb }}>
                      {t("learn.forGap")}
                    </Link>
                  )}
                </div>
                {item.last_error && (
                  <p className="text-danger">{item.last_error}</p>
                )}
              </div>
              <div className="learn-item-actions">
                {state === "new" ? (
                  <>
                    <button
                      disabled={action.isPending}
                      onClick={() => decide(item.id, "accept")}
                    >
                      {t("learn.accept")}
                    </button>
                    <button
                      className="plain"
                      disabled={action.isPending}
                      onClick={() => decide(item.id, "reject")}
                    >
                      {t("learn.reject")}
                    </button>
                  </>
                ) : (
                  <StatusChip state={item.state}>{t(`learn.state.${item.state}`)}</StatusChip>
                )}
              </div>
            </article>
          ))}
        </div>
      )}
      <More {...query} />
    </Frame>
  );
}
export function GapsPage({ nb }: PageProps) {
  const { t, language } = useI18n();
  const query = useList<Gap>(nb, "gaps");
  const status = useQuery({
    queryKey: ["learn", nb, "status"],
    queryFn: () => learnAPI.status(nb),
  });
  const action = useAction(nb);
  const rows = query.data?.pages.flatMap((p) => p.items) ?? [];
  return (
    <Frame
      nb={nb}
      title="learn.gaps"
      detail="learn.gapsHelp"
      action={<RunButton nb={nb} />}
    >
      {status.data?.search_configured === false && (
        <p className="caption muted">{t("learn.searchNotConfigured")}</p>
      )}
      {query.isPending ? (
        <Loading />
      ) : query.error ? (
        <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />
      ) : !rows.length ? (
        <Empty title={t("learn.gapsEmpty")} detail={t("learn.gapsEmptyHelp")} />
      ) : (
        <div className="learn-list">
          {rows.map((gap) => (
            <article className="learn-item" key={gap.id}>
              <div className="learn-item-main">
                <div className="row wrap">
                  <StatusChip state={gap.state}>{t(`learn.state.${gap.state}`)}</StatusChip>
                  <span className="caption muted">
                    {t("learn.asked", { count: gap.asked_count })}
                  </span>
                </div>
                <h2 className="learn-question">{gap.question}</h2>
                {gap.description && <p className="muted">{gap.description}</p>}
                {gap.last_error && (
                  <p className="text-danger">{gap.last_error}</p>
                )}
                {(gap.search_attempts ?? 0) >= 3 && (
                  <p className="caption muted">{t("learn.searchResting")}</p>
                )}
                <span className="caption muted">
                  {t("learn.lastAsked", {
                    date: new Date(gap.last_asked_at).toLocaleDateString(
                      language,
                    ),
                  })}
                </span>
                {gap.state === "candidates" && (
                  <p>
                    <Link to="/n/$nb/learn/inbox" params={{ nb }}>
                      {t("learn.reviewCandidates")}
                    </Link>
                  </p>
                )}
              </div>
              <div className="learn-item-actions">
                {gap.state === "open" &&
                  ((gap.search_attempts ?? 0) >= 3 || gap.last_error) && (
                    <button
                      className="plain"
                      disabled={action.isPending}
                      onClick={() =>
                        action.mutate(() => learnAPI.gap(nb, gap.id, "open"))
                      }
                    >
                      {t("learn.searchAgain")}
                    </button>
                  )}
                {gap.state !== "resolved" && gap.state !== "answered" && (
                  <button
                    className="plain"
                    disabled={action.isPending}
                    onClick={() =>
                      action.mutate(() =>
                        learnAPI.gap(
                          nb,
                          gap.id,
                          gap.state === "dismissed" ? "open" : "dismissed",
                        ),
                      )
                    }
                  >
                    {t(
                      gap.state === "dismissed"
                        ? "learn.reopen"
                        : "learn.dismiss",
                    )}
                  </button>
                )}
              </div>
            </article>
          ))}
        </div>
      )}
      <More {...query} />
    </Frame>
  );
}
const blankWatch: WatchConfig = {
  kind: "feed",
  target: "",
  title: "",
  enabled: true,
  interval_hours: 24,
  auto_accept: false,
  relevance_threshold: 0.84,
  daily_cap: 5,
  url_prefix: null,
};
export function WatchesPage({ nb }: PageProps) {
  const { t, language } = useI18n();
  const query = useList<Watch>(nb, "watches");
  const action = useAction(nb);
  const [edit, setEdit] = useState<{ id?: string; config: WatchConfig } | null>(
    null,
  );
  const rows = query.data?.pages.flatMap((p) => p.items) ?? [];
  return (
    <Frame
      nb={nb}
      title="learn.watches"
      detail="learn.watchesHelp"
      action={
        <button
          className="primary"
          onClick={() => setEdit({ config: { ...blankWatch } })}
        >
          {t("learn.addWatch")}
        </button>
      }
    >
      {query.isPending ? (
        <Loading />
      ) : query.error ? (
        <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />
      ) : !rows.length ? (
        <Empty
          title={t("learn.watchesEmpty")}
          detail={t("learn.watchesEmptyHelp")}
        />
      ) : (
        <div className="learn-list">
          {rows.map((w) => (
            <article className="learn-item" key={w.id}>
              <div className="learn-item-main">
                <div className="row wrap">
                  <strong>
                    {w.config.title ||
                      w.config.target ||
                      t("learn.kind.sources")}
                  </strong>
                  <StatusChip state="info">{t(`learn.kind.${w.kind}`)}</StatusChip>
                </div>
                <p className="muted learn-url">{w.config.target}</p>
                <div className="caption muted">
                  {w.enabled
                    ? t("learn.nextCheck", {
                        date: new Date(w.next_check_at).toLocaleString(
                          language,
                        ),
                      })
                    : t("learn.paused")}
                </div>
                <p className="caption">
                  {w.config.auto_accept
                    ? t("learn.autoRule", {
                        raw: w.config.relevance_threshold.toFixed(2),
                        score: Math.round(w.config.relevance_threshold * 100),
                        count: w.config.daily_cap,
                      })
                    : t("learn.reviewRequired")}
                </p>
                {w.last_error && <p className="text-danger">{w.last_error}</p>}
              </div>
              <div className="learn-item-actions">
                <button
                  disabled={action.isPending}
                  onClick={() =>
                    action.mutate(() => learnAPI.runWatch(nb, w.id))
                  }
                >
                  {t("learn.checkNow")}
                </button>
                <button
                  className="plain"
                  onClick={() => setEdit({ id: w.id, config: { ...w.config } })}
                >
                  {t("learn.edit")}
                </button>
                <Confirm
                  title={t("learn.removeWatch")}
                  description={t("learn.removeWatchHelp")}
                  onConfirm={() =>
                    action.mutateAsync(() => learnAPI.removeWatch(nb, w.id))
                  }
                >
                  <button className="plain">{t("learn.remove")}</button>
                </Confirm>
              </div>
            </article>
          ))}
        </div>
      )}
      <More {...query} />
      <Modal
        open={edit !== null}
        onOpenChange={(open) => {
          if (!open) setEdit(null);
        }}
        title={t(edit?.id ? "learn.editWatch" : "learn.addWatch")}
        description={t("learn.watchFormHelp")}
      >
        {edit && (
          <form
            className="learn-form"
            onSubmit={(e) => {
              e.preventDefault();
              action.mutate(() => learnAPI.watch(nb, edit.config, edit.id), {
                onSuccess: () => setEdit(null),
              });
            }}
          >
            <label>
              {t("learn.watchTitle")}
              <input
                value={edit.config.title}
                maxLength={300}
                onChange={(e) =>
                  setEdit({
                    ...edit,
                    config: { ...edit.config, title: e.target.value },
                  })
                }
              />
            </label>
            <label>
              {t("learn.kind")}
              <select
                value={edit.config.kind}
                onChange={(e) =>
                  setEdit({
                    ...edit,
                    config: {
                      ...edit.config,
                      kind: e.target.value as WatchConfig["kind"],
                    },
                  })
                }
              >
                {["url", "feed", "query", "sitemap", "sources"].map((k) => (
                  <option key={k} value={k}>
                    {t(`learn.kind.${k}`)}
                  </option>
                ))}
              </select>
            </label>
            {edit.config.kind !== "sources" && (
              <label>
                {t(edit.config.kind === "query" ? "learn.query" : "learn.url")}
                <input
                  required
                  value={edit.config.target}
                  type={edit.config.kind === "query" ? "text" : "url"}
                  onChange={(e) =>
                    setEdit({
                      ...edit,
                      config: { ...edit.config, target: e.target.value },
                    })
                  }
                />
              </label>
            )}
            {edit.config.kind === "sitemap" && (
              <label>
                {t("learn.urlPrefix")}
                <input
                  type="url"
                  value={edit.config.url_prefix ?? ""}
                  onChange={(e) =>
                    setEdit({
                      ...edit,
                      config: {
                        ...edit.config,
                        url_prefix: e.target.value || null,
                      },
                    })
                  }
                />
              </label>
            )}
            <label>
              {t("learn.interval")}
              <input
                type="number"
                min={1}
                max={8760}
                value={edit.config.interval_hours}
                onChange={(e) =>
                  setEdit({
                    ...edit,
                    config: {
                      ...edit.config,
                      interval_hours: Number(e.target.value),
                    },
                  })
                }
              />
            </label>
            <label className="row">
              <input
                type="checkbox"
                checked={edit.config.enabled}
                onChange={(e) =>
                  setEdit({
                    ...edit,
                    config: { ...edit.config, enabled: e.target.checked },
                  })
                }
              />
              {t("learn.enabled")}
            </label>
            <label className="row">
              <input
                type="checkbox"
                checked={edit.config.auto_accept}
                onChange={(e) =>
                  setEdit({
                    ...edit,
                    config: { ...edit.config, auto_accept: e.target.checked },
                  })
                }
              />
              {t("learn.autoAccept")}
            </label>
            {edit.config.auto_accept && (
              <div className="learn-form-grid">
                <label>
                  {t("learn.threshold")}
                  <input
                    type="number"
                    min={0}
                    max={1}
                    step={0.05}
                    value={edit.config.relevance_threshold}
                    onChange={(e) =>
                      setEdit({
                        ...edit,
                        config: {
                          ...edit.config,
                          relevance_threshold: Number(e.target.value),
                        },
                      })
                    }
                  />
                </label>
                <label>
                  {t("learn.dailyCap")}
                  <input
                    type="number"
                    min={0}
                    max={100}
                    value={edit.config.daily_cap}
                    onChange={(e) =>
                      setEdit({
                        ...edit,
                        config: {
                          ...edit.config,
                          daily_cap: Number(e.target.value),
                        },
                      })
                    }
                  />
                </label>
              </div>
            )}
            <div className="dialog-actions">
              <button type="button" onClick={() => setEdit(null)}>
                {t("common.cancel")}
              </button>
              <button className="primary" disabled={action.isPending}>
                {t("learn.save")}
              </button>
            </div>
          </form>
        )}
      </Modal>
    </Frame>
  );
}
export function QualityPage({ nb }: PageProps) {
  const { t, language } = useI18n();
  const query = useList<Quality>(nb, "quality");
  const rows = query.data?.pages.flatMap((p) => p.items) ?? [];
  return (
    <Frame
      nb={nb}
      title="learn.quality"
      detail="learn.qualityHelp"
      action={<RunButton nb={nb} />}
    >
      {query.isPending ? (
        <Loading />
      ) : query.error ? (
        <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />
      ) : !rows.length ? (
        <Empty
          title={t("learn.qualityEmpty")}
          detail={t("learn.qualityEmptyHelp")}
        />
      ) : (
        <>
          <p className="caption muted">{t("learn.qualityCaveat")}</p>
          <div className="learn-quality-list">
            {rows.map((row) => (
              <article className="learn-quality-row" key={row.id}>
                <div>
                  <strong>
                    {new Date(row.created_at).toLocaleDateString(language)}
                  </strong>
                  <p className="caption muted">
                    {t("learn.sample", { count: row.sample_size, k: row.k })}
                  </p>
                  <span className="caption muted learn-url">
                    {t("learn.embeddingSet", { id: row.embedding_set_id })}
                  </span>
                  {!!row.alert && (
                    <p className="text-danger">{t("learn.qualityDrop")}</p>
                  )}
                </div>
                <div className="learn-metrics">
                  <label>
                    {t("learn.recall", { k: row.k })}
                    <meter min={0} max={1} value={row.recall} />
                    <strong>{(row.recall * 100).toFixed(1)}%</strong>
                  </label>
                  <label>
                    {t("learn.mrr")}
                    <meter min={0} max={1} value={row.mrr} />
                    <strong>{row.mrr.toFixed(3)}</strong>
                  </label>
                </div>
              </article>
            ))}
          </div>
        </>
      )}
      <More {...query} />
    </Frame>
  );
}
export function OverviewPanel({ nb, openSource }: PanelProps) {
  const { t } = useI18n();
  const query = useQuery({
    queryKey: ["learn", nb, "overview"],
    queryFn: () => learnAPI.overview(nb),
  });
  return (
    <div className="learn-panel">
      <h2>{t("learn.overview")}</h2>
      <Derived />
      {query.isPending ? (
        <Loading />
      ) : query.error ? (
        <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />
      ) : query.data.overview ? (
        <>
          <p>{query.data.overview.body.summary}</p>
          {query.data.overview.body.topics.map((topic, i) => (
            <div key={i}>
              <h3>{topic.name}</h3>
              {topic.source_ids.map((id, n) => (
                <button key={id} onClick={() => openSource(id)}>
                  {t("learn.openSource", { number: n + 1 })}
                </button>
              ))}
            </div>
          ))}
        </>
      ) : (
        <p className="muted">{t("learn.overviewEmptyHelp")}</p>
      )}
      <Link to="/n/$nb/learn" params={{ nb }}>
        {t("learn.openLearning")}
      </Link>
    </div>
  );
}
export function SourceGuide({ nb, source }: { nb: string; source: Source }) {
  const { t } = useI18n();
  const query = useQuery({
    queryKey: ["learn", nb, "guide", source.id],
    queryFn: () => learnAPI.guide(nb, source.id),
  });
  return (
    <section className="learn-guide">
      <div className="row wrap">
        <h2>{t("learn.sourceGuide")}</h2>
        <Derived />
      </div>
      <p className="caption muted">{t("learn.guideHelp")}</p>
      {query.isPending ? (
        <Loading />
      ) : query.error ? (
        <ErrorState error={errorText(query.error, t)} retry={() => void query.refetch()} />
      ) : !query.data.guide ? (
        <div>
          {query.data.error && (
            <p className="text-danger">{query.data.error}</p>
          )}
          <p className="muted">
            {t(query.data.error ? "learn.guideRetry" : "learn.guideEmpty")}
          </p>
        </div>
      ) : (
        <>
          <p>{query.data.guide.body.summary}</p>
          {query.data.guide.body.key_points.map((point, i) => (
            <div key={i} className="learn-guide-point">
              <p>{point.text}</p>
              <details>
                <summary>{t("learn.verifiedQuote", { number: i + 1 })}</summary>
                <blockquote>{point.citation.quote}</blockquote>
                <span className="caption muted">
                  {t("learn.quoteRange", {
                    version: point.citation.version,
                    start: point.citation.char_start,
                    end: point.citation.char_end,
                  })}
                </span>
              </details>
            </div>
          ))}
          <h3>{t("learn.sourceQuestions")}</h3>
          <ul>
            {query.data.guide.body.questions.map((q, i) => (
              <li key={i}>{q}</li>
            ))}
          </ul>
          {!!query.data.guide.body.entities.length && (
            <p>
              {t("learn.entities")}:{" "}
              {query.data.guide.body.entities.join(" · ")}
            </p>
          )}
        </>
      )}
    </section>
  );
}
