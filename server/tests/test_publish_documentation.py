"""The publisher and MCP documents distinguish their observable response effects."""

from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs" / "api"


def test_attestation_document_distinguishes_approval_from_revision_effects() -> None:
    text = " ".join((DOCS / "publish.md").read_text().split())
    assert "the approval fields and approval audit do not change" in text
    assert "the source title and `updated_at`" in text
    assert "the revision's own audit row" in text


def test_passage_document_distinguishes_range_and_chunk_shapes() -> None:
    text = (DOCS / "mcp.md").read_text()
    row = next(line for line in text.splitlines() if line.startswith("| `read_passage`"))
    assert "a range read returns `provenance` and `approved` at the top level" in row
    assert "a `chunk_id` read returns them on each passage" in row


def test_publish_documents_list_documented() -> None:
    publish_text = (DOCS / "publish.md").read_text()
    api_text = (DOCS.parent / "API.md").read_text()
    assert "## List documents" in publish_text
    assert "GET /api/v1/notebooks/{nb}/publish/documents" in publish_text
    assert "GET /notebooks/{nb}/publish/documents" in api_text
