"""Immutable augmented ONNX download and schema-local model installation."""

import asyncio
import hashlib
import os
import tempfile
import zipfile
from pathlib import Path

import httpx
import oracledb

from glm.config import Settings
from glm.db.settings import OnnxSettings
from glm.db.sql import Connection, execute, identifier, one
from glm.ops.database import call_limit

MODEL_NAME = "GLM_MULTILINGUAL_E5_SMALL"
MODEL_SHA256 = "3edf789dad194922c6131dce3b4435d9541dfa4abfaea5f6a6a6f1d6dbf2bbf2"
MODEL_URL = (
    "https://adwc4pm.objectstorage.us-ashburn-1.oci.customer-oci.com/p/"
    "3ZkNN9ORHrCvTFBx5wXh_UnWT5SkudyzqzOFWkEwcDW32yRA1ZbOF-qeG-KQK7ba/n/"
    "adwc4pm/b/OML-ai-models/o/multilingual_e5_small_augmented.zip"
)


def verify_file(path: Path) -> Path:
    with path.open("rb") as file:
        actual = hashlib.file_digest(file, "sha256").hexdigest()
    if actual != MODEL_SHA256:
        raise ValueError(f"ONNX SHA-256 mismatch for {path}: {actual}")
    return path


async def fetch(settings: Settings | None = None) -> Path:
    """Use override without network; otherwise download, verify, and atomically populate cache."""
    settings = settings or Settings()
    if settings.onnx_model_path:
        return verify_file(settings.onnx_model_path.expanduser())
    directory = settings.model_cache.expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "multilingual_e5_small.onnx"
    if target.exists():
        return verify_file(target)
    with tempfile.TemporaryDirectory(dir=directory) as temporary:
        archive = Path(temporary) / "model.zip"
        async with httpx.AsyncClient(follow_redirects=True, timeout=120) as client:
            async with client.stream("GET", MODEL_URL) as response:
                response.raise_for_status()
                with archive.open("wb") as file:
                    async for part in response.aiter_bytes():
                        file.write(part)
        extracted = Path(temporary) / "model.onnx"
        with zipfile.ZipFile(archive) as zip_file:
            members = [n for n in zip_file.namelist() if n.endswith(".onnx")]
            if len(members) != 1:
                raise ValueError("Expected exactly one ONNX file in archive")
            with zip_file.open(members[0]) as source, extracted.open("wb") as destination:
                while part := source.read(1024 * 1024):
                    destination.write(part)
        verify_file(extracted)
        os.replace(extracted, target)
    return target


async def present(conn: Connection, model: str = MODEL_NAME) -> bool:
    return (
        await one(
            conn,
            "select model_name from user_mining_models where model_name=:n",
            {"n": identifier(model)},
        )
        is not None
    )


async def load(conn: Connection, path: Path, model: str = MODEL_NAME) -> None:
    """Model DDL commits implicitly; use a dedicated lifecycle connection."""
    if await present(conn, model):
        return
    await asyncio.to_thread(verify_file, path)
    blob = await conn.createlob(oracledb.DB_TYPE_BLOB)
    offset = 1
    with path.open("rb") as file:
        while part := file.read(1024 * 1024):
            await blob.write(part, offset)
            offset += len(part)
    with call_limit(conn, OnnxSettings().onnx_load_call_seconds):
        await execute(
            conn,
            """begin dbms_vector.load_onnx_model(model_name=>:n,model_data=>:b,
            metadata=>JSON('{"function":"embedding","embeddingOutput":"embedding",
            "input":{"input":["DATA"]}}')); end;""",
            {"n": identifier(model), "b": blob},
        )
