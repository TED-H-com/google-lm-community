"""Publisher status responses describe an optional, non-null owner-change flag."""

from glm.api.app import create_app
from glm.ingest.publish_models import Status


def test_owner_changed_schema_is_optional_and_never_null() -> None:
    schema = create_app().openapi()["components"]["schemas"]["Status"]
    assert "owner_changed" not in schema.get("required", [])
    flag = schema["properties"]["owner_changed"]
    assert flag.get("type") == "boolean" and flag.get("const") is True
    assert "anyOf" not in flag and flag.get("default", True) is not None

    base = {"receipt": "receipt", "version": 1, "state": "ready"}
    assert "owner_changed" not in Status.model_validate(base).model_dump(mode="json")
    assert Status.model_validate({**base, "owner_changed": True}).model_dump()["owner_changed"]


def test_evidence_fields_are_optional_and_validated_as_a_pair() -> None:
    from glm.api.publisher_gate import safe_response
    from glm.dto import new_id

    base = {"receipt": new_id(), "version": 1}
    digest = "1" * 64
    for status, record in [
        (200, {**base, "state": "ready", "failure": None}),
        (202, {**base, "accepted": True}),
    ]:
        assert (
            safe_response(status, {**record, "content_sha256": digest, "chars": 0}).status_code
            == status
        )
        for bad in (
            {"content_sha256": digest},
            {"chars": 1},
            {"content_sha256": "a" * 63, "chars": 1},
            {"content_sha256": "z" * 64, "chars": 0},
            {"content_sha256": digest, "chars": -1},
            {"content_sha256": digest, "chars": True},
            {"content_sha256": digest, "chars": 2, "text": "extra"},
        ):
            assert safe_response(status, {**record, **bad}).status_code == 503


def test_document_approval_gate() -> None:
    from glm.api.publisher_gate import safe_response
    from glm.dto import new_id

    base = {"receipt": new_id(), "version": 1, "state": "ready", "failure": None}
    for value in (True, False, 0, 1, None, "true"):
        item = {**base, "approved": value}
        expected = 200 if type(value) is bool else 503
        assert safe_response(200, item).status_code == expected
        listing = {"items": [{"doc_key": "note", **item}], "next_cursor": None}
        assert safe_response(200, listing).status_code == expected
