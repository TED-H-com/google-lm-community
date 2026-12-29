"""Tool results as text written for the calling model; structured content stays complete.

Text is what a model reads, so it carries what a model uses — titles, locations, the
passage text, provenance and the stable handle (source, version, code-point range) —
without JSON syntax, duplicated fields, internal ids or scores.
"""

from collections.abc import Callable
from typing import Any

HANDLE = (
    "Cite a passage, or read around it with read_passage, by source_id, version and "
    "start-end (Unicode code points); these handles stay valid when passages are rebuilt."
)


def _one_line(value: Any) -> str:
    return " ".join(str(value).split())


def _title(item: dict[str, Any], key: str = "source_title") -> str:
    title = item.get(key) or item.get("title")
    return f"“{_one_line(title)}”" if title else "(untitled source)"


def _where(item: dict[str, Any]) -> str:
    parts = []
    if item.get("heading_path"):
        parts.append(" › ".join(p.strip() for p in str(item["heading_path"]).splitlines() if p))
    if item.get("page_from") is not None:
        pages = item["page_from"]
        if item.get("page_to") not in (None, pages):
            pages = f"{pages}–{item['page_to']}"
        parts.append(f"p. {pages}")
    return "; ".join(parts)


def _derived(item: dict[str, Any]) -> str:
    if item.get("provenance") != "derived":
        return ""
    if item.get("approved"):
        return " [CURATED: approved note, model-written, not independent evidence]"
    return " [DERIVED: model-written, not evidence]"


def _handle(source_id: str, version: Any, start: Any, end: Any) -> str:
    return f"source_id={source_id} version={version} start={start} end={end}"


def search(value: dict[str, Any]) -> str:
    passages = value["passages"]
    queries = [q for q in value.get("queries") or [] if q]
    lines = [f"{len(passages)} passages for “{_one_line(value['query'])}”."]
    if len(queries) > 1:
        lines.append("Searched: " + " | ".join(f"“{_one_line(q)}”" for q in queries))
    if passages:
        lines.append(HANDLE)
    for i, p in enumerate(passages, 1):
        where = _where(p)
        lines.append("")
        lines.append(f"[{i}] {_title(p)}{' — ' + where if where else ''}{_derived(p)}")
        lines.append(_handle(p["source_id"], p["version"], p["char_start"], p["char_end"]))
        lines.append(p["text"].strip())
    return "\n".join(lines)


def read_passage(value: dict[str, Any]) -> str:
    passages = value["passages"]
    start, end = value["start"], value["end"]
    first = passages[0] if passages else value
    lines = [
        f"{_title(first)}{_derived(first)}:",
        _handle(value["source_id"], value["version"], start, end),
    ]
    exact = [p["char_start"] == start and p["char_end"] == end for p in passages]
    if not any(exact):
        lines.append(value["text"])
        if passages:
            lines += ["", "Passages containing it:"]
    for p, requested in zip(passages, exact, strict=True):
        where = _where(p)
        label = f"chars {p['char_start']}–{p['char_end']}{' — ' + where if where else ''}"
        if requested and len(passages) > 1:
            label += " (requested)"
        lines += ["", label, p["text"].strip()]
    return "\n".join(lines)


def read_source(value: dict[str, Any]) -> str:
    lines = [
        f"{_title(value)}{_derived(value)}, version {value['version']}, chars "
        f"{value['char_start']}–{value['char_end']} of {value['total_chars']}:",
        value["text"],
        "",
    ]
    if value.get("next_offset") is not None:
        lines.append(
            f"More follows: read_source source_id={value['source_id']} "
            f"version={value['version']} offset={value['next_offset']}"
        )
    else:
        lines.append("End of source.")
    return "\n".join(lines)


