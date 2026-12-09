"""reports: valid_to and retirement, so superseded source reports are retired, not deleted

Online-safe expand step: nullable columns without defaults are catalogue-only changes in
PostgreSQL (no rewrite, no scan), under a short lock_timeout. The previous app version
ignores both columns.

Revision ID: b9e4c7a2d813
Revises: a7d3e9b1c254
Create Date: 2026-12-09 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "b9e4c7a2d813"
down_revision: str | Sequence[str] | None = "a7d3e9b1c254"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '10s'")
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    with op.batch_alter_table("reports") as batch:
        batch.add_column(sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("retirement", json_type, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        batch.drop_column("retirement")
        batch.drop_column("valid_to")
