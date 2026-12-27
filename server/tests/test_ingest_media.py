import base64
import io
import json
from pathlib import Path
from typing import cast

import httpx
import pytest
from conftest import Sandbox
from ingest_support import http_peer
from PIL import Image

from glm.api.app import create_app
from glm.db.sql import transaction
from glm.dto import SourceCreate
from glm.ingest import service
from glm.ingest.extract import sniff
from glm.jobs.worker import Worker
from glm.llm.base import ImageInput
from glm.llm.fake import FakeModel
from glm.store import ingestion


async def test_jpeg_bytes_reach_ocr_and_are_stored_as_jpeg(
    db: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_file = tmp_path / "vision.toml"
    model_file.write_text(
        '[profiles.vision_fake]\nprovider = "fake"\nmodel = "vision-test"\nvision = true\n'
        '[defaults]\nvision = "vision_fake"\n'
    )
    monkeypatch.setenv("GLM_MODELS_FILE", str(model_file))
    data_file = io.BytesIO()
    with Image.new("RGB", (20, 10), "white") as image:
        image.save(data_file, format="JPEG")
    data = data_file.getvalue()
    FakeModel.reset_vision(["臺灣 research evidence"])
    try:
        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn,
                SourceCreate(
                    kind="file", media_type="text/plain", metadata={"filename": "wrong.txt"}
                ),
                data,
            )
        source_id = created["source"]["id"]
        worker = Worker(db.registry)
        assert await worker.tick() == 1
        await worker.drain()
        async with db.connection() as conn:
            source = await ingestion.detail(conn, source_id)
            assert source["status"] == "ready", source["status_detail"]
            version = await ingestion.version(conn, source_id)
        assert sniff(data, "wrong.txt", "text/plain") == "image/jpeg"
        assert source["media_type"] == version["raw_media_type"] == "image/jpeg"
        assert version["text_content"] == "臺灣 research evidence"
        assert len(FakeModel.vision_calls) == 1
        images = cast(list[ImageInput], FakeModel.vision_calls[0]["images"])
        assert len(images) == 1 and images[0].data == data and images[0].media_type == "image/jpeg"

        db.registry.settings.auth_disabled = True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://test",
        ) as client:
            response = await client.get(f"/api/v1/notebooks/test/sources/{source_id}/raw")
        assert response.content == data and response.headers["content-type"] == "image/jpeg"
    finally:
        FakeModel.reset_vision()


# Twenty milliseconds of silence, encoded as Ogg Opus and FLAC respectively.
@pytest.mark.parametrize(
    ("encoded", "media_type"),
    [
        (
            "T2dnUwACAAAAAAAAAAAAAAAAAAAAAGS5xGoBE09wdXNIZWFkAQE4AUAfAAAAAABPZ2dTAAAAAAAA"
            "AAAAAAAAAAABAAAASZW+VAEuT3B1c1RhZ3MGAAAAZmZtcGVnAQAAABQAAABlbmNvZGVyPUxhdmMg"
            "bGlib3B1c09nZ1MABPgEAAAAAAAAAAAAAAIAAAAgIbwkAgMDmP/+mP/+",
            "audio/ogg",
        ),
        (
            "ZkxhQwAAACICQAJAAAAAAASVAfQA8AAAAAAAAAAAAAAAAAAAAAAAAAAAhAAADgYAAABmZm1wZWcA"
            "AAAA//hkCACfNwAAAEEt",
            "audio/flac",
        ),
    ],
    ids=["ogg", "flac"],
)
async def test_audio_signature_reaches_transcriber_and_raw_response(
    db: Sandbox, monkeypatch: pytest.MonkeyPatch, encoded: str, media_type: str
) -> None:
    data = base64.b64decode(encoded)
    requests: list[tuple[str, bytes]] = []

    def transcriber(path: str, body: bytes, headers: dict[str, str]) -> tuple[int, dict, bytes]:
        requests.append((path, body))
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"text": "語音 evidence"}).encode(),
        )

    async with http_peer(transcriber) as base:
        monkeypatch.setenv("GLM_TRANSCRIPTION_BASE_URL", base + "/v1")
        monkeypatch.setenv("GLM_TRANSCRIPTION_MODEL", "fake-transcriber")
        monkeypatch.delenv("GLM_TRANSCRIPTION_API_KEY", raising=False)
        async with db.connection() as conn, transaction(conn):
            created = await service.create(
                conn,
                SourceCreate(
                    kind="file", media_type="audio/mpeg", metadata={"filename": "wrong.mp3"}
                ),
                data,
            )
        source_id = created["source"]["id"]
        worker = Worker(db.registry)
        assert await worker.tick() == 1
        await worker.drain()
        assert len(requests) == 1 and requests[0][0] == "/v1/audio/transcriptions"
        uploaded_type = requests[0][1].split(b"Content-Type: ", 1)[1].split(b"\r\n", 1)[0].decode()
        assert uploaded_type == media_type
        assert data in requests[0][1]
        async with db.connection() as conn:
            source = await ingestion.detail(conn, source_id)
            assert source["status"] == "ready", source["status_detail"]
            version = await ingestion.version(conn, source_id)
        assert sniff(data, "wrong.mp3", "audio/mpeg") == media_type
        assert source["media_type"] == version["raw_media_type"] == media_type
        assert version["text_content"] == "語音 evidence"

        db.registry.settings.auth_disabled = True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(registry=db.registry)),
            base_url="http://test",
        ) as client:
            response = await client.get(f"/api/v1/notebooks/test/sources/{source_id}/raw")
        assert response.content == data and response.headers["content-type"] == media_type
