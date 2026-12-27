import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useI18n } from "../../app/i18n";
import { Loading, ErrorState, Modal, errorText } from "../../components/ui";
import type { Citation } from "../../api/types";
import { sourceAPI } from "../sources/api";
import {
  stablePrefix,
  type RenderResult,
} from "../../../packages/page-renderer/index.js";
import { pagesAPI } from "./api";
import type { PageMessageData } from "./types";
export function PageFrame({
  nb,
  message: rawMessage,
  mode,
  theme,
  onCitation,
  onFeedback,
}: {
  nb?: string;
  message: PageMessageData;
  mode: "light" | "dark";
  theme: "workspace" | "paper";
  onCitation: (c: Citation) => void;
  onFeedback?: (key: string, kind: string, text?: string) => void;
}) {
  const { t, language } = useI18n();
  const [frames, setFrames] = useState(["", ""]);
  const [active, setActive] = useState(0);
  const [height, setHeight] = useState(240);
  const [error, setError] = useState<string>();
  const [destination, setDestination] = useState<string>();
  const refs = useRef<(HTMLIFrameElement | null)[]>([null, null]);
  const current = useRef(0);
  const frameVersions = useRef(["", ""]);
  const frameBlocks = useRef<{ key: string; text?: string }[][]>([[], []]);
  const pending = useRef<number | undefined>(undefined);
  const revision = useRef(0);
  const [visible, setVisible] = useState(false);
  const needsPageData = Boolean(
    nb &&
      rawMessage.id &&
      rawMessage.status === "completed" &&
      !rawMessage.page?.aliases,
  );
  const pageData = useQuery({
    queryKey: ["page", nb ?? "", rawMessage.id],
    queryFn: () => pagesAPI.get(nb ?? "", rawMessage.id),
    enabled: visible && needsPageData,
  });
  const notebookSources = useQuery({
    queryKey: ["sources", nb ?? ""],
    queryFn: ({ signal }) => sourceAPI.list(nb ?? "", signal),
    enabled: Boolean(nb && visible),
  });
  const message = pageData.data ?? rawMessage;
  const host = useRef<HTMLDivElement>(null);
  const workerRef = useRef<Worker | null>(null);
  const workerBusyRef = useRef(false);
  const framePendingRef = useRef(false);
  const lastStartRef = useRef(0);
  const renderedSigRef = useRef("");
  const timerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const deadlineRef = useRef<ReturnType<typeof setTimeout> | undefined>(
    undefined,
  );
  const frameTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(
    undefined,
  );
  const pumpRef = useRef<() => void>(() => {});
  const latest = useRef({
    nb,
    onCitation,
    onFeedback,
    message,
    sources: notebookSources.data,
    mode,
    theme,
    language,
    t,
    visible,
  });
  useEffect(() => {
    latest.current = {
      nb,
      onCitation,
      onFeedback,
      message,
      sources: notebookSources.data,
      mode,
      theme,
      language,
      t,
      visible,
    };
  }, [
    nb,
    onCitation,
    onFeedback,
    message,
    notebookSources.data,
    mode,
    theme,
    language,
    t,
    visible,
  ]);
  useEffect(() => {
    const observer = new IntersectionObserver(
      ([entry]) => {
        setVisible(entry.isIntersecting);
      },
      { rootMargin: "200px" },
    );
    if (host.current) observer.observe(host.current);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    const ensureWorker = () => {
      if (!workerRef.current) {
        workerRef.current = new Worker(
          new URL("./render.worker.ts", import.meta.url),
          { type: "module" },
        );
      }
      return workerRef.current;
    };
    const killWorker = () => {
      workerRef.current?.terminate();
      workerRef.current = null;
      workerBusyRef.current = false;
    };
    pumpRef.current = () => {
      const {
        nb: curNb,
        onFeedback: curFeedback,
        message: m,
        sources: curSources,
        mode: curMode,
        theme: curTheme,
        language: curLang,
        t: curT,
        visible: isVisible,
      } = latest.current;
      if (!isVisible || !m.content) {
        if (!m.content) renderedSigRef.current = "";
        return;
      }
      const streaming = m.status === "streaming";
      if (!streaming && curNb && m.id && !m.page?.aliases) return;
      const draftToRender = streaming ? stablePrefix(m.content) : m.content;
      if (streaming && !draftToRender.trim()) return;
      const lang = curLang === "en" ? "en" : "zh-TW";
      const rawAliases = m.page?.aliases ?? {};
      const aliases = Object.fromEntries(
        Object.entries(rawAliases).map(([k, c]) => {
          const s = curSources?.find((item) => item.id === c.source_id);
          return [
            k,
            s
              ? {
                  ...c,
                  source_title: c.source_title ?? s.title,
                  origin_uri: c.origin_uri ?? s.origin_uri,
                  metadata: c.metadata ?? s.metadata,
                }
              : c,
          ];
        }),
      );
      const sig = `${streaming ? "s" : "c"}|${curMode}|${curTheme}|${lang}|${curFeedback ? "f" : "r"}|${Object.keys(aliases).join(",")}|${curSources?.length ?? 0}|${draftToRender}`;
      if (sig === renderedSigRef.current) return;
      if (workerBusyRef.current) return;
      if (framePendingRef.current) {
        if (streaming) return;
        clearTimeout(frameTimerRef.current);
        frameTimerRef.current = undefined;
        framePendingRef.current = false;
      }
      const elapsed = performance.now() - lastStartRef.current;
      const wait =
        !streaming || renderedSigRef.current === ""
          ? 0
          : Math.max(0, 60 - elapsed);
      if (wait > 0) {
        if (!timerRef.current) {
          timerRef.current = setTimeout(() => {
            timerRef.current = undefined;
            pumpRef.current();
          }, wait);
        }
        return;
      }
      if (timerRef.current) {
        clearTimeout(timerRef.current);
        timerRef.current = undefined;
      }
      renderedSigRef.current = sig;
      lastStartRef.current = performance.now();
      workerBusyRef.current = true;
      const version = ++revision.current;
      const worker = ensureWorker();
      clearTimeout(deadlineRef.current);
      deadlineRef.current = setTimeout(() => {
        killWorker();
        if (latest.current.message.status !== "streaming") {
          setFrames(["", ""]);
          setError(curT("pages.renderTimeout"));
        }
        pumpRef.current();
      }, 2500);
      worker.onmessage = (event: MessageEvent<RenderResult>) => {
        clearTimeout(deadlineRef.current);
        workerBusyRef.current = false;
        if (version !== revision.current) {
          pumpRef.current();
          return;
        }
        if (!event.data.ok) {
          if (!streaming) {
            setFrames(["", ""]);
            setError(
              event.data.errors
                .map((e) => `${e.line}: ${e.message}`)
                .join("\n"),
            );
          }
          pumpRef.current();
          return;
        }
        setError(undefined);
        const next = 1 - current.current;
        frameVersions.current[next] = String(version);
        frameBlocks.current[next] = event.data.blocks ?? [];
        pending.current = next;
        framePendingRef.current = true;
        clearTimeout(frameTimerRef.current);
        frameTimerRef.current = setTimeout(() => {
          framePendingRef.current = false;
          pumpRef.current();
        }, 180);
        const html = event.data.html;
        setFrames((old) =>
          old.map((value, i) => (i === next ? html : value)),
        );
        if (latest.current.message.status !== "streaming" && streaming) {
          pumpRef.current();
        }
      };
      worker.onerror = () => {
        clearTimeout(deadlineRef.current);
        killWorker();
        setError(curT("pages.renderError"));
      };
      worker.postMessage({
        draft: m.content,
        citations: aliases,
        streaming,
        options: {
          lang,
          mode: curMode,
          theme: curTheme,
          parentOrigin: location.origin,
          renderId: String(version),
          feedback: Boolean(curFeedback),
        },
      });
    };
    if (visible) {
      ensureWorker();
      pumpRef.current();
    }
    return () => {
      clearTimeout(timerRef.current);
      timerRef.current = undefined;
      clearTimeout(deadlineRef.current);
      deadlineRef.current = undefined;
      clearTimeout(frameTimerRef.current);
      frameTimerRef.current = undefined;
      killWorker();
      framePendingRef.current = false;
    };
  }, [visible]);
  useEffect(() => {
    latest.current = {
      nb,
      onCitation,
      onFeedback,
      message,
      sources: notebookSources.data,
      mode,
      theme,
      language,
      t,
      visible,
    };
    pumpRef.current();
  }, [
    nb,
    message,
    message.content,
    message.page,
    message.status,
    notebookSources.data,
    mode,
    theme,
    language,
    t,
    visible,
    onCitation,
    onFeedback,
  ]);
  useEffect(() => {
    const receive = (event: MessageEvent) => {
      const index = refs.current.findIndex(
        (frame) => frame?.contentWindow === event.source,
      );
      if (
        index < 0 ||
        !event.data ||
        typeof event.data !== "object" ||
        event.data.pageBridge !== 1
      )
        return;
      const data = event.data;
      if (data.renderId !== frameVersions.current[index]) return;
      if (
        data.type === "height" &&
        typeof data.height === "number" &&
        Number.isFinite(data.height) &&
        data.height > 0
      ) {
        if (index !== current.current && index !== pending.current) return;
        pending.current = undefined;
        current.current = index;
        setActive(index);
        setHeight(Math.min(Math.ceil(data.height), 60000));
        clearTimeout(frameTimerRef.current);
        frameTimerRef.current = undefined;
        framePendingRef.current = false;
        pumpRef.current();
        return;
      }
      if (index !== current.current) return;
      const {
        message: m,
        onCitation: cite,
        onFeedback: feedback,
      } = latest.current;
      if (data.type === "cite" && typeof data.alias === "string") {
        const c = m.page?.aliases[data.alias];
        if (c)
          cite(
            (m.citations ?? []).find(
              (snapshot) => snapshot.marker === c.marker,
            ) ?? c,
          );
      }
      if (
        feedback &&
        data.type === "feedback" &&
        typeof data.key === "string" &&
        ["useful", "wrong", "followup"].includes(data.kind) &&
        m.status === "completed" &&
        (m.page?.blocks ?? frameBlocks.current[index]).some(
          (b) => b.key === data.key,
        )
      ) {
        const blockText = frameBlocks.current[index]?.find(
          (b) => b.key === data.key,
        )?.text;
        feedback(data.key, data.kind, blockText);
      }
      if (
        data.type === "link" &&
        typeof data.href === "string" &&
        data.href.length <= 4000
      ) {
        try {
          const url = new URL(data.href);
          if (["http:", "https:", "mailto:"].includes(url.protocol))
            setDestination(url.href);
        } catch {
          /* invalid destination */
        }
      }
    };
    window.addEventListener("message", receive);
    return () => window.removeEventListener("message", receive);
  }, []);
  const pageDataFailed = needsPageData && pageData.isError;
  return (
    <div ref={host} className="page-frame-host">
      {pageDataFailed && (
        <ErrorState
          error={errorText(pageData.error, t)}
          retry={() => void pageData.refetch()}
        />
      )}
      {!frames.some(Boolean) && !error && !pageDataFailed && <Loading />}
      {error && <ErrorState error={error} />}
      <div
        className="page-frames"
        style={{ height: !error && frames.some(Boolean) ? height : 0 }}
      >
        {frames.map(
          (html, i) =>
            visible &&
            !error &&
            html && (
              <iframe
                key={i}
                ref={(el) => {
                  refs.current[i] = el;
                }}
                title={t("pages.frame")}
                sandbox="allow-scripts"
                srcDoc={html}
                className={
                  i === active ? "page-frame active" : "page-frame staging"
                }
                tabIndex={i === active ? 0 : -1}
                aria-hidden={i !== active}
                style={{ height }}
              />
            ),
        )}
      </div>
      <Modal
        title={t("pages.openLink")}
        open={!!destination}
        onOpenChange={(open) => {
          if (!open) setDestination(undefined);
        }}
      >
        <p className="page-destination">{destination}</p>
        <a
          className="button"
          href={destination}
          target="_blank"
          rel="noopener noreferrer"
          onClick={() => setDestination(undefined)}
        >
          {t("pages.continue")}
        </a>
      </Modal>
    </div>
  );
}
