import { useEffect, useState, type CSSProperties } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { SidebarIcon, BookPanelIcon } from "@blocksuite/icons/rc";
import { useI18n } from "../../app/i18n";
import { rightPanels, type PageProps } from "../../app/features";
import { notebookAPI } from "../notebooks/api";
import { Sources } from "../sources/Sources";
import { lazyView } from "../../components/lazyView";
const Viewer = lazyView(() => import("../sources/Viewer").then(m => ({ default: m.Viewer })));
import { Chat } from "../chat/Chat";
import { ErrorBoundary, ErrorState, IconButton, errorText } from "../../components/ui";
import { select, selectedSource } from "../../app/selection";
import type { Citation } from "../../api/types";
const MIN_LEFT = 248;
const MAX_LEFT = 480;
const MIN_RIGHT = 320;
const MAX_RIGHT = 640;
const MIN_CHAT = 320;
function desktopBudget() {
  return typeof window !== "undefined" && window.innerWidth >= 1280
    ? window.innerWidth - MIN_CHAT
    : MAX_LEFT + MAX_RIGHT;
}
function clampWidths(
  leftWidth: number,
  rightWidth: number,
  bothOpen: boolean,
  budget: number,
): [number, number] {
  const l = Math.min(MAX_LEFT, Math.max(MIN_LEFT, leftWidth));
  const r = Math.min(MAX_RIGHT, Math.max(MIN_RIGHT, rightWidth));
  if (!bothOpen || l + r <= budget) return [l, r];
  const excess = l + r - budget;
  const slackLeft = l - MIN_LEFT;
  const slackRight = r - MIN_RIGHT;
  const totalSlack = slackLeft + slackRight;
  const shrinkLeft =
    totalSlack > 0
      ? Math.min(slackLeft, Math.round((excess * slackLeft) / totalSlack))
      : 0;
  const nextLeft = l - shrinkLeft;
  const nextRight = Math.max(MIN_RIGHT, budget - nextLeft);
  return [Math.max(MIN_LEFT, budget - nextRight), nextRight];
}
function Resize({
  side,
  value,
  max: maxProp,
  onChange,
}: {
  side: "left" | "right";
  value: number;
  max?: number;
  onChange: (v: number) => void;
}) {
  const { t } = useI18n();
  const min = side === "left" ? MIN_LEFT : MIN_RIGHT;
  const max = maxProp ?? (side === "left" ? MAX_LEFT : MAX_RIGHT);
  const clamp = (v: number) => Math.min(max, Math.max(min, v));
  return (
    <div
      className={`resize-handle resize-${side}`}
      role="separator"
      tabIndex={0}
      aria-label={`${t("workspace.resize")} ${t(side === "left" ? "workspace.sources" : "workspace.notes")}`}
      aria-orientation="vertical"
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuenow={value}
      onKeyDown={(e) => {
        if (["ArrowLeft", "ArrowRight"].includes(e.key)) {
          e.preventDefault();
          onChange(
            clamp(
              value +
                (e.key === "ArrowRight" ? 16 : -16) *
                  (side === "left" ? 1 : -1),
            ),
          );
        }
      }}
      onPointerDown={(e) => {
        e.currentTarget.setPointerCapture(e.pointerId);
        e.currentTarget.dataset.start = String(e.clientX);
        e.currentTarget.dataset.size = String(value);
      }}
      onPointerMove={(e) => {
        if (e.currentTarget.hasPointerCapture(e.pointerId))
          onChange(
            clamp(
              Number(e.currentTarget.dataset.size) +
                (e.clientX - Number(e.currentTarget.dataset.start)) *
                  (side === "left" ? 1 : -1),
            ),
          );
      }}
    />
  );
}
export function Workspace({ nb }: PageProps) {
  const { t } = useI18n();
  const client = useQueryClient();
  const notebook = useQuery({
    queryKey: ["notebook", nb],
    queryFn: () => notebookAPI.get(nb),
  });
  const [left, setLeft] = useState(
    () => window.matchMedia("(min-width: 1280px)").matches,
  );
  const [right, setRight] = useState(true);
  const [leftWidth, setLeftWidth] = useState(280);
  const [rightWidth, setRightWidth] = useState(360);
  const [budget, setBudget] = useState(desktopBudget);
  const [mobile, setMobile] = useState(() =>
    selectedSource() ? "notes" : "chat",
  );
  const [tab, setTab] = useState("notes");
  const [viewer, setViewer] = useState<
    { id: string; citation?: Citation } | undefined
  >(selectedSource);
  useEffect(() => {
    const onResize = () => setBudget(desktopBudget());
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);
  useEffect(() => {
    const syncFromHash = () => {
      const next = selectedSource();
      setViewer(next);
      if (next) {
        setRight(true);
        setMobile("notes");
      }
    };
    window.addEventListener("hashchange", syncFromHash);
    window.addEventListener("popstate", syncFromHash);
    return () => {
      window.removeEventListener("hashchange", syncFromHash);
      window.removeEventListener("popstate", syncFromHash);
    };
  }, []);
  useEffect(() => {
    const handle = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "/") {
        e.preventDefault();
        setLeft((v) => !v);
        setMobile("sources");
      } else if (
        e.key === "Escape" &&
        window.matchMedia("(min-width: 768px) and (max-width: 1279px)").matches
      ) {
        setLeft(false);
      }
    };
    const outside = (e: PointerEvent) => {
      if (
        window.matchMedia("(min-width: 768px) and (max-width: 1279px)")
          .matches &&
        e.target instanceof Element &&
        !e.target.closest(".sources-pane, [data-sources-toggle]")
      ) {
        setLeft(false);
      }
    };
    window.addEventListener("keydown", handle);
    window.addEventListener("pointerdown", outside);
    return () => {
      window.removeEventListener("keydown", handle);
      window.removeEventListener("pointerdown", outside);
    };
  }, []);
  const openSource = (id: string, citation?: Citation) => {
    client.setQueryData(["editor-selected", nb, "compact"], null);
    setViewer({ id, citation });
    select({
      source: id,
      version: citation?.version,
      start: citation?.char_start,
      end: citation?.char_end,
      page: citation?.page_from ?? undefined,
    });
    setRight(true);
    setMobile("notes");
  };
  const closeViewer = () => {
    setViewer(undefined);
    setMobile("chat");
    select({
      source: undefined,
      version: undefined,
      start: undefined,
      end: undefined,
      page: undefined,
    });
  };
  const viewerKey = viewer
    ? `${viewer.id}:${viewer.citation?.version}:${viewer.citation?.char_start}`
    : "";
  const Panel = rightPanels.find((p) => p.id === tab)?.component;
  const [shownLeft, shownRight] = clampWidths(
    leftWidth,
    rightWidth,
    left && right,
    budget,
  );
  const maxLeft = right
    ? Math.min(MAX_LEFT, Math.max(MIN_LEFT, budget - shownRight))
    : MAX_LEFT;
  const maxRight = left
    ? Math.min(MAX_RIGHT, Math.max(MIN_RIGHT, budget - shownLeft))
    : MAX_RIGHT;
  return (
    <div
      className="workspace"
      style={
        {
          "--source-width": `${shownLeft}px`,
          "--right-width": `${shownRight}px`,
        } as CSSProperties
      }
    >
      <div className="workspace-heading">
        <IconButton
          data-sources-toggle
          aria-expanded={left}
          label={t("workspace.toggleSources")}
          onClick={() => {
            setLeft((v) => !v);
            setMobile("sources");
          }}
        >
          <SidebarIcon />
        </IconButton>
        <h1 className="truncate">{notebook.data?.title ?? nb}</h1>
        <IconButton
          label={t("workspace.toggleNotes")}
          onClick={() => {
            setRight((v) => !v);
            setMobile("notes");
          }}
        >
          <BookPanelIcon />
        </IconButton>
      </div>
      {notebook.error && (
        <ErrorState
          error={errorText(notebook.error, t)}
          retry={() => void notebook.refetch()}
        />
      )}
      <div
        className="workspace-panes"
        data-mobile={mobile}
        data-left={left}
        data-right={right}
      >
        <aside
          className="pane sources-pane"
          aria-label={t("workspace.sources")}
        >
          <ErrorBoundary
            level="panel"
            resetKey={nb}
            queryKeys={[["sources", nb]]}
          >
            <Sources nb={nb} openSource={openSource} />
          </ErrorBoundary>
          <Resize
            side="left"
            value={shownLeft}
            max={maxLeft}
            onChange={(v) => {
              setLeftWidth(v);
              setRightWidth(shownRight);
            }}
          />
        </aside>
        <section className="pane chat-pane" aria-label={t("workspace.chat")}>
          <ErrorBoundary
            level="panel"
            resetKey={nb}
            queryKeys={[
              ["threads", nb],
              ["messages", nb],
              ["notebookModels", nb],
            ]}
          >
            <Chat key={nb} nb={nb} openSource={openSource} />
          </ErrorBoundary>
        </section>
        <aside
          className="pane right-pane"
          aria-label={viewer ? t("workspace.viewer") : t("workspace.notes")}
        >
          <Resize
            side="right"
            value={shownRight}
            max={maxRight}
            onChange={(v) => {
              setLeftWidth(shownLeft);
              setRightWidth(v);
            }}
          />
          {viewer ? (
            <ErrorBoundary
              key="viewer-boundary"
              level="panel"
              resetKey={viewerKey}
              queryKeys={[
                ["source", nb, viewer.id],
                ["versions", nb, viewer.id],
                ["content", nb, viewer.id],
              ]}
              onClose={closeViewer}
            >
              <Viewer
                key={viewerKey}
                nb={nb}
                {...viewer}
                onClose={closeViewer}
              />
            </ErrorBoundary>
          ) : (
            <>
              {rightPanels.length > 1 && (
                <div className="tabs">
                  {rightPanels.map((p) => (
                    <button
                      key={p.id}
                      aria-pressed={tab === p.id}
                      onClick={() => setTab(p.id)}
                    >
                      {t(p.label)}
                    </button>
                  ))}
                </div>
              )}
              <ErrorBoundary
                key="notes-boundary"
                level="panel"
                resetKey={`${nb}:${tab}`}
                queryKeys={[
                  ["notes", nb],
                  ["note", nb],
                ]}
              >
                {Panel && <Panel nb={nb} openSource={openSource} />}
              </ErrorBoundary>
            </>
          )}
        </aside>
      </div>
      <nav className="mobile-tabs" aria-label={t("workspace.chat")}>
        {["sources", "chat", "notes"].map((key) => (
          <button
            key={key}
            aria-current={mobile === key ? "page" : undefined}
            onClick={() => setMobile(key)}
          >
            {t(`workspace.${key}`)}
          </button>
        ))}
      </nav>
    </div>
  );
}
