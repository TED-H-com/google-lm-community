"""Bounded RSS, Atom, JSON Feed and sitemap parsing, with no XML entities/DTDs."""

import json
from urllib.parse import urljoin, urlsplit

from glm.ingest.fetch import canonical_url
from glm.ingest.xml import parse_xml
from glm.learn.search import SearchItem


def parse_feed(
    data: bytes,
    base: str,
    limit: int,
    *,
    sitemap: bool = False,
    prefix: str | None = None,
    offset: int = 0,
) -> tuple[list[SearchItem], int, int]:
    scope = urlsplit(canonical_url(prefix)) if prefix else None

    def in_scope(canon: str) -> bool:
        if scope is None:
            return True
        u = urlsplit(canon)
        return (u.scheme, u.netloc) == (scope.scheme, scope.netloc) and u.path.startswith(
            scope.path
        )

    skipped = 0
    values: list[SearchItem] = []
    seen_urls: set[str] = set()
    seen_ids: set[str] = set()

    if not sitemap and data.lstrip().startswith(b"{"):
        parsed = json.loads(data)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
            raise ValueError("JSON feed needs an items list")
        for item in parsed.get("items", []):
            if len(values) >= limit:
                break
            if not isinstance(item, dict):
                skipped += 1
                continue
            url = item.get("url") or item.get("external_url")
            if not url:
                continue
            try:
                canon = canonical_url(urljoin(base, str(url)))
            except Exception:
                skipped += 1
                continue
            if not in_scope(canon):
                continue
            entry_id = str(item.get("id") or "").strip()[:1000] or None
            if canon in seen_urls or (entry_id and entry_id in seen_ids):
                continue
            seen_urls.add(canon)
            if entry_id:
                seen_ids.add(entry_id)
            values.append(
                SearchItem(
                    url=canon,
                    title=str(item.get("title", ""))[:1000],
                    snippet=str(item.get("summary", item.get("content_text", "")))[:8000],
                    entry_id=entry_id,
                )
            )
        return values, 0, skipped

    try:
        root = parse_xml(data)
    except SyntaxError as exc:
        raise ValueError("Feed or sitemap is not valid XML") from exc

    if sitemap:
        if root.tag.split("}")[-1] != "urlset":
            raise ValueError("Use a URL sitemap, not an unbounded sitemap index")
        with_lastmod: list[tuple[str, str]] = []
        without_lastmod: list[str] = []
        for url_node in root.xpath("./*[local-name()='url']"):
            loc_nodes = url_node.xpath("./*[local-name()='loc']")
            if not loc_nodes or not (loc_nodes[0].text or "").strip():
                continue
            try:
                canon = canonical_url(urljoin(base, (loc_nodes[0].text or "").strip()))
            except Exception:
                skipped += 1
                continue
            if not in_scope(canon) or canon in seen_urls:
                continue
            seen_urls.add(canon)
            lm_nodes = url_node.xpath("./*[local-name()='lastmod']")
            lastmod = (lm_nodes[0].text or "").strip() if lm_nodes else ""
            if lastmod:
                with_lastmod.append((canon, lastmod))
            else:
                without_lastmod.append(canon)
        with_lastmod.sort(key=lambda pair: pair[1], reverse=True)
        ordered = [u for u, _ in with_lastmod] + without_lastmod
        if not ordered:
            return [], 0, skipped
        if len(ordered) > limit:
            start = offset if 0 <= offset < len(ordered) else 0
            selected = (ordered[start:] + ordered[:start])[:limit]
            next_offset = (start + limit) % len(ordered)
        else:
            selected = ordered
            next_offset = 0
        return [SearchItem(url=u) for u in selected], next_offset, skipped

    if root.tag.split("}")[-1] not in {"rss", "feed", "RDF"}:
        raise ValueError("Address returned XML that is not an RSS or Atom feed")
    for node in root.xpath("//*[local-name()='item' or local-name()='entry']"):
        if len(values) >= limit:
            break
        links = node.xpath("./*[local-name()='link']")
        url = next(
            (
                n.get("href") or n.text
                for n in links
                if n.get("rel", "alternate") == "alternate" and (n.get("href") or n.text)
            ),
            None,
        )
        if not url:
            continue
        try:
            canon = canonical_url(urljoin(base, url.strip()))
        except Exception:
            skipped += 1
            continue
        if not in_scope(canon):
            continue

        def value(names: set[str], node=node) -> str:
            return next(
                (
                    "".join(n.itertext())
                    for n in node
                    if isinstance(n.tag, str) and n.tag.split("}")[-1] in names
                ),
                "",
            )

        entry_id = value({"guid", "id"}).strip()[:1000] or None
        if canon in seen_urls or (entry_id and entry_id in seen_ids):
            continue
        seen_urls.add(canon)
        if entry_id:
            seen_ids.add(entry_id)
        values.append(
            SearchItem(
                url=canon,
                title=value({"title"})[:1000],
                snippet=value({"description", "summary", "content"})[:8000],
                entry_id=entry_id,
            )
        )
    return values, 0, skipped


def entries(
    data: bytes,
    base: str,
    limit: int,
    *,
    sitemap: bool = False,
    prefix: str | None = None,
    offset: int = 0,
) -> list[SearchItem]:
    items, _, _ = parse_feed(data, base, limit, sitemap=sitemap, prefix=prefix, offset=offset)
    return items
