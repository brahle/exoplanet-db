from __future__ import annotations

from sqlalchemy import BigInteger, Float, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from exoplanet_db.models.base import Base


class GaiaNssOrbit(Base):
    """One Gaia DR3 non-single-star two-body orbit (nss_two_body_orbit, VizieR I/357).

    Counter-evidence only: it is listed next to novelty answers and candidate details and
    never feeds planet_score, variable_matches or a novelty status. Values are as published;
    t_periastron is a periastron time, not a conjunction or eclipse epoch."""

    __tablename__ = "gaia_nss_orbits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    # nss_solution_type verbatim (SB1, SB1C, SB2, SB2C, AstroSpectroSB1, Orbital, ...)
    model_type: Mapped[str] = mapped_column(String(40), nullable=False)
    vizier_table: Mapped[str] = mapped_column(String(24), nullable=False)
    # ICRS at epoch 2016.0, as Gaia publishes them
    ra_deg: Mapped[float] = mapped_column(Float, nullable=False)
    dec_deg: Mapped[float] = mapped_column(Float, nullable=False)
    period_d: Mapped[float] = mapped_column(Float, nullable=False)
    period_err_d: Mapped[float | None] = mapped_column(Float, nullable=True)
    # days from 2016.0 (JD 2457389.0, TCB)
    t_periastron_d: Mapped[float | None] = mapped_column(Float, nullable=True)
    t_periastron_err_d: Mapped[float | None] = mapped_column(Float, nullable=True)
    eccentricity: Mapped[float | None] = mapped_column(Float, nullable=True)
    eccentricity_err: Mapped[float | None] = mapped_column(Float, nullable=True)
    k1_km_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    k1_err_km_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    k2_km_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    k2_err_km_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    significance: Mapped[float | None] = mapped_column(Float, nullable=True)
    goodness_of_fit: Mapped[float | None] = mapped_column(Float, nullable=True)
    flags: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (Index("idx_gaia_nss_orbits_coords", "dec_deg", "ra_deg"),)
