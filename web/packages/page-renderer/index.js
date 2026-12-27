// Shared synchronous renderer, called in a disposable Node process or a browser worker.
import temml from "temml";
import { parseDocLoose } from "../../vendor/page-renderer/src/parse.js";
import { COMPONENTS } from "../../vendor/page-renderer/src/components/index.js";
import { md, safeLink, withCitations } from "../../vendor/page-renderer/src/markdown.js";
import { useTemml as configureMath } from "../../vendor/page-renderer/src/math.js";
import { lintDoc } from "../../vendor/page-renderer/src/lint/ste.js";
import { hasRtl } from "../../vendor/page-renderer/src/bidi.js";
import { esc } from "../../vendor/page-renderer/src/svg/text.js";
import { sha256Base64 } from "../../vendor/page-renderer/src/sha256.js";
import en from "../../vendor/page-renderer/src/languages/en.js";
import zh from "../../vendor/page-renderer/src/languages/zh-Hant.js";
import english from "./locales/en.json" with { type: "json" };
import taiwan from "./locales/zh-TW.json" with { type: "json" };
import { CSS, BRIDGE, NOTICE, composeCss } from "./assets.js";
import { formatSourceTitle } from "./source-title.js";
export { formatSourceTitle } from "./source-title.js";
configureMath(temml);
export const VERSION = "glm-pages-1";
export const SCRIPT_HASH = `sha256-${sha256Base64(BRIDGE)}`;
export const CSP = `default-src 'none'; script-src '${SCRIPT_HASH}'; style-src 'unsafe-inline'; img-src 'none'; font-src 'none'; media-src 'none'; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'`;
export const LIMITS = {
  bytes: 65536,
  panels: 8,
  blocks: 64,
  diagramItems: 40,
  line: 2000,
  ms: 1500,
};
const words = { en: english, "zh-TW": taiwan };

const error = (
  line,
  component,
  message,
  example = "## Answer\nA supported claim. [[P1]]",
) => ({ line, component, message, example });
const structured = (e) =>
  error(
    e.line || 1,
    e.component || "draft",
    e.message || "Invalid draft",
    e.example,
  );
const digest = (s) =>
  sha256Base64(s).replaceAll("/", "_").replaceAll("+", "-").replaceAll("=", "");

