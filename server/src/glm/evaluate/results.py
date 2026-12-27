"""Portable measurement artifacts and a durable append journal for interrupted runs.

These are explicit benchmark exports, not application or notebook persistence.
"""

import fcntl
import hashlib
import json
import os
import statistics
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = 1


def code_version() -> dict[str, Any]:
    module = Path(__file__).resolve()
    source_root = module.parents[4]
    commit: str | None = None
    dirty: bool | None = None
    digest = hashlib.sha256()
    try:
        # Only the source checkout that owns the imported module may provide Git metadata.
        source_layout = module.parent == source_root / "server/src/glm/evaluate"
        if source_layout and (source_root / ".git").exists():
            git = ["git", "-C", str(source_root)]
            commit = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            dirty = bool(subprocess.check_output([*git, "status", "--porcelain"], text=True))
            digest.update(subprocess.check_output([*git, "diff", "HEAD"]))
        else:
            stamp = module.parents[1] / "build-info.json"
            if stamp.is_file():
                metadata = json.loads(stamp.read_text(encoding="utf-8"))
                value = metadata.get("commit") if isinstance(metadata, dict) else None
                if isinstance(value, str) and value:
                    commit = value
        for path in sorted(module.parent.glob("*.py")):
            digest.update(path.read_bytes())
        return {"commit": commit, "dirty": dirty, "implementation_sha256": digest.hexdigest()}
    except (OSError, ValueError, subprocess.CalledProcessError):
        return {"commit": None, "dirty": None, "implementation_sha256": None}


