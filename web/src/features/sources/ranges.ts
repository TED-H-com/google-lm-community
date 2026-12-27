import type { Citation, ContentRange } from "../../api/types";

export const RANGE_SIZE = 8000;

export interface TextWindow {
  start: number;
  end: number;
}

export interface SectionSpan {
  char_start: number;
  char_end: number;
  heading: string;
  path: string;
}

export interface PageUnit {
  page: number;
  char_start: number;
  char_end: number;
}

const MARKDOWN_EXTRACTOR_FAMILIES = new Set([
  "markdown",
  "html",
  "docx",
  "pptx",
  "xlsx",
  "epub",
  "csv",
  "tab-separated-values",
  "demo",
]);

const NON_MARKDOWN_EXTRACTOR_FAMILIES = new Set([
  "plain",
  "text",
  "pdfium",
  "pypdf",
  "vision-ocr",
  "json",
  "xml",
  "yaml",
  "toml",
  "sql",
  "javascript",
]);

function normalizeExtractorFamily(extractor: string): string {
  return extractor
    .trim()
    .toLowerCase()
    .replace(/\+ocr(?:-v\d+)?$/, "")
    .replace(/-v\d+$/, "");
}

const MARKDOWN_MEDIA_TYPES = new Set([
  "text/markdown",
  "text/html",
  "application/xhtml+xml",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/epub+zip",
  "text/csv",
  "text/tab-separated-values",
]);

const PLAIN_EXTENSIONS = new Set([
  ".txt",
  ".text",
  ".log",
  ".py",
  ".js",
  ".ts",
  ".tsx",
  ".jsx",
  ".css",
  ".sql",
  ".sh",
  ".rs",
  ".go",
  ".java",
  ".c",
  ".h",
  ".cpp",
  ".yaml",
  ".yml",
  ".toml",
  ".json",
  ".xml",
  ".pdf",
]);

export function isMarkdownSource(
  source?: {
    kind?: string;
    media_type?: string | null;
    metadata?: Record<string, unknown> | null;
  } | null,
  extractor?: string | { extractor?: string | null } | null,
  structure?: Record<string, unknown> | null,
): boolean {
  if (structure?.format === "markdown") return true;
  if (structure?.format === "plain") return false;
  if (source?.kind === "note") return true;
  const rawExtractor =
    typeof extractor === "string" ? extractor : (extractor?.extractor ?? "");
  const family = rawExtractor ? normalizeExtractorFamily(rawExtractor) : "";
  if (family && NON_MARKDOWN_EXTRACTOR_FAMILIES.has(family)) return false;
  const filename =
    typeof source?.metadata?.filename === "string"
      ? source.metadata.filename.toLowerCase()
      : "";
  const dot = filename.lastIndexOf(".");
  if (dot >= 0 && PLAIN_EXTENSIONS.has(filename.slice(dot))) return false;
  if (family && MARKDOWN_EXTRACTOR_FAMILIES.has(family)) return true;
  const media = (source?.media_type ?? "").split(";")[0].trim().toLowerCase();
  if (media) return MARKDOWN_MEDIA_TYPES.has(media);
  if (source?.kind === "url") return true;
  return !source && !rawExtractor;
}

export function scanCodeFenceStateBefore(
  textOrChars: string | string[],
  start: number,
): string | null {
  const fullChars = Array.isArray(textOrChars)
    ? textOrChars
    : Array.from(textOrChars);
  return (enrichContentStructure(fullChars, start, null, true).open_fence ??
    null) as string | null;
}

