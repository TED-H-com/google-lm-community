import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { CloseIcon } from "@blocksuite/icons/rc";
import { useI18n } from "../../app/i18n";
import { sourceViewers } from "../../app/features";
import { sourceAPI } from "./api";
import {
  citationWindow,
  isMarkdownSource,
  RANGE_SIZE,
  windowFooterContext,
} from "./ranges";
import {
  Derived,
  Empty,
  ErrorState,
  Loading,
  IconButton,
  Status,
  safeURL,
  sourceTitle,
  errorText,
} from "../../components/ui";
import { SourceText } from "./SourceText";
import type { Citation } from "../../api/types";
export function Viewer({
  nb,
  id,
  citation,
  onClose,
}: {
  nb: string;
  id: string;
  citation?: Citation;
  onClose?: () => void;
}) {
  const { t } = useI18n();
  const [version, setVersion] = useState(citation?.version);
  const [anchor, setAnchor] = useState(() => citationWindow(citation));
  const [range, setRange] = useState(() => citationWindow(citation));
  const scroll = useRef<HTMLDivElement>(null);
  const citationLocation = [
    citation?.page_from ? t("viewer.page", { page: citation.page_from }) : "",
    citation?.heading_path?.trim(),
  ].filter(Boolean).join(" · ");
  const citeVersion = citation?.version;
  const citeStart = citation?.char_start;
  const citeEnd = citation?.char_end;
  useEffect(() => {
    const next = citationWindow(citation);
    setVersion(citeVersion);
    setAnchor(next);
    setRange(next);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Only a new source, version or range should reset navigation.
  }, [id, citeVersion, citeStart, citeEnd]);
  const source = useQuery({
    queryKey: ["source", nb, id],
    queryFn: () => sourceAPI.get(nb, id),
    refetchInterval: (q) =>
      q.state.data?.status === "pending" ||
      q.state.data?.status === "processing"
        ? 2000
        : false,
  });
  const pendingOrProcessing =
    source.data?.status === "pending" || source.data?.status === "processing";
  const versions = useQuery({
    queryKey: ["versions", nb, id],
    queryFn: () => sourceAPI.versions(nb, id),
    refetchInterval: pendingOrProcessing ? 2000 : false,
  });
  const { refetch: refetchVersions } = versions;
  const selectedVersion =
    version ??
    source.data?.current_version ??
    versions.data?.items[0]?.version;
  const versionInfo = versions.data?.items.find(
    (v) => v.version === selectedVersion,
  );
  const versionKey =
    selectedVersion === undefined
      ? undefined
      : `${nb}:${id}:${selectedVersion}`;
  const refetchedMissingVersion = useRef<string | null>(null);
  const [checkedMissingVersion, setCheckedMissingVersion] = useState<
    string | null
  >(null);
  const missingReadyVersion =
    source.data?.status === "ready" &&
    selectedVersion !== undefined &&
    !!versions.data &&
    !versionInfo;
  useEffect(() => {
    if (
      !missingReadyVersion ||
      !versionKey ||
      versions.isFetching ||
      versions.error ||
      refetchedMissingVersion.current === versionKey
    ) {
      return;
    }
    refetchedMissingVersion.current = versionKey;
    void refetchVersions().finally(() => {
      setCheckedMissingVersion(versionKey);
    });
  }, [
    missingReadyVersion,
    versionKey,
    versions.isFetching,
    versions.error,
    refetchVersions,
  ]);
  const total = versionInfo?.char_count;
  const end = total === undefined ? undefined : Math.min(total, range.end);
  const readable = citation?.available !== false;
  const content = useQuery({
    queryKey: ["content", nb, id, selectedVersion, range.start, end],
    queryFn: ({ signal }) =>
      sourceAPI.content(nb, id, selectedVersion, range.start, end, signal),
    enabled: readable && total !== undefined,
  });
  const markdown = isMarkdownSource(
    source.data,
    versionInfo?.extractor,
    content.data?.structure,
  );
  const extraction =
    content.data?.structure?.extraction ??
    (selectedVersion === source.data?.current_version
      ? source.data?.metadata?.extraction
      : undefined);
  const conversion =
    extraction && typeof extraction === "object"
      ? (extraction as { method?: string; model?: string; pages?: number[] })
      : undefined;
  const recognized =
    conversion?.method === "ocr" ||
    conversion?.method === "text_extraction+ocr";
  useEffect(() => {
    if (content.data) {
      const mark = scroll.current?.querySelector("mark");
      if (mark) mark.scrollIntoView({ block: "center" });
      else scroll.current?.scrollTo({ top: 0 });
    }
  }, [content.data]);
  return (
    <>
      <div className="panel-header">
        <h2 className="truncate">
          {source.data ? sourceTitle(source.data, t) : t("workspace.viewer")}
        </h2>
        {onClose && <IconButton label={t("common.close")} onClick={onClose}>
          <CloseIcon />
        </IconButton>}
      </div>
      {source.data && (
        <div className="viewer-meta">
          <div className="row wrap">
            {source.data.provenance === "derived" && <Derived />}
            {source.data.status !== "ready" && (
              <Status state={source.data.status} />
            )}
            <label className="inline-label">
              {t("viewer.version")}
              <select
                aria-label={t("viewer.version")}
                value={version ?? source.data.current_version ?? 1}
                onChange={(e) => {
                  setVersion(Number(e.target.value));
                  const next = { start: 0, end: RANGE_SIZE };
                  setAnchor(next);
                  setRange(next);
                }}
              >
                {versions.data?.items.map((v) => (
                  <option key={v.version} value={v.version}>
                    {t("viewer.versionNumber", { number: v.version })}
                  </option>
                ))}
              </select>
            </label>
            {!versionInfo?.raw_released_at && (
              <a
                className="button"
                target="_blank"
                rel="noopener noreferrer"
                href={sourceAPI.raw(
                  nb,
                  id,
                  citation?.page_from,
                  selectedVersion,
                )}
              >
                {t("viewer.original")}
              </a>
            )}
          </div>
          {versionInfo?.raw_released_at && (
            <p className="caption">{t("viewer.originalReleased")}</p>
          )}
          {recognized && (
            <p className="caption">
              {t("viewer.recognized", {
                model: conversion?.model ?? "—",
                pages: conversion?.pages?.join(", ") ?? "—",
              })}
            </p>
          )}
          {safeURL(source.data.origin_uri) && (
            <a
              className="caption truncate"
              href={safeURL(source.data.origin_uri)}
              target="_blank"
              rel="noopener noreferrer"
            >
              {source.data.origin_uri}
            </a>
          )}
          {citationLocation && (
            <p className="caption muted">{citationLocation}</p>
          )}
        </div>
      )}
      <div className="panel-scroll viewer-body" ref={scroll}>
        {citation?.available === false ? (
          <ErrorState error={t("viewer.unavailable")} />
        ) : source.error || versions.error ? (
          <ErrorState
            error={errorText(source.error ?? versions.error, t)}
            retry={() => {
              if (source.error) void source.refetch();
              if (versions.error) void refetchVersions();
            }}
          />
        ) : !source.data ||
          versions.isPending ||
          (missingReadyVersion &&
            (versions.isFetching || checkedMissingVersion !== versionKey)) ? (
          <Loading />
        ) : total === undefined ? (
          source.data.status === "ready" ? (
            <ErrorState error={t("viewer.unavailable")} />
          ) : (
            <Empty
              title={t(`state.${source.data.status}`)}
              detail={
                source.data.status === "failed"
                  ? t("sources.failedDetail")
                  : undefined
              }
            >
              {source.data.status_detail?.trim() &&
                source.data.status_detail.trim() !==
                  t("sources.failedDetail") && (
                  <p className="caption muted">
                    {source.data.status_detail.trim()}
                  </p>
                )}
            </Empty>
          )
        ) : content.isPending ? (
          <Loading />
        ) : content.error ? (
          <ErrorState
            error={errorText(content.error, t)}
            retry={() => void content.refetch()}
          />
        ) : (
          content.data && (
            <SourceText
              content={content.data}
              citation={citation}
              quoteLabel={t("viewer.quote")}
              markdown={markdown}
            />
          )
        )}
        {source.data &&
          sourceViewers
            .filter((v) => v.matches(source.data!))
            .map((extension) => (
              <extension.component
                key={extension.id}
                nb={nb}
                source={source.data!}
              />
            ))}
      </div>
      {/* The footer stays while the next range loads, so it does not blink away on
          every page turn; its buttons wait for the text they would move from. */}
      {readable && total !== undefined && end !== undefined && (() => {
        const currentStart = content.data?.start ?? range.start;
        const currentEnd = content.data?.end ?? end;
        const totalChars = content.data?.total_chars ?? total;
        const ctx = windowFooterContext({
          currentStart,
          currentEnd,
          totalChars,
          anchor,
          text: content.data?.text,
          structure: content.data?.structure,
          citation,
          markdown,
          t,
        });
        const prevWindow = ctx.windows[ctx.windowIndex - 1];
        const nextWindow = ctx.windows[ctx.windowIndex + 1];
        return (
          <footer className="range-footer">
            <span className="caption muted truncate">{ctx.label}</span>
            <div className="row">
              <button
                disabled={content.isPending || !prevWindow}
                onClick={() => {
                  if (prevWindow) setRange(prevWindow);
                }}
              >
                {t("viewer.previous")}
              </button>
              <button
                disabled={content.isPending || !nextWindow}
                onClick={() => {
                  if (nextWindow) setRange(nextWindow);
                }}
              >
                {t("viewer.next")}
              </button>
            </div>
          </footer>
        );
      })()}
    </>
  );
}
