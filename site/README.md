# Project page · 專案說明頁

[繁體中文](https://ted-h-com.github.io/google-lm-community/) · [English](https://ted-h-com.github.io/google-lm-community/en/) · [Design notes](DESIGN.md)

Build from the repository root with Python 3.10 or later. Choose an empty directory on disk outside the checkout.

在專案根目錄執行。輸出到專案外的磁碟資料夾。網頁展示不需要 Oracle、模型、憑證或雲端帳戶。

```sh
preview=$(mktemp -d "$HOME/glm-pages-XXXXXXXX")
python3 site/build.py --out "$preview"
python3 -m http.server 18784 --bind 127.0.0.1 --directory "$preview"
```

Install the web project's dependencies with `pnpm --dir web install --frozen-lockfile` and Chromium with `pnpm --dir web exec playwright install chromium` if needed. In another terminal run the optional browser checks against the preview or the public site. Use a disk-backed temporary directory.

在另一個終端機執行瀏覽器測試，檢查繁中、英文、明暗模式、三種寬度、六段引文、圖集、指令和導覽。

```sh
mkdir -p "$HOME/agent-work/tmp"
TMPDIR="$HOME/agent-work/tmp" node site/check.mjs
TMPDIR="$HOME/agent-work/tmp" node site/check.mjs https://ted-h-com.github.io/google-lm-community/
```

Stop the local server with Ctrl+C and remove your temporary preview directory when finished.

## Maintaining the page

- Write short translations side by side as `{{繁中|English}}` in `index.html.in`. The builder escapes them as text. Python's string template fills in per-language URLs and generated elements. Use relative paths for Pages project subdirectories.
- Each entry in `QUOTES` selects a range of sentences from the actual quickstart Markdown file. Character positions shown to readers count from one and include both endpoints. When changing the samples, confirm that all prepared answers are still supported.
- The Lake walks views in `docs/images` show a running quickstart. The Studio library and quiz screenshots are from the public web app's Urban cooling fixtures. Use synthetic data for all captures.
- `assets/display.woff2` contains only the Chinese heading characters from Noto Serif CJK TC Black 2.003. See [OFL.txt](assets/OFL.txt). Refresh the subset when changing headings. The two 1200×630 social previews are captures of the cover for sharing.
- GitHub Actions tests the generated file tree on pull requests. Only the build output from the main branch is published. Keep credentials, test fixtures and scratch files outside the output.
