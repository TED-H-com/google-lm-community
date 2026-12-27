# Pages

Pages turn notebook answers into compact cited documents. Open a notebook's Pages
navigation item, choose Plain, Page or Auto, and ask a question. Page is useful for
comparisons, relationships, processes and decisions with trade-offs. The default
on existing ask/chat clients remains Markdown.

The Pages composer is feature-owned; existing chat history renders saved page
messages through the message-renderer extension. The core chat composer is not
modified. View draft shows the exact stored Markdown-like input. Paper theme
provides an alternative typography using the same application tokens. A citation
opens the existing source viewer at its Unicode-code-point range. External links
show the destination in a parent-owned dialog before opening a new tab.

Download HTML creates a standalone document with expanded source quotes. Sources
are collapsed in the embedded page to keep the answer compact. Block actions are
available on hover/focus (always visible on phones). Useful/wrong saves feedback;
follow-up pre-fills an editable question. Drafts and feedback stay inside the
notebook's Oracle database. HTML and browser screenshots are not stored in it.

## Installation and build

```sh
pnpm --dir web install --frozen-lockfile
make web
uv --directory server build
```

Build before packaging: `pnpm --dir web build:pages` generates `web/packages/page-renderer/assets.js`,
`server/src/glm/pages/renderer.mjs`, and `server/src/glm/pages/script_hash.py`; `renderer.mjs` is included in the Python wheel.
The Node bundle and `assets.js` are committed so a clean checkout can type-check, run `pnpm dev`, and render pages without
running `build:pages` first. `make check` verifies with `node web/packages/page-renderer/build.mjs --check` that the committed
bundle matches its sources without rewriting tracked files; when renderer sources change, run `pnpm --dir web build:pages` and
commit the updated bundle alongside the source changes.
A missing or intentionally omitted bundle degrades to Markdown. Node 24+ and Linux `libseccomp.so.2` are runtime requirements for
server rendering. Browsers run the same source in a disposable lazy worker.

```sh
glm db migrate my-notebook
glm ask my-notebook 'Compare the approaches and their trade-offs' --format page --out answer.html
```

If generation falls back to Markdown, `--out` contains that Markdown (even if the
chosen extension is `.html`); CLI output reports evidence and the JSON message
includes format/warnings. Use `--json` when automating the check. Model calls per
page answer are strictly bounded: at most one fast-model query-planning call, at
most one fast-model `auto` classifier call (when `format="auto"`), one initial
page-generation call plus at most one correction round when the reply is not a page
(has no `##` panel with content) or at most two repair rounds when a page draft has
component or citation errors (at most three generation calls total inside the single
`model_timeout` deadline), and at most one fast-model thread-title call on a new
thread. There are no continuation calls: retries replace the draft. The maximum is
five calls for explicit Page or six for Auto; a persistently non-page reply uses at
most four or five respectively. The optional PNG endpoint reports unavailable; this feature does not start
Chromium on the server.

## Settings

Feature settings use the same `GLM_` prefix, without changing core Settings:

| Variable | Default | Purpose |
| --- | --- | --- |
| `GLM_PAGE_NODE` | `node` | Node executable |
| `GLM_PAGE_RENDERER` | packaged renderer.mjs | Trusted built bundle path |
| `GLM_PAGE_TIMEOUT` | 5 seconds | Whole child process wall deadline |
| `GLM_PAGE_MEMORY_MB` | 96 | V8 old-space cap (64–256) |
| `GLM_PAGE_CONCURRENCY` | 2 | Simultaneous renderer processes (1–4) |

No new public URL variable is introduced. Page links are same-origin API paths.

### Availability diagnostics (`GET /api/v1/notebooks/{nb}/pages/status`)

Before spending a model call on `auto` classification or page generation, the server
probes the isolated child once per process (and re-probes after any child failure) by
launching `sandbox.py` and Node with the production permission flags and rendering a
minimal draft (`## Check\nOk.`). When a prerequisite fails, `/pages/status` reports
`available: false` with a diagnostic reason and `auto` silently chooses Markdown:

```text
[page-renderer]
  node executable     FAIL  Node.js 24 or later is required for page rendering.
  permission flags    FAIL  Node.js 24 or later is required for page rendering.
  renderer bundle     FAIL  The page renderer is not built; run make web.
  platform seccomp    FAIL  The isolated page renderer requires Linux seccomp.
  libseccomp.so.2     FAIL  The isolated page renderer requires libseccomp.
  startup probe       OK    glm-pages-1 (seccomp + --permission --jitless)
```

## Isolation and resource limits

Models never author executable HTML. Raw HTML, SVG and image markup are escaped
or rendered as code/alt text. Markdown links allow only http, https and mailto;
only the system emits local citation anchors. No file/image reader ships.

Before `render()` returns a page, the rendered `<main>` body is checked against a
fixed allow-list (`ALLOWED_ELEMENTS` in `web/packages/page-renderer/index.js`):

