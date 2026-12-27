"""Main-content extraction with a conservative coverage/structure fallback."""

import json
import re
from typing import Any

from bs4 import BeautifulSoup, Tag
from markdownify import markdownify
from readability import Document
from readability.readability import Unparseable

BOILERPLATE = re.compile(
    r"(?:^|[-_\s])(?:cookie|consent|sidebar|related|recommended|comments?)(?:$|[-_\s])", re.I
)


def metadata(soup: BeautifulSoup) -> dict[str, Any]:
    values: dict[str, str] = {}
    for node in soup.find_all("meta"):
        key = node.get("property") or node.get("name")
        value = node.get("content")
        if isinstance(key, str) and isinstance(value, str):
            values[key.lower()] = value
    result: dict[str, Any] = {}
    for key, aliases in {
        "title": ("og:title", "twitter:title"),
        "author": ("author", "article:author"),
        "site_name": ("og:site_name", "application-name"),
        "published_at": ("article:published_time", "date", "datepublished", "pubdate"),
        "language": ("language", "content-language", "og:locale"),
    }.items():
        for alias in aliases:
            if values.get(alias):
                result[key] = values[alias]
                break
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            pending = [json.loads(script.get_text())]
        except (ValueError, TypeError):
            continue
        for _ in range(1000):
            if not pending:
                break
            item = pending.pop()
            if isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, dict):
                if "@graph" in item:
                    pending.append(item["@graph"])
                for key, field in {
                    "title": "headline",
                    "author": "author",
                    "site_name": "publisher",
                    "published_at": "datePublished",
                    "language": "inLanguage",
                }.items():
                    value = item.get(field)
                    if isinstance(value, list):
                        value = ", ".join(
                            v.get("name", "") if isinstance(v, dict) else str(v) for v in value
                        )
                    if isinstance(value, dict):
                        value = value.get("name")
                    if isinstance(value, str) and value:
                        result.setdefault(key, value)
    title = soup.find("title")
    if "title" not in result and title and title.get_text(" ", strip=True):
        result["title"] = title.get_text(" ", strip=True)
    author = soup.select_one("[rel~=author]")
    if "author" not in result and author:
        result["author"] = author.get_text(" ", strip=True)
    date = soup.find("time")
    if "published_at" not in result and date:
        result["published_at"] = date.get("datetime") or date.get_text(" ", strip=True)
    if soup.html and soup.html.get("lang"):
        result["language"] = soup.html["lang"]
    return result


def main_content(text: str) -> tuple[str, dict[str, Any]]:
    soup = BeautifulSoup(text, "html.parser")
    info = metadata(soup)
    forum = bool(soup.select_one('[itemtype*="DiscussionForumPosting"]'))
    for node in soup.select(
        "script,style,nav,footer,header,aside,form,noscript,[role=navigation],[aria-hidden=true]"
    ):
        if node.name == "header" and (node.find_parent("article") or node.find_parent("main")):
            continue
        node.decompose()
    for node in list(soup.find_all(True)):
        if not node.attrs:  # a parent may already have been removed
            continue
        classes = node.get("class") or ""
        labels = (
            str(node.get("id", ""))
            + " "
            + (" ".join(classes) if isinstance(classes, list) else classes)
        )
        if BOILERPLATE.search(labels) and not (forum and re.search("comment", labels, re.I)):
            node.decompose()
    body = soup.body or soup
    whole = str(body)
    # Feed decoded Unicode, avoiding readability's independent charset guesses.
    try:
        article = BeautifulSoup(Document(whole).summary(html_partial=True), "html.parser")
    except (ValueError, TypeError, Unparseable):
        article = BeautifulSoup("", "html.parser")
    coverage = len(article.get_text(" ", strip=True)) / max(1, len(body.get_text(" ", strip=True)))
    # Readability can discard documentation code/tables or siblings in an article
    # index. In those cases use all cleaned evidence, including the missing units.
    selected_text = article.get_text(" ", strip=True)
    loses_structure = any(
        node.get_text(" ", strip=True) not in selected_text
        for node in body.select("pre,table,ul,ol,h1,h2,h3,h4,h5,h6,a")
    )
    articles = body.find_all("article")
    loses_article = len(articles) > 1 and any(
        node.get_text(" ", strip=True) not in article.get_text(" ", strip=True) for node in articles
    )
    selected: Tag | BeautifulSoup = (
        body if coverage < 0.6 or loses_structure or loses_article else article
    )
    info["extraction"] = {
        "method": "html",
        "model": None,
        "extractor": "cleaned_page" if selected is body else "readability",
    }
    # A code language is useful context, but code contents are never synthesized.
    markdown = markdownify(str(selected), heading_style="ATX", bullets="-", strip=["img"])
    return markdown, info
