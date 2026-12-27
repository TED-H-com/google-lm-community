"""Build the bilingual GitHub Pages tree using only Python's standard library."""

import argparse
import html
import re
import shutil
from html.parser import HTMLParser
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPO = "https://github.com/TED-H-com/google-lm-community"
BASE = "https://ted-h-com.github.io/google-lm-community/"
LANGUAGES = {"zh-Hant": "", "en": "en/"}
# The preview and question citations use the exact same documents as ./quickstart.
# Each key maps to a filename and a contiguous selection of complete sentences.
QUOTES = {
    "bird": ("bird-hide", 1, 2),
    "first": ("lakeside-shuttle", 0, 1),
    "trail": ("willow-loop", 0, 1),
    "gate": ("willow-loop", 1, 2),
    "time": ("willow-loop", 2, 3),
    "return": ("lakeside-shuttle", 1, 3),
}
PICTURES = ("workspace", "library", "quiz")


def evidence(lang: str) -> tuple[str, str]:
    zh = lang == "zh-Hant"
    hero = ""
    passages = []
    for key, (name, start, stop) in QUOTES.items():
        file = Path(f"examples/quickstart/{name}.md")
        raw = (ROOT / file).read_text(encoding="utf-8")
        heading, english, chinese = raw.strip().split("\n\n")
        title = html.escape(heading.removeprefix("# ").split(" · ")[int(zh)])
        text = chinese if zh else english
        sentences = re.split(r"(?<=。)" if zh else r"(?<=\.) ", text)
        sentences = [s for s in sentences if s]
        quote = ("" if zh else " ").join(sentences[start:stop])
        if len(sentences) < stop or not quote or quote not in text:
            raise ValueError(f"Review the quotation in {file}")
        left, _, right = text.partition(quote)
        first = raw.index(text) + len(left)
        last = first + len(quote)
        if raw[first:last] != quote:
            raise ValueError(f"Incorrect range for {key}")
        line = raw[:first].count("\n") + 1
        if key == "bird":
            hero = html.escape(quote)
        where = f"第 {first + 1}–{last} 字元" if zh else f"Characters {first + 1}–{last}"
        version = "第 1 版" if zh else "Version 1"
        link = "查看範例檔" if zh else "View sample file"
        marked = f"{html.escape(left)}<mark>{html.escape(quote)}</mark>{html.escape(right)}"
        passages.append(f"""
        <article id="source-{key}" class="document" tabindex="-1">
          <header><svg class="ico" aria-hidden="true"><use href="#file"/></svg>
            <strong>{title}</strong><span>{version}</span></header>
          <blockquote lang="{lang}">{marked}</blockquote>
          <footer><span>{where}</span>
            <a href="{REPO}/blob/main/{file}?plain=1#L{line}">{link} ↗</a></footer>
        </article>""")
    return hero, "".join(passages)


def gallery(lang: str) -> str:
    zh = lang == "zh-Hant"
    labels = (
        ("湖畔漫步 · 本機試用畫面", "Lake walks · Local quickstart"),
        ("工作室 · 都市降溫示範資料", "Studio · Urban cooling sample data"),
        ("測驗解析 · 都市降溫示範資料", "Quiz feedback · Urban cooling sample data"),
    )
    descriptions = (
        (
            "步道距離的回答與標亮的原文並排顯示。",
            "The trail distance beside the highlighted passage.",
        ),
        (
            "工作室列出心智圖、比較表、測驗等產出選項。",
            "Studio offers mind maps, tables, quizzes and other formats.",
        ),
        ("答題後，測驗提供解析和支持答案的引文。", "Quiz feedback includes a cited explanation."),
    )
    zoom = "放大畫面" if zh else "Enlarge"
    output = []
    idx = 0 if zh else 1
    for name, label, alt in zip(PICTURES, labels, descriptions, strict=True):
        src = ("./" if zh else "../") + f"assets/{name}-{lang}.png"
        output.append(f"""
            <figure id="screen-{name}">
              <a href="{src}" class="zoom" aria-label="{zoom} · {label[idx]}">
                <img src="{src}" width="1440" height="850" loading="lazy" alt="{alt[idx]}">
                <span><svg class="ico" aria-hidden="true"><use href="#zoom"/></svg>{zoom}</span>
              </a>
              <figcaption>{label[idx]}</figcaption>
            </figure>""")
    return "".join(output)


