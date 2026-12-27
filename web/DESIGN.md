# DESIGN.md — google-lm web

How the web application should look and why. `AGENTS.md` says how to build; this file says how it looks.
The visual language is AFFiNE's calm workspace look,
applied to a research notebook: sources on the left, conversation in the middle, notes and outputs on the
right. Token values start with the `@toeverything/theme` npm package (MPL-2.0, used unmodified as a
dependency), with the contrast overrides below shared by the editor and shell. We do not use AFFiNE's
name, logo or illustrations.

## 1. Visual theme and atmosphere

A quiet desk for reading and thinking. White reading surfaces beside light-grey side panels, hairline
borders instead of shadows, compact controls, one blue accent used for focus, selection and the single
primary action of a view. The interface is dense like a tool, never spacious like a landing page. What
makes it recognisable: numbered citation chips inside answers, the highlighted passage they jump to, and
plain-worded evidence labels. Chinese and English are equal citizens: every screen must read well in
Traditional Chinese.

## 2. Colour palette and roles

Load `@toeverything/theme/style.css`; themes switch with `<html data-theme="light|dark">`.
Application code uses only the `--glm-*` aliases below, defined once in `web/src/styles/tokens.css`.
Never write a hex value in a component.

| Alias | Source variable | Light → dark | Role |
|---|---|---|---|
| `--glm-bg` | `--affine-v2-layer-background-primary` | `#ffffff → #141414` | reading surfaces: chat, viewer, editor |
| `--glm-bg-panel` | `--affine-v2-layer-background-secondary` | `#f5f5f5 → #252525` | side panels, app background |
| `--glm-bg-overlay` | `--affine-v2-layer-background-overlayPanel` | `#ffffff → #252525` | menus, popovers, dialogs |
| `--glm-bg-hover` | `--affine-v2-layer-background-hoverOverlay` | `#0000000d → #ffffff17` | row and ghost-button hover |
| `--glm-bg-code` | `--affine-v2-layer-background-codeBlock` | `#f5f5f5 → #252525` | code, quoted passages |
| `--glm-scrim` | `--affine-v2-layer-background-modal` | `#000000b2 → #00000085` | dialog backdrop |
| `--glm-border` | `--affine-v2-layer-insideBorder-border` | `#e6e6e6 → #414141` | hairlines and dividers |
| `--glm-control-border` | contrast override | `#858585 → #6e6e6e` | control boundaries |
| `--glm-border-focus` | `--affine-v2-layer-insideBorder-primaryBorder` | `#1e96eb` | focus ring colour |
| `--glm-text` | `--affine-v2-text-primary` | `#141414 → #e6e6e6` | body |
| `--glm-text-2` | light contrast override / `--affine-v2-text-secondary` | `#696969 → #929292` | metadata, labels, placeholders |
| `--glm-text-3` | `--affine-v2-text-placeholder` | `#929292 → #7a7a7a` | placeholders, disabled only |
| `--glm-link` | `--affine-v2-text-link` | `#035f9f → #7ac8ff` | links in prose |
| `--glm-primary` | light contrast override / `--affine-v2-button-primary` | `#106db0 → #1e96eb` | accent text, links, active indicator |
| `--glm-primary-fill` | contrast override | `#127bc5` | filled primary controls with white labels |
| `--glm-on-primary` | — | `#ffffff` | text on primary |
| `--glm-icon` | `--affine-v2-icon-primary` | `#7a7a7a → #f3f3f3` | icons |
| `--glm-danger` | light contrast override / `--affine-v2-button-error` | `#ea1a1a → #c83030` | danger fill with white labels |
| `--glm-danger-text` | contrast override | `#d11414 → #db6868` | destructive text, errors, danger control boundaries |
| `--glm-bg-danger` / `-success` / `-warning` / `-processing` | `--affine-v2-layer-background-error` … | `#fff1f1`, `#f1fdf4`, `#fff7ee`, `#eef2ff` → `#460606`, `#1c3027`, `#321a04`, `#002742` | status backgrounds |

Additions that AFFiNE has no token for (define them in `tokens.css` from theme variables):

