"""Catalogued variable stars and eclipsing binaries near a position, at a signal's period.

A transit-like dip at the period (or a harmonic) of a catalogued eclipsing binary within a
couple of TESS pixels (21 arcsec each) is most likely that binary's light leaking into the
aperture. These catalogues are reference data: they never create signals.
"""

from __future__ import annotations

import math
import re
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exoplanet_db.models import PublishedSnapshot, Signal, Target, VariableStar
from exoplanet_db.services.reconciliation import angular_distance_arcsec

CATALOGUES = {
    "tess_eb": "TESS eclipsing binaries (Prša et al. 2022, J/ApJS/258/16)",
    "gaia_dr3_eb": "Gaia DR3 eclipsing binaries (I/358/veb); epoch = primary eclipse "
    "(reference_time + derived_primary_ecl_phase / frequency), BJD_TCB as derived, BJD_TDB "
    "converted",
    "tess_ten_thousand": "TESS Ten Thousand eclipsing binaries (Kostov et al. 2025, "
    "J/ApJS/279/50 tables 3 and 4)",
    "vsx": "AAVSO International Variable Star Index (B/vsx): every entry with a period, plus "
    "E*-type (eclipsing / ellipsoidal) entries without one",
}
# VSX "V" column (VarFlag)
VSX_VAR_FLAGS = {
    0: "variable",
    1: "suspected",
    2: "constant_or_nonexistent",
    3: "possible_duplicate",
}
VSX_REPORT_URL = "https://vsx.aavso.org/index.php?view=detail.top&oid={oid}"

# Terms of use and the credit a catalogue's provider asks for, as checked on the date given.
# Served with every novelty answer (checked_sources[].provenance) and stored in each load's
# snapshot. VizieR's own rules (scientific use free, cite the original authors, commercial
# use depends on the origin) apply to every catalogue: rights_uri, from each response.
TERMS: dict[str, dict[str, str]] = {
    "gaia_dr3_eb": {
        "licence": "CC BY-NC 3.0 IGO",
        "licence_url": "https://www.cosmos.esa.int/web/gaia-users/license",
        "credit": "ESA/Gaia/DPAC",
        "acknowledgement": "This work has made use of data from the European Space Agency "
        "(ESA) mission Gaia (https://www.cosmos.esa.int/gaia), processed by the Gaia Data "
        "Processing and Analysis Consortium (DPAC, "
        "https://www.cosmos.esa.int/web/gaia/dpac/consortium). Funding for the DPAC has been "
        "provided by national institutions, in particular the institutions participating in "
        "the Gaia Multilateral Agreement.",
        "terms_checked": "2026-12-06",
    },
}
HARMONIC_RATIOS = (0.25, 1 / 3, 0.5, 2.0, 3.0, 4.0)
PERIOD_UNKNOWN = "eclipsing_period_unknown"
SAME_STAR_ARCSEC = 2.5

# Stored per signal and scored: tighter than the interactive novelty check, because a real
# contaminating binary and the transit search measure the same physical period, and a loose
# tolerance in a crowded field matches some unrelated variable by chance.
SIGNAL_RADIUS_ARCSEC = 120.0
SIGNAL_TOLERANCE_PERCENT = 0.3
SIGNAL_RATIOS = (0.5, 2.0)


_ECLIPSING_TYPES = {"E", "EA", "EB", "EW"}
BINARY_CATALOGUES = ("tess_eb", "gaia_dr3_eb", "tess_ten_thousand")


def _type_bases(var_type: str | None) -> list[str]:
    """Base classes in a VSX/GCVS type string, as published.

    "|" separates alternatives (either), "+" combined types (both), "/" a subclass
    (EA/DM, EB/KE), and a trailing ":" marks the class uncertain. "EXOR" (an eruptive
    young star) is not "E", so prefixes are never matched, only whole base classes."""
    out = []
    for token in re.split(r"[|+]", (var_type or "").upper()):
        base = token.split("/")[0].strip().rstrip(":").strip()
        if base:
            out.append(base)
    return out


def binary_class(catalogue: str, var_type: str | None) -> str:
    """eclipsing, ellipsoidal, transit (VSX EP: an already-reported exoplanet transit) or
    other. The binary catalogues list eclipsing binaries only."""
    if catalogue in BINARY_CATALOGUES:
        return "eclipsing"
    bases = _type_bases(var_type)
    if any(b in _ECLIPSING_TYPES for b in bases):
        return "eclipsing"
    if "ELL" in bases:
        return "ellipsoidal"
    if "EP" in bases:
        return "transit"
    return "other"


def type_uncertain(var_type: str | None) -> bool:
    """The catalogue marks the type uncertain (":") or gives alternatives ("|")."""
    return ":" in (var_type or "") or "|" in (var_type or "")


def is_eclipsing(catalogue: str, var_type: str | None) -> bool:
    """An eclipsing or ellipsoidal binary: both make periodic dips at the orbital period."""
    return binary_class(catalogue, var_type) in ("eclipsing", "ellipsoidal")