const MATHML_ATTRS = new Set([
  "accent", "accentunder", "class", "columnalign", "columnlines", "columnspacing",
  "depth", "dir", "display", "displaystyle", "encoding", "fence", "form", "frame",
  "framespacing", "height", "id", "largeop", "linebreak", "linethickness", "lspace",
  "mathbackground", "mathcolor", "mathsize", "mathvariant", "maxsize", "minsize",
  "movablelimits", "notation", "rowalign", "rowlines", "rowspacing", "rspace",
  "scriptlevel", "selection", "separator", "stretchy", "style", "symmetric",
  "voffset", "width", "xmlns",
]);
export const ALLOWED_ELEMENTS = new Map([
  ["main", new Set(["class", "dir"])],
  ["header", new Set(["dir"])],
  ["section", new Set(["class", "dir"])],
  ["details", new Set(["class", "dir"])],
  ["summary", new Set(["dir"])],
  ["div", new Set(["aria-hidden", "aria-label", "class", "data-block", "data-delta", "data-key", "data-line-after", "data-line-before", "data-step", "dir", "role", "style"])],
  ["span", new Set(["aria-hidden", "aria-label", "class", "dir", "hidden", "role", "style", "title"])],
  ["p", new Set(["class", "dir"])],
  ["h1", new Set(["dir"])],
  ["h2", new Set(["dir"])],
  ["h3", new Set(["dir"])],
  ["h4", new Set(["dir"])],
  ["h5", new Set(["dir"])],
  ["h6", new Set(["dir"])],
  ["blockquote", new Set(["dir"])],
  ["pre", new Set(["dir"])],
  ["code", new Set(["dir"])],
  ["strong", new Set(["class", "dir"])],
  ["em", new Set(["class", "dir"])],
  ["del", new Set(["class", "dir"])],
  ["small", new Set(["class", "dir"])],
  ["bdi", new Set(["dir"])],
  ["hr", new Set()],
  ["br", new Set()],
  ["ul", new Set(["class", "dir"])],
  ["ol", new Set(["class", "dir", "start", "style"])],
  ["li", new Set(["class", "data-delta", "data-key", "data-line-after", "data-line-before", "data-step", "dir", "id", "style"])],
  ["dl", new Set(["class", "dir", "style"])],
  ["dt", new Set(["dir"])],
  ["dd", new Set(["dir"])],
  ["table", new Set(["class", "dir", "hidden"])],
  ["caption", new Set(["dir"])],
  ["thead", new Set(["dir"])],
  ["tbody", new Set(["dir"])],
  ["tr", new Set(["dir"])],
  ["th", new Set(["align", "dir", "scope"])],
  ["td", new Set(["align", "dir"])],
  ["a", new Set(["aria-label", "class", "data-cite", "href", "rel", "target"])],
  ["button", new Set(["aria-pressed", "class", "data-feedback", "data-view", "type"])],
  ["fieldset", new Set(["class", "data-ask", "data-multi", "dir"])],
  ["legend", new Set(["class", "dir"])],
  ["label", new Set(["class", "dir"])],
  ["input", new Set(["checked", "data-suggested", "disabled", "name", "type", "value"])],
  ["figure", new Set(["class", "dir"])],
  ["figcaption", new Set(["class", "dir"])],
  ["aside", new Set(["class", "dir", "role"])],
  ["svg", new Set(["aria-label", "direction", "height", "role", "viewBox", "width", "xmlns"])],
  ["defs", new Set()],
  ["marker", new Set(["id", "markerHeight", "markerWidth", "orient", "refX", "refY", "viewBox"])],
  ["g", new Set(["aria-label", "class", "data-delta", "data-key", "data-step", "data-tip", "role", "tabindex", "transform"])],
  ["path", new Set(["class", "d", "fill", "marker-end", "marker-start", "stroke", "stroke-dasharray", "stroke-width"])],
  ["rect", new Set(["class", "data-delta", "fill", "height", "rx", "width", "x", "y"])],
  ["circle", new Set(["class", "cx", "cy", "fill", "r", "style"])],
  ["polygon", new Set(["class", "points"])],
  ["polyline", new Set(["class", "fill", "points", "stroke", "stroke-width"])],
  ["line", new Set(["class", "opacity", "stroke", "stroke-dasharray", "x1", "x2", "y1", "y2"])],
  ["text", new Set(["class", "data-delta", "dominant-baseline", "font-weight", "style", "text-anchor", "transform", "x", "y"])],
  ["title", new Set()],
  ["math", new Set(["class", "data-am-tex", "dir", "display", "style", "xmlns"])],
  ...[
    "annotation", "menclose", "merror", "mfenced", "mfrac", "mi", "mmultiscripts",
    "mn", "mo", "mover", "mpadded", "mphantom", "mprescripts", "mroot", "mrow",
    "ms", "mspace", "msqrt", "mstyle", "msub", "msubsup", "msup", "mtable", "mtd",
    "mtext", "mtr", "munder", "munderover", "none", "semantics",
  ].map((tag) => [tag, MATHML_ATTRS]),
]);
const BOOLEAN_ATTRS = new Set(["hidden", "data-multi", "data-suggested"]);
// The only transforms the components write: a shift of a group, and the slant of a chart label that
// does not fit flat. Numbers only, so the attribute cannot carry anything else.
const NUM = String.raw`-?\d+(?:\.\d+)?`;
const TRANSFORM_RE = new RegExp(`^(?:translate\\(${NUM},${NUM}\\)|rotate\\(${NUM} ${NUM} ${NUM}\\))$`);
const OPEN_TAG_RE = /^<([a-z][a-z0-9-]*)((?:\s+[a-zA-Z][a-zA-Z0-9-]*(?:="[^<>"]*")?)*)\s*\/?>$/;
const CLOSE_TAG_RE = /^<\/([a-z][a-z0-9-]*)>$/;
const ATTR_RE = /([a-zA-Z][a-zA-Z0-9-]*)(?:="([^<>"]*)")?/g;
const STYLE_DECL_RE = /^(?:--(?:kv-cols|n|row|rows):\s*\d+|(?:width|left|right):\s*-?\d+(?:\.\d+)?(?:px|em|ex|pt|%)?|fill:\s*var\(--paper,\s*#ffffff\)|font-size:\s*\d+(?:\.\d+)?px|font-style:\s*italic|font-weight:\s*bold|font-family:\s*Cambria,\s*'Times New Roman',\s*serif|opacity:\s*0\.65|display:\s*(?:block math|flex)|math-depth:\s*\d+|text-align:\s*(?:left|center|right)|justify-content:\s*center|white-space:\s*pre-line|transform:\s*scaleX\(-1\)|position:\s*(?:relative|absolute)|bottom:\s*0|margin-left:\s*-?\d+(?:\.\d+)?(?:em|ex|pt|px|mu|cm|mm|in|pc|dd|cc|nd|nc|bp|sp)|height:\s*\d+(?:\.\d+)?(?:em|ex|pt|px)|padding(?:-(?:top|bottom|left|right))?:\s*(?:-?\d+(?:\.\d+)?(?:em|ex|pt|px|%)?\s*)+|border(?:-(?:top|bottom|left|right))?:\s*\d+(?:\.\d+)?(?:em|px|pt)\s+(?:solid|dashed|double)(?:\s+(?:#[0-9a-fA-F]{3,8}|[a-zA-Z]{1,24}))?|color:\s*(?:#[0-9a-fA-F]{3,8}|[a-zA-Z]{1,24}))$/;

function decodeAttr(val) {
  return val
    .replace(/&#(?:(\d+)|x([0-9a-fA-F]+));?/g, (_, d, h) => {
      const cp = d ? Number.parseInt(d, 10) : Number.parseInt(h, 16);
      return cp > 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : "\uFFFD";
    })
    .replace(/&(colon|tab|newline|amp|lt|gt|quot|#39);?/gi, (m, name) => {
      const lower = name.toLowerCase();
      if (lower === "colon") return ":";
      if (lower === "tab") return "\t";
      if (lower === "newline") return "\n";
      if (lower === "amp") return "&";
      if (lower === "lt") return "<";
      if (lower === "gt") return ">";
      if (lower === "quot") return '"';
      if (lower === "#39") return "'";
      return m;
    });
}

function validStyle(raw) {
  const decoded = decodeAttr(raw).trim();
  if (!decoded || /url\s*\(|expression\s*\(|@|\\|\/\*/i.test(decoded)) return false;
  const parts = decoded.split(";").map((s) => s.trim()).filter(Boolean);
  return parts.length > 0 && parts.every((decl) => STYLE_DECL_RE.test(decl));
}

const DIAGRAM_LANGS = new Set(["flow", "state", "sequence", "er", "class", "chart"]);
const PROSE_FENCE_LANGS = new Set(["callout", "kv", "tree", "timeline", "ask"]);
const SENTENCE_RE =
  /((?:\[\[[^\]\n]{1,80}\]\]|[^。！？.!?\n])+[。！？.!?]?(?:\s*\[\[[^\]\n]{1,80}\]\])*)/g;
const DELIM_ROW_RE = /^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$/;
const FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const INDENT_CODE_RE = /^(?: {4}| {0,3}\t)/;

function inlineCodeSpans(text) {
  const spans = [];
  let i = 0;
  while (i < text.length) {
    if (text[i] === "\\" && i + 1 < text.length) {
      i += 2;
      continue;
    }
    if (text[i] !== "`") {
      i++;
      continue;
    }
    const start = i;
    while (i < text.length && text[i] === "`") i++;
    const len = i - start;
    let j = i;
    let closed = -1;
    while (j < text.length) {
      if (text[j] !== "`") {
        j++;
        continue;
      }
      const closeStart = j;
      while (j < text.length && text[j] === "`") j++;
      if (j - closeStart === len) {
        closed = j;
        break;
      }
    }
    if (closed >= 0) {
      spans.push([start, closed]);
      i = closed;
    }
  }
  return spans;
}

function inRanges(pos, ranges) {
  return ranges.some(([start, end]) => pos >= start && pos < end);
}

function isEscaped(text, pos) {
  let backslashes = 0;
  for (let i = pos - 1; i >= 0 && text[i] === "\\"; i--) backslashes++;
  return backslashes % 2 === 1;
}

function maskRanges(text, ranges) {
  if (!ranges.length) return text;
  let out = "";
  let pos = 0;
  for (const [start, end] of ranges) {
    out += text.slice(pos, start) + "a".repeat(end - start);
    pos = end;
  }
  return out + text.slice(pos);
}

function blockKind(b) {
  if (b.type === "md") return "prose";
  if (DIAGRAM_LANGS.has(b.lang)) return "diagram";
  if (PROSE_FENCE_LANGS.has(b.lang)) return "prose";
  return "structure";
}

function parseAliases(raw) {
  const code = inlineCodeSpans(raw);
  const aliases = [];
  for (const m of raw.matchAll(/\[\[([^\]\n]{1,80})\]\]/g)) {
    if (inRanges(m.index, code) || isEscaped(raw, m.index)) continue;
    const alias = m[1].trim();
    if (alias && !aliases.includes(alias)) aliases.push(alias);
  }
  return aliases;
}

function cleanUnitText(raw) {
  const code = inlineCodeSpans(raw);
  let out = "";
  let pos = 0;
  for (const m of raw.matchAll(/\[\[[^\]\n]{1,80}\]\]/g)) {
    if (inRanges(m.index, code) || isEscaped(raw, m.index)) continue;
    out += raw.slice(pos, m.index);
    pos = m.index + m[0].length;
  }
  out += raw.slice(pos);
  return out.replace(/\s+/g, " ").trim();
}