| Alias | Value | Role |
|---|---|---|
| `--glm-cite-bg` / `--glm-cite-bg-active` | `--affine-v2-block-footnote-numberBg` (`#e6e6e6 → #565656`) / `--glm-primary-fill` | citation chip, and the chip whose passage is open |
| `--glm-highlight` | `--affine-v2-text-highlight-bg-yellow` (`#fff9b6 → #321a04`) | the cited range in the source viewer |
| `--glm-highlight-bar` | `--affine-v2-chip-tag-yellow` (`#facc15`) | 2px bar beside the cited block |
| `--glm-derived-bg` | `--affine-v2-chip-label-purple` (`#ede9ff → #25136d`) | "derived" label (content a model wrote) |
| `--glm-kind-*` | `--affine-v2-icon-fileIconColors-{blue,green,red,yellow,purple,magenta}` | source-kind icon tint: web, sheet, PDF, slides, note, media |
| `--glm-usage-*` | `--affine-v2-chip-tag-{blue,green,purple,orange,teal,grey}` | storage bar: raw files, text, vectors, indexes, models, other |

Status is never colour alone: every status has an icon or a word next to it.

Meaningful text and icons meet WCAG AA: text under 18px (or under 14px bold) has contrast
at least 4.5:1; larger text, icons, and control boundaries at least 3:1. Disabled controls are exempt.
Small primary/accent/link, secondary and danger text must meet 4.5:1 on `--glm-bg`,
`--glm-bg-panel`, `--glm-bg-overlay` and `--glm-bg-code` in both themes; the light text overrides
also meet it on the audit's darker `#e9e9e9` reference surface. White labels on primary and danger
fills meet 4.5:1. Use the fill tokens only for fills, and the text tokens for text.
The boot fallback repeats these tokens inline so it remains readable before styles load.

Answer pages (`web/packages/page-renderer/`) are standalone documents with their own small palette.
Their workspace and paper styling uses custom properties bundled from the package’s `tokens.css` and `page.css`.

## 3. Typography

```
--glm-font: 'Inter', 'Source Sans 3', -apple-system, BlinkMacSystemFont, 'Segoe UI',
            'PingFang TC', 'Microsoft JhengHei', 'Noto Sans TC', 'Noto Sans CJK TC', sans-serif;
--glm-font-mono: 'Source Code Pro', 'IBM Plex Mono', ui-monospace, Menlo, Consolas,
            'Noto Sans Mono CJK TC', monospace;
```

Inter and Source Code Pro are self-hosted from the theme package's unmodified font files;
`src/styles/fonts.css` loads only their normal variable faces (weights 100–900).
nothing loads from a CDN. Chinese falls to the system's Traditional Chinese face, so the stack names TC
fonts explicitly and `<html lang>` follows the UI language (`zh-Hant` / `en`).

| Role | Size / line height / weight |
|---|---|
| Caption, chip, small button | 12 / 20 / 500 |
| UI text: lists, menus, forms, tabs | 14 / 22 / 400 (500 for the selected item) |
| Reading text: answers, source text, notes | 15 / 1.75 / 400 |
| Section title, dialog title | 18 / 26 / 600 |
| Page title | 22 / 30 / 600 |
| Code | 13 / 20 mono |

At most four sizes on one screen. Numbers in tables, meters and timestamps use `font-variant-numeric:
tabular-nums`. Do not add manual spaces between Chinese and Latin text; do not letter-space Chinese.
Truncate with an ellipsis or a 2-line clamp, never by shrinking type.

## 4. Components

- **Button** — radius 8, gap 4, icon 16. Heights: 28 (default; padding 4×12; 12px/500), 32 (form
  footers and dialogs; 14px), 40 (only the sign-in button and the one call to action of a phone
  screen). Variants: `primary` (filled `--glm-primary-fill`, one per view or independent section), `secondary` (surface with
  hairline border), `plain` (no border; hover `--glm-bg-hover`), `danger`. Disabled is opacity .5.
  Focus-visible ring: `0 0 0 2px rgba(30,150,235,.30)`. Never full-width on desktop.
  An independent section is a card or form with its own submit; never give one section two primary actions.
  In the three-panel workspace, the conversation's Ask is the only primary; panel actions such as
  New note are secondary. In Settings, each independent section's own submit may be primary.
- **Icon button** — 24 or 28 square, radius 4, icon 16 or 20, always with a tooltip and `aria-label`.
- **Input / textarea / select** — height 32 (28 in dense toolbars, 40 and 16px text on phones), radius
  8, hairline border, focus ring as above. The chat composer is the exception: radius 12, grows to 8 lines.
- **Menu / popover** — min-width 180, radius 8, padding 8, overlay background, menu shadow; items 14px,
  padding 4, radius 4, gap 8, hover `--glm-bg-hover`.
- **Dialog** — radius 12, padding 20×24, title 18/600, body line height 1.6; widths 480 or 640;
  backdrop `--glm-scrim`; opens with opacity + `scale(.96)` in 150 ms.
