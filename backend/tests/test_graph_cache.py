"""The in-memory graph is only a cache of the database.

* #163: every graph read must see the whole project, also right after a restart, when the cache
  is still empty. Only GET /graph used to load it.
* #164: deleting a project must release its cached graph.
"""
import gc
import os
import weakref
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient

os.environ["OGI_DB_PATH"] = ":memory:"
os.environ["OGI_USE_SQLITE"] = "true"
os.environ["OGI_SUPABASE_URL"] = ""
os.environ["OGI_SUPABASE_ANON_KEY"] = ""
os.environ["OGI_SUPABASE_SERVICE_ROLE_KEY"] = ""
os.environ["OGI_SUPABASE_JWT_SECRET"] = ""
os.environ["OGI_API_KEY_ENCRYPTION_KEY"] = "k0f97udxEhQ4duzTQESsQNmjUG74U7SMiFd7LrD0WBE="

from ogi.api import dependencies
from ogi.config import settings
from ogi.main import app


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings, "telemetry_enabled", False)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        async with app.router.lifespan_context(app):
            yield c


async def _add_entity(client: AsyncClient, base: str, value: str) -> str:
    response = await client.post(f"{base}/entities", json={"type": "Domain", "value": value})
    assert response.status_code == 201
    return response.json()["id"]


async def _project_with_chain(client: AsyncClient) -> tuple[str, list[str]]:
    """A project with the graph a - b - c. Returns its base path and the entity ids."""
    response = await client.post("/api/v1/projects", json={"name": "GraphCache"})
    assert response.status_code == 201
    base = f"/api/v1/projects/{response.json()['id']}"
    ids = [await _add_entity(client, base, f"{name}.example.com") for name in "abc"]
    for source_id, target_id in zip(ids, ids[1:]):
        edge = await client.post(
            f"{base}/edges", json={"source_id": source_id, "target_id": target_id}
        )
        assert edge.status_code == 201
    return base, ids


def _restart_process() -> None:
    """A restarted server has the same database but an empty graph cache."""
    dependencies._graph_engines.clear()


@pytest.mark.asyncio
async def test_stats_is_complete_after_restart(client: AsyncClient) -> None:
    base, _ids = await _project_with_chain(client)
    _restart_process()

    stats = (await client.get(f"{base}/graph/stats")).json()

    assert (stats["entity_count"], stats["edge_count"]) == (3, 2)


@pytest.mark.asyncio
async def test_neighbors_are_complete_after_restart(client: AsyncClient) -> None:
    base, (a, b, c) = await _project_with_chain(client)
    _restart_process()

    body = (await client.get(f"{base}/graph/neighbors/{b}")).json()

    assert {entity["id"] for entity in body["entities"]} == {a, c}
    assert len(body["edges"]) == 2


@pytest.mark.asyncio
async def test_analysis_is_complete_after_restart(client: AsyncClient) -> None:
    base, ids = await _project_with_chain(client)
    _restart_process()

    response = await client.post(
        f"{base}/graph/analyze", json={"algorithm": "degree_centrality"}
    )

    assert set(response.json()["scores"]) == set(ids)


@pytest.mark.asyncio
async def test_stats_is_complete_when_a_write_comes_first_after_restart(
    client: AsyncClient,
) -> None:
    base, _ids = await _project_with_chain(client)
    _restart_process()
    await _add_entity(client, base, "d.example.com")

    stats = (await client.get(f"{base}/graph/stats")).json()

    assert (stats["entity_count"], stats["edge_count"]) == (4, 2)


@pytest.mark.asyncio
async def test_deleting_a_project_releases_its_graph(client: AsyncClient) -> None:
    base, _ids = await _project_with_chain(client)
    assert (await client.get(f"{base}/graph")).status_code == 200
    cached = weakref.ref(dependencies.get_graph_engine(UUID(base.rsplit("/", 1)[1])))

    assert (await client.delete(base)).status_code == 204

    gc.collect()
    assert cached() is None
