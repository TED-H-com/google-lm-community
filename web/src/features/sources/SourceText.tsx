import type { ReactNode } from "react";
import type { Citation, ContentRange } from "../../api/types";
interface LineInfo {
  start: number;
  end: number;
  bodyEnd: number;
  body: string;
}
const TABLE_DELIMITER_RE = /^\s*\|(?:\s*:?-{1,}:?\s*\|)+\s*$/;

/** Line and table styling: textContent is byte-for-byte the stored window, including markup. */
export function SourceText({
  content,
  citation,
  quoteLabel,
  markdown = true,
}: {
  content: ContentRange;
  citation?: Citation;
  quoteLabel: string;
  markdown?: boolean;
}) {
  const chars = Array.from(content.text);
  const hasHighlight =
    citation !== undefined && citation.version === content.version;
  const hStart = hasHighlight
    ? Math.max(0, citation.char_start - content.start)
    : 0;
  const hEnd = hasHighlight
    ? Math.min(chars.length, citation.char_end - content.start)
    : 0;
  function renderSlice(a: number, b: number, keyPrefix: string): ReactNode {
    if (a >= b) return null;
    if (!hasHighlight || hStart >= hEnd || b <= hStart || a >= hEnd)
      return chars.slice(a, b).join("");
    const mStart = Math.max(a, hStart);
    const mEnd = Math.min(b, hEnd);
    return (
      <>
        {a < mStart ? chars.slice(a, mStart).join("") : null}
        <mark
          key={`${keyPrefix}-mark`}
          data-testid="citation-highlight"
          aria-label={quoteLabel}
        >
          {chars.slice(mStart, mEnd).join("")}
        </mark>
        {mEnd < b ? chars.slice(mEnd, b).join("") : null}
      </>
    );
  }
  const lines: LineInfo[] = [];
  let cursor = 0;
  while (cursor < chars.length || lines.length === 0) {
    let lineEnd = cursor;
    while (lineEnd < chars.length && chars[lineEnd] !== "\n") lineEnd++;
    const bodyEnd = lineEnd;
    if (lineEnd < chars.length && chars[lineEnd] === "\n") lineEnd++;
    lines.push({
      start: cursor,
      end: lineEnd,
      bodyEnd,
      body: chars.slice(cursor, bodyEnd).join(""),
    });
    cursor = lineEnd;
    if (cursor >= chars.length) break;
  }
  const elements: ReactNode[] = [];
  const effectiveMarkdown =
    content.structure?.format === "markdown"
      ? true
      : content.structure?.format === "plain"
        ? false
        : markdown;
  const fenceKnown =
    content.start === 0 ||
    (content.structure != null && "open_fence" in content.structure);
  const canStyleMarkdown = effectiveMarkdown && fenceKnown;
  let fence =
    content.start === 0
      ? ""
      : typeof content.structure?.open_fence === "string"
        ? content.structure.open_fence
        : "";
  const startsMidLine =
    content.start > 0 && Boolean(content.structure?.starts_mid_line);
  const endsMidLine = Boolean(content.structure?.ends_mid_line);
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!canStyleMarkdown) {
      elements.push(
        <span
          key={content.start + line.start}
          className="source-line"
        >
          {renderSlice(line.start, line.end, `ln-${line.start}`)}
        </span>,
      );
      i++;
      continue;
    }
    const atLineStart = i > 0 || !startsMidLine;
    const atLineEnd = i < lines.length - 1 || !endsMidLine;
    const isCompleteLine = atLineStart && atLineEnd;
    const openMatch =
      !fence && isCompleteLine
        ? /^ {0,3}(`{3,}|~{3,})([^\r\n]*)\r?$/.exec(line.body)
        : null;
    const validOpen =
      openMatch && (openMatch[1][0] !== "`" || !openMatch[2].includes("`"))
        ? openMatch[1]
        : null;
    const closeMatch =
      fence && isCompleteLine
        ? /^ {0,3}(`{3,}|~{3,})[ \t]*\r?$/.exec(line.body)
        : null;
    const validClose =
      closeMatch &&
      closeMatch[1][0] === fence[0] &&
      closeMatch[1].length >= fence.length
        ? closeMatch[1]
        : null;
    const boundary = validOpen ?? validClose;
    const code = !!fence || !!boundary;
    if (validOpen) {
      fence = validOpen;
    } else if (validClose) {
      fence = "";
    }
    if (code) {
      elements.push(
        <span
          key={content.start + line.start}
          className={`source-line source-code${boundary ? " source-fence" : ""}`}
        >
          {renderSlice(line.start, line.end, `code-${line.start}`)}
        </span>,
      );
      i++;
      continue;
    }
    if (
      atLineStart &&
      /^\s*\|.*\|/.test(line.body) &&
      i + 1 < lines.length &&
      (i + 1 < lines.length - 1 || !endsMidLine) &&
      TABLE_DELIMITER_RE.test(lines[i + 1].body)
    ) {
      const tableLines: LineInfo[] = [];
      while (
        i < lines.length &&
        !/^\s*(`{3,}|~{3,})/.test(lines[i].body) &&
        /^\s*\|.*\|/.test(lines[i].body)
      ) {
        tableLines.push(lines[i]);
        i++;
      }
      const hasSep = true;
      elements.push(
        <div
          key={`table-${content.start + tableLines[0].start}`}
          className="source-table-block"
          role="table"
        >
          {tableLines.map((tLine, rowIdx) => {
            const isSep = rowIdx === 1 && TABLE_DELIMITER_RE.test(tLine.body);
            if (isSep) {
              return (
                <div
                  key={content.start + tLine.start}
                  className="source-line source-table source-table-row source-table-sep"
                  role="row"
                >
                  <span className="source-syntax">
                    {renderSlice(tLine.start, tLine.end, `sep-${tLine.start}`)}
                  </span>
                </div>
              );
            }
            const pipes: number[] = [];
            for (let p = tLine.start; p < tLine.bodyEnd; p++) {
              if (chars[p] === "|") pipes.push(p);
            }
            const isHeader = hasSep && rowIdx === 0;
            return (
              <div
                key={content.start + tLine.start}
                className={`source-line source-table source-table-row${isHeader ? " source-table-header" : ""}`}
                role="row"
              >
                <span className="source-syntax">
                  {renderSlice(
                    tLine.start,
                    pipes[0] + 1,
                    `tp0-${tLine.start}`,
                  )}
                </span>
                {pipes.slice(0, -1).map((pipePos, cellIdx) => {
                  const nextPipe = pipes[cellIdx + 1];
                  return (
                    <span
                      key={pipePos}
                      className="source-table-cell"
                      role={isHeader ? "columnheader" : "cell"}
                    >
                      {renderSlice(
                        pipePos + 1,
                        nextPipe,
                        `tc-${tLine.start}-${cellIdx}`,
                      )}
                      <span className="source-syntax">
                        {renderSlice(
                          nextPipe,
                          nextPipe + 1,
                          `tp-${tLine.start}-${cellIdx}`,
                        )}
                      </span>
                    </span>
                  );
                })}
                <span className="source-syntax">
                  {renderSlice(
                    pipes[pipes.length - 1] + 1,
                    tLine.end,
                    `tpe-${tLine.start}`,
                  )}
                </span>
              </div>
            );
          })}
        </div>,
      );
      continue;
    }
    const headingMatch = atLineStart
      ? /^ {0,3}(#{1,6})[ \t]+/.exec(line.body)
      : null;
    if (headingMatch) {
      const prefixLen = Array.from(headingMatch[0]).length;
      const level = headingMatch[1].length;
      elements.push(
        <span
          key={content.start + line.start}
          className={`source-line source-heading source-heading-${level}`}
          role="heading"
          aria-level={level}
        >
          <span className="source-syntax">
            {renderSlice(
              line.start,
              line.start + prefixLen,
              `hp-${line.start}`,
            )}
          </span>
          <span>
            {renderSlice(line.start + prefixLen, line.end, `hb-${line.start}`)}
          </span>
        </span>,
      );
      i++;
      continue;
    }
    const list =
      atLineStart && /^\s*(?:[-+*]|\d+[.)])\s/.test(line.body);
    elements.push(
      <span
        key={content.start + line.start}
        className={`source-line${list ? " source-list-line" : ""}`}
      >
        {renderSlice(line.start, line.end, `ln-${line.start}`)}
      </span>,
    );
    i++;
  }
  return <div className="source-text">{elements}</div>;
}
