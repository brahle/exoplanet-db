"""Shared ingest plumbing: idempotent report/fit upserts, GitHub revisions, TIC enrichment."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exoplanet_db.models import EphemerisFit, Report, ReproducibilityRun, Target

logger = logging.getLogger(__name__)

# MAST is the TIC's home archive (TIC 8.2, the same release VizieR IV/39/tic82 mirrors).
# TIC enrichment read TAPVizieR until CDS took it offline in November 2026; VizieR's mirrors
# have no TAP and ASU cannot select a list of ids, so the lookups go to MAST instead.
MAST_INVOKE_URL = "https://mast.stsci.edu/api/v0/invoke"
TIC_BATCH = 400
TIC_ATTEMPTS = 3
TIC_RETRY_PAUSE_S = 30.0


# The limit lines catalogue ingests (NASA, ExoFOP, eumemic) add to a signal. Each source
# builds its lines from these, and a dossier re-ingest on a shared signal keeps only lines
# that match them: everything else on the signal was written by a dossier, so it is rebuilt
# from the current dossiers rather than patched (see git_dossier).
NASA_COMPOSITE_LIMIT = "NASA confirmed exoplanet composite row"
NASA_NO_PERIOD_LIMIT = "Orbital period unconstrained (e.g. direct imaging or partial arc)"
TOI_LIMIT_PREFIX = "NASA Exoplanet Archive TESS Object of Interest ("
TFOPWG_LIMIT = "TFOPWG disposition classification pipeline"
CTOI_LIMIT_PREFIX = "ExoFOP community TOI "
CTOI_PROMOTED_LIMIT_PREFIX = "Promoted to TOI "
CTOI_NO_PERIOD_LIMIT = "No period published (single transit or unconstrained)"
EUMEMIC_LIMIT_PREFIX = "eumemic/exoplanets"
EUMEMIC_TESS_ONLY_LIMIT = "TESS-only vetting; ground-based follow-up needed to confirm or reject."

_CATALOGUE_LIMIT_OPENINGS = (
    NASA_COMPOSITE_LIMIT,
    NASA_NO_PERIOD_LIMIT,
    TOI_LIMIT_PREFIX,
    TFOPWG_LIMIT,
    CTOI_LIMIT_PREFIX,
    CTOI_PROMOTED_LIMIT_PREFIX,
    CTOI_NO_PERIOD_LIMIT,
    EUMEMIC_LIMIT_PREFIX,
    EUMEMIC_TESS_ONLY_LIMIT,
)


def is_catalogue_limit(line: str) -> bool:
    """True for a limit line a catalogue ingest wrote, not a dossier."""
    return line.startswith(_CATALOGUE_LIMIT_OPENINGS)


def _column_values(obj: Any, skip: tuple[str, ...] = ("id", "created_at")) -> dict[str, Any]:
    mapper = sa_inspect(type(obj))
    return {
        c.key: getattr(obj, c.key)
        for c in mapper.column_attrs
        if c.key not in skip and getattr(obj, c.key) is not None
    }


async def upsert_report(session: AsyncSession, report: Report) -> Report:
    """Insert `report`, or update the existing row with the same (source_name, source_key).

    Re-ingesting a source then refreshes its links and values instead of piling up copies.
    A retired report that its source publishes again is reinstated; its retirement record
    stays, with the reinstatement noted.
    """
    existing = (
        (
            await session.execute(
                select(Report).where(
                    Report.source_name == report.source_name,
                    Report.source_key == report.source_key,
                )
            )
        )
        .scalars()
        .first()
    )
    if existing is None:
        session.add(report)
        await session.flush()
        return report
    for key, value in _column_values(report).items():
        setattr(existing, key, value)
    if existing.valid_to is not None and report.valid_to is None:
        existing.valid_to = None
        existing.retirement = {
            **(existing.retirement or {}),
            "reinstated_utc": report.retrieval_utc.isoformat() if report.retrieval_utc else None,
            "reinstated_commit": report.commit_sha,
        }
    await session.flush()
    return existing


async def upsert_fit(session: AsyncSession, fit: EphemerisFit) -> EphemerisFit:
    """One ephemeris fit per report: update it in place when the report already has one."""
    existing = (
        (await session.execute(select(EphemerisFit).where(EphemerisFit.report_id == fit.report_id)))
        .scalars()
        .first()
    )
    if existing is None:
        session.add(fit)
        await session.flush()
        return fit
    for key, value in _column_values(fit).items():
        setattr(existing, key, value)
    await session.flush()
    return existing


async def upsert_repro_run(session: AsyncSession, run: ReproducibilityRun) -> ReproducibilityRun:
    existing = (
        (
            await session.execute(
                select(ReproducibilityRun).where(ReproducibilityRun.report_id == run.report_id)
            )
        )
        .scalars()
        .first()
    )
    if existing is None:
        session.add(run)
        await session.flush()
        return run
    for key, value in _column_values(run).items():
        setattr(existing, key, value)
    await session.flush()
    return existing


async def github_head_sha(repo: str, ref: str = "main", timeout: float = 30.0) -> str:
    """Resolve a branch to its commit SHA so stored links point at an immutable revision."""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        resp = await client.get(
            f"https://api.github.com/repos/{repo}/commits/{ref}",
            headers={"Accept": "application/vnd.github.sha"},
        )
        resp.raise_for_status()
        sha = resp.text.strip()
    if len(sha) != 40:
        raise ValueError(f"Unexpected commit SHA for {repo}@{ref}: {sha!r}")
    return sha


def _float(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None  # drop NaN


async def _mast_tic_batch(client: httpx.AsyncClient, batch: list[str], sleep) -> list[dict]:
    """One MAST TIC lookup by id, retrying what waiting can fix (timeouts, connect errors,
    5xx, a non-COMPLETE status). A 4xx is raised at once."""
    request = {
        "service": "Mast.Catalogs.Filtered.Tic",
        "format": "json",
        "params": {"columns": "*", "filters": [{"paramName": "ID", "values": batch}]},
        "pagesize": len(batch),
        "page": 1,
    }
    for attempt in range(TIC_ATTEMPTS):
        last = attempt == TIC_ATTEMPTS - 1
        try:
            resp = await client.post(MAST_INVOKE_URL, data={"request": json.dumps(request)})
            resp.raise_for_status()
            body = resp.json()
            if body.get("status") != "COMPLETE":
                raise ValueError(f"MAST TIC status {body.get('status')}: {body.get('msg')}")
            paging = body.get("paging") or {}
            if paging.get("rowsFiltered", 0) > len(body.get("data", [])):
                raise ValueError(f"MAST TIC returned a partial page: {paging}")
            return body.get("data", [])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500 or last:
                raise
        except (httpx.TransportError, ValueError):
            if last:
                raise
        logger.warning("MAST TIC lookup failed (attempt %d), retrying", attempt + 1)
        await sleep(TIC_RETRY_PAUSE_S * (attempt + 1))
    return []


async def fetch_tic_rows(
    tic_ids: list[str],
    timeout: float = 120.0,
    sleep=None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, dict[str, Any]]:
    """TIC 8.2 coordinates and stellar parameters from MAST, keyed by TIC id."""
    sleep = sleep or asyncio.sleep
    ids = sorted({t for t in tic_ids if t and t.isdigit()}, key=int)
    out: dict[str, dict[str, Any]] = {}
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=15.0), transport=transport
    ) as client:
        for i in range(0, len(ids), TIC_BATCH):
            for row in await _mast_tic_batch(client, ids[i : i + TIC_BATCH], sleep):
                out[str(row["ID"]).strip()] = {
                    "ra_deg": _float(row.get("ra")),
                    "dec_deg": _float(row.get("dec")),
                    "tess_mag": _float(row.get("Tmag")),
                    "v_mag": _float(row.get("Vmag")),
                    "teff_k": _float(row.get("Teff")),
                    "radius_rsun": _float(row.get("rad")),
                    "mass_msun": _float(row.get("mass")),
                    "gaia_dr2_id": str(row.get("GAIA") or "").strip() or None,
                    "pm_ra_mas_yr": _float(row.get("pmRA")),
                    "pm_dec_mas_yr": _float(row.get("pmDEC")),
                }
    return out


async def enrich_tic_targets(session: AsyncSession) -> int:
    """Fill coordinates and stellar parameters for TIC targets that lack them.

    Community catalogues (eumemic, some CTOIs) publish only a TIC id; a target stored with
    RA/Dec 0/0 would be scheduled at the wrong place in the sky.
    """
    targets = list(
        (
            await session.execute(
                select(Target).where(
                    Target.tic_id.is_not(None),
                    (
                        ((Target.ra_deg == 0.0) & (Target.dec_deg == 0.0))
                        | Target.radius_rsun.is_(None)
                        | Target.mass_msun.is_(None)
                        | Target.teff_k.is_(None)
                    ),
                )
            )
        ).scalars()
    )
    if not targets:
        return 0
    rows = await fetch_tic_rows([t.tic_id for t in targets])
    updated = 0
    for t in targets:
        row = rows.get(t.tic_id)
        if not row:
            continue
        if t.ra_deg == 0.0 and t.dec_deg == 0.0 and row["ra_deg"] is not None:
            t.ra_deg = row["ra_deg"]
            t.dec_deg = row["dec_deg"]
            t.pm_ra_mas_yr = t.pm_ra_mas_yr or row["pm_ra_mas_yr"]
            t.pm_dec_mas_yr = t.pm_dec_mas_yr or row["pm_dec_mas_yr"]
        # TIC 8.2's GAIA column is a Gaia DR2 source_id, so it never fills gaia_dr3_id
        for key in ("teff_k", "radius_rsun", "mass_msun", "tess_mag", "v_mag"):
            if getattr(t, key) is None and row.get(key) is not None:
                setattr(t, key, row[key])
        updated += 1
    await session.commit()
    logger.info("Enriched %d TIC targets from MAST TIC 8.2", updated)
    return updated


async def prune_orphan_signals(session: AsyncSession) -> list[str]:
    """Delete signals no report points at.

    Every ingest writes a report for each signal it creates, so a signal without one has
    lost its provenance (its report was re-attached to the right signal by an upsert).
    """
    from sqlalchemy import delete, exists

    from exoplanet_db.models import Signal

    orphan = ~exists().where(Report.signal_id == Signal.id)
    names = list((await session.execute(select(Signal.display_name).where(orphan))).scalars())
    if names:
        await session.execute(delete(Signal).where(orphan))
        await session.commit()
        logger.info("Pruned %d signals without reports: %s", len(names), ", ".join(names))
    return names


async def signal_for_existing_report(session: AsyncSession, source_name: str, source_key: str):
    """The signal that already owns this source's report, if any.

    Re-ingests reuse it, so a signal merged by de-duplication (and renamed after its most
    authoritative source) keeps its reports instead of being recreated each run.
    """
    from exoplanet_db.models import Signal

    return (
        (
            await session.execute(
                select(Signal)
                .join(Report, Report.signal_id == Signal.id)
                .where(Report.source_name == source_name, Report.source_key == source_key)
            )
        )
        .scalars()
        .first()
    )
