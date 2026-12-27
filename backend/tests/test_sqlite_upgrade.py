"""A local SQLite database from an older version must keep working after an update.

Alembic only runs on PostgreSQL. On SQLite, `create_all` adds missing tables but never touches
existing ones, so columns that newer versions add to them need a step of their own.
"""
import os
import sqlite3
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

os.environ["OGI_DB_PATH"] = ":memory:"
os.environ["OGI_USE_SQLITE"] = "true"
os.environ["OGI_SUPABASE_URL"] = ""
os.environ["OGI_SUPABASE_ANON_KEY"] = ""
os.environ["OGI_SUPABASE_SERVICE_ROLE_KEY"] = ""
os.environ["OGI_SUPABASE_JWT_SECRET"] = ""

from ogi.api import dependencies
from ogi.config import settings
from ogi.main import app


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "ogi.db"
    monkeypatch.setattr(settings, "telemetry_enabled", False)
    monkeypatch.setattr(settings, "database_path", str(path))
    return path


async def _add_entity_and_count(value: str) -> int:
    """Start OGI, add an entity to its only project, and return the size of the graph."""
    dependencies._graph_engines.clear()  # a new process has no graphs in memory yet
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            projects = await client.get("/api/v1/projects")
            assert projects.status_code == 200, projects.text
            project = (
                projects.json() or [(await client.post("/api/v1/projects", json={"name": "P"})).json()]
            )[0]
            assert "graph_version" not in project
            base = f"/api/v1/projects/{project['id']}"
            added = await client.post(f"{base}/entities", json={"type": "Domain", "value": value})
            assert added.status_code == 201, added.text
            return len((await client.get(f"{base}/graph")).json()["entities"])


@pytest.mark.asyncio
async def test_a_database_from_before_graph_version_keeps_working(db_path: Path) -> None:
    assert await _add_entity_and_count("old.example.com") == 1
    connection = sqlite3.connect(db_path)
    connection.execute("ALTER TABLE projects DROP COLUMN graph_version")
    connection.commit()
    connection.close()

    assert await _add_entity_and_count("new.example.com") == 2
    assert await _add_entity_and_count("next-start.example.com") == 3
