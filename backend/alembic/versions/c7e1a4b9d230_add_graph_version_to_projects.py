"""add graph_version to projects

Counts the changes to a project's entities and edges, so that every API process can tell
whether the graph it has in memory is still current.

Revision ID: c7e1a4b9d230
Revises: 95b728f80eaf
Create Date: 2026-12-27 20:30:00
"""

from alembic import op
import sqlalchemy as sa


revision = "c7e1a4b9d230"
down_revision = "95b728f80eaf"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "projects",
        sa.Column("graph_version", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("projects", "graph_version")
