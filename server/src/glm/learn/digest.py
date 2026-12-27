"""Cited daily synthesis with a deterministic operational report when a model is unavailable."""

import asyncio
import re
import string
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from glm.dto import SourceCreate, now
from glm.ingest import service as ingest
from glm.jobs.registry import discover
from glm.learn.model import generate, item_failure
from glm.learn.runtime import Runtime
from glm.learn.settings import LearnSettings
from glm.notes.links import passage_url
from glm.store import jobs, learn, learn_content


def checked_digest(raw: dict[str, Any], passages: list[dict[str, Any]]) -> dict[str, Any]:
    statements = raw.get("statements")
    if not isinstance(statements, list) or not 1 <= len(statements) <= 8:
        raise ValueError("Digest needs one to eight cited statements")
    allowed = {p["ref"] for p in passages}
    for statement in statements:
        if not isinstance(statement, dict):
            raise ValueError("Digest statement must be an object")
        text, refs = statement.get("text"), statement.get("references")
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text) > 1500
            or not isinstance(refs, list)
            or not refs
            or any(type(ref) is not int or ref not in allowed for ref in refs)
        ):
            raise ValueError("Every digest statement must cite supplied original passages")
    return {"statements": statements}


async def synthesis(runtime: Runtime, changes: list[dict[str, Any]]) -> str:
    passages = []
    for change in changes[:12]:
        if change["char_end"] <= change["char_start"]:
            continue
        passages.append(
            {
                "ref": len(passages) + 1,
                "source_id": change["id"],
                "title": change["title"],
                "version": change["version"],
                "char_start": change["char_start"],
                "char_end": change["char_end"],
                "text": change["quote"],
                "change": "added" if change["version"] == 1 else "updated",
            }
        )
        if change.get("previous"):
            passages.append(
                {
                    "ref": len(passages) + 1,
                    "source_id": change["id"],
                    "title": change["title"],
                    "change": "previous",
                    **change["previous"],
                }
            )
    if not passages:
        return ""
    raw = await generate(
        runtime,
        "digest-synthesis",
        "digest",
        {"passages": passages},
        output_tokens=1600,
        validate=lambda raw: checked_digest(raw, passages),
    )
    lines = ["## 今日重點" if runtime.policy.language == "zh-Hant" else "## What changed", ""]
    for statement in raw["statements"]:
        links = []
        for ref in dict.fromkeys(statement["references"]):
            p = passages[ref - 1]
            url = passage_url(
                runtime.ctx.slug, p["source_id"], p["version"], p["char_start"], p["char_end"]
            )
            links.append(f"[{ref}]({url})")
        lines.append("- " + markdown_text(statement["text"]) + " " + " ".join(links))
    return "\n".join(lines) + "\n\n"


def markdown_text(value: str) -> str:
    """Preserve visible text, including addresses that GFM would otherwise linkify.

    GFM can recognize addresses after backslash/entity decoding. Code spans protect
    addresses without inserting invisible characters or changing their copied text.
    Their delimiter must be longer than any backtick run in the outside text.
    """
    value = " ".join(value.split())
    address = re.compile(
        r"(?:[a-z][a-z0-9+.-]*:[^\s]+|www\.[^\s]+|[^\s<>@]+@[^\s<>@]+)",
        re.IGNORECASE,
    )
    escaped = {ord(char): "\\" + char for char in string.punctuation}
    parts = []
    end = 0
    for match in address.finditer(value):
        parts.append(value[end : match.start()].translate(escaped))
        literal = match.group()
        width = max((len(run) for run in re.findall(r"`+", literal)), default=0) + 1
        fence = "`" * width
        # CommonMark removes one padding space at each side of nonblank code spans.
        parts.append(f"{fence} {literal} {fence}")
        end = match.end()
    parts.append(value[end:].translate(escaped))
    return "".join(parts)


