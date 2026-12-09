"""Gaia DR3 non-single-star orbits near a position: counter-evidence, not a verdict.

A spectroscopic or astrometric orbit at a transit signal's period, on or near its host, is
a reason to look harder (the dip may be a grazing eclipse, or the host a binary that
dilutes it). It is listed next to novelty answers and candidate details as published, and
never sets a novelty status, a variable_matches entry or a planet_score factor.

Epochs: Gaia publishes t_periastron (periastron passage), not a conjunction, eclipse or
transit time, and no transit epoch is derived from it here. Whether the orbit's
conjunctions fall on the observed transits is therefore unknown (epoch_relation
"unknown"), and so is whether the binary produces the signal.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exoplanet_db.models import GaiaNssOrbit, PublishedSnapshot
from exoplanet_db.services import variables
from exoplanet_db.services.reconciliation import angular_distance_arcsec

CATALOGUE = "gaia_dr3_nss"
SNAPSHOT_SOURCE = "counter_evidence:gaia_dr3_nss"
DESCRIPTION = (
    "Gaia DR3 non-single-star two-body orbits (nss_two_body_orbit, VizieR I/357): "
    "spectroscopic (SB1, SB2, ...), astrometric and eclipsing solutions, each with a period. "
    "Counter-evidence only: listed, never counted in status or planet_score"
)
CITATION = (
    "Gaia Collaboration, Arenou F. et al. 2023, A&A 674, A34 (2023A&A...674A..34G); "
    "Gaia Collaboration 2022, VizieR I/357 (doi:10.26093/cds/vizier.1357)"
)
TERMS = variables.TERMS["gaia_dr3_eb"]  # same mission, same terms and credit
EPOCH_RELATION = "unknown"
EPOCH_NOTE = (
    "Gaia DR3 NSS gives t_periastron (days from 2016.0 = JD 2457389.0, TCB), a periastron "
    "time, not a conjunction, eclipse or transit epoch; none is derived. Whether this orbit's "
    "conjunctions coincide with the transits is unknown."
)
ROLE_NOTE = (
    "Counter-evidence for review, not a planet probability or an adjudication: it does not "
    "change status, variable_matches or planet_score."
)
SAME_STAR_ARCSEC = 2.5
# Candidate details use the stored-signal tolerances of the variable cross-match
SIGNAL_RADIUS_ARCSEC = variables.SIGNAL_RADIUS_ARCSEC
SIGNAL_TOLERANCE_PERCENT = variables.SIGNAL_TOLERANCE_PERCENT
SIGNAL_RATIOS = variables.SIGNAL_RATIOS


async def cone(
    session: AsyncSession, ra_deg: float, dec_deg: float, radius_arcsec: float
) -> list[tuple[GaiaNssOrbit, float]]:
    rows = (
        await session.execute(
            select(GaiaNssOrbit).where(
                variables.cone_condition(
                    GaiaNssOrbit.ra_deg, GaiaNssOrbit.dec_deg, ra_deg, dec_deg, radius_arcsec
                )
            )
        )
    ).scalars()
    hits = []
    for o in rows:
        sep = angular_distance_arcsec(ra_deg, dec_deg, o.ra_deg, o.dec_deg)
        if sep <= radius_arcsec:
            hits.append((o, sep))
    hits.sort(key=lambda h: h[1])
    return hits


def report(o: GaiaNssOrbit) -> dict[str, Any]:
    """The solution as published, with its errors; nulls are values Gaia does not give."""
    return {
        "catalogue": CATALOGUE,
        "evidence_role": "counter_evidence",
        "source_id": o.source_id,
        "name": f"Gaia DR3 {o.source_id}",
        "model_type": o.model_type,
        "vizier_table": f"I/357/{o.vizier_table}",
        "catalog_period_d": o.period_d,
        "catalog_period_err_d": o.period_err_d,
        "eccentricity": o.eccentricity,
        "eccentricity_err": o.eccentricity_err,
        "k1_km_s": o.k1_km_s,
        "k1_err_km_s": o.k1_err_km_s,
        "k2_km_s": o.k2_km_s,
        "k2_err_km_s": o.k2_err_km_s,
        "significance": o.significance,
        "goodness_of_fit": o.goodness_of_fit,
        "flags": o.flags,
        "t_periastron_d_from_2016": o.t_periastron_d,
        "t_periastron_err_d": o.t_periastron_err_d,
        "catalog_epoch_bjd_tdb": None,
        "epoch_relation": EPOCH_RELATION,
        "position_epoch": "J2016.0",
    }


def match(
    hits: list[tuple[GaiaNssOrbit, float]],
    period_d: float,
    period_tolerance_percent: float,
    harmonic_tolerance_percent: float,
    ratios: tuple[float, ...] = variables.HARMONIC_RATIOS,
    same_source_id: str | None = None,
    snapshot: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Orbits in the cone at the period or a harmonic, plus any orbit on the same star
    (within SAME_STAR_ARCSEC, or the host's own Gaia DR3 id) whatever its period."""
    out = []
    for o, sep in hits:
        ratio = o.period_d / period_d if period_d > 0 else None
        same_source = same_source_id is not None and o.source_id == same_source_id
        if ratio is not None and abs(ratio - 1.0) * 100.0 <= period_tolerance_percent:
            reason = "nss_period_match"
        elif ratio is not None and any(
            abs(ratio - h) / h * 100.0 <= harmonic_tolerance_percent for h in ratios
        ):
            reason = "nss_harmonic"
        elif sep <= SAME_STAR_ARCSEC or same_source:
            reason = "same_star_nss_orbit"
        else:
            continue
        entry = {
            **report(o),
            "separation_arcsec": round(sep, 3),
            "period_ratio": round(ratio, 6) if ratio is not None else None,
            "match_reason": reason,
        }
        if o.period_err_d and period_d > 0:
            entry["period_difference_sigma"] = round((o.period_d - period_d) / o.period_err_d, 2)
        if same_source_id is not None:
            entry["host_gaia_dr3_id_match"] = same_source
        if snapshot:
            entry["snapshot_id"] = snapshot.get("snapshot_id")
            entry["retrieved_utc"] = snapshot.get("retrieved_utc")
        out.append(entry)
    order = {"nss_period_match": 0, "nss_harmonic": 1, "same_star_nss_orbit": 2}
    out.sort(key=lambda m: (order[m["match_reason"]], m["separation_arcsec"]))
    return out


