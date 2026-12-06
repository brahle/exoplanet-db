"""variable_stars: catalogue flags, epoch scale, and period-less eclipsing entries

Online-safe expand step: nullable columns without defaults and DROP NOT NULL are catalogue
-only changes in PostgreSQL (no table rewrite, no scan). lock_timeout keeps the brief
ACCESS EXCLUSIVE lock from queueing behind a long read and stalling the API; a timeout
fails the PreSync hook, which ArgoCD retries.

Revision ID: f5c8d2a7b391
Revises: e4b7a19c3f60
Create Date: 2026-12-06 03:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f5c8d2a7b391"
down_revision: str | Sequence[str] | None = "e4b7a19c3f60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_COLUMNS = (
    sa.Column("epoch_jd", sa.Float(), nullable=True),
    sa.Column("epoch_scale", sa.String(8), nullable=True),
    sa.Column("var_flag", sa.SmallInteger(), nullable=True),
    sa.Column("period_limit_flag", sa.String(2), nullable=True),
    sa.Column("period_uncertainty_flag", sa.String(2), nullable=True),
)


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '10s'")
    with op.batch_alter_table("variable_stars") as batch:
        for column in NEW_COLUMNS:
            batch.add_column(column.copy())
        batch.alter_column("period_d", existing_type=sa.Float(), nullable=True)


def downgrade() -> None:
    # Period-less rows must go before the column can be NOT NULL again
    op.execute("DELETE FROM variable_stars WHERE period_d IS NULL")
    with op.batch_alter_table("variable_stars") as batch:
        batch.alter_column("period_d", existing_type=sa.Float(), nullable=False)
        for column in reversed(NEW_COLUMNS):
            batch.drop_column(column.name)