def distribution(values: list[float]) -> dict[str, Any]:
    ordered = sorted(values)
    return {
        "n": len(values),
        "mean": statistics.mean(values) if values else None,
        "p50": statistics.median(values) if values else None,
        "p95": ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))] if ordered else None,
        "min": min(values) if values else None,
        "max": max(values) if values else None,
    }


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    metrics = {
        key
        for r in rows
        for key, value in r.get("metrics", {}).items()
        if value is None or isinstance(value, (bool, int, float))
    }
    result: dict[str, Any] = {
        "n": len(rows),
        "errors": sum(r["status"] != "ok" for r in rows),
        "small_sample": len(rows) < 30,
    }
    for metric in sorted(metrics):
        values = [
            r["metrics"][metric] for r in rows if r.get("metrics", {}).get(metric) is not None
        ]
        result[metric] = statistics.mean(values) if values else None
        result[metric + ":n"] = len(values)
    scored_answers = [
        r["metrics"] for r in rows if "verified_gold_evidence_count" in r.get("metrics", {})
    ]
    if scored_answers:
        result["citation_evidence_totals"] = {
            "answers_scored": len(scored_answers),
            "answers_without_citations": sum(m["no_citations"] for m in scored_answers),
            "gold_items": sum(m["gold_evidence_count"] for m in scored_answers),
            "verified_gold_items": sum(m["verified_gold_evidence_count"] for m in scored_answers),
        }
    result["no_answer_top_scores"] = distribution(
        [
            r["metrics"]["top_score"]
            for r in rows
            if not r["answerable"] and r.get("metrics", {}).get("top_score") is not None
        ]
    )
    result["answerable_top_scores"] = distribution(
        [
            r["metrics"]["top_score"]
            for r in rows
            if r["answerable"] and r.get("metrics", {}).get("top_score") is not None
        ]
    )
    timing_keys = {k for r in rows for k in r.get("timing_ms", {})}
    result["timing_ms"] = {
        k: distribution(
            [r["timing_ms"][k] for r in rows if r.get("timing_ms", {}).get(k) is not None]
        )
        for k in sorted(timing_keys)
    }
    for token in (
        "input_tokens",
        "output_tokens",
        "uncached_input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    ):
        total = sum((r.get("usage") or {}).get(token, 0) or 0 for r in rows)
        if token in ("input_tokens", "output_tokens") or total:
            result[token] = total
    planning_statuses: dict[str, int] = {}
    planning_reasons: dict[str, int] = {}
    for r in rows:
        plan = r.get("planning")
        if isinstance(plan, dict):
            status = plan.get("status")
            if status:
                planning_statuses[str(status)] = planning_statuses.get(str(status), 0) + 1
            reason = plan.get("reason")
            if reason:
                planning_reasons[str(reason)] = planning_reasons.get(str(reason), 0) + 1
    if planning_statuses:
        result["planning_statuses"] = dict(sorted(planning_statuses.items()))
    if planning_reasons:
        result["planning_reasons"] = dict(sorted(planning_reasons.items()))
    if rows and all(r.get("without_history") for r in rows):
        result["without_history"] = True
    return result


def aggregates(rows: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        prefix = row["variant"]
        for group in ("overall", "category/" + row["category"], "language/" + row["language_pair"]):
            groups.setdefault(prefix + "/" + group, []).append(row)
        if "context" in row:
            mode = (row["context"] or {}).get("effective_mode") or "unknown"
            group = f"{prefix}/context/{mode}/language/{row['language_pair']}"
            groups.setdefault(group, []).append(row)
    return {key: aggregate(value) for key, value in sorted(groups.items())}


def atomic_json(path: Path, value: Any) -> None:
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


class Journal:
    """Single-writer lock; tolerate only a torn final line, never interior corruption."""

    def __init__(self, path: Path, config: dict[str, Any], *, fresh: bool = False) -> None:
        self.path, self.config = path, config
        path.parent.mkdir(parents=True, exist_ok=True)
        sidecar = path.with_suffix(path.suffix + ".jsonl")
        if fresh and os.path.lexists(path):
            raise FileExistsError(f"Result already exists; choose a new output path: {path}")
        self.stream = sidecar.open("x+" if fresh else "a+", encoding="utf-8")
        try:
            fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.stream.seek(0)
            data = self.stream.read()
            if data and not data.endswith("\n"):
                end = data.rfind("\n") + 1
                self.stream.seek(0)
                self.stream.truncate()
                self.stream.write(data[:end])
                data = data[:end]
            records = [json.loads(line) for line in data.splitlines()]
            self.header = (
                records[0]
                if records
                else {
                    "schema": SCHEMA,
                    "config": config,
                    "code": code_version(),
                    "created_at": datetime.now(UTC).isoformat(),
                }
            )
            if self.header["config"] != config:
                raise ValueError("Result configuration changed; choose a new output path")
            self.rows = records[1:]
            self.done = {r["key"] for r in self.rows}
            if len(self.done) != len(self.rows):
                raise ValueError("Duplicate journal records")
            if not records:
                self.append_raw(self.header)
            self.save()
        except BaseException:
            self.stream.close()
            raise

    def append_raw(self, row: dict[str, Any]) -> None:
        self.stream.seek(0, 2)
        self.stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.stream.flush()
        os.fsync(self.stream.fileno())

    def append(self, row: dict[str, Any]) -> None:
        if row["key"] in self.done:
            raise ValueError("Duplicate result key")
        self.append_raw(row)
        self.rows.append(row)
        self.done.add(row["key"])
        self.save()

    def save(self) -> dict[str, Any]:
        value = {**self.header, "results": self.rows, "aggregates": aggregates(self.rows)}
        atomic_json(self.path, value)
        return value

    def close(self) -> None:
        self.stream.close()


def compare(
    base: dict[str, Any], new: dict[str, Any], thresholds: dict[str, Any]
) -> tuple[str, bool]:
    for field in (
        "kind",
        "dataset",
        "question_ids",
        "variants",
        "embedding",
        "requested_context_mode",
    ):
        if base["config"].get(field) != new["config"].get(field):
            raise ValueError(f"Incompatible result configuration: {field}")
    if {r["key"] for r in base["results"]} != {r["key"] for r in new["results"]}:
        raise ValueError("Cannot compare incomplete or different question/variant sets")
    if thresholds.get("dataset") not in (None, base["config"]["dataset"]):
        raise ValueError("Thresholds belong to another dataset")
    lines = [
        "# Evaluation comparison",
        "",
        "| Group | Metric | Before | After | Delta |",
        "|---|---|---:|---:|---:|",
    ]
    failed = False
    for rule in thresholds.get("rules", []):
        group, metric = rule["group"], rule["metric"]
        old = base["aggregates"].get(group, {}).get(metric)
        value = new["aggregates"].get(group, {}).get(metric)
        if old is None or value is None:
            raise ValueError(f"Missing threshold metric: {group}/{metric}")
        delta = value - old
        regression = (-delta if rule.get("direction", "higher") == "higher" else delta) > rule[
            "tolerance"
        ] + 1e-12
        failed |= regression
        suffix = " FAIL" if regression else ""
        lines.append(f"| {group} | {metric} | {old:.4f} | {value:.4f} | {delta:+.4f}{suffix} |")
    metric = "recall@5" if base["config"]["kind"] == "retrieval" else "fact_coverage"
    for group, after in new["aggregates"].items():
        if "/category/" not in group:
            continue
        before = base["aggregates"].get(group, {})
        a, b = before.get(metric), after.get(metric)
        if a is not None and b is not None:
            lines.append(f"| {group} | {metric} | {a:.4f} | {b:.4f} | {b - a:+.4f} |")
    old_rows = {r["key"]: r for r in base["results"]}
    for r in new["results"]:
        old = old_rows[r["key"]]
        a, b = old.get("metrics", {}).get(metric), r.get("metrics", {}).get(metric)
        if a is not None and b is not None and abs(a - b) > 1e-6:
            label = "Improved" if b > a else "Regressed"
            lines += [
                "",
                f"- {label} {r['key']}: {a:.3f} → {b:.3f}; {r['question']}",
            ]
        if r["status"] != "ok":
            failed = True
    return "\n".join(lines) + "\n", failed


BASELINE_METRICS = (
    "recall@5",
    "recall@10",
    "recall@20",
    "mrr@20",
    "derived_hits",
    "fact_coverage",
    "citation_precision",
    "verified_citation_precision",
    "gold_citation_recall",
    "verified_gold_citation_recall",
    "ranked_gold_passage_recall",
    "writer_gold_passage_recall",
    "ranked_gold_range_coverage",
    "writer_gold_range_coverage",
    "unverified_quotes",
    "no_citations",
    "abstained",
    "derived_as_evidence",
    "language_match",
    "traditional_clean",
)


def compact_baseline(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": value["schema"],
        "config": value["config"],
        "code": value["code"],
        "created_at": value["created_at"],
        "aggregates": {
            group: {
                k: v
                for k, v in agg.items()
                if not k.endswith(":n")
                and k not in ("timing_ms", "no_answer_top_scores", "answerable_top_scores")
            }
            for group, agg in value["aggregates"].items()
        },
        "results": [
            {
                "key": r["key"],
                "status": r["status"],
                "metrics": {
                    k: v for k in BASELINE_METRICS if (v := r.get("metrics", {}).get(k)) is not None
                },
            }
            for r in value["results"]
        ],
    }


def write_compact_baseline(path: Path, value: dict[str, Any]) -> dict[str, Any]:
    compacted = compact_baseline(value)
    cfg_json = json.dumps(compacted["config"], ensure_ascii=False, separators=(",", ":"))
    code_json = json.dumps(compacted["code"], ensure_ascii=False, separators=(",", ":"))
    lines = [
        "{",
        f'  "schema": {json.dumps(compacted["schema"])},',
        f'  "config": {cfg_json},',
        f'  "code": {code_json},',
        f'  "created_at": {json.dumps(compacted["created_at"])},',
        '  "aggregates": {',
    ]
    agg_items = list(compacted["aggregates"].items())
    for i, (group, agg) in enumerate(agg_items):
        comma = "," if i + 1 < len(agg_items) else ""
        agg_json = json.dumps(agg, ensure_ascii=False, separators=(",", ":"))
        lines.append(f"    {json.dumps(group)}: {agg_json}{comma}")
    lines.append("  },")
    lines.append('  "results": [')
    res_items = compacted["results"]
    for i, row in enumerate(res_items):
        comma = "," if i + 1 < len(res_items) else ""
        row_json = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        lines.append(f"    {row_json}{comma}")
    lines.append("  ]")
    lines.append("}\n")
    temp = path.with_name(path.name + ".tmp")
    temp.write_text("\n".join(lines), encoding="utf-8")
    temp.replace(path)
    return compacted


def report(value: dict[str, Any]) -> str:
    retrieval = value["config"]["kind"] == "retrieval"
    metrics = (
        ["recall@5", "recall@10", "recall@20", "mrr@20", "derived_hits"]
        if retrieval
        else [
            "fact_coverage",
            "citation_precision",
            "verified_citation_precision",
            "gold_citation_recall",
            "verified_gold_citation_recall",
            "ranked_gold_passage_recall",
            "writer_gold_passage_recall",
            "ranked_gold_range_coverage",
            "writer_gold_range_coverage",
            "unverified_quotes",
            "no_citations",
            "abstained",
            "derived_as_evidence",
            "language_match",
            "traditional_clean",
        ]
    )
    lines = [
        "# Evaluation results",
        "",
        f"Code: `{value['code']['commit']}`; dataset: `{value['config']['dataset']}`.",
        "",
        (
            "All category groups below 30 observations are exploratory; "
            "related questions are correlated."
        ),
        "",
        "| Group | n | Errors | " + " | ".join(metrics) + " |",
        "|---|---:|---:|" + "---:|" * len(metrics),
    ]
    for group, row in value["aggregates"].items():
        cells = ["—" if row.get(m) is None else f"{row[m]:.3f}" for m in metrics]
        without_hist = row.get("without_history") or (
            retrieval
            and group.endswith("/category/follow-up")
            and group.split("/", 1)[0] in {"text", "vector", "hybrid"}
        )
        label = f"{group} (without history)" if without_hist else group
        lines.append(f"| {label} | {row['n']} | {row['errors']} | " + " | ".join(cells) + " |")
    if retrieval and any(g.endswith("/category/follow-up") for g in value["aggregates"]):
        lines += [
            "",
            (
                "Single-query `follow-up` variants (`text`, `vector`, `hybrid`) are measured "
                "without conversation history; `gold` uses the stored standalone rewrite and "
                "`planned` receives the prior conversation turn."
            ),
        ]
    if not retrieval:
        context_groups = [(g, r) for g, r in value["aggregates"].items() if "/context/" in g]
        if context_groups:
            lines += [
                "",
                "## Context measurement coverage",
                "",
                "Ranked and writer range coverage use the union of matching primary chunks. "
                "Verified citation overlap is a separate measure, not the next stage of a funnel.",
            ]
            for group, row in context_groups:
                ranked_n = row.get("ranked_gold_range_coverage:n", 0)
                writer_n = row.get("writer_gold_range_coverage:n", 0)
                lines.append(
                    f"- {group}: {row['n']} rows; "
                    f"{ranked_n} ranked and {writer_n} writer rows with scored gold ranges."
                )
    has_evidence_totals = any(
        row.get("citation_evidence_totals") for row in value["aggregates"].values()
    )
    if not retrieval and has_evidence_totals:
        lines += [
            "",
            "## Citation evidence counts",
            "",
            "Verified gold recall requires the same citation to match its exact stored quote and "
            "overlap a gold range. It does not score whether the quote entails the answer.",
        ]
        for group, row in value["aggregates"].items():
            totals = row.get("citation_evidence_totals")
            if totals and group.endswith("/overall"):
                lines.append(
                    f"- {group}: {totals['verified_gold_items']}/{totals['gold_items']} gold items "
                    f"verified; {totals['answers_without_citations']}/{totals['answers_scored']} "
                    "scored answers had no citations."
                )
    lines += [
        "",
        "## Timing and no-answer scores",
        "",
        (
            "Scores are reciprocal-rank scores, not similarity probabilities. "
            "Warm-up is excluded from steady timing."
        ),
    ]
    for group, row in value["aggregates"].items():
        if group.endswith("/overall"):
            planning_note = ""
            if row.get("planning_statuses") or row.get("planning_reasons"):
                planning_note = (
                    f" planning_statuses={json.dumps(row.get('planning_statuses', {}))};"
                    f" planning_reasons={json.dumps(row.get('planning_reasons', {}))};"
                )
            in_tok = row.get("input_tokens", 0)
            out_tok = row.get("output_tokens", 0)
            lines += [
                "",
                f"- {group}: timing_ms={json.dumps(row.get('timing_ms', {}))}; "
                f"no_answer_top_scores={json.dumps(row.get('no_answer_top_scores', {}))}; "
                f"{planning_note}"
                f"tokens={in_tok} input / {out_tok} output.",
            ]
    return "\n".join(lines) + "\n"
