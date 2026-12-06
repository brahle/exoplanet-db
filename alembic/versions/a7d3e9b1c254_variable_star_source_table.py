"""variable_stars.source_table: which of a catalogue's tables a row came from

Online-safe expand step: one nullable column without a default (catalogue-only change in
PostgreSQL, no rewrite), under a short lock_timeout.

Revision ID: a7d3e9b1c254
Revises: f5c8d2a7b391
Create Date: 2026-12-06 04:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a7d3e9b1c254"
down_revision: str | Sequence[str] | None = "f5c8d2a7b391"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '10s'")
    with op.batch_alter_table("variable_stars") as batch:
        batch.add_column(sa.Column("source_table", sa.String(40), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("variable_stars") as batch:
        batch.drop_column("source_table")
