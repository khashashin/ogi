"""Uploads must be bounded while they are read, not after (#168).

Checking the size of a file that is already in memory protects nothing: a large enough upload
exhausts the API process before the check runs. The same goes for a small archive that unpacks
to a huge file.
"""
import io
import json
import os
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient, Response
from starlette.datastructures import UploadFile

os.environ["OGI_DB_PATH"] = ":memory:"
os.environ["OGI_USE_SQLITE"] = "true"
os.environ["OGI_SUPABASE_URL"] = ""
os.environ["OGI_SUPABASE_ANON_KEY"] = ""
os.environ["OGI_SUPABASE_SERVICE_ROLE_KEY"] = ""
os.environ["OGI_SUPABASE_JWT_SECRET"] = ""

from ogi.config import settings
from ogi.main import app

LIMIT = 10_000
OVERSIZED = 1_000_000
# How far past the limit a read may go before it notices, e.g. one chunk.
READ_SLACK = 100_000

GRAPHML = (
    '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">'
    '<key id="type" for="node" attr.name="type"/><key id="value" for="node" attr.name="value"/>'
    '<graph id="G" edgedefault="directed"><node id="n1">'
    '<data key="type">Domain</data><data key="value">import.example.com</data>'
    "</node></graph></graphml>"
)


@pytest.fixture
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings, "telemetry_enabled", False)
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    monkeypatch.setattr(settings, "media_upload_max_bytes", LIMIT)
    monkeypatch.setattr(settings, "import_max_bytes", LIMIT)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        async with app.router.lifespan_context(app):
            yield c


@pytest.fixture
def bytes_read(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Size of every chunk the routes take from an upload."""
    sizes: list[int] = []
    original = UploadFile.read

    async def recording_read(self: UploadFile, size: int = -1) -> bytes:
        data = await original(self, size)
        sizes.append(len(data))
        return data

    monkeypatch.setattr(UploadFile, "read", recording_read)
    return sizes


async def _project(client: AsyncClient) -> str:
    response = await client.post("/api/v1/projects", json={"name": "Uploads"})
    assert response.status_code == 201
    return f"/api/v1/projects/{response.json()['id']}"


async def _upload_image(client: AsyncClient, base: str, size: int) -> Response:
    person = await client.post(f"{base}/entities", json={"type": "Person", "value": "Jane Doe"})
    assert person.status_code == 201
    return await client.post(
        f"{base}/entities/{person.json()['id']}/person-image",
        files={"file": ("jane.png", b"x" * size, "image/png")},
    )


def _import_file(kind: str, size: int) -> bytes:
    """A valid import file with one entity, padded to `size` bytes."""
    if kind == "json":
        entity = {"id": "1", "type": "Domain", "value": "import.example.com"}
        return json.dumps({"entities": [entity], "edges": []}).encode().ljust(size)
    if kind == "csv":
        return b"type,value\nDomain,import.example.com\n".ljust(size, b"\n")
    if kind == "graphml":
        return GRAPHML.encode().ljust(size)
    return _mtgx(GRAPHML.encode().ljust(size), zipfile.ZIP_STORED)


def _mtgx(graphml: bytes, compression: int) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        archive.writestr("Graphs/Graph1.graphml", graphml)
    return buffer.getvalue()


async def _import(client: AsyncClient, base: str, kind: str, content: bytes) -> Response:
    return await client.post(f"{base}/import/{kind}", files={"file": (f"graph.{kind}", content)})


async def _assert_rejected(client: AsyncClient, base: str, response: Response) -> None:
    assert response.status_code == 400
    assert "too large" in response.json()["error"]["message"]
    assert (await client.get(f"{base}/entities")).json() == []


@pytest.mark.asyncio
async def test_oversized_image_is_not_read_completely(
    client: AsyncClient, bytes_read: list[int]
) -> None:
    response = await _upload_image(client, await _project(client), OVERSIZED)

    assert response.status_code == 400
    assert "too large" in response.json()["error"]["message"]
    assert sum(bytes_read) <= LIMIT + READ_SLACK


@pytest.mark.asyncio
async def test_image_of_exactly_the_limit_is_accepted(client: AsyncClient) -> None:
    response = await _upload_image(client, await _project(client), LIMIT)

    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["json", "csv", "graphml", "maltego"])
async def test_oversized_import_is_rejected(
    client: AsyncClient, bytes_read: list[int], kind: str
) -> None:
    base = await _project(client)

    response = await _import(client, base, kind, _import_file(kind, OVERSIZED))

    await _assert_rejected(client, base, response)
    assert sum(bytes_read) <= LIMIT + READ_SLACK


@pytest.mark.asyncio
async def test_small_archive_that_unpacks_to_a_huge_file_is_rejected(client: AsyncClient) -> None:
    base = await _project(client)
    archive = _mtgx(GRAPHML.encode().ljust(OVERSIZED), zipfile.ZIP_DEFLATED)
    assert len(archive) < LIMIT

    response = await _import(client, base, "maltego", archive)

    await _assert_rejected(client, base, response)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["json", "csv", "graphml"])
async def test_import_of_exactly_the_limit_is_accepted(client: AsyncClient, kind: str) -> None:
    base = await _project(client)

    response = await _import(client, base, kind, _import_file(kind, LIMIT))

    assert response.status_code == 200
    assert response.json()["entities_added"] == 1
