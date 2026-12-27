"""The web application's API types and mock schemas are generated from this server."""

import json
from pathlib import Path

from glm.api.app import create_app

WEB = Path(__file__).parents[2] / "web" / "src"
HOW = "run `pnpm --dir web gen:api` and commit web/src/api/generated.ts and the mock schema"


def test_generated_web_types_are_current() -> None:
    spec = create_app().openapi()
    schemas = spec["components"]["schemas"]
    snapshot = json.loads((WEB / "mocks" / "schema.generated.json").read_text())
    stale = sorted(
        name for name in schemas.keys() | snapshot.keys() if schemas.get(name) != snapshot.get(name)
    )
    assert not stale, f"{HOW}; schemas that differ: {stale}"
    generated = (WEB / "api" / "generated.ts").read_text()
    missing = [path for path in spec["paths"] if f'"{path}": {{' not in generated]
    assert not missing, f"{HOW}; routes missing from the generated types: {missing}"