function sentencesFromLine(rawLine, panel, blockKey) {
  const out = [];
  const masked = maskRanges(rawLine, inlineCodeSpans(rawLine));
  for (const m of masked.matchAll(SENTENCE_RE)) {
    const raw = rawLine.slice(m.index, m.index + m[0].length);
    const text = cleanUnitText(raw);
    if (text) {
      out.push({
        panel,
        block_key: blockKey,
        text,
        aliases: parseAliases(raw),
      });
    }
  }
  return out;
}

function unitsFromMarkdown(sourceText, panel, blockKey) {
  const lines = sourceText.replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let fenceChar = "";
  let fenceLen = 0;
  let inParagraph = false;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (fenceChar) {
      const m = /^ {0,3}(`{3,}|~{3,})$/.exec(line.replace(/[ \t]+$/, ""));
      if (m && m[1][0] === fenceChar && m[1].length >= fenceLen) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    const fenceMatch = FENCE_OPEN_RE.exec(line);
    if (fenceMatch && (fenceMatch[1][0] === "~" || !fenceMatch[2].includes("`"))) {
      fenceChar = fenceMatch[1][0];
      fenceLen = fenceMatch[1].length;
      inParagraph = false;
      continue;
    }
    const trimmed = line.trim();
    if (!trimmed) {
      inParagraph = false;
      continue;
    }
    if (!inParagraph && INDENT_CODE_RE.test(line)) {
      continue;
    }
    if (/^ {0,3}#{1,6}(?:\s|$)/.test(line) || /^(?:[-*_]\s*){3,}$/.test(trimmed)) {
      inParagraph = false;
      continue;
    }
    if (
      line.includes("|") &&
      i + 1 < lines.length &&
      DELIM_ROW_RE.test(lines[i + 1])
    ) {
      i += 2;
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        let row = lines[i].trim();
        if (row.startsWith("|")) row = row.slice(1);
        if (row.endsWith("|") && !row.endsWith("\\|")) row = row.slice(0, -1);
        const cells = row
          .split(/(?<!\\)\|/)
          .map((c) => c.replace(/\\\|/g, "|").trim());
        for (let col = 0; col < cells.length; col++) {
          const cell = cells[col];
          if (!cell || /^[-—–]+$/u.test(cell)) continue;
          if (
            cells.length >= 2 &&
            col === 0 &&
            !parseAliases(cell).length &&
            !/[。！？.!?]/.test(cell)
          )
            continue;
          const text = cleanUnitText(cell);
          if (text) {
            out.push({
              panel,
              block_key: blockKey,
              text,
              aliases: parseAliases(cell),
            });
          }
        }
        i++;
      }
      i--;
      inParagraph = false;
      continue;
    }
    inParagraph = true;
    const stripped = line
      .replace(/^\s*>\s*/, "")
      .replace(/^\s*(?:[-*+]|\d+\.)\s+/, "");
    out.push(...sentencesFromLine(stripped, panel, blockKey));
  }
  return out;
}