def _source_line(item: dict[str, Any]) -> str:
    stats = item.get("stats") or {}
    parts = [item.get("kind"), item.get("status"), item.get("provenance")]
    if item.get("current_version"):
        parts.append(f"version {item['current_version']}")
    if stats.get("char_count"):
        parts.append(f"{stats['char_count']} chars")
    if stats.get("chunk_count"):
        parts.append(f"{stats['chunk_count']} passages")
    if item.get("status") == "failed" and item.get("status_detail"):
        parts.append(_one_line(item["status_detail"])[:200])
    return f"- {_title(item)} ({', '.join(str(p) for p in parts if p)}) source_id={item['id']}"


def list_sources(value: dict[str, Any]) -> str:
    items = value.get("items") or []
    lines = [f"{len(items)} sources" + (" on this page:" if value.get("next_cursor") else ":")]
    lines += [_source_line(item) for item in items]
    if value.get("next_cursor"):
        lines.append(f"More: list_sources cursor={value['next_cursor']}")
    return "\n".join(lines)


def source(value: dict[str, Any]) -> str:
    lines = [_source_line(value)]
    if publisher := value.get("publisher"):
        lines.append(f"Publisher {publisher['producer']} doc_key={publisher['doc_key']}")
    for v in value.get("versions", []):
        lines.append(
            f"Version {v['version']} {v['created_at']} {v['chars']} chars "
            f"content_sha256={v['content_sha256']} current={v['current']} approved={v['approved']}"
        )
    if value.get("versions_truncated"):
        lines.append("Earlier versions omitted.")
    if value.get("origin_uri"):
        lines.append(f"Origin: {value['origin_uri']}")
    metadata = value.get("metadata") or {}
    extraction = metadata.get("extraction")
    if isinstance(extraction, dict) and extraction:
        method = extraction.get("method") or extraction.get("kind") or extraction
        lines.append(f"Text obtained by: {_one_line(method)}")
    if metadata.get("managed_by"):
        lines.append(f"Managed by {metadata['managed_by']}; edit it there.")
    job = value.get("job")
    if job:
        lines.append(f"Ingestion job {job.get('state')}, progress {job.get('progress')}")
    if value.get("updated_at"):
        lines.append(f"Updated {value['updated_at']}")
    return "\n".join(lines)


def ask(value: dict[str, Any]) -> str:
    lines = [value["answer"].strip()]
    evidence = value.get("evidence")
    if evidence and evidence != "grounded":
        lines += ["", f"Evidence: {evidence}." + (f" {value['gap']}" if value.get("gap") else "")]
    citations = value.get("citations") or []
    if citations:
        lines += ["", "Citations (the answer is model-written; each quote is exact source text):"]
    for c in citations:
        where = _where(c)
        notebook = f"[{c['notebook']}] " if c.get("notebook") else ""
        lines.append(
            f"[{c['marker']}] {notebook}{_title(c)}{' — ' + where if where else ''}{_derived(c)}; "
            + _handle(c["source_id"], c["version"], c["char_start"], c["char_end"])
            + f"\n    “{_one_line(c['quote'])}”"
        )
    if value.get("thread_id"):
        lines += ["", f"Saved in thread {value['thread_id']}."]
    return "\n".join(lines)


def queued(value: dict[str, Any]) -> str:
    duplicate = " (already present)" if value.get("duplicate") else ""
    return (
        f"Queued source {value['source_id']}{duplicate}: status {value['status']}, "
        f"provenance {value['provenance']}. It becomes searchable once ingested; "
        "check it with source_status."
    )


def notebook_info(value: dict[str, Any]) -> str:
    counts = value.get("source_counts") or {}
    lines = [
        f"Notebook {value.get('notebook')}: {_one_line(value.get('title') or '(untitled)')}",
    ]
    if value.get("description"):
        lines.append(_one_line(value["description"]))
    lines.append(
        "Sources: " + (", ".join(f"{n} {state}" for state, n in sorted(counts.items())) or "none")
    )
    if value.get("storage_bytes") is not None:
        lines.append(f"Storage: {round(value['storage_bytes'] / 1_048_576, 1)} MB")
    models = value.get("models") or {}
    names = [m.get("name") for m in models.get("items", []) if m.get("available", True)]
    if names:
        defaults = models.get("defaults") or {}
        lines.append(
            "Models: " + ", ".join(str(n) for n in names) + f" (default {defaults.get('chat')})"
        )
    updated = value.get("source_updated_at") or value.get("updated_at")
    if updated:
        lines.append(f"Last source change: {updated}")
    return "\n".join(lines)


