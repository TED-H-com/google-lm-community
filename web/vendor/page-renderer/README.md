# Page renderer source adaptation

Source: `answer-me-with-html`, upstream `origin/main` commit
`5bebfd3974b20b7a89e039cae0fba5e11d933678` (`5bebfd3`).
The reference fork's `zh-tw` working branch was not used as the source.
Files were read and extracted with `git show COMMIT:path`; no upstream CLI,
server, package scripts, installers, or tests were executed in the clone.
The upstream MIT LICENSE is retained verbatim. Additional dependency notices
and full license texts are in `../../../THIRD_PARTY_NOTICES.md`.

## Exact vendored file list

The machine-readable list is `manifest.json`. Every file below was read before
vendoring; the two tests were then adapted and run in this repository.

- `src/components/annot.js`
- `src/components/api.js`
- `src/components/ask.js`
- `src/components/callout.js`
- `src/components/chart-bar.js`
- `src/components/chart-line.js`
- `src/components/chart-parts.js`
- `src/components/chart-pie.js`
- `src/components/chart-scale.js`
- `src/components/chart.js`
- `src/components/class.js`
- `src/components/delta.js`
- `src/components/er.js`
- `src/components/error.js`
- `src/components/flow-check.js`
- `src/components/flow.js`
- `src/components/index.js`
- `src/components/kv.js`
- `src/components/limits.js`
- `src/components/sequence.js`
- `src/components/state.js`
- `src/components/timeline.js`
- `src/components/tree.js`
- `src/svg/geometry.js`
- `src/svg/loop.js`
- `src/svg/shapes.js`
- `src/svg/text.js`
- `src/parse.js`
- `src/markdown.js`
- `src/attrs.js`
- `src/math.js`
- `src/bidi.js`
- `src/runtime/rtl-letter.js`
- `src/sha256.js`
- `src/themes/type-scale.js`
- `src/lint/ste.js`
- `src/lint/wordlist.en.js`
- `src/lint/wordlist.zh.js`
- `src/languages/en.js`
- `src/languages/zh-Hant.js`
- `LICENSE`
- `test/parse.test.js`
- `test/components-basic.test.js`

## Every modification to vendored files

- `src/parse.js`: replace theme-registry import with the two local theme names;
  remove the video template choice and voice constants. Other frontmatter is
  parsed for compatibility but cannot supply CSS, scripts, language or theme
  to the application renderer. Keep error locations and table validation.
- `src/markdown.js`: replace upstream orchestration with a private Marked
  instance; escape raw HTML, render image alt text only, allow only absolute
  http/https/mailto links, add noopener/noreferrer, and implement answer-local
  `[[alias]]` citation tokens. Preserve status cells and math. Remove raw HTML
  blocks, HTML-in-Markdown passthrough, table sorting and its runtime hooks.
- `src/components/index.js`: remove HTML/SVG raw fence names from RAW_LANGS.
- `src/components/chart.js`: a first line with an empty label cell names the
  series even when the names are numbers (years), and the syntax text says so.
- `src/components/api.js`: import English UI defaults directly rather than the
  whole language registry; the adapter passes English or Taiwan Chinese UI.
- `src/svg/text.js`: recognize non-BMP Han characters in diagram width estimates.
- `src/themes/type-scale.js`: map text sizes to the application's documented
  12/13/15/18/22px scale (diagram geometry is retained).
- `src/lint/wordlist.zh.js`: replace Simplified/Mainland wording with a Taiwan
  Traditional Chinese advisory list. Never rewrite the source text.
- `src/languages/en.js`, `src/languages/zh-Hant.js`: retain only the component
  UI labels used by the adapter; remove voice, video, fonts, branding and upstream
  runtime text. Use Taiwan wording for limit and before/after labels.
- `src/math.js`: explicitly disable Temml trust; cap dimensions at 20em and
  expansion at 100. Default rendering otherwise remains native MathML.
- `test/parse.test.js`: use local theme names and remove the renderDoc-dependent
  panel HTML test; its numbering behavior is tested in the adapter suite.
- `test/components-basic.test.js`: remove upstream base-CSS/video tests and
  the unused filesystem import. Keep component rendering/escaping tests.

All other listed files are unchanged from that commit. The retained closure
is 40 source files plus LICENSE and two tests. The study's larger closure
included its render/template/theme/runtime orchestration; this adaptation
replaces that orchestration with the smaller application adapter.

## New application adapter (not upstream files)

`../../packages/page-renderer/index.js` owns deterministic rendering, limits,
first-use citation numbering, system-supplied sources, content keys, escaped
standalone draft, the two token-based themes, and explicit `en`/`zh-TW` language.
It invokes all 14 retained components. Unknown ordinary fences (including HTML
and SVG) are code. No file/image readers, video, theme market, local state,
HTTP server, update checks, export tools or upstream executable runtime ship.
`bridge.js` is the only executable script in a rendered document. It reads
escaped data attributes and sends a fixed, small message protocol. It contains
no model text or generated JavaScript. No network, fonts, images or remote CSS
can load in the document. Standalone downloads expand all citation snapshots.

`build.mjs` compiles that source twice with esbuild: a lazy browser worker module
and a single Node ESM bundle. Dependencies are locked in the web lockfile:
Marked 18.1.2, Dagre 3.1.3/Graphlib 4.0.6, Temml 0.14.0. Application theme CSS
comes from the existing MPL-2.0 dependency, with network URL custom properties
removed. Source for those properties remains in the installed package.
No Temml fonts or optional extensions ship in the page bundle. The standalone
HTML embeds the full attribution/license inventory in a non-visible comment.

Run `pnpm --dir web test:pages` for the adapted upstream tests and application
hardening tests. `make web` builds both bundles. The browser bundle is ignored;
the Node bundle is committed for clean Python installs and is included in the wheel.
The generated bridge hash
in Python is committed and must change with the fixed bridge. See `docs/PAGES.md`
for the sandbox, installation, and browser-policy constraints.