def render(lang: str) -> str:
    zh = lang == "zh-Hant"
    cover, passages = evidence(lang)
    # Keep short bilingual strings side by side in the template. They are plain text.
    source = (HERE / "index.html.in").read_text(encoding="utf-8")
    local = re.sub(
        r"\{\{([^{}|]+)\|([^{}|]+)\}\}", lambda m: html.escape(m[1 if zh else 2]), source
    )
    if "{{" in local:
        raise ValueError("Untranslated string")
    return Template(local).substitute(
        lang=lang,
        altlang="en" if zh else "zh-Hant",
        other="./en/" if zh else "../",
        root="./" if zh else "../",
        path=LANGUAGES[lang],
        base=BASE,
        repo=REPO,
        blob=REPO + "/blob/main/",
        zhdoc=".zh-TW" if zh else "",
        screens=gallery(lang),
        copy=(
            '<button class="copy js-only"><svg class="ico" aria-hidden="true">'
            '<use href="#copy"/></svg>' + ("複製" if zh else "Copy") + "</button>"
        ),
        font=(
            '<link rel="preload" as="font" type="font/woff2" crossorigin '
            'href="./assets/display.woff2">'
            if zh
            else ""
        ),
        quote=cover,
        sources=passages,
    )


class Check(HTMLParser):
    """Check each page as the browser will see it, including relative paths under /en/."""

    def __init__(self, page: Path, out: Path) -> None:
        super().__init__()
        self.page, self.out = page, out
        self.ids: set[str] = set()
        self.targets: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if key := values.get("id"):
            if key in self.ids:
                raise ValueError(f"Duplicate ID {key}")
            self.ids.add(key)
        for attr in ("aria-controls", "aria-labelledby"):
            self.targets.update((values.get(attr) or "").split())
        for attr in ("src", "href"):
            if not (link := values.get(attr)):
                continue
            if link.startswith(REPO + "/blob/main/"):
                file = ROOT / urlsplit(link).path.split("/blob/main/")[1]
                if not file.is_file():
                    raise FileNotFoundError(file)
            parsed = urlsplit(link)
            if parsed.scheme or parsed.netloc:
                continue
            if not parsed.path and parsed.fragment:
                self.targets.add(parsed.fragment)
            elif parsed.path:
                target = (self.page.parent / parsed.path).resolve()
                if target.is_dir():
                    target = target / "index.html"
                if not target.is_relative_to(self.out) or not target.is_file():
                    raise FileNotFoundError(target)


def build(out: Path) -> None:
    if out.exists() and any(out.iterdir()):
        raise ValueError("Choose a new or empty output folder")
    assets = out / "assets"
    assets.mkdir(parents=True)
    files = ["book.svg", "lake.webp", "display.woff2", "OFL.txt", "theme.js", "site.js", "site.css"]
    for lang in LANGUAGES:
        files.extend(f"{name}-{lang}.png" for name in PICTURES[1:])
        files.append(f"share-{lang}.jpg")
        shutil.copyfile(
            ROOT / f"docs/images/workspace-{lang}.png", assets / f"workspace-{lang}.png"
        )
    for file in files:
        shutil.copyfile(HERE / "assets" / file, assets / file)
    shutil.copyfile(ROOT / "web/src/styles/tokens.css", assets / "tokens.css")
    for lang, folder in LANGUAGES.items():
        page = out / folder / "index.html"
        page.parent.mkdir(exist_ok=True)
        page.write_text(render(lang), encoding="utf-8")
    for folder in LANGUAGES.values():
        page = out / folder / "index.html"
        check = Check(page, out)
        check.feed(page.read_text(encoding="utf-8"))
        check.close()
        if missing := check.targets - check.ids:
            raise ValueError(f"Missing targets in {page}: {missing}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    build(parser.parse_args().out.resolve())
