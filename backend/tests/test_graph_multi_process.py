"""Several API processes share one database, but each keeps its own in-memory graphs (#165).

A change made by one process, or by a background worker, must show up in the next graph read of
every other process.
"""
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient, Response

os.environ["OGI_DB_PATH"] = ":memory:"
os.environ["OGI_USE_SQLITE"] = "true"
os.environ["OGI_SUPABASE_URL"] = ""
os.environ["OGI_SUPABASE_ANON_KEY"] = ""
os.environ["OGI_SUPABASE_SERVICE_ROLE_KEY"] = ""
os.environ["OGI_SUPABASE_JWT_SECRET"] = ""

from ogi.api import dependencies
from ogi.config import settings
from ogi.db import database
from ogi.engine.graph_engine import GraphEngine
from ogi.main import app
from ogi.models import EdgeCreate, Entity, EntityType
from ogi.store.edge_store import EdgeStore
from ogi.store.entity_store import EntityStore


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings, "telemetry_enabled", False)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        async with app.router.lifespan_context(app):
            yield c


SwitchTo = Callable[[str], None]


@pytest.fixture
def switch_to(monkeypatch: pytest.MonkeyPatch) -> SwitchTo:
    """Choose which of two API processes, "A" or "B", handles the next requests.

    They share the app and the database here, and differ only in their graph cache.
    """
    caches: dict[str, dict[UUID, GraphEngine]] = {"A": {}, "B": {}}

    def switch(process: str) -> None:
        monkeypatch.setattr(dependencies, "_graph_engines", caches[process])

    return switch


@dataclass
class Chain:
    """A project with the graph a - b - c."""

    client: AsyncClient
    project_id: UUID
    entity_ids: list[str]
    edge_ids: list[str]

    @property
    def base(self) -> str:
        return f"/api/v1/projects/{self.project_id}"

    async def graph(self) -> dict[str, dict[str, object]]:
        """What GET /graph returns, by id."""
        body = (await self.client.get(f"{self.base}/graph")).json()
        return {item["id"]: item for item in [*body["entities"], *body["edges"]]}

    async def database(self) -> dict[str, dict[str, object]]:
        """The same from the list endpoints, which always read the database."""
        entities = (await self.client.get(f"{self.base}/entities")).json()
        edges = (await self.client.get(f"{self.base}/edges")).json()
        ids = {entity["id"] for entity in entities}
        # SQLite does not cascade deletes, so edges of deleted entities stay behind there.
        edges = [e for e in edges if e["source_id"] in ids and e["target_id"] in ids]
        return {item["id"]: item for item in [*entities, *edges]}


async def _ok(response: Awaitable[Response]) -> Response:
    result = await response
    assert result.is_success, result.text
    return result


@pytest.fixture
async def chain(client: AsyncClient) -> Chain:
    project = (await _ok(client.post("/api/v1/projects", json={"name": "Shared"}))).json()
    base = f"/api/v1/projects/{project['id']}"
    entity_ids = [
        (await _ok(client.post(f"{base}/entities", json={"type": "Person", "value": name}))).json()["id"]
        for name in "abc"
    ]
    edge_ids = [
        (
            await _ok(client.post(f"{base}/edges", json={"source_id": source, "target_id": target}))
        ).json()["id"]
        for source, target in zip(entity_ids, entity_ids[1:])
    ]
    return Chain(client, UUID(project["id"]), entity_ids, edge_ids)


async def _create_entity(chain: Chain) -> None:
    await _ok(chain.client.post(f"{chain.base}/entities", json={"type": "Person", "value": "d"}))


async def _update_entity(chain: Chain) -> None:
    await _ok(chain.client.patch(f"{chain.base}/entities/{chain.entity_ids[0]}", json={"value": "new"}))


async def _delete_entity(chain: Chain) -> None:
    await _ok(chain.client.delete(f"{chain.base}/entities/{chain.entity_ids[0]}"))


async def _bulk_delete_entities(chain: Chain) -> None:
    await _ok(
        chain.client.post(f"{chain.base}/entities/bulk-delete", json={"entity_ids": chain.entity_ids[:2]})
    )


async def _create_edge(chain: Chain) -> None:
    a, _b, c = chain.entity_ids
    await _ok(chain.client.post(f"{chain.base}/edges", json={"source_id": a, "target_id": c}))


async def _update_edge(chain: Chain) -> None:
    await _ok(chain.client.patch(f"{chain.base}/edges/{chain.edge_ids[0]}", json={"label": "new"}))


async def _delete_edge(chain: Chain) -> None:
    await _ok(chain.client.delete(f"{chain.base}/edges/{chain.edge_ids[0]}"))


