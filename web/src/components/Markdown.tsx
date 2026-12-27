import ReactMarkdown, { defaultUrlTransform } from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeKatex from "rehype-katex";
import * as HoverCard from "@radix-ui/react-hover-card";
import { useState } from "react";
import type { Citation } from "../api/types";
import { useI18n } from "../app/i18n";
import { Derived, sourceTitle } from "./ui";
interface Node {
  type: string;
  value?: string;
  children?: Node[];
  url?: string;
  data?: { hProperties: Record<string, string | number> };
  position?: { start?: { offset?: number }; end?: { offset?: number } };
}
/** Only plain prose text is transformed; links, code, HTML and math remain literal. */
export function citationForMarker(
  marker: number,
  citations?: Citation[],
): Citation | undefined {
  return citations?.find((c) => c.marker === marker);
}

function oddBackslash(source: string, index: number): boolean {
  let count = 0;
  for (let i = index - 1; i >= 0 && source[i] === "\\"; i -= 1) count += 1;
  return count % 2 === 1;
}

// Punctuation at both ends, the same flanking class as `[` and `]`.
const MARKER_OPEN = "\u27E6";
const MARKER_CLOSE = "\u27E7";

function referenceDefinitionSpans(source: string): Array<[number, number]> {
  const spans: Array<[number, number]> = [];
  for (const match of source.matchAll(
    /^ {0,3}\[\d{1,9}\]:[ \t]*\S[^\r\n]*/gm,
  )) {
    const start = match.index ?? 0;
    spans.push([start, start + match[0].length]);
  }
  return spans;
}

function disableLinkDefinitions(this: {
  data(): { micromarkExtensions?: unknown[] };
}) {
  const data = this.data();
  const extensions = (data.micromarkExtensions ??= []);
  extensions.push({ disable: { null: ["definition"] } });
}

export interface CitationSpan {
  marker: number;
  start: number;
  end: number;
}

function codePointOffset(text: string, index: number): number {
  let units = 0;
  let seen = 0;
  for (const ch of text) {
    if (seen >= index) return units;
    units += ch.length;
    seen += 1;
  }
  return units;
}

