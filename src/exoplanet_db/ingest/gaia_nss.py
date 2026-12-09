"""Loads Gaia DR3 non-single-star two-body orbits (nss_two_body_orbit) into gaia_nss_orbits.

Why the whole table rather than a cone or per-target query (Nexus 89c604c1): novelty is
checked at arbitrary positions, not only at catalogued hosts, so a per-target fetch would
leave gaps, and a live TAP call per novelty request would answer from an undated source.
The table is small (443,205 orbits, ~50 MB as TSV, about a fifth of the Gaia EB load this
repo already bulk-loads), and VizieR serves each of its 12 per-model tables in seconds, so
this follows the variable-catalogue pattern: a dated local copy, read over ASU-TSV with
mirror failover and per-request receipts (ingest.vizier). The ESA Gaia TAP was tried first
(2026-12-09): a sync join of nss_two_body_orbit to gaia_source for positions timed out
(HTTP 408) on a 10-degree band; VizieR's copy already carries the positions.

Scope: every two-body orbit solution (all 12 model types; each has a period). The NSS
tables without a period (nss_acceleration_astro, nss_non_linear_spectro, nss_vim_fl) are
not loaded. Gaia DR3 is a fixed release, so each table must give exactly its published
row count, and a load is repeated only when LOADER_VERSION changes or on request.
"""

from __future__ import annotations

import logging
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Any, NamedTuple

import httpx
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from exoplanet_db.ingest import vizier
from exoplanet_db.ingest.variables import _f, _gaia_source_id, _i
from exoplanet_db.models import GaiaNssOrbit, PublishedSnapshot
from exoplanet_db.services.nss import CITATION, SNAPSHOT_SOURCE, TERMS

logger = logging.getLogger(__name__)

LOADER_VERSION = 1
CHUNK_ROWS = 50_000
ATTEMPTS = 3

_BASE = ("Source", "NSSmodel", "RA_ICRS", "DE_ICRS", "Per")
_ORBITAL = ("e_Per", "Tperi", "e_Tperi", "ecc", "e_ecc", "Signi", "goodness", "Flags")


class Table(NamedTuple):
    vizier_table: str
    model_type: str
    columns: tuple[str, ...]
    expected_rows: int


# Row counts are Gaia DR3's (checked against the ESA archive's nss_two_body_orbit grouped by
# nss_solution_type on 2026-12-09); VizieR omits columns a model does not fit.
TABLES: tuple[Table, ...] = (
    Table(
        "I/357/tbosb1",
        "SB1",
        (
            *_BASE,
            "e_Per",
            "Tperi",
            "e_Tperi",
            "ecc",
            "e_ecc",
            "K1",
            "e_K1",
            "Signi",
            "goodness",
            "Flags",
        ),
        181327,
    ),
    Table(
        "I/357/tbosb1c",
        "SB1C",
        (*_BASE, "e_Per", "Tperi", "e_Tperi", "K1", "e_K1", "Signi", "goodness", "Flags"),
        202,
    ),
    Table(
        "I/357/tbosb2",
        "SB2",
        (
            *_BASE,
            "e_Per",
            "Tperi",
            "e_Tperi",
            "ecc",
            "e_ecc",
            "K1",
            "e_K1",
            "K2",
            "e_K2",
            "Signi",
            "goodness",
            "Flags",
        ),
        4630,
    ),
    Table(
        "I/357/tbosb2c",
        "SB2C",
        (
            *_BASE,
            "e_Per",
            "Tperi",
            "e_Tperi",
            "K1",
            "e_K1",
            "K2",
            "e_K2",
            "Signi",
            "goodness",
            "Flags",
        ),
        746,
    ),
    Table("I/357/tboasb1c", "AstroSpectroSB1", (*_BASE, *_ORBITAL), 33467),
    Table(
        "I/357/tboes",
        "EclipsingSpectro",
        (*_BASE, "Tperi", "e_Tperi", "ecc", "e_ecc", "K1", "e_K1", "Signi", "goodness", "Flags"),
        155,
    ),
    Table(
        "I/357/tboeb",
        "EclipsingBinary",
        (*_BASE, "Tperi", "e_Tperi", "ecc", "e_ecc", "Signi", "goodness", "Flags"),
        86918,
    ),
    Table("I/357/tbooc", "Orbital", (*_BASE, *_ORBITAL), 134598),
    Table("I/357/tbooac", "OrbitalAlternative", (*_BASE, *_ORBITAL), 619),
    Table("I/357/tbooavc", "OrbitalAlternativeValidated", (*_BASE, *_ORBITAL), 10),
    Table("I/357/tbootsc", "OrbitalTargetedSearch", (*_BASE, *_ORBITAL), 345),
    Table("I/357/tbootsvc", "OrbitalTargetedSearchValidated", (*_BASE, *_ORBITAL), 188),
)
EXPECTED_TOTAL = 443205