def notebooks(value: dict[str, Any]) -> str:
    lines = []
    for item in value.get("notebooks") or []:
        state = item.get("state", "ready")
        line = f"- {item['slug']}: {state}"
        if item.get("scopes"):
            line += f", scopes {', '.join(item['scopes'])}"
        if item.get("reason"):
            line += f". {item['reason']}"
        lines.append(line)
    if value.get("unchecked"):
        lines.append(value["unchecked"])
    return "\n".join(lines) or "No notebooks are available to this credential."


def search_notebooks(value: dict[str, Any]) -> str:
    items = value.get("items") or []
    notebooks_status = value.get("notebooks") or []
    lines = [
        f"{len(items)} passages across {len(notebooks_status)} notebooks for "
        f"“{_one_line(value['query'])}” (equal-rank RRF, not calibrated across notebooks)."
    ]
    if notebooks_status:
        parts = []
        for nb in notebooks_status:
            if nb.get("status") == "ok":
                parts.append(f"{nb['notebook']}: ok ({nb.get('hits', 0)} hits)")
            else:
                parts.append(f"{nb['notebook']}: {nb.get('status')} ({nb.get('code')})")
        lines.append("Coverage: " + "; ".join(parts))
    unchecked = int(value.get("unchecked") or 0)
    if unchecked > 0:
        noun = "notebook" if unchecked == 1 else "notebooks"
        lines.append(f"Note: {unchecked} other configured {noun} did not answer in time.")
    if value.get("partial"):
        lines.append("Results are partial: one or more notebooks could not be searched.")
    if items:
        lines.append(HANDLE)
    for item in items:
        hit = item["hit"]
        chunk = hit["chunk"]
        src = hit["source"]
        where = _where(chunk)
        lines.append("")
        lines.append(
            f"[{item['rank']}] [{item['notebook']}] {_title(src, 'title')}"
            f"{' — ' + where if where else ''}{_derived(src)}"
        )
        lines.append(
            f"notebook={item['notebook']} "
            + _handle(chunk["source_id"], chunk["version"], chunk["char_start"], chunk["char_end"])
            + f" uri={item['citation_uri']}"
        )
        lines.append(chunk["text"].strip())
    return "\n".join(lines)


def ask_notebooks(value: dict[str, Any]) -> str:
    rendered = ask({**value, "answer": value["content"]})
    coverage = value.get("coverage") or {}
    statuses = ", ".join(
        f"{item['notebook']} ({item['status']})" for item in coverage.get("notebooks", [])
    )
    partial = "Incomplete coverage" if coverage.get("partial") else "Coverage"
    return f"{rendered}\n{partial}: {statuses}. Unchecked: {coverage.get('unchecked', 0)}."


def error(value: dict[str, Any]) -> str:
    return f"Error ({value.get('error')}): {value.get('detail')}"


RENDERERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "search": search,
    "search_notebooks": search_notebooks,
    "ask_notebooks": ask_notebooks,
    "read_passage": read_passage,
    "read_source": read_source,
    "ask": ask,
    "list_sources": list_sources,
    "get_source": source,
    "source_status": source,
    "add_source": queued,
    "add_note": queued,
    "notebook_info": notebook_info,
    "list_notebooks": notebooks,
}


def text(name: str, value: dict[str, Any]) -> str:
    renderer = RENDERERS.get(name)
    return renderer(value) if renderer else _one_line(value)
