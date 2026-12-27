import { useState, useRef } from "react";
import { FileIcon, PlusIcon, SearchIcon } from "@blocksuite/icons/rc";
import { toast } from "../../components/toasts";
import { useI18n } from "../../app/i18n";
import { useSources, useRefreshSources } from "./hooks";
import { sourceAPI } from "./api";
import { usePermissions } from "../shell/api";
import type { Source, SourceResult } from "../../api/types";
import type { PanelProps } from "../../app/features";
import {
  Actions,
  Derived,
  Empty,
  ErrorState,
  Loading,
  Modal,
  Status,
  Switch,
  errorText,
  sourceTitle,
} from "../../components/ui";
export function sourceLabel(source: Source) {
  if (source.kind === "note") return "sources.labelNote";
  const media = source.media_type ?? "";
  if (media.includes("pdf")) return "sources.labelPDF";
  if (media.startsWith("audio/")) return "sources.labelAudio";
  if (media.startsWith("video/")) return "sources.labelVideo";
  if (media.startsWith("image/")) return "sources.labelImage";
  if (media.includes("markdown")) return "sources.labelMarkdown";
  if (media.includes("html") || source.kind === "url")
    return "sources.labelWeb";
  return source.kind === "text" || media.startsWith("text/")
    ? "sources.labelText"
    : "sources.labelFile";
}
export function Sources({ nb, openSource }: PanelProps) {
  const { t } = useI18n();
  const { canWrite } = usePermissions();
  const sources = useSources(nb);
  const refresh = useRefreshSources(nb);
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState("");
  const [add, setAdd] = useState(false);
  const [action, setAction] = useState<{
    source: Source;
    kind: "rename" | "delete" | "purge";
  } | null>(null);
  const [title, setTitle] = useState("");
  const [busy, setBusy] = useState(false);
  const items = (sources.data ?? [])
    .filter((s) => !kind || s.kind === kind)
    .filter((s) =>
      sourceTitle(s, t).toLowerCase().includes(query.toLowerCase()),
    );
  const patch = async (source: Source, enabled: boolean) => {
    try {
      await sourceAPI.patch(nb, source.id, { enabled });
      refresh();
    } catch (e) {
      toast.error(errorText(e, t));
    }
  };
  return (
    <>
      <div className="panel-header">
        <h2>{t("workspace.sources")}</h2>
        <span className="count">{sources.data?.length ?? 0}</span>
        {canWrite && (
          <button className="plain" onClick={() => setAdd(true)}>
            <PlusIcon />
            {t("sources.add")}
          </button>
        )}
      </div>
      <div className="source-tools">
        <div className="search-field">
          <SearchIcon />
          <input
            aria-label={t("sources.search")}
            placeholder={t("sources.search")}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
        <select
          aria-label={t("sources.filter")}
          value={kind}
          onChange={(e) => setKind(e.target.value)}
        >
          <option value="">{t("sources.all")}</option>
          {["file", "url", "text", "note"].map((k) => (
            <option key={k} value={k}>
              {t(
                `sources.${{ file: "files", url: "urls", text: "text", note: "note" }[k]}`,
              )}
            </option>
          ))}
        </select>
        {canWrite ? (
          <div className="scope-row">
            <span className="caption muted">{t("sources.scope")}</span>
            <Switch
              checked={
                !!sources.data?.length && sources.data.every((s) => s.enabled)
              }
              label={t("sources.includeAll")}
              disabled={busy}
              onChange={async (enabled) => {
                setBusy(true);
                const pending = (sources.data ?? []).filter(
                  (s) => s.enabled !== enabled,
                );
                let failure: unknown;
                try {
                  for (let i = 0; i < pending.length; i += 4) {
                    const results = await Promise.allSettled(
                      pending
                        .slice(i, i + 4)
                        .map((s) => sourceAPI.patch(nb, s.id, { enabled })),
                    );
                    const rejected = results.find(
                      (result) => result.status === "rejected",
                    );
                    if (rejected && rejected.status === "rejected") {
                      failure = rejected.reason;
                      break;
                    }
                  }
                } catch (e) {
                  failure = e;
                } finally {
                  setBusy(false);
                }
                if (failure) toast.error(errorText(failure, t));
                void refresh();
              }}
            />
          </div>
        ) : (
          <p className="caption muted">{t("auth.readOnly")}</p>
        )}
      </div>
      <div className="panel-scroll source-list">
        {sources.isPending ? (
          <Loading />
        ) : sources.error ? (
          <ErrorState
            error={errorText(sources.error, t)}
            retry={() => void sources.refetch()}
          />
        ) : !sources.data.length ? (
          <Empty title={t("sources.empty")} detail={t("sources.emptyHelp")}>
            {canWrite && (
              <button onClick={() => setAdd(true)}>{t("sources.add")}</button>
            )}
          </Empty>
        ) : !items.length ? (
          <Empty title={t("sources.noMatch")} />
        ) : (
          items.map((source) => {
            const displayTitle = sourceTitle(source, t);
            const hasReadableVersion =
              (source.current_version ?? 0) >= 1 &&
              (source.stats?.char_count ?? 0) > 0;
            const detailText =
              source.status === "ready"
                ? t(sourceLabel(source))
                : source.status === "failed"
                  ? source.status_detail?.trim() || t("sources.failedDetail")
                  : source.status_detail;
            return (
              <div
                className="source-row"
                key={source.id}
                data-source-id={source.id}
                data-status={source.status}
              >
                <FileIcon className={`kind-icon kind-${source.kind}`} />
                <div className="source-body">
                  <button
                    className="source-open"
                    onClick={() => openSource(source.id)}
                  >
                    <span className="truncate">{displayTitle}</span>
                    <span className="source-meta">
                      {source.provenance === "derived" && <Derived />}
                      {source.status !== "ready" && (
                        <Status state={source.status} />
                      )}
                      <span
                        className={`caption ${source.status === "failed" ? "source-failure-detail" : "muted source-detail"}`}
                        title={detailText ?? undefined}
                      >
                        {detailText}
                      </span>
                    </span>
                    {source.job && (
                      <>
                        <progress
                          max={1}
                          value={
                            typeof source.job.progress.fraction === "number"
                              ? source.job.progress.fraction
                              : undefined
                          }
                        />
                        <span className="caption muted">
                          {t("sources.progress", {
                            percent: Math.round(
                              Number(source.job.progress.fraction ?? 0) * 100,
                            ),
                          })}
                        </span>
                      </>
                    )}
                  </button>
                  {canWrite && source.status === "failed" && (
                    <div className="source-failed-actions">
                      <button
                        className="plain"
                        disabled={busy}
                        onClick={() => {
                          void sourceAPI
                            .refresh(nb, source.id)
                            .then(refresh)
                            .catch((e) => toast.error(errorText(e, t)));
                        }}
                      >
                        {t("common.retry")}
                      </button>
                      <button
                        className="plain text-danger"
                        disabled={busy}
                        onClick={() => setAction({ source, kind: "delete" })}
                      >
                        {t("sources.remove")}
                      </button>
                    </div>
                  )}
                </div>
                {canWrite && (
                  <div className="source-controls">
                    {(source.status !== "failed" || hasReadableVersion) && (
                      <Switch
                        checked={source.enabled}
                        label={t("sources.include", { title: displayTitle })}
                        onChange={(value) => void patch(source, value)}
                      />
                    )}
                    <Actions
                      label={`${t("common.actions")}: ${displayTitle}`}
                      items={[
                        {
                          label: t("common.rename"),
                          action: () => {
                            setTitle(source.title ?? "");
                            setAction({ source, kind: "rename" });
                          },
                        },
                        {
                          label: t("sources.refresh"),
                          action: () => {
                            void sourceAPI
                              .refresh(nb, source.id)
                              .then(refresh)
                              .catch((e) => toast.error(errorText(e, t)));
                          },
                        },
                        {
                          label: t("common.delete"),
                          action: () => setAction({ source, kind: "delete" }),
                          danger: true,
                        },
                        {
                          label: t("sources.purge"),
                          action: () => setAction({ source, kind: "purge" }),
                          danger: true,
                        },
                      ]}
                    />
                  </div>
                )}
              </div>
            );
          })
        )}
      </div>
      {canWrite && <AddSources nb={nb} open={add} onOpenChange={setAdd} />}
      <Modal
        title={t(
          action?.kind === "rename"
            ? "common.rename"
            : action?.kind === "purge"
              ? "sources.purge"
              : "common.delete",
        )}
        description={
          action?.kind === "rename"
            ? undefined
            : t(
                action?.kind === "purge"
                  ? "sources.purgeHelp"
                  : "sources.deleteHelp",
              )
        }
        open={!!action}
        onOpenChange={(v) => {
          if (!v) setAction(null);
        }}
      >
        <form
          className="form"
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            try {
              if (action!.kind === "rename")
                await sourceAPI.patch(nb, action!.source.id, { title });
              else
                await sourceAPI.delete(
                  nb,
                  action!.source.id,
                  action!.kind === "purge",
                );
              setAction(null);
              refresh();
            } catch (err) {
              toast.error(errorText(err, t));
            } finally {
              setBusy(false);
            }
          }}
        >
          {action?.kind === "rename" && (
            <label>
              {t("common.title")}
              <input
                required
                value={title}
                onChange={(e) => setTitle(e.target.value)}
              />
            </label>
          )}
          <div className="dialog-actions">
            <button
              type="button"
              disabled={busy}
              onClick={() => setAction(null)}
            >
              {t("common.cancel")}
            </button>
            <button
              disabled={busy}
              className={action?.kind === "rename" ? "primary" : "danger"}
            >
              {t(busy ? "common.working" : "common.confirm")}
            </button>
          </div>
        </form>
      </Modal>
    </>
  );
}
interface UploadItem {
  name: string;
  phase: "uploading" | "saving" | "added" | "duplicate" | "error";
  percent: number;
  error?: string;
}
export function AddSources({
  nb,
  open,
  onOpenChange,
}: {
  nb: string;
  open: boolean;
  onOpenChange: (v: boolean) => void;
}) {
  const { t } = useI18n();
  const refresh = useRefreshSources(nb);
  const [tab, setTab] = useState("files");
  const [urls, setUrls] = useState("");
  const [text, setText] = useState("");
  const [title, setTitle] = useState("");
  const [items, setItems] = useState<UploadItem[]>([]);
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const setItem = (index: number, patch: Partial<UploadItem>) =>
    setItems((old) =>
      old.map((x, i) => (i === index ? { ...x, ...patch } : x)),
    );
  const finish = (index: number, result: SourceResult) => {
    setItem(index, { phase: result.duplicate ? "duplicate" : "added" });
    refresh();
  };
  async function files(files: File[]) {
    setBusy(true);
    setItems(
      files.map((file) => ({
        name: file.name,
        phase: "uploading",
        percent: 0,
      })),
    );
    for (const [index, file] of files.entries()) {
      try {
        finish(
          index,
          await sourceAPI.upload(nb, file, (sent, total) =>
            setItem(index, {
              phase: sent >= total ? "saving" : "uploading",
              percent: total ? Math.round((sent / total) * 100) : 0,
            }),
          ),
        );
      } catch (e) {
        setItem(index, { phase: "error", error: errorText(e, t) });
      }
    }
    setBusy(false);
  }
  async function submit() {
    setBusy(true);
    const rows =
      tab === "urls"
        ? urls
            .split("\n")
            .map((s) => s.trim())
            .filter(Boolean)
        : [title];
    setItems(rows.map((name) => ({ name, phase: "saving", percent: 0 })));
    for (const [index, name] of rows.entries()) {
      try {
        finish(
          index,
          await sourceAPI.create(
            nb,
            tab === "urls"
              ? { kind: "url", url: name }
              : { kind: "text", title, text },
          ),
        );
      } catch (e) {
        setItem(index, { phase: "error", error: errorText(e, t) });
      }
    }
    setBusy(false);
  }
  return (
    <Modal
      title={t("sources.add")}
      open={open}
      onOpenChange={(v) => {
        if (!busy) onOpenChange(v);
      }}
    >
      <div className="tabs" role="tablist">
        {["files", "urls", "text"].map((key) => (
          <button
            key={key}
            role="tab"
            aria-selected={tab === key}
            onClick={() => setTab(key)}
          >
            {t(`sources.${key}`)}
          </button>
        ))}
      </div>
      {tab === "files" ? (
        <div
          className="dropzone"
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => {
            e.preventDefault();
            if (!busy) void files(Array.from(e.dataTransfer.files));
          }}
        >
          <FileIcon />
          <p>{t("sources.fileHelp")}</p>
          <input
            ref={input}
            className="sr-only"
            tabIndex={-1}
            type="file"
            multiple
            onChange={(e) => void files(Array.from(e.target.files ?? []))}
          />
          <button disabled={busy} onClick={() => input.current?.click()}>
            {t("sources.choose")}
          </button>
        </div>
      ) : (
        <form
          className="form"
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          {tab === "urls" ? (
            <label>
              {t("sources.urlHelp")}
              <textarea
                required
                value={urls}
                onChange={(e) => setUrls(e.target.value)}
                rows={5}
                placeholder="https://…"
              />
            </label>
          ) : (
            <>
              <label>
                {t("common.title")}
                <input
                  required
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                />
              </label>
              <label>
                {t("sources.content")}
                <textarea
                  required
                  value={text}
                  onChange={(e) => setText(e.target.value)}
                  rows={7}
                />
              </label>
            </>
          )}
          <div className="dialog-actions">
            <button className="primary" disabled={busy}>
              {t(busy ? "common.working" : "sources.add")}
            </button>
          </div>
        </form>
      )}
      <ul className="upload-list" aria-live="polite">
        {items.map((item, i) => (
          <li key={i}>
            <strong className="truncate">{item.name}</strong>
            <span
              className={`caption ${item.phase === "error" ? "text-danger" : "muted"}`}
            >
              {item.error ??
                t(`sources.${item.phase}`, { percent: item.percent })}
            </span>
          </li>
        ))}
      </ul>
    </Modal>
  );
}