- **Tooltip** — 14px (12px for shortcuts), padding 5×12, radius 4, max-width 280.
- **Tabs / segmented control** — tabs: 14px/500, padding 6×4, 2px indicator in `--glm-primary`;
  segmented: container radius 8 padding 4, items 12px/600 padding 4×8.
- **Switch** — pill; on = `--glm-primary`.
- **List row** (sources, notes, threads, jobs) — min-height 30 for one line, 52 for two; radius 4;
  padding 4×8; hover overlay; selected = `--glm-bg-hover` plus 500 weight. Leading 20px kind icon,
  trailing actions appear on hover/focus and are always reachable by keyboard.
- **Status chip** — 12px/500, height 20, radius 4, padding 0×6, icon + word: 處理中 / 失敗 / 待處理.
  A ready source shows no chip. Progress is a 2px bar under the row plus a percentage in words.
- **Provenance label** — `衍生` / `Derived` chip on `--glm-derived-bg` wherever model-written content
  is listed or cited; original content carries no label.
- **Citation chip** — inline, min-width 16, height 16, radius 8, 11px/600 tabular, margin 0 2px,
  `--glm-cite-bg`; hover and active `--glm-primary-fill` with white text (150 ms). Hover/focus opens a
  popover (max-width 360): quoted text on `--glm-bg-code` with a 2px left bar, source title, page or
  heading, provenance label. Click opens the source viewer at the range.
- **Evidence label** — under an answer, icon + words: 已引用原始來源, 部分依據
  (warning), 來源中找不到 (neutral panel background). When not grounded, the "what was missing" sentence
  follows in secondary text.
- **Message** — user turns are right-aligned bubbles on `--glm-bg-panel`, radius 12, max 80% width;
  answers are plain text on the surface with no bubble, full reading width (max 800).
- **Storage bar** — one 8px stacked bar (radius 4) with a legend listing each category's name, bytes
  and percentage; the unused part is `--glm-bg-panel`.
- **Empty state** — centred column, gap 16: one 15px/500 line, one 14px secondary line (max-width
  300), one or two buttons. No illustration, no emoji.
- **Toast** — bottom right, radius 8, padding 16, hairline + light shadow; errors stay until dismissed.
- **Skeleton** — `--glm-border` blocks, pulse 2 s; shown after 150 ms, never for less than 300 ms.

## 5. Layout

Fixed-viewport application: `html`, `body`, `#app` are 100% high and each region scrolls by itself.

```
┌────────────┬───────────────────────────────────────┬──────────────┐
│ Sources    │ header 52 (title · scope · model)     │ Notes / etc. │
│ 248–480    ├───────────────────────────────────────┤ 320–640      │
│ panel bg   │ conversation, reading column ≤ 800    │ panel bg     │
│ header 52  │ composer pinned to the bottom         │ header 52    │
└────────────┴───────────────────────────────────────┴──────────────┘
```

- Spacing scale: 4, 8, 12, 16, 24, 32. Related things 4–8 apart, groups 16–24.
- Radius scale: 4 (rows, icon buttons, chips), 8 (buttons, inputs, menus, cards), 12 (dialogs, composer,
  preview panels). Nothing else.
- Panel headers are 52 high with 16 horizontal padding; panels are separated by a 0.5–1px hairline, not
  by gaps or shadows. Both side panels resize by dragging and collapse to nothing (toggle in the header,
  `Mod+/` for the left one).
- The source viewer replaces the conversation's neighbour, not the conversation: on wide screens it
  opens in the right panel (or as a centred preview: 90% of the viewport, max-width 1248, radius 12);
  the conversation stays visible so the reader can go back and forth.
- Text columns: answers ≤ 800, source text and notes ≤ 944 with 24–96 side padding depending on width.
- The notebook list is a grid of equal cards (min 280, radius 8, hairline, padding 16); no nested cards.

## 6. Depth and elevation

| Level | Token (from the theme) | Use |
|---|---|---|
| 0 | hairline `--glm-border` | panels, cards, rows — the default |
| 1 | `--affine-shadow-1` | toasts, floating buttons |
| 2 | `--affine-menu-shadow` | menus, popovers, citation popover |
| 3 | `--affine-popover-shadow` | dialogs, floating side panel on narrow screens |
| 4 | `--affine-cmd-shadow` | the command palette only |

## 7. Do and don't

- Do keep one primary button per view or independent section as defined in §4; everything else is secondary or plain.
- Do show state: hover, focus-visible, disabled, loading, empty, error — for every interactive thing.
- Do keep answers readable: 15px, 1.75 line height, real tables and code blocks, citations inline.
- Do write interface text in plain words, in both languages; Taiwan usage for Chinese (資料庫、來源、
  筆記本、設定、檔案、網址), never Mainland terms (数据库、文件夹、设置).