COLUMNS = (
    "source_id",
    "model_type",
    "vizier_table",
    "ra_deg",
    "dec_deg",
    "period_d",
    "period_err_d",
    "t_periastron_d",
    "t_periastron_err_d",
    "eccentricity",
    "eccentricity_err",
    "k1_km_s",
    "k1_err_km_s",
    "k2_km_s",
    "k2_err_km_s",
    "significance",
    "goodness_of_fit",
    "flags",
)


class NssLoadError(ValueError):
    """A table did not match the published release."""


def parse(r: dict[str, str], table: Table) -> tuple | None:
    """One row as published; None if it lacks an identifier, position or positive period.
    A model type other than the table's own is an error, not a row to skip."""
    model = (r.get("NSSmodel") or "").strip()
    if model != table.model_type:
        raise NssLoadError(f"{table.vizier_table}: model {model!r}, expected {table.model_type}")
    source, period = _gaia_source_id(r.get("Source")), _f(r.get("Per"))
    ra, dec = _f(r.get("RA_ICRS")), _f(r.get("DE_ICRS"))
    if source is None or not period or period <= 0 or ra is None or dec is None:
        return None
    return (
        source,
        model,
        table.vizier_table.removeprefix("I/357/"),
        ra,
        dec,
        period,
        _f(r.get("e_Per")),
        _f(r.get("Tperi")),
        _f(r.get("e_Tperi")),
        _f(r.get("ecc")),
        _f(r.get("e_ecc")),
        _f(r.get("K1")),
        _f(r.get("e_K1")),
        _f(r.get("K2")),
        _f(r.get("e_K2")),
        _f(r.get("Signi")),
        _f(r.get("goodness")),
        _i(r.get("Flags")),
    )


async def _insert(session: AsyncSession, rows: list[tuple]) -> None:
    if not rows:
        return
    conn = await session.connection()
    if conn.dialect.name == "postgresql":
        raw = await conn.get_raw_connection()
        await raw.driver_connection.copy_records_to_table(
            "gaia_nss_orbits", records=rows, columns=list(COLUMNS)
        )
    else:
        await session.execute(insert(GaiaNssOrbit), [dict(zip(COLUMNS, r)) for r in rows])


async def _load_table(
    session: AsyncSession, client: httpx.AsyncClient, table: Table, receipt: dict[str, Any], sleep
) -> int:
    for attempt in range(ATTEMPTS):
        savepoint = await session.begin_nested()
        count, chunk = 0, []
        receipt.clear()
        try:
            rows = vizier.stream_rows(
                client, table.vizier_table, table.columns, {}, receipt=receipt
            )
            async with aclosing(rows) as stream:
                async for raw in stream:
                    row = parse(raw, table)
                    if row is None:
                        continue
                    chunk.append(row)
                    if len(chunk) >= CHUNK_ROWS:
                        await _insert(session, chunk)
                        count, chunk = count + len(chunk), []
            await _insert(session, chunk)
            count += len(chunk)
            if count != table.expected_rows:
                raise NssLoadError(
                    f"{table.vizier_table} gave {count} usable rows, "
                    f"Gaia DR3 has {table.expected_rows}"
                )
            await savepoint.commit()
            receipt["rows_loaded"] = count
            receipt["attempt"] = attempt + 1
            return count
        except (httpx.HTTPError, vizier.VizierError):
            await savepoint.rollback()
            if attempt == ATTEMPTS - 1:
                raise
            logger.warning("VizieR read of %s failed, retrying", table.vizier_table)
            await sleep(30.0 * (attempt + 1))
    return 0


