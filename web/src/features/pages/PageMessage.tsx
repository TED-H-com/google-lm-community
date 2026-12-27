import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import { useTheme } from "../../app/theme";
import { Markdown } from "../../components/Markdown";
import { Derived, Modal, errorText } from "../../components/ui";
import { toast } from "../../components/toasts";
import { usePermissions } from "../shell/api";
import { sourceAPI } from "../sources/api";
import type { Citation, Message, Source } from "../../api/types";
import type { PageMessageData } from "./types";
import { PageFrame } from "./PageFrame";
import { pagesAPI } from "./api";
import "./pages.css";
function resolveNotebook(notebook?: string): string {
  if (notebook) return notebook;
  const match = location.pathname.match(/^\/n\/([^/]+)/);
  return match ? decodeURIComponent(match[1]) : "";
}
export function PageMessage({
  message,
  onCitation,
  onFollowup,
  notebook,
}: {
  message: Message | PageMessageData;
  onCitation: (c: Citation) => void;
  onFollowup?: (text: string) => void;
  notebook?: string;
}) {
  const { t } = useI18n(),
    { theme } = useTheme();
  const { canWrite } = usePermissions();
  const nb = resolveNotebook(notebook);
  const client = useQueryClient();
  const [draft, setDraft] = useState(false),
    [paper, setPaper] = useState(false);
  const [mode, setMode] = useState<"light" | "dark">(
    document.documentElement.dataset.theme === "dark" ? "dark" : "light",
  );
  const [followup, setFollowup] = useState<string>(),
    [busy, setBusy] = useState(false);
  const raw = message as PageMessageData;
  const cachedPage = useQuery({
    queryKey: ["page", nb, raw.id],
    queryFn: () => pagesAPI.get(nb, raw.id),
    enabled: false,
  });
  const m = cachedPage.data ?? raw;
  useEffect(() => {
    const update = () =>
      setMode(
        document.documentElement.dataset.theme === "dark" ? "dark" : "light",
      );
    const observer = new MutationObserver(update);
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"],
    });
    update();
    return () => observer.disconnect();
  }, [theme]);
  async function feedback(key: string, kind: string, blockText?: string) {
    if (!canWrite) return;
    try {
      await pagesAPI.feedback(nb, m.id, key, kind);
      if (kind === "followup") {
        const block = m.page?.blocks?.find((b) => b.key === key);
        const text = t("pages.followupPrompt", {
          text: blockText ?? block?.text ?? "",
        });
        if (onFollowup) onFollowup(text);
        else setFollowup(text);
      } else toast.success(t("pages.feedbackSaved"));
    } catch (e) {
      toast.error(errorText(e, t));
    }
  }
  return (
    <div className="page-message">
      <div className="page-toolbar">
        <Derived />
        <button type="button" onClick={() => setDraft((v) => !v)}>
          {t(draft ? "pages.viewPage" : "pages.viewDraft")}
        </button>
        <button
          type="button"
          aria-pressed={paper}
          onClick={() => setPaper((v) => !v)}
        >
          {t("pages.paper")}
        </button>
        {m.status === "completed" && (
          <a
            className="button"
            href={pagesAPI.download(
              nb,
              m.id,
              mode,
              paper ? "paper" : "workspace",
            )}
            download
          >
            {t("pages.download")}
          </a>
        )}
      </div>
      {draft ? (
        <pre className="page-draft">{m.content}</pre>
      ) : (
        <PageFrame
          nb={nb}
          message={m}
          mode={mode}
          theme={paper ? "paper" : "workspace"}
          onCitation={onCitation}
          onFeedback={
            canWrite ? (key, kind, text) => void feedback(key, kind, text) : undefined
          }
        />
      )}
      {m.status !== "streaming" && m.page?.warnings?.length ? (
        <details className="caption muted">
          <summary>
            {t("pages.writingWarnings", { count: m.page.warnings.length })}
          </summary>
          <ul>
            {m.page.warnings.map((w, i) => {
              const ruleKey = `pages.rule.${w.rule ?? ""}`;
              const ruleLabel =
                w.rule && t(ruleKey) !== ruleKey ? t(ruleKey) : w.message;
              return (
                <li key={i}>
                  {t("pages.warningLine", { line: w.line })}: {ruleLabel}
                </li>
              );
            })}
          </ul>
        </details>
      ) : null}
      <Modal
        title={t("pages.followup")}
        open={followup !== undefined}
        onOpenChange={(open) => {
          if (!open && !busy) setFollowup(undefined);
        }}
      >
        <form
          className="form"
          onSubmit={async (e) => {
            e.preventDefault();
            setBusy(true);
            try {
              await pagesAPI.ask(nb, followup ?? "", m.thread_id);
              await client.invalidateQueries({
                queryKey: ["messages", nb, m.thread_id],
              });
              setFollowup(undefined);
            } catch (err) {
              toast.error(errorText(err, t));
            } finally {
              setBusy(false);
            }
          }}
        >
          <textarea
            aria-label={t("pages.question")}
            value={followup ?? ""}
            onChange={(e) => setFollowup(e.target.value)}
            rows={5}
          />
          <button className="primary" disabled={busy || !followup?.trim()}>
            {t(busy ? "common.working" : "pages.ask")}
          </button>
        </form>
      </Modal>
    </div>
  );
}
// Plain fallback shares the application's established citation renderer.
export function PlainPageMessage({
  message,
  onCitation,
  notebook,
  sources,
}: {
  message: Message | PageMessageData;
  onCitation: (c: Citation) => void;
  notebook?: string;
  sources?: Source[];
}) {
  const nb = resolveNotebook(notebook);
  const notebookSources = useQuery({
    queryKey: ["sources", nb],
    queryFn: ({ signal }) => sourceAPI.list(nb, signal),
    enabled: Boolean(nb && !sources),
  });
  return (
    <Markdown
      text={message.content}
      streaming={message.status === "streaming"}
      citations={message.citations ?? []}
      markers={
        message.status !== "streaming" ? (message.markers ?? []) : undefined
      }
      sources={sources ?? notebookSources.data}
      onCitation={onCitation}
    />
  );
}
