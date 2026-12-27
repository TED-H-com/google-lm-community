"""Private per-notebook RSS. A feed token is a revocable bearer capability."""

from email.utils import format_datetime
from urllib.parse import quote
from xml.etree.ElementTree import Element, SubElement, tostring

from glm.studio.settings import StudioSettings


def feed_url(nb: str, token: str) -> str:
    base = (StudioSettings().public_url or "").strip().rstrip("/")
    return (
        f"{base}/api/v1/notebooks/{quote(nb, safe='')}/artifacts/feed.xml"
        f"?token={quote(token, safe='')}"
    )


def rss(nb: str, token: str, items: list[dict]) -> bytes:
    root = Element("rss", version="2.0")
    channel = SubElement(root, "channel")
    SubElement(channel, "title").text = f"{nb} · Studio"
    public_base = (StudioSettings().public_url or "").strip().rstrip("/")
    SubElement(channel, "link").text = public_base + f"/n/{quote(nb, safe='')}/studio"
    SubElement(channel, "description").text = "Derived audio overviews / 衍生語音總覽"
    for artifact in items:
        item = SubElement(channel, "item")
        SubElement(item, "title").text = artifact["title"]
        SubElement(item, "guid", isPermaLink="false").text = artifact["id"]
        SubElement(item, "pubDate").text = format_datetime(artifact["created_at"])
        SubElement(item, "description").text = "Derived content / 衍生內容"
        base = feed_url(nb, token).split("/feed.xml?")[0]
        SubElement(
            item,
            "enclosure",
            url=f"{base}/feed/{artifact['id']}/audio?token={quote(token, safe='')}",
            length=str(artifact["content"]["bytes"]),
            type=artifact["content"]["media_type"],
        )
    return tostring(root, encoding="utf-8", xml_declaration=True)
