"""gaia_nss_orbits: Gaia DR3 non-single-star two-body orbits (counter-evidence, Nexus 89c604c1)

A new table only; no existing table is touched or locked.

Revision ID: c6f1a8d3e520
Revises: b9e4c7a2d813
Create Date: 2026-12-09 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c6f1a8d3e520"
down_revision: str | Sequence[str] | None = "b9e4c7a2d813"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "gaia_nss_orbits",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("source_id", sa.String(20), nullable=False),
        sa.Column("model_type", sa.String(40), nullable=False),
        sa.Column("vizier_table", sa.String(24), nullable=False),
        sa.Column("ra_deg", sa.Float(), nullable=False),
        sa.Column("dec_deg", sa.Float(), nullable=False),
        sa.Column("period_d", sa.Float(), nullable=False),
        sa.Column("period_err_d", sa.Float(), nullable=True),
        sa.Column("t_periastron_d", sa.Float(), nullable=True),
        sa.Column("t_periastron_err_d", sa.Float(), nullable=True),
        sa.Column("eccentricity", sa.Float(), nullable=True),
        sa.Column("eccentricity_err", sa.Float(), nullable=True),
        sa.Column("k1_km_s", sa.Float(), nullable=True),
        sa.Column("k1_err_km_s", sa.Float(), nullable=True),
        sa.Column("k2_km_s", sa.Float(), nullable=True),
        sa.Column("k2_err_km_s", sa.Float(), nullable=True),
        sa.Column("significance", sa.Float(), nullable=True),
        sa.Column("goodness_of_fit", sa.Float(), nullable=True),
        sa.Column("flags", sa.BigInteger(), nullable=True),
    )
    op.create_index("ix_gaia_nss_orbits_source_id", "gaia_nss_orbits", ["source_id"])
    op.create_index("idx_gaia_nss_orbits_coords", "gaia_nss_orbits", ["dec_deg", "ra_deg"])


def downgrade() -> None:
    op.drop_index("idx_gaia_nss_orbits_coords", table_name="gaia_nss_orbits")
    op.drop_index("ix_gaia_nss_orbits_source_id", table_name="gaia_nss_orbits")
    op.drop_table("gaia_nss_orbits")
