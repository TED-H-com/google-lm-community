// Adapted from upstream: GFM/status tables and math; all authored HTML is escaped.
import { Marked } from 'marked';
import { mathExtension } from './math.js';
import { esc } from './svg/text.js';

let citation = null;
export function withCitations(renderCitation, render) {
  const previous = citation;
  citation = renderCitation;
  try { return render(); } finally { citation = previous; }
}
export function safeLink(href) {
  if (typeof href !== 'string' || /[\u0000-\u0020\u007f]/.test(href)) return null;
  try {
    const url = new URL(href);
    return ['http:', 'https:', 'mailto:'].includes(url.protocol) ? url.href : null;
  } catch { return null; }
}
const marked = new Marked({ gfm: true });
marked.use({
  tokenizer: {
    tag(src) {
      const m = this.rules.inline.tag.exec(src);
      if (!m) return undefined;
      this.lexer.state.inLink = false;
      this.lexer.state.inRawBlock = false;
      return { type: 'html', raw: m[0], inLink: false, inRawBlock: false, block: false, text: m[0] };
    },
    inlineText(src) {
      const m = this.rules.inline.text.exec(src);
      return m ? { type: 'text', raw: m[0], text: m[0], escaped: false } : undefined;
    },
  },
  renderer: {
    html: ({ text }) => esc(text),
    image: ({ text }) => esc(text),
    code: ({ text }) => `<pre><code>${esc(text)}</code></pre>\n`,
    codespan: ({ text }) => `<code>${esc(text)}</code>`,
    text(token) {
      return 'tokens' in token && token.tokens ? this.parser.parseInline(token.tokens) : esc(token.text);
    },
    link({ href, tokens }) {
      const label = this.parser.parseInline(tokens);
      const safe = safeLink(href);
      return safe ? `<a href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${label}</a>` : label;
    },
  },
  extensions: [{
  name: 'citation', level: 'inline',
  start: (src) => src.indexOf('[['),
  tokenizer(src) {
    const m = /^\[\[([^\]\n]{1,80})\]\]/.exec(src);
    return m ? { type: 'citation', raw: m[0], alias: m[1] } : undefined;
  },
  renderer: (token) => citation ? citation(token.alias) : esc(token.raw),
}] });
marked.use(mathExtension({ enabled: () => true, note: () => {} }));
const STATUS = { ok: ['ok', '✓'], no: ['no', '✗'], warn: ['warn', '!'] };
export function statusHtml(word, label = '') {
  const value = STATUS[word];
  return value ? `<span class="am-status am-status--${value[0]}"><span aria-hidden="true">${value[1]}</span> ${label}</span>` : null;
}
export function md(text) {
  return marked.parse(String(text ?? ''))
    .replace(/<table>/g, '<div class="am-table-wrap"><table>')
    .replace(/<\/table>/g, '</table></div>')
    .replace(/<td>\s*(ok|no|warn)(?:\s+([^<]*))?\s*<\/td>/g, (_, w, label = '') => `<td>${statusHtml(w, label)}</td>`);
}
export function mdInline(text) { return marked.parseInline(String(text ?? '')); }