def is_known_transit(var_type: str | None) -> bool:
    """VSX type EP: an exoplanet transit, i.e. a previously reported transit, not a binary."""
    return "EP" in _type_bases(var_type)


def report(v: VariableStar) -> dict[str, Any]:
    """The catalogue entry as published: identifiers, type and flags verbatim, the epoch on
    the catalogue's own time scale, and a link to the original record where one exists."""
    out: dict[str, Any] = {
        "catalogue": v.catalogue,
        "source_id": v.source_id,
        "name": v.name,
        "var_type": v.var_type,
        "binary_class": binary_class(v.catalogue, v.var_type),
        "type_uncertain": type_uncertain(v.var_type),
        "catalog_period_d": v.period_d,
        "mag": v.mag,
        "mag_band": v.mag_band,
    }
    if v.period_limit_flag or v.period_uncertainty_flag:
        out["period_limit_flag"] = v.period_limit_flag
        out["period_uncertainty_flag"] = v.period_uncertainty_flag
    if v.epoch_jd is not None:
        out["catalog_epoch_jd"] = v.epoch_jd
        out["epoch_time_scale"] = v.epoch_scale
        if v.epoch_bjd is not None and v.epoch_scale != "BJD_TDB":
            out["catalog_epoch_bjd_tdb"] = v.epoch_bjd  # converted (Gaia: from TCB)
    if v.source_table:
        out["catalogue_table"] = v.source_table
    if v.catalogue == "vsx":
        if v.var_flag is not None:
            out["vsx_var_flag"] = VSX_VAR_FLAGS.get(v.var_flag, str(v.var_flag))
        out["report_url"] = VSX_REPORT_URL.format(oid=v.source_id)
    return out


def cone_condition(ra_col, dec_col, ra_deg: float, dec_deg: float, radius_arcsec: float):
    """Index-friendly bounding box around a cone; correct across RA 0/360 and near the poles."""
    r_deg = radius_arcsec / 3600.0
    dec_lo, dec_hi = max(-90.0, dec_deg - r_deg), min(90.0, dec_deg + r_deg)
    cond = (dec_col >= dec_lo) & (dec_col <= dec_hi)
    if dec_hi < 89.9 and dec_lo > -89.9:
        cos_edge = min(math.cos(math.radians(dec_lo)), math.cos(math.radians(dec_hi)))
        ra_half = min(180.0, r_deg / max(cos_edge, 1e-6))
        ra_lo, ra_hi = ra_deg - ra_half, ra_deg + ra_half
        if ra_half < 180.0:
            if ra_lo < 0:
                ra_cond = (ra_col >= ra_lo + 360.0) | (ra_col <= ra_hi)
            elif ra_hi >= 360.0:
                ra_cond = (ra_col >= ra_lo) | (ra_col <= ra_hi - 360.0)
            else:
                ra_cond = (ra_col >= ra_lo) & (ra_col <= ra_hi)
            cond = cond & ra_cond
    return cond


async def cone(
    session: AsyncSession, ra_deg: float, dec_deg: float, radius_arcsec: float
) -> list[tuple[VariableStar, float]]:
    rows = (
        await session.execute(
            select(VariableStar).where(
                cone_condition(
                    VariableStar.ra_deg, VariableStar.dec_deg, ra_deg, dec_deg, radius_arcsec
                )
            )
        )
    ).scalars()
    hits = []
    for v in rows:
        sep = angular_distance_arcsec(ra_deg, dec_deg, v.ra_deg, v.dec_deg)
        if sep <= radius_arcsec:
            hits.append((v, sep))
    hits.sort(key=lambda h: h[1])
    return hits


def match(
    hits: list[tuple[VariableStar, float]],
    period_d: float,
    period_tolerance_percent: float,
    harmonic_tolerance_percent: float,
    ratios: tuple[float, ...] = HARMONIC_RATIOS,
) -> list[dict[str, Any]]:
    """Variables in the cone at the period or a harmonic; eclipsing binaries on the same star
    are listed whatever their period (a catalogue period can itself be an alias).

    Eclipsing / ellipsoidal binaries (and VSX EP transits) that the catalogue lists without
    a period are listed as eclipsing_period_unknown: no period relation can be tested, so
    they are evidence to look at, not a match (see PERIOD_UNKNOWN)."""
    out = []
    for v, sep in hits:
        ratio = v.period_d / period_d if period_d > 0 and v.period_d else None
        reason = None
        if ratio is not None and abs(ratio - 1.0) * 100.0 <= period_tolerance_percent:
            reason = "variable_period_match"
        elif ratio is not None and any(
            abs(ratio - h) / h * 100.0 <= harmonic_tolerance_percent for h in ratios
        ):
            reason = "variable_harmonic"
        elif sep <= SAME_STAR_ARCSEC and is_eclipsing(v.catalogue, v.var_type):
            reason = "same_star_eclipsing_binary"
        elif v.period_d is None and binary_class(v.catalogue, v.var_type) != "other":
            reason = PERIOD_UNKNOWN
        if reason is None:
            continue
        out.append(
            {
                **report(v),
                "eclipsing": is_eclipsing(v.catalogue, v.var_type),
                "known_transit": is_known_transit(v.var_type),
                "separation_arcsec": round(sep, 2),
                "period_ratio": round(ratio, 4) if ratio is not None else None,
                "match_reason": reason,
            }
        )
    order = {PERIOD_UNKNOWN: 2, "same_star_eclipsing_binary": 1}
    out.sort(key=lambda m: (order.get(m["match_reason"], 0), m["separation_arcsec"]))
    return out