_REQUEST_FACTS = (
    "table",
    "mirror",
    "url",
    "request_date",
    "rows",
    "rows_loaded",
    "attempt",
    "response_sha256",
    "response_bytes",
    "data_sha256",
)


def provenance(receipts: list[dict[str, Any]], retrieved: datetime) -> dict[str, Any]:
    first = next((r for r in receipts if r.get("cites")), {})
    return {
        "loader_version": LOADER_VERSION,
        "vizier_table": "I/357 (nss_two_body_orbit, 12 tables)",
        "catalogue_version": "Gaia DR3 (fixed release, 2022-06-13)",
        "vizier_publication_date": first.get("publication_date"),
        "retrieved_utc": retrieved.isoformat(),
        "protocol": "ASU-TSV (TAPVizieR offline since 2026-11)",
        "selection": "every nss_two_body_orbit solution (all 12 model types), "
        f"{EXPECTED_TOTAL} rows; no acceleration, trend or VIM solutions",
        "passes": [
            {
                "table": t.vizier_table,
                "model_type": t.model_type,
                "columns": list(t.columns),
                "rows": t.expected_rows,
                "table_title": r.get("table_title"),
            }
            for t, r in zip(TABLES, receipts, strict=True)
        ],
        "citation": CITATION,
        "cites": first.get("cites"),
        "rights_uri": first.get("rights_uri"),
        "reference_url": first.get("reference_url"),
        **TERMS,
        "data_sha256_rule": vizier.DATA_SHA256_RULE,
        "raw_archive": {
            "status": "not_archived",
            "reason": "fixed published release: a re-fetch reproduces each request's "
            "data_sha256 (decision 68be9ea3)",
        },
        "requests": [{k: r.get(k) for k in _REQUEST_FACTS} for r in receipts],
    }


async def load(session: AsyncSession, client: httpx.AsyncClient | None = None, sleep=None) -> int:
    """Replace every orbit in one transaction and record a dated snapshot. Earlier
    snapshots stay; nothing else (signals, scores, stored novelty) is touched."""
    import asyncio

    sleep = sleep or asyncio.sleep
    own = client is None
    client = client or httpx.AsyncClient(timeout=vizier.TIMEOUT)
    receipts: list[dict[str, Any]] = []
    try:
        await session.execute(delete(GaiaNssOrbit))
        total = 0
        for table in TABLES:
            receipt: dict[str, Any] = {}
            total += await _load_table(session, client, table, receipt, sleep)
            receipts.append({"table": table.vizier_table, **receipt})
        now = datetime.now(UTC)
        session.add(
            PublishedSnapshot(
                source_name=SNAPSHOT_SOURCE,
                snapshot_utc=now,
                record_count=total,
                status="validated",
                validation_metrics=provenance(receipts, now),
                published_at=now,
            )
        )
        await session.commit()
        return total
    except Exception:
        await session.rollback()
        raise
    finally:
        if own:
            await client.aclose()


async def refresh(session: AsyncSession, force: bool = False) -> str:
    """Load when the table is empty or was loaded by another LOADER_VERSION (or if forced)."""
    snap = (
        await session.execute(
            select(PublishedSnapshot)
            .where(PublishedSnapshot.source_name == SNAPSHOT_SOURCE)
            .order_by(PublishedSnapshot.snapshot_utc.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    present = (await session.execute(select(GaiaNssOrbit.id).limit(1))).first()
    current = (
        snap is not None and (snap.validation_metrics or {}).get("loader_version") == LOADER_VERSION
    )
    if present and current and not force:
        return f"fresh ({snap.snapshot_utc.date()}, fixed release)"
    return f"{await load(session)} orbits"