export function enrichContentStructure(
  fullChars: string[],
  start: number,
  baseStructure?: Record<string, unknown> | null,
  markdown = true,
  end?: number,
): Record<string, unknown> {
  const result: Record<string, unknown> = { ...(baseStructure ?? {}) };
  const total = fullChars.length;
  const stop = end === undefined ? total : Math.min(total, Math.max(start, end));
  const startsMidLine = start > 0 && start < total && fullChars[start - 1] !== "\n";
  const atLineEnd =
    stop >= total ||
    fullChars[stop - 1] === "\n" ||
    fullChars[stop] === "\n" ||
    (fullChars[stop] === "\r" && (stop + 1 >= total || fullChars[stop + 1] === "\n"));
  const endsMidLine = start < stop && !atLineEnd;
  if (!("starts_mid_line" in result)) {
    result.starts_mid_line = startsMidLine;
  }
  if (!("ends_mid_line" in result)) {
    result.ends_mid_line = endsMidLine;
  }
  if (!("format" in result)) {
    result.format = markdown ? "markdown" : "plain";
  }
  if (!markdown) {
    if (!("open_fence" in result)) result.open_fence = null;
    return result;
  }
  const sections: SectionSpan[] = [];
  let stack: Array<{ level: number; title: string }> = [];
  let fence: string | null = null;
  let openFenceAtStart: string | null = null;
  let cursor = 0;

  while (cursor < total) {
    let bodyEnd = cursor;
    while (bodyEnd < total && fullChars[bodyEnd] !== "\n") bodyEnd++;
    const lineEnd =
      bodyEnd < total && fullChars[bodyEnd] === "\n" ? bodyEnd + 1 : bodyEnd;
    const body = fullChars.slice(cursor, bodyEnd).join("");

    if (cursor === start) {
      openFenceAtStart = fence;
    }

    const currentFence: string | null = fence;
    const openMatch: RegExpExecArray | null =
      currentFence === null
        ? /^ {0,3}(`{3,}|~{3,})([^\r\n]*)\r?$/.exec(body)
        : null;
    const validOpen: string | null =
      openMatch && (openMatch[1][0] !== "`" || !openMatch[2].includes("`"))
        ? openMatch[1]
        : null;
    const closeMatch: RegExpExecArray | null =
      currentFence !== null ? /^ {0,3}(`{3,}|~{3,})[ \t]*\r?$/.exec(body) : null;
    const validClose: string | null =
      closeMatch &&
      currentFence !== null &&
      closeMatch[1][0] === currentFence[0] &&
      closeMatch[1].length >= currentFence.length
        ? closeMatch[1]
        : null;

    if (currentFence === null && !validOpen) {
      const headingMatch = /^ {0,3}(#{1,6})[ \t]+(.+?)\s*$/.exec(body);
      if (headingMatch) {
        if (sections.length > 0) {
          sections[sections.length - 1].char_end = cursor;
        }
        const level = headingMatch[1].length;
        const title = headingMatch[2].trim();
        stack = [
          ...stack.filter((h) => h.level < level),
          { level, title },
        ];
        sections.push({
          char_start: cursor,
          char_end: total,
          heading: title,
          path: Array.from(stack.map((h) => h.title).join(" > "))
            .slice(0, 1000)
            .join(""),
        });
      }
    }
    if (validOpen) {
      fence = validOpen;
    } else if (validClose) {
      fence = null;
    }
    if (cursor < start && start < lineEnd) {
      openFenceAtStart = fence;
    }
    cursor = lineEnd;
  }

  if (start >= total) {
    openFenceAtStart = fence;
  }
  if (!Array.isArray(result.sections)) {
    result.sections = sections;
  }
  if (!("open_fence" in result)) {
    result.open_fence = openFenceAtStart;
  }
  return result;
}

export function citationWindow(citation?: Citation): TextWindow {
  const start = Math.max(0, (citation?.char_start ?? 1000) - 1000);
  return {
    start,
    end: Math.min(
      start + 200000,
      Math.max(start + RANGE_SIZE, citation?.char_end ?? 0),
    ),
  };
}

export function buildWindows(
  totalChars: number,
  anchor: TextWindow,
): TextWindow[] {
  if (totalChars <= 0) return [{ start: 0, end: 0 }];
  const anchorStart = Math.max(0, Math.min(totalChars, anchor.start));
  const rawEnd =
    anchor.end <= anchorStart ? anchorStart + RANGE_SIZE : anchor.end;
  const anchorEnd = Math.max(anchorStart, Math.min(totalChars, rawEnd));
  const before: TextWindow[] = [];
  let cursor = anchorStart;
  while (cursor > 0) {
    const prevStart = Math.max(0, cursor - RANGE_SIZE);
    before.unshift({ start: prevStart, end: cursor });
    cursor = prevStart;
  }
  const current: TextWindow[] =
    anchorEnd > anchorStart ? [{ start: anchorStart, end: anchorEnd }] : [];
  const after: TextWindow[] = [];
  cursor = anchorEnd;
  while (cursor < totalChars) {
    const nextEnd = Math.min(totalChars, cursor + RANGE_SIZE);
    after.push({ start: cursor, end: nextEnd });
    cursor = nextEnd;
  }
  return [...before, ...current, ...after];
}

export function windowFooterContext({
  currentStart,
  currentEnd,
  totalChars,
  anchor,
  text,
  structure,
  citation,
  markdown,
  knownSections,
  t,
}: {
  currentStart: number;
  currentEnd: number;
  totalChars: number;
  anchor: TextWindow;
  text?: string;
  structure?: Record<string, unknown> | null;
  citation?: Citation;
  markdown: boolean;
  knownSections?: SectionSpan[];
  t: (key: string, vars?: Record<string, string | number>) => string;
}) {
  const windows = buildWindows(totalChars, anchor);
  let windowIndex = windows.findIndex((w) => w.start === currentStart);
  if (windowIndex < 0) {
    windowIndex = windows.findIndex(
      (w) => w.start <= currentStart && currentStart < w.end,
    );
  }
  if (windowIndex < 0) windowIndex = 0;

  const part = windowIndex + 1;
  const parts = windows.length;
  const partLabel = t("viewer.partRange", { part, parts });

  const inCite =
    citation !== undefined &&
    citation.char_start < currentEnd &&
    citation.char_end > currentStart;

  let pageLabel: string | null = null;
  const rawUnits = Array.isArray(structure?.units)
    ? (structure.units as PageUnit[])
    : null;
  if (rawUnits && rawUnits.length > 0) {
    const matching = rawUnits.filter(
      (u) =>
        typeof u?.page === "number" &&
        typeof u?.char_start === "number" &&
        typeof u?.char_end === "number" &&
        (currentStart < currentEnd
          ? u.char_start < currentEnd && u.char_end > currentStart
          : u.char_start <= currentStart && currentStart <= u.char_end),
    );
    if (matching.length > 0) {
      const first = matching[0].page;
      const last = matching[matching.length - 1].page;
      pageLabel = t("viewer.page", {
        page: first === last ? first : `${first}–${last}`,
      });
    }
  }
  if (!pageLabel && inCite && citation?.page_from != null) {
    const first = citation.page_from;
    const last = citation.page_to ?? first;
    pageLabel = t("viewer.page", {
      page: first === last ? first : `${first}–${last}`,
    });
  }

  let sectionLabel: string | null = null;
  if (markdown) {
    const leadingWs = Array.from((text ?? "").match(/^\s*/)?.[0] ?? "").length;
    const probe = Math.min(currentEnd, currentStart + leadingWs);
    const structSections = Array.isArray(structure?.sections)
      ? (structure.sections as SectionSpan[])
      : knownSections && knownSections.length > 0
        ? knownSections
        : currentStart === 0 && text
          ? (enrichContentStructure(Array.from(text), 0, null, true)
              .sections as SectionSpan[])
          : [];
    const active = structSections.find(
      (s) =>
        typeof s?.char_start === "number" &&
        typeof s?.char_end === "number" &&
        s.char_start <= probe &&
        (probe < s.char_end || (probe === currentEnd && probe <= s.char_end)),
    );
    if (active) {
      sectionLabel = active.path?.trim() || active.heading?.trim() || null;
    }
  }
  if (!sectionLabel && inCite) {
    sectionLabel = citation?.heading_path?.trim() || null;
  }

  const label = [pageLabel, sectionLabel, partLabel]
    .filter(Boolean)
    .join(" · ");
  return {
    label,
    windows,
    windowIndex,
    part,
    parts,
    pageLabel,
    sectionLabel,
    partLabel,
  };
}

export function highlightRange(content: ContentRange, citation?: Citation) {
  const chars = Array.from(content.text);
  if (
    !citation ||
    citation.version !== content.version ||
    citation.char_end <= content.start ||
    citation.char_start >= content.end
  )
    return { before: content.text, highlight: "", after: "" };
  const start = Math.max(0, citation.char_start - content.start);
  const end = Math.min(chars.length, citation.char_end - content.start);
  return {
    before: chars.slice(0, start).join(""),
    highlight: chars.slice(start, end).join(""),
    after: chars.slice(end).join(""),
  };
}