- **Document & prose elements:** `main`, `header`, `section`, `details`, `summary`,
  `div`, `span`, `p`, `h1`–`h6`, `blockquote`, `pre`, `code`, `strong`, `em`, `del`,
  `small`, `bdi`, `hr`, `br`, `ul`, `ol`, `li`, `dl`, `dt`, `dd`, `table`, `caption`,
  `thead`, `tbody`, `tr`, `th`, `td`, `a`, `button`, `fieldset`, `legend`, `label`,
  `input`, `figure`, `figcaption`, `aside`.
- **SVG diagram & chart elements:** `svg`, `defs`, `marker`, `g`, `path`, `rect`,
  `circle`, `polygon`, `polyline`, `line`, `text`, `title`.
- **MathML elements (Temml `trust: false`):** `math`, `annotation`, `menclose`,
  `merror`, `mfenced`, `mfrac`, `mi`, `mmultiscripts`, `mn`, `mo`, `mover`, `mpadded`,
  `mphantom`, `mprescripts`, `mroot`, `mrow`, `ms`, `mspace`, `msqrt`, `mstyle`,
  `msub`, `msubsup`, `msup`, `mtable`, `mtd`, `mtext`, `mtr`, `munder`, `munderover`,
  `none`, `semantics`.
- **Attributes:** Only the structural, ARIA, `data-*`, SVG geometry, and MathML
  attributes emitted by built-in components are allowed per tag. No `meta`, `base`,
  `link`, `script`, `iframe`, `object`, `embed`, `form`, `img`, `style` element, or
  `on*` event-handler attribute is permitted in the body. `href` is allowed only on
  `<a>` and restricted to `#cite-<n>`, `http:`, `https:`, and `mailto:`. `style`
  attributes are restricted to the CSS custom properties (`--kv-cols`, `--n`,
  `--row`, `--rows`), percentage bar offsets, SVG label font sizes/fills, and Temml
  math layout declarations. Any violation fails rendering (`ok: false`) so the caller
  shows cited Markdown instead. The document `<head>` and trailing bridge `<script>`
  are written by the renderer shell alone.

The Python launcher first applies Linux seccomp to deny socket/network syscalls,
then execs Node with `--permission --allow-fs-read=<bundle> --jitless
--disallow-code-generation-from-strings --max-old-space-size=96`. It grants no
writes, child processes, workers or addons. Node's permission model alone does
not prohibit networking, hence the seccomp layer. Environment contains no notebook
or provider secrets. CPU is capped at 5 seconds, address space at 2 GiB, open files
at 32; the separate 5-second wall deadline kills and reaps on timeout/cancellation.
The 96 MiB cap is V8 old space, not a claimed total RSS limit. Non-Linux hosts fail
closed to plain answers instead of starting a weaker renderer.

The renderer limits drafts to 64 KiB UTF-8, 8 panels, 64 blocks, 2,000 code points
per line and 40 diagram items/edges before graph layout; it checks a 1.5-second
render budget. The disposable browser worker has a 2.5-second hard deadline.
Request payloads including snapshots are limited to 2 MiB. Math is untrusted,
dimension-limited and expansion-limited. Structural failures become repair errors;
writing-style findings are warnings and never silently alter Taiwan Chinese.

## Browser CSP and bridge

A real Chromium probe (`web/packages/page-renderer/csp-probe.mjs`) proves that a
sandboxed srcdoc inherits the shell's CSP: the fixed bridge is blocked by
`script-src 'self'` and runs when its exact SHA-256 hash is also allowed. The
shell therefore allows that one generated hash and same-origin workers; it does
not permit arbitrary inline scripts. The page adds a stricter meta CSP with all
network/resource loads denied. Downloads also carry CSP in an HTTP header.

Iframes use only `sandbox="allow-scripts"`, never same-origin/top-navigation/
popups. The fixed bridge reports height and citation/link/feedback events. The
parent validates event.source, render revision, type, bounds, aliases and saved
block keys. It never trusts origin alone (the frame has an opaque origin). Link
schemes are validated again by the parent. Streaming uses two frames; the previous
page remains until the next reports its height. Completed offscreen pages are
unmounted, with height preserved. Drafts incomplete at a fence/line/panel boundary
wait for a valid prefix. No author HTML enters React via innerHTML.

## Verification

`pnpm --dir web test:pages` covers retained upstream behavior and hardening.
`pytest-disktmp uv --directory server run pytest -q tests/test_pages.py` exercises
real Oracle storage, repairs/fallback, API/export and the actual Node sandbox.
`make e2e` exercises streaming, citation navigation, feedback, frame isolation,
hostile drafts, and layouts in both themes/languages at desktop/phone sizes.
For opt-in CLI acceptance with a logged-in Codex profile:

```sh
GLM_PAGES_RUN_DIR=/absolute/run/directory pytest-disktmp uv --directory server run pytest -q -m live tests/test_pages_live.py
```

The test creates/drops its own Oracle schema and retains only HTML/message/trace
artifacts in that directory. It does not manage containers or cloud resources.
