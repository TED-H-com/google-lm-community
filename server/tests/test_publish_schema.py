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