def render(
    language: str,
    date: str,
    report: dict[str, Any],
    changes: list[dict[str, Any]],
    inbox: int,
    gaps: int,
    slug: str,
) -> tuple[str, str]:
    zh = language == "zh-Hant"
    title = ("每日摘要 · " if zh else "Daily digest · ") + date
    lines = [
        "# " + title,
        "",
        "衍生內容，用於導覽；不作為獨立證據。"
        if zh
        else "Derived navigation; not independent evidence.",
        "",
    ]
    if changes:
        lines += ["## 來源更新" if zh else "## Source updates", ""]
        for source in changes:
            label = markdown_text(source.get("title") or source["id"])
            url = passage_url(
                slug,
                source["id"],
                source["version"],
                source["char_start"],
                source["char_end"],
            )
            action = (
                ("新增" if source["version"] == 1 else "更新")
                if zh
                else ("Added" if source["version"] == 1 else "Updated")
            )
            excerpt = markdown_text(source.get("quote", ""))
            lines.append(f"- {action} [{label}]({url}) · v{source['version']} — {excerpt}")
    lines += [
        "",
        f"待處理收件匣：{inbox}；尚待解答：{gaps}。"
        if zh
        else f"Inbox waiting: {inbox}; open gaps: {gaps}.",
    ]
    for resolved in report.get("resolved", []):
        question = markdown_text(resolved["question"])
        url = passage_url(
            slug,
            resolved["source_id"],
            resolved["version"],
            resolved["char_start"],
            resolved["char_end"],
        )
        lines.append(
            f"- 已為你的問題「{question}」加入[來源]({url}) — 請再次提問。"
            if zh
            else f"- Added [a source]({url}) for your question “{question}” — ask again."
        )
    quality = report.get("quality")
    if quality:
        if quality.get("measured") is False:
            reason = str(quality.get("reason") or "not measured")
            zh_reasons = {
                "no eligible passages": "無可用段落",
                "no verified questions": "無通過驗證的測試問題",
                "question generation failed": "測試問題產生失敗",
                "query evaluation failed": "檢索評估失敗",
            }
            lines += [
                "",
                f"未測量檢索品質（{zh_reasons.get(reason, markdown_text(reason))}）。"
                if zh
                else f"Retrieval quality was not measured ({markdown_text(reason)}).",
            ]
        else:
            lines += [
                "",
                f"Recall@{quality['k']}: {quality['recall']:.3f} · "
                f"MRR: {quality['mrr']:.3f} · n={quality['sample_size']}",
            ]
            if quality["alert"]:
                lines.append(
                    "檢索品質下降，請檢查來源與嵌入設定。"
                    if zh
                    else "Retrieval quality dropped; review sources and embedding settings."
                )
    storage = report.get("storage", {})
    if storage:
        lines += [
            "",
            (
                f"儲存空間：{storage['bytes'] / 1024**3:.3f} / 20 GB；"
                f"剩餘 {storage['headroom_bytes'] / 1024**3:.3f} GB。"
                if zh
                else f"Storage: {storage['bytes'] / 1024**3:.3f} / 20 GB; "
                f"headroom {storage['headroom_bytes'] / 1024**3:.3f} GB."
            ),
        ]
        if storage.get("forecast_days") is not None:
            forecast = float(storage["forecast_days"])
            forecast_text = (
                ("超過一年。" if zh else "more than a year.")
                if forecast > 365
                else (f"{forecast:.1f} 天。" if zh else f"{forecast:.1f} days.")
            )
            lines.append(
                (
                    "依近期配置量推估剩餘天數："
                    if zh
                    else "Days remaining at recent allocation growth: "
                )
                + forecast_text
            )
    if report.get("budget"):
        budget_text = markdown_text(str(report["budget"]))
        lines += [
            "",
            f"已達每日預算，已停止後續學習：{budget_text}。"
            if zh
            else f"Daily budget reached; further learning stopped: {budget_text}.",
        ]
    if report.get("errors"):
        lines += ["", "## 錯誤" if zh else "## Errors", ""] + [
            "- " + markdown_text(x) for x in report["errors"][:50]
        ]
    if report.get("pending_ingestion"):
        lines += [
            "",
            "部分來源仍在處理，下次執行會再次檢查。"
            if zh
            else "Some sources are still processing; the next run will check them again.",
        ]
    return title, "\n".join(lines) + "\n"


async def digest(runtime: Runtime, run: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    async with runtime.ctx.connection() as conn:
        changes = await learn_content.changes(conn, run["id"], runtime.policy.max_items)
        counts = await learn_content.summary_counts(conn)
    meaningful = bool(
        changes
        or report.get("candidates")
        or report.get("gap_candidates")
        or report.get("gaps_collected")
        or report.get("resolved")
        or report.get("budget")
        or report.get("errors")
        or report.get("quality", {}).get("alert")
        or report.get("storage", {}).get("expired")
        or report.get("storage", {}).get("purged")
    )
    if not meaningful and not run["options"]["force_digest"]:
        return {"digest_source_id": None, "changes": len(changes)}
    date = now().astimezone(ZoneInfo(runtime.policy.timezone)).date().isoformat()
    title, text = render(
        runtime.policy.language,
        date,
        report,
        changes,
        counts["inbox"],
        counts["gaps"],
        runtime.ctx.slug,
    )
    if changes and not report.get("budget"):
        try:
            summary = await synthesis(runtime, changes)
            title_line, rest = text.split("\n", 1)
            text = title_line + "\n\n" + summary + rest
        except (jobs.LeaseLost, asyncio.CancelledError):
            raise
        except Exception as exc:
            detail = item_failure(exc)
            # Budget exhaustion and model failures still produce the useful, cited
            # source-change list and operational report without another call.
            label = (
                "模型摘要暫停" if runtime.policy.language == "zh-Hant" else "Model summary paused"
            )
            text += "\n" + label + ": " + markdown_text(detail) + "\n"
    async with runtime.write() as conn:
        cached = await learn.checkpoint(conn, run["id"], "digest")
        if cached:
            return cached
        result = await ingest.create(
            conn,
            SourceCreate(
                kind="note",
                title=title,
                provenance="derived",
                enabled=False,
                media_type="text/markdown",
                created_by="learn",
                metadata={
                    "managed_by": "learn",
                    "learn": {"kind": "digest", "run_id": run["id"], "date": date},
                },
            ),
            text.encode(),
        )
        source_id = result["source"]["id"]
        if runtime.policy.notifications and "channel.notify" in discover():
            base = LearnSettings().public_url
            link = (
                base.rstrip("/") + f"/n/{quote(runtime.ctx.slug, safe='')}/learn" if base else None
            )
            # A completed notification remains deduplicated for this date, too.
            if not await learn.checkpoint(conn, "notifications", "digest:" + date):
                await jobs.enqueue(
                    conn,
                    "channel.notify",
                    {
                        "target": "all",
                        "kind": "digest",
                        "title": title,
                        "body_markdown": text,
                        "link": link,
                        "source_id": source_id,
                    },
                    dedupe_key=f"channel.notify:digest:{date}",
                )
                await learn.save_checkpoint(
                    conn, "notifications", "digest:" + date, {"source_id": source_id}
                )
        saved = {"digest_source_id": source_id, "changes": len(changes)}
        await learn.save_checkpoint(conn, run["id"], "digest", saved)
        await learn.set_digest(conn, run["id"], source_id)
    return saved