function extractProseUnits(b, panel, blockKey) {
  if (blockKind(b) !== "prose") return [];
  if (b.type === "md" || b.lang === "callout")
    return unitsFromMarkdown(b.text, panel, blockKey);
  const lines = b.text.replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (b.lang === "kv") {
      const idx = trimmed.search(/[:：]/);
      const val = idx >= 0 ? trimmed.slice(idx + 1) : trimmed;
      out.push(...sentencesFromLine(val, panel, blockKey));
    } else if (b.lang === "timeline") {
      const cols = trimmed.split("|").map((s) => s.trim());
      out.push(...sentencesFromLine(cols[2] || cols[1] || "", panel, blockKey));
    } else if (b.lang === "tree") {
      const cols = trimmed.split("|").map((s) => s.trim());
      out.push(...sentencesFromLine(cols[1] || cols[0] || "", panel, blockKey));
    } else if (b.lang === "ask") {
      if (/^[*-]\s+/.test(trimmed)) {
        const cols = trimmed
          .replace(/^[*-]\s+/, "")
          .split("|")
          .map((s) => s.trim());
        out.push(...sentencesFromLine(cols[1] || cols[0] || "", panel, blockKey));
      }
    }
  }
  return out;
}

export function verifyBody(mainHtml) {
  if (typeof mainHtml !== "string" || mainHtml.includes("\u0000")) {
    return "Rendered body contains invalid characters";
  }
  let pos = 0;
  while (pos < mainHtml.length) {
    const lt = mainHtml.indexOf("<", pos);
    if (lt < 0) {
      if (mainHtml.slice(pos).includes(">")) return "Unescaped '>' in body text";
      break;
    }
    if (mainHtml.slice(pos, lt).includes(">")) return "Unescaped '>' in body text";
    const gt = mainHtml.indexOf(">", lt);
    if (gt < 0) return "Unclosed tag in rendered body";
    const rawTag = mainHtml.slice(lt, gt + 1);
    const closeMatch = CLOSE_TAG_RE.exec(rawTag);
    if (closeMatch) {
      if (!ALLOWED_ELEMENTS.has(closeMatch[1])) return `Disallowed closing element </${closeMatch[1]}>`;
      pos = gt + 1;
      continue;
    }
    const openMatch = OPEN_TAG_RE.exec(rawTag);
    if (!openMatch) return `Malformed or disallowed tag in body: ${rawTag.slice(0, 40)}`;
    const [, tag, attrStr] = openMatch;
    const allowedAttrs = ALLOWED_ELEMENTS.get(tag);
    if (!allowedAttrs) return `Disallowed element <${tag}>`;
    for (const am of attrStr.matchAll(ATTR_RE)) {
      const [, attr, val] = am;
      if (/^on/i.test(attr) || !allowedAttrs.has(attr)) {
        return `Disallowed attribute ${attr} on <${tag}>`;
      }
      if (val === undefined) {
        if (!BOOLEAN_ATTRS.has(attr)) return `Missing value for attribute ${attr} on <${tag}>`;
        continue;
      }
      if (val.includes("\u0000")) return `Null byte in attribute ${attr}`;
      if (attr === "href") {
        const decoded = decodeAttr(val);
        if (tag !== "a" || (!/^#cite-\d+$/.test(decoded) && safeLink(decoded) === null)) {
          return `Disallowed href target on <${tag}>`;
        }
      } else if (attr === "marker-start" || attr === "marker-end") {
        const decoded = decodeAttr(val);
        if (!/^url\(#g\d+-(?:arrow(?:-(?:added|removed))?|triangle|diamond|filled|open)\)$/.test(decoded)) {
          return `Disallowed ${attr} reference on <${tag}>`;
        }
      } else if (attr === "xmlns") {
        const decoded = decodeAttr(val);
        const okSvg = tag === "svg" && decoded === "http://www.w3.org/2000/svg";
        const okMath = tag === "math" && decoded === "http://www.w3.org/1998/Math/MathML";
        if (!okSvg && !okMath) return `Disallowed xmlns on <${tag}>`;
      } else if (attr === "style") {
        if (!validStyle(val)) return `Disallowed style on <${tag}>: ${val}`;
      } else if (attr === "transform") {
        if (!TRANSFORM_RE.test(val)) return `Disallowed transform on <${tag}>: ${val}`;
      }
    }
    pos = gt + 1;
  }
  return null;
}

export function stablePrefix(source) {
  const lines = source.replaceAll("\r\n", "\n").split("\n");
  lines.pop(); // incomplete last line
  let front = lines[0]?.trim() === "---",
    fence = null,
    stable = 0;
  for (let i = front ? 1 : 0; i < lines.length; i++) {
    const line = lines[i];
    if (front) {
      if (line.trim() === "---") {
        front = false;
        stable = i + 1;
      }
      continue;
    }
    if (fence) {
      if (new RegExp(`^ {0,3}${fence[0]}{${fence.length},}\\s*$`).test(line))
        fence = null;
    } else {
      const m = line.match(/^ {0,3}(`{3,}|~{3,}|:{3,})/);
      if (m) fence = m[1];
    }
    if (!fence) stable = i + 1;
  }
  return front ? "" : lines.slice(0, stable).join("\n");
}

export function render({ draft, citations = {}, options = {} }) {
  const started = performance.now();
  const errors = [],
    used = [],
    blocks = [],
    prose_units = [];
  const lang = options.lang === "zh-TW" ? "zh-TW" : "en";
  const t = words[lang];
  try {
    if (
      typeof draft !== "string" ||
      new TextEncoder().encode(draft).length > LIMITS.bytes
    )
      return {
        ok: false,
        errors: [
          error(
            1,
            "limit",
            "Draft exceeds 65536 UTF-8 bytes",
            "Use at most eight short panels.",
          ),
        ],
      };
    const lines = draft.split("\n");
    const long = lines.findIndex((l) => [...l].length > LIMITS.line);
    if (long >= 0)
      return {
        ok: false,
        errors: [
          error(
            long + 1,
            "limit",
            "Line exceeds 2000 characters",
            "Split the paragraph into short lines.",
          ),
        ],
      };
    const { doc, errors: parseErrors } = parseDocLoose(draft);
    errors.push(...parseErrors.map(structured));
    if (doc.panels.length === 0 || !doc.panels.some((p) => p.blocks.length > 0))
      errors.push(
        error(
          1,
          "structure",
          "A page draft requires at least one ## panel with content",
          "# Title\n## Answer\nA supported claim. [[P1]]",
        ),
      );
    if (doc.panels.length > LIMITS.panels)
      errors.push(
        error(
          doc.panels[8].line,
          "limit",
          "At most eight panels",
          "Keep one question per panel; cut repeated facts.",
        ),
      );
    const count =
      doc.intro.length + doc.panels.reduce((n, p) => n + p.blocks.length, 0);
    if (count > LIMITS.blocks)
      errors.push(error(1, "limit", "At most 64 blocks"));
    if (
      errors.length &&
      (count > LIMITS.blocks || doc.panels.length > LIMITS.panels)
    )
      return { ok: false, errors };
    let seq = 0;
    const warnings = lintDoc(doc, { tag: lang, declared: true });
    const blockHTML = (b, panel) => {
      if (performance.now() - started > LIMITS.ms)
        throw error(
          b.line,
          "limit",
          "Render exceeded time limit",
          "Use a smaller diagram.",
        );
      const cite = (alias) => {
        if (!Object.hasOwn(citations, alias)) {
          const at = b.text.indexOf(`[[${alias}]]`);
          errors.push(
            error(
              b.line +
                (b.type === "fence" ? 1 : 0) +
                b.text.slice(0, Math.max(at, 0)).split("\n").length -
                1,
              "citation",
              `Unknown passage alias: ${alias}`,
              `Use [[${Object.keys(citations)[0] || "P1"}]] only when supplied in the retrieval set.`,
            ),
          );
          return "";
        }
        if (!used.includes(alias)) used.push(alias);
        const n = used.indexOf(alias) + 1;
        return `<a class="citation-chip" href="#cite-${n}" data-cite="${esc(alias)}" aria-label="${t.citation} ${n}">${n}</a>`;
      };
      let html;
      try {
        html = withCitations(cite, () => {
          if (b.type === "md") return `<div class="am-md" dir="auto">${md(b.text)}</div>`;
          if (/\bsrc\s*=/.test(b.args))
            throw error(
              b.line,
              "code",
              "Local file references are disabled",
              "```text\nPaste the relevant passage.\n```",
            );
          const c = COMPONENTS.get(b.lang);
          if (!c) return `<pre dir="auto"><code>${esc(b.text)}</code></pre>`;
          // Bound inputs BEFORE any graph layout, including one-line chains and fan-out.
          if (
            !["callout", "kv"].includes(b.lang) &&
            b.text.split(/\n|--?>|&|[,，]/).length > LIMITS.diagramItems
          )
            throw error(
              b.line,
              "limit",
              "Diagram exceeds 40 items or edges",
              "```flow\nSource -> Answer\n```",
            );
          if (
            !["callout", "kv", "tree", "timeline", "ask"].includes(b.lang) &&
            /\[\[/.test(b.text)
          )
            throw error(
              b.line,
              "citation",
              "Place diagram citations in prose after the diagram",
              "```flow\nSource -> Answer\n```\nSupported relationship. [[P1]]",
            );
          return c.render(b.text, {
            args: b.args,
            uid: () => `g${++seq}`,
            ui: (lang === "en" ? en : zh).ui,
            dir: hasRtl(b.text) ? "rtl" : "ltr",
            warn: (w) => warnings.push({ ...w, line: b.line + (w.line || 0) }),
          });
        });
      } catch (e) {
        errors.push(
          e.component
            ? e
            : error(
                b.line + (e.line || 0),
                b.lang || "draft",
                e.message,
                COMPONENTS.get(b.lang)?.example,
              ),
        );
        return "";
      }
      const key = `${panel}|${b.type === "md" ? "prose" : b.lang}|${digest(b.text.replace(/\s+/g, " ").trim())}`;
      const unique = `${key}|${blocks.filter((x) => x.key.startsWith(key + "|")).length}`;
      const kind = blockKind(b);
      blocks.push({ key: unique, kind, text: b.text });
      prose_units.push(...extractProseUnits(b, panel, unique));
      const actions =
        options.parentOrigin && options.feedback !== false
          ? `<div class="block-actions">${["useful", "wrong", "followup"].map((k) => `<button type="button" data-feedback="${k}">${t[k]}</button>`).join("")}</div>`
          : "";
      return `<div class="block" data-block="${esc(unique)}">${html}${actions}</div>`;
    };
    const intro = doc.intro.map((b) => blockHTML(b, "intro")).join("");
    const panels = doc.panels
      .map(
        (p) =>
          `<section class="panel"><div class="panel-heading" dir="auto"><span>${esc(p.id)}</span><h2>${esc(p.title)}</h2></div>${p.blocks.map((b) => blockHTML(b, p.id)).join("")}</section>`,
      )
      .join("");
    // Headers cannot introduce unvalidated citation markers.
    for (const p of [{ title: doc.meta.title, line: 1 }, ...doc.panels])
      if (/\[\[/.test(p.title))
        errors.push(
          error(p.line, "citation", "Put citation markers in the panel body"),
        );
    if (errors.length) return { ok: false, errors };
    const sources = used.length
      ? `${options.parentOrigin ? "<details" : "<section"} class="sources">${options.parentOrigin ? "<summary>" : ""}<h2>${t.sources}</h2>${options.parentOrigin ? "</summary>" : ""}<ol>${used
          .map((alias, i) => {
            const c = citations[alias];
            const locator = [
              `${t.version} ${Number(c.version)}`,
              esc(String(c.heading_path || "").trim()),
              `${Number(c.char_start)}–${Number(c.char_end)}`,
            ].filter(Boolean).join(" · ");
            return `<li id="cite-${i + 1}"><strong>${esc(formatSourceTitle(c, t.untitledSource))}</strong> ${c.provenance === "derived" ? `<span class="derived">${t.derived}</span>` : ""}<div class="locator">${locator}</div><blockquote dir="auto">${esc(c.quote)}</blockquote></li>`;
          })
          .join("")}</ol>${options.parentOrigin ? "</details>" : "</section>"}`
      : "";
    const mode = options.mode === "dark" ? "dark" : "light";
    const theme = options.theme === "paper" ? "paper" : "workspace";
    let origin = "";
    try {
      if (["http:", "https:"].includes(new URL(options.parentOrigin).protocol))
        origin = new URL(options.parentOrigin).origin;
    } catch {
      /* standalone */
    }
    const notice = !origin
      ? `<p class="page-evidence"><span class="derived">${t.derived}</span>${["grounded", "partial", "none"].includes(options.evidence) ? ` · ${t[options.evidence]}` : ""}</p>`
      : "";
    const gapText =
      options.gap_code === "insufficient_evidence" && t.insufficient_evidence
        ? t.insufficient_evidence
        : options.gap;
    const gap =
      !origin && typeof gapText === "string" && gapText
        ? `<p class="page-gap" dir="auto">${esc(gapText)}</p>`
        : "";
    const mainHtml = `<main class="${options.template === "doc" ? "doc" : "sheet"}" dir="auto"><header dir="auto">${notice}<h1>${esc(doc.meta.title || t.untitled)}</h1>${doc.meta.subtitle ? `<p class="subtitle">${esc(doc.meta.subtitle)}</p>` : ""}</header><div class="intro">${intro}</div>${panels}${gap}${sources}</main>`;
    const violation = verifyBody(mainHtml);
    if (violation) {
      return {
        ok: false,
        errors: [error(1, "security", violation)],
      };
    }
    const noticeComment =
      typeof options.notice === "string" && options.notice
        ? options.notice.replaceAll("--", "- -")
        : NOTICE;
    const styleCss =
      typeof options.tokensCss === "string" &&
      options.tokensCss &&
      !/<\/style|@import|url\(/i.test(options.tokensCss)
        ? composeCss(options.tokensCss)
        : CSS;
    const html = `<!doctype html><!--${noticeComment}--><html lang="${lang}" data-theme="${mode}" data-page-theme="${theme}" data-parent-origin="${esc(origin)}" data-render-id="${esc(String(options.renderId || ""))}"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${esc(CSP)}"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${esc(doc.meta.title || t.untitled)}</title><style>${styleCss}</style></head><body>${mainHtml}<textarea hidden readonly id="page-draft">${esc(draft)}</textarea><script>${BRIDGE}</script></body></html>`;
    if (performance.now() - started > LIMITS.ms)
      return {
        ok: false,
        errors: [
          error(
            1,
            "limit",
            "Render exceeded time limit",
            "Use fewer components.",
          ),
        ],
      };
    return {
      ok: true,
      html,
      csp: CSP,
      renderer_version: VERSION,
      warnings,
      used,
      blocks,
      prose_units,
      ms: performance.now() - started,
    };
  } catch (e) {
    return { ok: false, errors: (e.errors || [e]).map(structured) };
  }
}
