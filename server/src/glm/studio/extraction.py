"""Choose one verified original value per cell before assigning citation ranges."""

from typing import Any


def select_values(units: list[dict], sources: dict[int, str]) -> list[dict]:
    """Each validated candidate has one marker. Prefer the first passage in source order."""
    selected: dict[str, dict] = {}
    for unit in sorted(units, key=lambda u: u["refs"][0]):
        selected.setdefault(sources[unit["refs"][0]], unit)
    return list(selected.values())


def table(
    columns: list[str],
    sections: list[dict],
    manifest: list[dict],
    citations: list[dict],
    incomplete: set[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    sources = {c["source_id"]: c["source_title"] or c["source_id"] for c in manifest}
    refs = {c["marker"]: c for c in citations}
    values: dict[tuple[str, str], dict] = {}
    for section in sections:
        field = section["id"]
        for unit in section["units"]:
            value = unit["text"]
            if unit.get("unverified") or not value.strip():
                continue
            for marker in unit.get("refs", []):
                citation = refs.get(marker)
                if citation and value in citation["quote"]:
                    values.setdefault(
                        (citation["source_id"], field),
                        {"field": field, "value": value, "refs": [marker]},
                    )
    return [
        {
            "source_id": identity,
            "source_title": title,
            "cells": [
                values.get((identity, field), {"field": field, "value": None, "refs": []})
                for field in columns
            ],
            "incomplete_fields": [
                field for field in columns if incomplete and (identity, field) in incomplete
            ],
        }
        for identity, title in sources.items()
    ]