async def latest_snapshot(session: AsyncSession) -> PublishedSnapshot | None:
    return (
        await session.execute(
            select(PublishedSnapshot)
            .where(PublishedSnapshot.source_name == SNAPSHOT_SOURCE)
            .order_by(PublishedSnapshot.snapshot_utc.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def snapshot_ref(snap: PublishedSnapshot | None) -> dict[str, Any] | None:
    if snap is None:
        return None
    utc = snap.snapshot_utc
    if utc is not None and utc.tzinfo is None:  # SQLite drops the zone; stored as UTC
        utc = utc.replace(tzinfo=UTC)
    return {"snapshot_id": snap.id, "retrieved_utc": utc.isoformat() if utc else None}


_PROVENANCE_KEYS = (
    "vizier_table",
    "catalogue_version",
    "vizier_publication_date",
    "retrieved_utc",
    "citation",
    "cites",
    "rights_uri",
    "selection",
)


async def catalogue_status(session: AsyncSession) -> list[dict[str, Any]]:
    """The checked_sources entry (empty until the first load)."""
    count = (await session.execute(select(func.count(GaiaNssOrbit.id)))).scalar_one()
    if not count:
        return []
    snap = await latest_snapshot(session)
    metrics = (snap.validation_metrics or {}) if snap else {}
    entry: dict[str, Any] = {
        "source_name": CATALOGUE,
        "description": DESCRIPTION,
        "role": "counter_evidence",
        "affects_status": False,
        "nss_orbits": count,
        "last_ingested_utc": snap.snapshot_utc if snap else None,
        "epoch_relation": EPOCH_RELATION,
    }
    if snap is not None:
        entry["provenance"] = {
            "snapshot_id": snap.id,
            **{k: metrics[k] for k in _PROVENANCE_KEYS if metrics.get(k) is not None},
            **TERMS,
        }
    return [entry]


async def counter_evidence(
    session: AsyncSession,
    ra_deg: float | None,
    dec_deg: float | None,
    period_d: float | None,
    gaia_dr3_id: str | None = None,
) -> dict[str, Any]:
    """Per-candidate block: orbits within 120 arcsec at the signal's period (0.3%, or twice
    or half), and any orbit on the host itself."""
    out: dict[str, Any] = {
        "gaia_dr3_nss": [],
        "epoch_relation": EPOCH_RELATION,
        "note": f"{ROLE_NOTE} {EPOCH_NOTE}",
    }
    if ra_deg is None or dec_deg is None:
        return out
    hits = await cone(session, ra_deg, dec_deg, SIGNAL_RADIUS_ARCSEC)
    if gaia_dr3_id:
        own = (
            await session.execute(select(GaiaNssOrbit).where(GaiaNssOrbit.source_id == gaia_dr3_id))
        ).scalars()
        seen = {o.id for o, _ in hits}
        for o in own:  # a high proper-motion host can sit outside the cone
            if o.id not in seen:
                hits.append((o, angular_distance_arcsec(ra_deg, dec_deg, o.ra_deg, o.dec_deg)))
    if not hits:
        return out
    out["gaia_dr3_nss"] = match(
        hits,
        period_d if (period_d or 0) > 0 else 0.0,
        SIGNAL_TOLERANCE_PERCENT,
        SIGNAL_TOLERANCE_PERCENT,
        SIGNAL_RATIOS,
        same_source_id=gaia_dr3_id,
        snapshot=snapshot_ref(await latest_snapshot(session)),
    )
    return out