- Don't use gradients, glows, glass blur, drop shadows on cards, or coloured section backgrounds.
- Don't use emoji as icons or decoration (a notebook's own icon chosen by its owner is content).
- Don't invent sizes, colours, radii or shadows; add a token here first.
- Don't centre a big hero on an application screen; start with the content.
- Don't put cards inside cards, or pill-shape things that are not switches or citation chips.
- Don't animate layout for more than 230 ms, bounce, or slide long distances; honour
  `prefers-reduced-motion`.

Motion reference: small controls 150–200 ms, panels 230 ms, `cubic-bezier(.42,0,.58,1)`; entrances are
opacity plus `scale(.96)` or a 10px offset.

## 8. Responsive behaviour

| Width | Layout |
|---|---|
| ≥ 1280 | three panels |
| 768–1279 | conversation plus one docked side panel; the right panel is docked by default |
| < 768 | one panel at a time with a bottom tab bar (來源 · 對話 · 筆記); dialogs become full-height sheets; inputs 40 high with 16px text; tap targets ≥ 44 |

Nothing scrolls horizontally at 390, 768 or 1440. Tables inside answers scroll inside their own box.

At 768–1279, Toggle sources and `Mod+/` always open the sources panel floating over the content,
with the level-3 shadow, above popovers. The same toggle, Escape, or a click outside dismisses it.
A citation popover closes when its citation opens the source viewer, so it never covers the viewer.

## 9. Agent prompt guide

Quick reference: surfaces `--glm-bg` / `--glm-bg-panel`; text `--glm-text` / `--glm-text-2`; border
`--glm-border`; accent `--glm-primary`; radius 4 / 8 / 12; spacing 4 / 8 / 12 / 16 / 24; type 12 / 14 /
15 / 18 / 22; header 52; control heights 28 / 32 / 40. Icons come from `@blocksuite/icons/rc` (24px
viewBox, shown at 16 or 20); primitives from Radix; toasts from `sonner`.

Example prompts:

1. "A source row: 20px kind icon tinted with `--glm-kind-*`, title 14px clamped to one line, second line
   12px `--glm-text-2` with origin host and relative time, a trailing switch 'include in answers', and a
   status chip only when the source is not ready."
2. "An answer block: 15px/1.75 Markdown on `--glm-bg`, citation chips inline, below it an evidence label,
   then up to three follow-up chips (secondary buttons, 28 high), then plain icon buttons: copy, save as
   note, retry."
3. "The source viewer: header 52 with title, version select and 'open original'; body is the extracted
   text at 15px/1.75, max-width 944; the cited range has `--glm-highlight` and its block a 2px
   `--glm-highlight-bar`; it scrolls into view centred."
4. "The storage card in settings: '3.2 GB of 20 GB used' in 18px/600, the stacked 8px bar, a six-row
   legend with tabular numbers."

## 10. Implementation tokens

`tokens.css` also names the existing numeric scale: `--glm-s1` through `--glm-s8`
(4, 8, 12, 16, 24, 32 px), `--glm-r1/r2/r3` (4/8/12 px),
`--glm-caption/ui/reading/section/title/code` (12/14/15/18/22/13 px),
`--glm-control/form-control/phone-control/touch/header` (28/32/40/44/52 px).
`--glm-phone-text:16px` names the existing phone input text size. Replaced form controls use
a 44px hit box (at least the 40px phone control height); compact buttons and inline links keep
their visual size and extend their hit area with a transparent generated box.
Layout tokens are `--glm-source-width:280px`, `--glm-right-width:360px`,
`--glm-page-width:1120px`, `--glm-reading-width:800px`, `--glm-settings-width:944px`,
`--glm-signin-width:400px`, `--glm-dialog-width:480px`, `--glm-popover-width:360px`.
A citation is 16px with 11px text; a meter is 8px and a progress line is 2px.
The desktop app header is 52px. The phone app header stays at 52px with notebook title, back and one menu; workspace
navigation uses a 52px bottom bar. Forms and dialogs use the scale above.

The published 1.1.23 package contains all the documented color variables and
`data-theme` selectors. `--glm-on-primary` aliases `--affine-v2-layer-pureWhite`.
The focus ring uses the documented accent at 30% opacity via `color-mix`.
Dynamic widths and percentages are presentation only; no content is persisted in CSS.

Source viewer line styling preserves every stored character: heading lines use the section type scale,
code/table lines use the mono face and their own horizontal scroll, and list continuation lines align
with a hanging indent. Citation highlights explicitly inherit `--glm-text` in both themes.