async def _import_json(chain: Chain) -> None:
    content = json.dumps(
        {
            "entities": [{"id": n, "type": "Person", "value": n} for n in ("a", "imported")],
            "edges": [{"source_id": "a", "target_id": "imported"}],
        }
    )
    summary = await _ok(
        chain.client.post(f"{chain.base}/import/json", files={"file": ("graph.json", content)})
    )
    assert (summary.json()["entities_added"], summary.json()["edges_added"]) == (1, 1)


async def _import_csv(chain: Chain) -> None:
    content = "type,value,notes\nPerson,a,changed\nPerson,imported,\n"
    summary = await _ok(
        chain.client.post(f"{chain.base}/import/csv", files={"file": ("graph.csv", content)})
    )
    assert (summary.json()["entities_added"], summary.json()["entities_merged"]) == (1, 1)


async def _save_transform_result(chain: Chain) -> None:
    """What the transform worker and the AI Investigator do, in processes of their own."""
    assert database.async_session_maker is not None
    async with database.async_session_maker() as session:
        found = await EntityStore(session).save(
            chain.project_id, Entity(type=EntityType.PERSON, value="found", project_id=chain.project_id)
        )
        await EdgeStore(session).create(
            chain.project_id, EdgeCreate(source_id=UUID(chain.entity_ids[0]), target_id=found.id)
        )


Change = Callable[[Chain], Awaitable[None]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        _create_entity,
        _update_entity,
        _delete_entity,
        _bulk_delete_entities,
        _create_edge,
        _update_edge,
        _delete_edge,
        _import_json,
        _import_csv,
        _save_transform_result,
    ],
)
async def test_a_change_in_one_process_reaches_the_others(
    chain: Chain, switch_to: SwitchTo, change: Change
) -> None:
    switch_to("A")
    before = await chain.graph()
    assert before == await chain.database()

    switch_to("B")
    await change(chain)

    switch_to("A")
    after = await chain.graph()
    assert after != before
    assert after == await chain.database()


@pytest.mark.asyncio
async def test_stats_neighbors_and_analysis_follow_changes_in_other_processes(
    chain: Chain, switch_to: SwitchTo
) -> None:
    a, _b, c = chain.entity_ids
    switch_to("A")
    await chain.graph()

    switch_to("B")
    await _create_edge(chain)

    switch_to("A")
    stats = (await chain.client.get(f"{chain.base}/graph/stats")).json()
    neighbors = (await chain.client.get(f"{chain.base}/graph/neighbors/{a}")).json()
    analysis = (
        await chain.client.post(f"{chain.base}/graph/analyze", json={"algorithm": "degree_centrality"})
    ).json()
    assert stats["edge_count"] == 3
    assert c in {entity["id"] for entity in neighbors["entities"]}
    assert len(set(analysis["scores"].values())) == 1  # a triangle: all three are equal


@pytest.mark.asyncio
async def test_a_process_sees_its_own_change_after_one_in_another_process(
    chain: Chain, switch_to: SwitchTo
) -> None:
    switch_to("A")
    await chain.graph()
    switch_to("B")
    await _create_entity(chain)
    switch_to("A")
    await _update_edge(chain)

    assert await chain.graph() == await chain.database()


@pytest.mark.asyncio
async def test_a_change_made_while_the_graph_is_loading_is_not_missed(
    chain: Chain, switch_to: SwitchTo, monkeypatch: pytest.MonkeyPatch
) -> None:
    list_entities = EntityStore.list_by_project
    changed = False

    async def list_then_change(store: EntityStore, project_id: UUID) -> list[Entity]:
        nonlocal changed
        entities = await list_entities(store, project_id)
        if not changed:
            changed = True
            await _create_entity(chain)
        return entities

    monkeypatch.setattr(EntityStore, "list_by_project", list_then_change)
    switch_to("A")
    await chain.graph()
    assert changed

    assert await chain.graph() == await chain.database()


@pytest.mark.asyncio
async def test_an_unchanged_graph_is_read_from_the_database_only_once(
    chain: Chain, switch_to: SwitchTo, monkeypatch: pytest.MonkeyPatch
) -> None:
    list_entities = EntityStore.list_by_project
    loads = 0

    async def count_loads(store: EntityStore, project_id: UUID) -> list[Entity]:
        nonlocal loads
        loads += 1
        return await list_entities(store, project_id)

    monkeypatch.setattr(EntityStore, "list_by_project", count_loads)
    switch_to("A")
    for path in ("graph", "graph", "graph/stats", f"graph/neighbors/{chain.entity_ids[0]}"):
        await _ok(chain.client.get(f"{chain.base}/{path}"))

    assert loads == 1
