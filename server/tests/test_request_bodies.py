import re
from typing import Any

import httpx
import pytest
from conftest import Sandbox
from pydantic import SecretStr

from glm.api.app import create_app


def json_bodies(schema: dict[str, Any]):
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            body = operation.get("requestBody", {}).get("content", {}).get("application/json")
            if body:
                yield method, path, body["schema"]


def test_every_typed_request_object_is_closed() -> None:
    schema = create_app().openapi()
    visited: set[str] = set()

    def check(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                check(item)
        elif isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                if name not in visited:
                    visited.add(name)
                    check(schema["components"]["schemas"][name])
            elif node.get("type") == "object" and "properties" in node:
                assert node.get("additionalProperties") is False, node.get("title")
            for value in node.values():
                check(value)

    for _, _, body in json_bodies(schema):
        check(body)
    assert {"NotebookPatch", "Parameters", "Host", "ScheduleSpec"} <= {
        name.split("-")[0] for name in visited
    }


def test_openai_protocol_extensions_remain_open() -> None:
    from glm.openai_compat.models import CompletionRequest

    body = CompletionRequest.model_validate(
        {
            "model": "test",
            "seed": 123,
            "stream_options": {"include_usage": True, "client_extension": True},
            "messages": [
                {
                    "role": "user",
                    "name": "client",
                    "content": [{"type": "text", "text": "臺灣😀𠮷", "client_extension": True}],
                }
            ],
        }
    )
    assert body.messages[0].text() == "臺灣😀𠮷"
    assert body.stream_options and body.stream_options.include_usage


async def test_unknown_fields_return_problem_for_every_json_endpoint(db: Sandbox) -> None:
    db.registry.settings.owner_token = SecretStr("test-owner")
    app = create_app(registry=db.registry)
    headers = {"Authorization": "Bearer test-owner", "X-GLM-Request": "1"}
    count = 0
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local", headers=headers
    ) as client:
        for method, path, _ in json_bodies(app.openapi()):
            path = re.sub(r"\{[^}]+\}", "01ARZ3NDEKTSV4RRFFQ69G5FAV", path.replace("{nb}", "test"))
            response = await client.request(method, path, json={"unknown_field": "must reject"})
            assert response.status_code == 422, (method, path, response.text)
            assert response.headers["content-type"] == "application/problem+json"
            assert "body.unknown_field: Extra inputs are not permitted" in response.json()["detail"]
            count += 1
        response = await client.patch("/api/v1/notebooks/test", json={"titel": "x"})
        assert response.status_code == 422
        # The extension map remains open, and normal notebook writes still work.
        response = await client.patch(
            "/api/v1/notebooks/test",
            json={"title": "臺灣😀𠮷", "settings": {"plugin_option": {"arbitrary": True}}},
        )
        assert response.status_code == 200, response.text
        assert response.json()["settings"]["plugin_option"] == {"arbitrary": True}
    print(f"Strict request bodies verified through {count} JSON endpoints")


async def test_nested_request_fields_rejected_and_maps_stay_open(db: Sandbox) -> None:
    db.registry.settings.owner_token = SecretStr("test-owner")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
        base_url="http://local",
        headers={"Authorization": "Bearer test-owner"},
    ) as client:
        for body, location in (
            ({"kind": "briefing", "parameters": {"lenght": "short"}}, "parameters.lenght"),
            (
                {
                    "kind": "audio_overview",
                    "parameters": {"hosts": [{"name": "Alex", "voise": "x"}, {"name": "Jamie"}]},
                },
                "parameters.hosts.0.voise",
            ),
        ):
            response = await client.post("/api/v1/notebooks/test/artifacts", json=body)
            assert response.status_code == 422, response.text
            assert location in response.json()["detail"]
        response = await client.post(
            "/api/v1/notebooks/test/artifacts/unused/schedule",
            json={"name": "schedule", "spec": {"daily_at": "09:00", "timeznoe": "UTC"}},
        )
        assert response.status_code == 422 and "spec.timeznoe" in response.json()["detail"]
    from glm.ingest.api_models import PatchBody
    from glm.studio.types import Parameters

    assert PatchBody(metadata={"custom": 1}, refresh_policy={"future": True}).metadata == {
        "custom": 1
    }
    assert Parameters(pronunciation={"𠮷": "Yoshi"}).pronunciation == {"𠮷": "Yoshi"}


@pytest.mark.measure
async def test_misspelt_notebook_field(db: Sandbox):
    db.registry.settings.owner_token = SecretStr("test-owner")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(registry=db.registry)), base_url="http://local"
    ) as client:
        response = await client.patch(
            "/api/v1/notebooks/test",
            json={"titel": "x"},
            headers={"Authorization": "Bearer test-owner"},
        )
    print(f"misspelt title: {response.status_code}, {response.headers['content-type']}")