function decodeCharacterReferences(
  source: string,
  parse: (value: string) => unknown,
): string {
  return source.replace(
    /&(?:#(\d{1,7})|#x([\da-f]{1,6})|([\da-z]{1,31}));/gi,
    (match, dec, hex) => {
      if (dec || hex) {
        const code = Number.parseInt(dec ?? hex, dec ? 10 : 16);
        return code > 0 && code <= 0x10ffff
          ? String.fromCodePoint(code)
          : "\uFFFD";
      }
      const root = parse(match) as Node;
      const first = root.children?.[0]?.children?.[0];
      return first?.type === "text" && first.value ? first.value : match;
    },
  );
}

export function citationPlugin(
  citations?: Citation[],
  trailingMarkers: number[] = [],
  placed?: CitationSpan[],
) {
  return function (this: { parse(value: string): unknown }) {
    const parse = this.parse.bind(this);
    return (tree: Node, file?: { value?: unknown }) => {
      const source = typeof file?.value === "string" ? file.value : "";
      const definitions = referenceDefinitionSpans(source);
      const markers: {
        start: number;
        end: number;
        marker: number;
        raw: string;
      }[] = [];
      function collect(node: Node) {
        if (
          [
            "link",
            "definition",
            "code",
            "inlineCode",
            "html",
            "math",
            "inlineMath",
            "table",
          ].includes(node.type)
        )
          return;
        if (node.type === "text") {
          const start = node.position?.start?.offset;
          const end = node.position?.end?.offset;
          if (start === undefined || end === undefined) return;
          for (const match of source
            .slice(start, end)
            .matchAll(/\[(\d{1,9})\]/g)) {
            const raw = match[1];
            const offset = start + match.index;
            const markerEnd = offset + match[0].length;
            const marker = Number(raw);
            if (
              (raw.length > 1 && raw[0] === "0") ||
              oddBackslash(source, offset) ||
              definitions.some(([from, to]) => offset >= from && markerEnd <= to) ||
              !citationForMarker(marker, citations)
            )
              continue;
            markers.push({
              start: offset,
              end: markerEnd,
              marker,
              raw: match[0],
            });
          }
          return;
        }
        node.children?.forEach(collect);
      }
      if (placed) {
        for (const span of [...placed].sort((a, b) => a.start - b.start)) {
          if (!citationForMarker(span.marker, citations)) continue;
          const start = codePointOffset(source, span.start);
          const end = codePointOffset(source, span.end);
          markers.push({
            start,
            end,
            marker: span.marker,
            raw: source.slice(start, end),
          });
        }
      } else collect(tree);

      function citationNode(marker: number): Node {
        return {
          type: "link",
          url: `#citation-${marker}`,
          data: { hProperties: { "data-citation": marker } },
          children: [{ type: "text", value: String(marker) }],
        };
      }
      const validTrailing = trailingMarkers.filter((marker) =>
        citationForMarker(marker, citations),
      );
      if (!markers.length) {
        if (validTrailing.length && tree.children) {
          const nodes: Node[] = validTrailing.flatMap((marker) => [
            { type: "text", value: " " },
            citationNode(marker),
          ]);
          const last = tree.children.at(-1);
          if (last?.type === "paragraph") last.children?.push(...nodes);
          else tree.children.push({ type: "paragraph", children: nodes });
        }
        return;
      }

      const decoded = decodeCharacterReferences(source, parse);
      let prefix = MARKER_OPEN;
      while (source.includes(prefix) || decoded.includes(prefix))
        prefix += MARKER_OPEN;
      let cursor = 0;
      let protectedSource = "";
      markers.forEach((marker, index) => {
        protectedSource +=
          source.slice(cursor, marker.start) +
          `${prefix}${index}${MARKER_CLOSE}`;
        cursor = marker.end;
      });
      protectedSource += source.slice(cursor);
      tree.children = (parse(protectedSource) as Node).children;

      if (validTrailing.length && tree.children) {
        const nodes: Node[] = validTrailing.flatMap((marker) => [
          { type: "text", value: " " },
          citationNode(marker),
        ]);
        const last = tree.children.at(-1);
        if (last?.type === "paragraph") last.children?.push(...nodes);
        else tree.children.push({ type: "paragraph", children: nodes });
      }
      const placeholderRe = new RegExp(`${prefix}(\\d+)${MARKER_CLOSE}`, "g");
      function walk(node: Node) {
        if (
          [
            "link",
            "definition",
            "code",
            "inlineCode",
            "html",
            "math",
            "inlineMath",
            "table",
          ].includes(node.type) ||
          !node.children
        )
          return;
        node.children = node.children.flatMap((child) => {
          if (child.type !== "text") {
            walk(child);
            return [child];
          }
          const text = child.value ?? "";
          const matches = [...text.matchAll(placeholderRe)];
          const result: Node[] = [];
          let offset = 0;
          matches.forEach((match) => {
            const span = markers[Number(match[1])];
            if (!span) return;
            result.push({
              type: "text",
              value: text.slice(offset, match.index),
            });
            result.push(citationNode(span.marker));
            offset = match.index! + match[0].length;
          });
          result.push({ type: "text", value: text.slice(offset) });
          return result;
        });
      }
      function restore(value: unknown) {
        if (!value || typeof value !== "object") return;
        if (Array.isArray(value)) {
          value.forEach(restore);
          return;
        }
        const record = value as Record<string, unknown>;
        for (const [key, entry] of Object.entries(record)) {
          if (typeof entry === "string") {
            record[key] = entry.replace(
              placeholderRe,
              (match, digits) => markers[Number(digits)]?.raw ?? match,
            );
          } else {
            restore(entry);
          }
        }
      }
      walk(tree);
      restore(tree);
    };
  };
}
export function CitationChip({
  citation,
  source,
  onClick,
}: {
  citation: Citation;
  source?: {
    title?: string | null;
    metadata?: Record<string, unknown> | null;
    origin_uri?: string | null;
  };
  onClick: (citation: Citation) => void;
}) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  return (
    <HoverCard.Root
      open={open}
      onOpenChange={setOpen}
      openDelay={150}
      closeDelay={100}
    >
      <HoverCard.Trigger asChild>
        <button
          className="citation"
          aria-label={t("chat.citation", { number: citation.marker })}
          onClick={() => {
            setOpen(false);
            onClick(citation);
          }}
        >
          {citation.marker}
        </button>
      </HoverCard.Trigger>
      <HoverCard.Portal>
        <HoverCard.Content className="citation-popover" sideOffset={8}>
          {citation.notebook && <div className="caption muted">{citation.notebook}</div>}
          <blockquote>{citation.quote}</blockquote>
          <strong>
            {sourceTitle(
              {
                title: citation.source_title ?? source?.title,
                metadata: source?.metadata,
                origin_uri: source?.origin_uri,
              },
              t,
            )}
          </strong>
          <div className="caption muted">
            {citation.page_from &&
              t("viewer.page", { page: citation.page_from })}{" "}
            {citation.heading_path?.trim()}
          </div>
          {citation.provenance === "derived" && <Derived />}
          {!citation.available && <p>{t("chat.sourceUnavailable")}</p>}
        </HoverCard.Content>
      </HoverCard.Portal>
    </HoverCard.Root>
  );
}
export function Markdown({
  text,
  citations,
  sources = [],
  onCitation = () => {},
  resolveUrl = (url: string) => url,
  trailingMarkers = [],
  markers,
}: {
  text: string;
  citations?: Citation[];
  markers?: CitationSpan[];
  sources?: {
    id: string;
    title?: string | null;
    metadata?: Record<string, unknown> | null;
    origin_uri?: string | null;
  }[];
  onCitation?: (citation: Citation) => void;
  resolveUrl?: (url: string) => string;
  streaming?: boolean;
  trailingMarkers?: number[];
}) {
  return (
    <div className="markdown">
      <ReactMarkdown
        urlTransform={(url) => defaultUrlTransform(resolveUrl(url))}
        remarkPlugins={[
          remarkGfm,
          remarkMath,
          disableLinkDefinitions,
          ...(citations?.length || markers
            ? [citationPlugin(citations, trailingMarkers, markers)]
            : []),
        ]}
        rehypePlugins={[rehypeKatex]}
        components={{
          a: ({ node, children, ...props }) => {
            const rawMarker = node?.properties["data-citation"];
            const citation =
              rawMarker !== undefined
                ? citationForMarker(Number(rawMarker), citations)
                : undefined;
            return citation ? (
              <CitationChip
                citation={citation}
                source={sources.find((s) => s.id === citation.source_id)}
                onClick={onCitation}
              />
            ) : (
              <a {...props} target="_blank" rel="noopener noreferrer">
                {children}
              </a>
            );
          },
          table: ({ children }) => (
            <div className="table-scroll">
              <table>{children}</table>
            </div>
          ),
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}
