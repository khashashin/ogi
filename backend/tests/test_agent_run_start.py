"""Starting (and retrying) an AI investigation must be safe against races and partial writes.

These tests reproduce two reported defects through the public API:

* #166: two simultaneous starts both pass the "is a run active?" check. The database lets only
  one of them in, and the loser must get the documented 409, not a server error.
* #167: the run and its first step belong together. If the step cannot be written, no active run
  may stay behind, because it would never be picked up and would block every later start.
"""
import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import event, text, update
from sqlalchemy.exc import OperationalError
from sqlmodel import select

os.environ["OGI_DB_PATH"] = ":memory:"
os.environ["OGI_USE_SQLITE"] = "true"
os.environ["OGI_SUPABASE_URL"] = ""
os.environ["OGI_SUPABASE_ANON_KEY"] = ""
os.environ["OGI_SUPABASE_SERVICE_ROLE_KEY"] = ""
os.environ["OGI_SUPABASE_JWT_SECRET"] = ""
os.environ["OGI_API_KEY_ENCRYPTION_KEY"] = "k0f97udxEhQ4duzTQESsQNmjUG74U7SMiFd7LrD0WBE="

from ogi.agent.models import AgentRun, AgentRunStatus
from ogi.agent.store import ACTIVE_RUN_STATUSES, AgentRunStore, AgentStepStore
from ogi.config import settings
from ogi.db import database as db_module
from ogi.main import app

START_PAYLOAD = {
    "prompt": "Investigate",
    "scope": {"mode": "all", "entity_ids": []},
    "provider": "openai",
    "model": "gpt-4.1-mini",
}

# Same index as in alembic/versions/b7c1d2e3f4a5. SQLite gets its schema from create_all,
# which does not know about it, so the tests have to add it themselves.
ACTIVE_RUN_INDEX = """
CREATE UNIQUE INDEX uq_agent_runs_active_per_project
ON agent_runs (project_id)
WHERE status IN ('pending', 'running', 'paused')
"""


@pytest.fixture
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    # A file, not :memory:. An in-memory database shares one connection between all sessions,
    # so two requests would also share one transaction and could not race each other.
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "ogi.db"))
    monkeypatch.setattr(settings, "telemetry_enabled", False)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        async with app.router.lifespan_context(app):
            assert db_module.engine is not None
            async with db_module.engine.begin() as conn:
                await conn.execute(text(ACTIVE_RUN_INDEX))
            yield c


async def _create_project(client: AsyncClient) -> UUID:
    response = await client.post("/api/v1/projects", json={"name": "AgentStart"})
    assert response.status_code == 201
    return UUID(response.json()["id"])


async def _launch_path(client: AsyncClient, project_id: UUID, action: str) -> str:
    """Path that creates a new run: a plain start, or the retry of an already failed run."""
    base = f"/api/v1/projects/{project_id}/agent"
    if action == "start":
        return f"{base}/start"

    started = await client.post(f"{base}/start", json=START_PAYLOAD)
    assert started.status_code == 201
    source_run_id = UUID(started.json()["id"])
    assert db_module.async_session_maker is not None
    async with db_module.async_session_maker() as session:
        await session.execute(
            update(AgentRun)
            .where(AgentRun.id == source_run_id)
            .values(status=AgentRunStatus.FAILED)
        )
        await session.commit()
    return f"{base}/runs/{source_run_id}/retry"


async def _launch(client: AsyncClient, path: str) -> Response:
    return await client.post(path, json=START_PAYLOAD)


async def _active_runs(project_id: UUID) -> list[AgentRun]:
    assert db_module.async_session_maker is not None
    async with db_module.async_session_maker() as session:
        result = await session.execute(
            select(AgentRun)
            .where(AgentRun.project_id == project_id)
            .where(AgentRun.status.in_(ACTIVE_RUN_STATUSES))
        )
        return list(result.scalars().all())


@contextmanager
def _step_inserts_fail() -> Iterator[None]:
    """Fail every INSERT into agent_steps, as a connection lost at that moment would."""
    assert db_module.engine is not None
    sync_engine = db_module.engine.sync_engine

    def fail(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("INSERT INTO AGENT_STEPS"):
            raise OperationalError(statement, None, Exception("connection lost"))

    event.listen(sync_engine, "before_cursor_execute", fail)
    try:
        yield
    finally:
        event.remove(sync_engine, "before_cursor_execute", fail)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["start", "retry"])
async def test_simultaneous_launch_returns_conflict(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    project_id = await _create_project(client)
    path = await _launch_path(client, project_id, action)

    # Hold both requests right after the pre-check, so both have seen "no active run".
    both_checked = asyncio.Barrier(2)
    original = AgentRunStore.get_active_for_project

    async def check_then_wait(self: AgentRunStore, checked_project_id: UUID) -> AgentRun | None:
        active = await original(self, checked_project_id)
        await asyncio.wait_for(both_checked.wait(), timeout=10)
        return active

    monkeypatch.setattr(AgentRunStore, "get_active_for_project", check_then_wait)

    responses = await asyncio.gather(_launch(client, path), _launch(client, path))

    assert len(await _active_runs(project_id)) == 1
    assert sorted(response.status_code for response in responses) == [201, 409]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["start", "retry"])
async def test_failed_first_step_does_not_block_later_runs(
    client: AsyncClient, action: str
) -> None:
    project_id = await _create_project(client)
    path = await _launch_path(client, project_id, action)

    with _step_inserts_fail():
        failed = await _launch(client, path)
    assert failed.status_code == 500

    # Give the worker's recovery its chance: everything left behind is a day old by now.
    assert db_module.async_session_maker is not None
    async with db_module.async_session_maker() as session:
        await session.execute(
            update(AgentRun)
            .where(AgentRun.project_id == project_id)
            .values(updated_at=datetime.now(timezone.utc) - timedelta(days=1))
        )
        await session.commit()
        await AgentStepStore(session).recover_stale_claims(timeout_seconds=60)
        await AgentRunStore(session).recover_stale_runs(timeout_seconds=60)
        claimed = await AgentStepStore(session).claim_next_runnable_step(
            "worker", stale_after_seconds=60
        )
    assert claimed is None

    assert await _active_runs(project_id) == []
    assert (await _launch(client, path)).status_code == 201
