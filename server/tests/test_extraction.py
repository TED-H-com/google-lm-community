import csv
import io
import json

import pytest
from pydantic import ValidationError

from glm.studio import extraction, render
from glm.studio.kinds.extraction import kind
from glm.studio.service import _compute_plan_estimate
from glm.studio.types import Create, Parameters


def test_table_rejects_unverified_invented_and_mixed_source_values() -> None:
    citations = [
        {"marker": 1, "source_id": "a", "source_title": "A", "quote": "Price: 12"},
        {"marker": 2, "source_id": "b", "source_title": "B", "quote": "Price: 17"},
    ]
    sections = [
        {
            "id": "Price",
            "units": [
                {"text": "12", "refs": [1]},
                {"text": "17", "refs": [2], "unverified": True},
                {"text": "12", "refs": [1, 2]},
                {"text": "invented", "refs": [2]},
            ],
        }
    ]
    rows = extraction.table(["Price"], sections, citations, citations)
    assert rows[0]["cells"] == [{"field": "Price", "value": "12", "refs": [1]}]
    assert rows[1]["cells"] == [{"field": "Price", "value": None, "refs": []}]


@pytest.mark.parametrize(
    "fields", [[], [" "], ["Name", "Name"], ["x" * 81], [str(i) for i in range(13)]]
)
def test_extraction_requires_bounded_unique_columns(fields: list[str]) -> None:
    with pytest.raises(ValidationError):
        Create.model_validate({"kind": "extraction", "parameters": {"fields": fields}})


def test_extraction_csv_protects_formula_headers_sources_and_values() -> None:
    artifact = {
        "kind": "extraction",
        "title": "Table",
        "language": "en",
        "parameters": {"fields": ["=formula"]},
        "citations": [],
        "content": {
            "table": [
                {
                    "source_id": "id",
                    "source_title": "@source",
                    "cells": [{"field": "=formula", "value": "\t+formula", "refs": []}],
                }
            ]
        },
    }
    payload, media, extension = render.export(artifact, "csv")
    rows = list(csv.reader(io.StringIO(payload.decode("utf-8-sig"))))
    assert extension == "csv" and media.startswith("text/csv")
    assert rows[0][3] == "'=formula"
    assert rows[1][0] == "'@source" and rows[1][3] == "' +formula"


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ("Total\t=1+1", "Total =1+1"),
        ("\tTitle", "' Title"),
        ("\rTitle\r\n=1+2", "' Title  =1+2"),
        ("  |DDE", "'  |DDE"),
        ("\x00=SUM(1,2)", "' =SUM(1,2)"),
        ("\u200b@foo", "' @foo"),
        ("  ＝1", "'  ＝1"),
        ('a,"b"\x1d+1', 'a,"b" +1'),
    ],
)
def test_extraction_delimiters_and_json_round_trip(raw: str, safe: str) -> None:
    row = {
        "source_id": "id",
        "source_title": raw,
        "cells": [{"field": raw, "value": raw, "refs": []}],
        "incomplete_fields": [raw],
    }
    artifact = {
        "kind": "extraction",
        "title": "Title",
        "language": "en",
        "parameters": {"fields": [raw]},
        "content": {"table": [row]},
        "citations": [],
    }
    csv_text = render.export(artifact, "csv")[0].decode("utf-8-sig")
    header, values = csv.reader(io.StringIO(csv_text))
    assert len(header) == len(values) == 6
    assert header[3] == values[0] == values[3] == values[-1] == safe
    assert "\t" not in csv_text
    exported = json.loads(render.export(artifact, "json")[0])
    assert exported["fields"] == [raw] and exported["rows"] == [row]
    assert "\r" not in render.markdown(artifact)


def test_extraction_verifies_each_reference_and_rejects_normalized_values() -> None:
    original = {1: "Price: 12", 2: "Price: 120", 3: "Price: 12", 4: "Jan 15,\n2026"}
    raw = json.dumps(
        {
            "units": [
                {
                    "text": "12",
                    "refs": [1, 2, 3, 999],
                    "quotes": [{"marker": m, "quote": q} for m, q in original.items()],
                },
                {"text": "Jan 15, 2026", "refs": [4], "quote": "Jan 15, 2026"},
                {"text": "12", "refs": [1], "quote": "Price"},
                {"text": "12", "refs": [3]},
            ]
        }
    )
    accepted, dropped = kind.validate(raw, set(original), original)
    assert [u["refs"] for u in accepted] == [[1], [3]]
    assert dropped == 4
    assert all(u["quotes"] == [{"marker": u["refs"][0], "quote": "Price: 12"}] for u in accepted)


def test_extraction_plan_reserves_all_columns_and_never_reduces_or_trims() -> None:
    fields = [f"Field {i}" for i in range(12)]
    with pytest.raises(ValueError, match="extraction fields"):
        kind.plan(Parameters())
    selection = [f"{i:026}" for i in range(500)]
    params = Parameters(fields=fields, source_ids=selection)

    def estimate(tokens: int, count: int) -> dict:
        return _compute_plan_estimate(
            source_count=count,
            passage_count=count,
            source_tokens=10 * count,
            kind=kind,
            params=params,
            language="en",
            context_tokens=5000,
            output_tokens=640,
            total_tokens=tokens,
            model_name="chat",
            reducer_name="fast",
        )

    small = estimate(600000, 2)
    assert small["within_budget"] and small["section_calls"] == 12
    many = estimate(600000, 500)
    assert not many["within_budget"] and many["estimated_total_tokens"] > 600000
    assert many["estimated_calls"] == many["section_calls"] * 4
    assert many["section_calls"] >= 12 * 100
    assert not many["map_calls"] and many["source_basis"] == "originals"
    assert many["reducer_model"] is None