def is_match(m: dict[str, Any]) -> bool:
    """Whether a listed variable counts towards variable_star_match."""
    return m["match_reason"] != PERIOD_UNKNOWN


# Catalogue-level provenance shown with every novelty answer; the per-request receipts
# (URLs, response hashes) are on /v1/snapshots/{snapshot_id}.
PROVENANCE_KEYS = (
    "vizier_table",
    "catalogue_version",
    "citation",
    "cites",
    "rights_uri",
    "selection",
)


async def catalogue_status(session: AsyncSession) -> list[dict[str, Any]]:
    """checked_sources entries for the variable catalogues (count, last load)."""
    counts = dict(
        (
            await session.execute(
                select(VariableStar.catalogue, func.count(VariableStar.id)).group_by(
                    VariableStar.catalogue
                )
            )
        ).all()
    )
    newest = (
        select(
            PublishedSnapshot.source_name,
            func.max(PublishedSnapshot.snapshot_utc).label("utc"),
        )
        .where(PublishedSnapshot.source_name.like("variables:%"))
        .group_by(PublishedSnapshot.source_name)
        .subquery()
    )
    # A load replaces a catalogue's rows in one transaction, so every row belongs to the
    # catalogue's newest snapshot.
    latest = {
        snap.source_name: snap
        for snap in (
            await session.execute(
                select(PublishedSnapshot).join(
                    newest,
                    (PublishedSnapshot.source_name == newest.c.source_name)
                    & (PublishedSnapshot.snapshot_utc == newest.c.utc),
                )
            )
        ).scalars()
    }
    out = []
    for cat, desc in CATALOGUES.items():
        if not counts.get(cat):
            continue
        snap = latest.get(f"variables:{cat}")
        entry: dict[str, Any] = {
            "source_name": f"variables:{cat}",
            "description": desc,
            "variable_stars": counts.get(cat, 0),
            "last_ingested_utc": snap.snapshot_utc if snap else None,
        }
        metrics = (snap.validation_metrics or {}) if snap else {}
        if metrics.get("requests"):
            entry["provenance"] = {
                "snapshot_id": snap.id,
                **{k: metrics.get(k) for k in PROVENANCE_KEYS if metrics.get(k) is not None},
                # current terms, also for loads made before they were recorded
                **TERMS.get(cat, {}),
            }
        out.append(entry)
    return out


async def crossmatch_signals(session: AsyncSession) -> dict[str, int]:
    """Store, on every periodic signal, the catalogued variables near its host that share its
    period (or twice / half of it). Planet scoring reads Signal.variable_matches."""
    if not (await session.execute(select(VariableStar.id).limit(1))).first():
        return {"signals": 0, "with_matches": 0, "skipped": "no variable catalogues loaded"}
    rows = (
        await session.execute(
            select(Signal.id, Signal.primary_period_d, Target.ra_deg, Target.dec_deg).join(
                Target, Target.id == Signal.target_id
            )
        )
    ).all()
    by_target: dict[tuple[float, float], list[tuple[str, float | None]]] = {}
    for sid, period, ra, dec in rows:
        if ra is None or dec is None:
            continue
        by_target.setdefault((ra, dec), []).append((sid, period))
    updates, with_matches = [], 0
    for (ra, dec), signals in by_target.items():
        hits = await cone(session, ra, dec, SIGNAL_RADIUS_ARCSEC)
        for sid, period in signals:
            matches = (
                match(
                    hits,
                    period,
                    SIGNAL_TOLERANCE_PERCENT,
                    SIGNAL_TOLERANCE_PERCENT,
                    SIGNAL_RATIOS,
                )
                if (period or 0) > 0
                else []
            )
            matches = [
                m
                for m in matches
                if m["match_reason"] not in ("same_star_eclipsing_binary", PERIOD_UNKNOWN)
            ]
            with_matches += bool(matches)
            updates.append({"_id": sid, "variable_matches": matches[:10]})
    from sqlalchemy import bindparam

    stmt = (
        update(Signal.__table__)
        .where(Signal.__table__.c.id == bindparam("_id"))
        .values(variable_matches=bindparam("variable_matches"))
    )
    for i in range(0, len(updates), 2000):
        await session.execute(stmt, updates[i : i + 2000])
    await session.commit()
    return {"signals": len(updates), "with_matches": with_matches}
