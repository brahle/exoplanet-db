"""Loads eclipsing-binary and variable-star catalogues from VizieR into variable_stars.

TESS EBs (4.6k), Gaia DR3 eclipsing binaries (2.2M) and from VSX every entry with a period
(~4.8M) plus the E*-type entries (eclipsing, ellipsoidal) that have none. Only the columns
contamination checks need are fetched, in declination bands so no single response is
large, from whichever VizieR mirror answers (see ingest.vizier). The catalogues change
rarely (VSX monthly, the others are fixed releases), so a catalogue loaded within
REFRESH_DAYS by the current LOADER_VERSION is skipped unless forced.

Each load is one published_snapshots row whose validation_metrics record what was read:
the VizieR table and its version, citation and licence URI as the response states them,
the selection, and one receipt per request (mirror, full URL, rows, SHA-256 and size of
the exact response bytes, and data_sha256 over the data rows alone). TAPVizieR is offline
(see ingest.vizier), so the recorded queries are ASU requests, not ADQL.

Raw responses (decision 68be9ea3): VSX, which VizieR replaces in place each month, is
archived byte for byte when RAW_ARCHIVE_S3_* is configured (see ingest.archive), and its
receipts name the stored object. The fixed releases are not archived: re-fetching one
reproduces its receipts' data_sha256 (ingest.vizier.verify_request).
"""

from __future__ import annotations

import asyncio
import logging
import math
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import httpx
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from exoplanet_db.ingest import archive, vizier
from exoplanet_db.models import PublishedSnapshot, VariableStar
from exoplanet_db.services.variables import TERMS, binary_class

logger = logging.getLogger(__name__)

REFRESH_DAYS = 30
# Bump when a load stores something new, so the next nightly run reloads every catalogue.
# 2: VSX flags, epoch scale, period-less eclipsing entries, per-request receipts.
LOADER_VERSION = 2
# Per-catalogue overrides, to reload one catalogue without the others (VSX alone is ~5M
# rows). gaia_dr3_eb reads TimeRef and PhaseE1 since v0.1.39; its rows fill in at its next
# load (the monthly refresh, or sooner by listing it here as 3).
# tess_eb 3: all 4584 entries (the two without a period were dropped) and a row-count check.
LOADER_VERSIONS: dict[str, int] = {"tess_eb": 3}


def loader_version(catalogue: str) -> int:
    return LOADER_VERSIONS.get(catalogue, LOADER_VERSION)


BAND_DEG = 5.0
COLUMNS = (
    "catalogue",
    "source_id",
    "name",
    "ra_deg",
    "dec_deg",
    "period_d",
    "var_type",
    "mag",
    "mag_band",
    "epoch_bjd",
    "epoch_jd",
    "epoch_scale",
    "var_flag",
    "period_limit_flag",
    "period_uncertainty_flag",
    "source_table",
)
CITATIONS = {
    "tess_ten_thousand": "Kostov V.B. et al. 2025, ApJS 279, 50 (2025ApJS..279...50K), "
    "doi:10.3847/1538-4365/ade2d8",
    "tess_eb": "Prša A. et al. 2022, ApJS 258, 16 (2022ApJS..258...16P)",
    "gaia_dr3_eb": "Mowlavi N. et al. 2023, A&A 674, A16 (2023A&A...674A..16M)",
    "vsx": "Watson C.L., Henden A.A., Price A. 2006, SASS 25, 47 (2006SASS...25...47W); "
    "AAVSO International Variable Star Index",
}


def _f(value: str | None) -> float | None:
    """A finite float, or None for blanks, junk, NaN and overflow ("1e400" is inf)."""
    try:
        v = float(value) if value not in (None, "") else None
    except ValueError:
        return None
    return v if v is not None and math.isfinite(v) else None


def _s(value: str | None, size: int) -> str | None:
    v = (value or "").strip()
    return v[:size] or None


def _i(value: str | None) -> int | None:
    try:
        return int((value or "").strip())
    except ValueError:
        return None


def _tess_eb(r: dict[str, str]) -> tuple | None:
    """One J/ApJS/258/16 row. Every entry is an eclipsing binary, so all 4584 are kept: the
    two without a period (TIC 233866651, 430000969) as period-unknown, which cone checks
    list but never count as a period match. A non-positive period is junk, not an EB."""
    period, bjd0 = _f(r.get("Per")), _f(r.get("BJD0"))
    if period is not None and period <= 0:
        return None
    tic = r["TIC"].strip().lstrip("0") or "0"  # ASU zero-pads this column ("0185259483")
    bjd = bjd0 + 2457000.0 if bjd0 is not None else None  # published as BJD - 2457000
    return (
        "tess_eb",
        tic,
        f"TIC {tic}",
        _f(r["RAJ2000"]),
        _f(r["DEJ2000"]),
        period,
        "EB",
        _f(r.get("Tmag")),
        "T",
        bjd,
        bjd,
        "BJD_TDB" if bjd is not None else None,
        None,
        None,
        None,
        None,
    )


# Gaia DR3 times are barycentric JD in TCB, published as JD - 2455197.5 (reference_time).
GAIA_TIME_ZERO_JD = 2455197.5
# TCB -> TDB, IAU 2006 Resolution B3: TDB = TCB - L_B (JD_TCB - T0) 86400 s + TDB0. Linear and
# exact by definition; it agrees with astropy's Time(..., scale="tcb").tdb to the ~40 us a
# single float64 JD resolves.
_L_B = 1.550519768e-8
_T0_JD = 2443144.5003725
_TDB0_S = -6.55e-5
INT64_MAX = 2**63 - 1


def tcb_to_tdb(jd_tcb: float) -> float:
    return jd_tcb - _L_B * (jd_tcb - _T0_JD) + _TDB0_S / 86400.0


def _gaia_source_id(value: str | None) -> str | None:
    """Gaia DR3 source_id as its exact decimal string (a signed 64-bit integer in the
    archive, always positive); anything else is not a Gaia identifier."""
    v = (value or "").strip()
    if not v.isdigit() or not v.isascii() or int(v) > INT64_MAX or int(v) == 0:
        return None
    return v.lstrip("0")


def _gaia_eb(r: dict[str, str]) -> tuple | None:
    """One I/358/veb row. Period = 1/Freq (the geometric model's frequency, d^-1). The
    epoch is the primary eclipse, the model's deepest point: reference_time (TimeRef) +
    derived_primary_ecl_phase (PhaseE1) / Freq, both phases being relative to TimeRef. It is
    kept as published-derived in epoch_jd (BJD_TCB) and converted to BJD_TDB in epoch_bjd.
    Models without a Gaussian have no PhaseE1, hence no epoch."""
    freq, source = _f(r.get("Freq")), _gaia_source_id(r.get("Source"))
    if not freq or freq <= 0 or source is None:
        return None
    period = 1.0 / freq
    if not math.isfinite(period):  # a subnormal frequency
        return None
    t_ref, phase = _f(r.get("TimeRef")), _f(r.get("PhaseE1"))
    jd_tcb = GAIA_TIME_ZERO_JD + t_ref + phase / freq if None not in (t_ref, phase) else None
    if jd_tcb is not None and not math.isfinite(jd_tcb):
        jd_tcb = None
    return (
        "gaia_dr3_eb",
        source,
        f"Gaia DR3 {source}",
        _f(r["RA_ICRS"]),
        _f(r["DE_ICRS"]),
        period,
        "EB",
        _f(r.get("magModRef")),
        "G",
        tcb_to_tdb(jd_tcb) if jd_tcb is not None else None,
        jd_tcb,
        "BJD_TCB" if jd_tcb is not None else None,
        None,
        None,
        None,
        None,
    )


def _vsx_row(r: dict[str, str], period: float | None) -> tuple:
    epoch = _f(r.get("Epoch"))
    return (
        "vsx",
        r["OID"].strip(),
        _s(r.get("Name"), 128),
        _f(r["RAJ2000"]),
        _f(r["DEJ2000"]),
        period,
        _s(r.get("Type"), 32),
        _f(r.get("max")),
        _s(r.get("n_max"), 8),
        None,  # VSX epochs are HJD, not BJD
        epoch,
        "HJD" if epoch is not None else None,  # B/vsx: "Epoch of maximum or minimum (HJD)"
        _i(r.get("V")),
        _s(r.get("l_Period"), 2),
        _s(r.get("u_Period"), 2),
        None,
    )


def _vsx(r: dict[str, str]) -> tuple | None:
    period = _f(r.get("Period"))
    if not period or period <= 0:
        return None
    return _vsx_row(r, period)


def _vsx_no_period(r: dict[str, str]) -> tuple | None:
    """An E*-type entry without a period: kept if it is an eclipsing or ellipsoidal binary
    (or an EP transit), so cone checks still see it. EXOR and the like are dropped."""
    if _f(r.get("Period")):
        return None  # the periodic pass has it
    if binary_class("vsx", r.get("Type")) == "other":
        return None
    return _vsx_row(r, None)


class Pass(NamedTuple):
    """One read of a catalogue: server-side filters, row parser, and what it selects. The
    filters drop rows the parser would discard anyway (VSX: half its rows have no period);
    passes never overlap. A pass can read its own table (with its own columns), and
    expected_rows makes a load fail unless exactly that many rows were kept (a fixed
    published table: anything else is truncation or a changed release)."""

    filters: dict[str, str]
    parse: Any
    selection: str
    table: str | None = None
    columns: tuple[str, ...] | None = None
    expected_rows: int | None = None


def _t10k(r: dict[str, str], table: str, period_col: str, epoch_col: str) -> tuple | None:
    """TESS Ten Thousand (Kostov et al. 2025): epochs are published as BJD - 2457000."""
    period, t0 = _f(r.get(period_col)), _f(r.get(epoch_col))
    if not period or period <= 0:
        return None
    tic = r["TIC"].strip().lstrip("0") or "0"
    jd = t0 + 2457000.0 if t0 is not None else None
    return (
        "tess_ten_thousand",
        tic,
        f"TIC {tic}",
        _f(r["RAJ2000"]),
        _f(r["DEJ2000"]),
        period,
        "EB",
        _f(r.get("Tmag")),
        "T" if r.get("Tmag") else None,
        None,  # time scale stated as BJD only; kept in epoch_jd, not relabelled BJD_TDB
        jd,
        "BJD" if jd is not None else None,
        None,
        None,
        None,
        table,
    )


def _t10k_new(r: dict[str, str]) -> tuple | None:
    return _t10k(r, "table3", "Per", "T0-pri")


def _t10k_known(r: dict[str, str]) -> tuple | None:
    return _t10k(r, "table4", "Per-TESS", "T0-TESS")


# catalogue -> (VizieR table, columns, declination column, banded, passes)
SPECS: dict[str, tuple[str, tuple[str, ...], str, bool, tuple[Pass, ...]]] = {
    "tess_eb": (
        "J/ApJS/258/16/tess-ebs",
        ("TIC", "RAJ2000", "DEJ2000", "Tmag", "BJD0", "Per"),
        "DEJ2000",
        False,
        (
            Pass(
                {},
                _tess_eb,
                "every entry (4582 with a period, 2 without)",
                expected_rows=4584,
            ),
        ),
    ),
    "gaia_dr3_eb": (
        "I/358/veb",
        ("Source", "RA_ICRS", "DE_ICRS", "Freq", "magModRef", "TimeRef", "PhaseE1"),
        "DE_ICRS",
        True,
        (
            Pass(
                {},
                _gaia_eb,
                "every entry with Freq > 0 (period = 1/Freq; epoch = primary eclipse, "
                "TimeRef + PhaseE1/Freq)",
            ),
        ),
    ),
    # Only the two published, vetted tables: the unvetted neural-network detections are
    # not part of the catalogue proper and never get an EB label here.
    "tess_ten_thousand": (
        "J/ApJS/279/50",
        (),
        "DEJ2000",
        False,
        (
            Pass(
                {},
                _t10k_new,
                "table3: the 7936 newly reported EBs",
                "J/ApJS/279/50/table3",
                ("TIC", "RAJ2000", "DEJ2000", "Tmag", "Per", "T0-pri"),
                7936,
            ),
            Pass(
                {},
                _t10k_known,
                "table4: the 2065 previously known EBs (TESS period)",
                "J/ApJS/279/50/table4",
                ("TIC", "RAJ2000", "DEJ2000", "Per-TESS", "T0-TESS"),
                2065,
            ),
        ),
    ),
    "vsx": (
        "B/vsx/vsx",
        (
            "OID",
            "Name",
            "V",
            "RAJ2000",
            "DEJ2000",
            "Type",
            "l_Period",
            "Period",
            "u_Period",
            "max",
            "n_max",
            "Epoch",
        ),
        "DEJ2000",
        True,
        (
            Pass({"Period": ">0"}, _vsx, "every entry with Period > 0"),
            Pass(
                {"Type": "E*", "Period": "NULL"},
                _vsx_no_period,
                "entries with no period whose type is eclipsing (E, EA, EB, EW), "
                "ellipsoidal (ELL) or a transit (EP)",
            ),
        ),
    ),
}


def _bands(banded: bool) -> list[tuple[float, float] | None]:
    if not banded:
        return [None]
    edges = [-90.0 + i * BAND_DEG for i in range(int(180 / BAND_DEG) + 1)]
    return list(zip(edges[:-1], edges[1:], strict=True))


def _band_filter(dec_col: str, band: tuple[float, float] | None) -> dict[str, str]:
    """ASU constraint for one half-open declination band; the last band keeps +90."""
    if band is None:
        return {}
    if band[1] >= 90.0:
        return {dec_col: f">={band[0]}"}
    return {dec_col: f">={band[0]}&<{band[1]}"}


CHUNK_ROWS = 50_000
BAND_ATTEMPTS = 3
RETRY_PAUSE_S = 30.0


# Catalogues whose raw responses are archived: VizieR keeps no past state of B/vsx.
ARCHIVED_CATALOGUES = frozenset({"vsx"})


def _fetch(
    client: httpx.AsyncClient,
    table: str,
    columns,
    constraints: dict[str, str],
    receipt: dict[str, Any] | None = None,
    spool: archive.RawSpool | None = None,
):
    """Stream one VizieR read as dict rows (a dense band can hold a million rows)."""
    return vizier.stream_rows(client, table, columns, constraints, receipt=receipt, spool=spool)


async def _insert(session: AsyncSession, rows: list[tuple]) -> None:
    if not rows:
        return
    conn = await session.connection()
    if conn.dialect.name == "postgresql":
        raw = await conn.get_raw_connection()
        await raw.driver_connection.copy_records_to_table(
            "variable_stars", records=rows, columns=list(COLUMNS)
        )
    else:
        await session.execute(insert(VariableStar), [dict(zip(COLUMNS, r)) for r in rows])


async def _load_band(
    session: AsyncSession,
    client: httpx.AsyncClient,
    table: str,
    columns,
    constraints: dict[str, str],
    parse,
    sleep=None,
    receipt: dict[str, Any] | None = None,
    archive_to: archive.ArchiveConfig | None = None,
) -> int:
    """Insert one band in chunks; a failed attempt rolls back to a savepoint and retries.

    Each attempt already tries every mirror, so the pause between attempts is for an
    outage that clears in minutes, or a mirror that broke off mid-response. `receipt` ends
    up describing the attempt whose rows were kept. With `archive_to`, that attempt's exact
    response is stored before the band counts as loaded; archive.ArchiveError propagates."""
    sleep = sleep or asyncio.sleep
    receipt = {} if receipt is None else receipt
    for attempt in range(BAND_ATTEMPTS):
        savepoint = await session.begin_nested()
        count, chunk = 0, []
        receipt.clear()
        spool = archive.RawSpool() if archive_to is not None else None
        try:
            fetch = _fetch(client, table, columns, constraints, receipt, spool)
            async with aclosing(fetch) as rows:
                async for raw in rows:
                    row = parse(raw)
                    if row is None or row[3] is None or row[4] is None:
                        continue
                    chunk.append(row)
                    if len(chunk) >= CHUNK_ROWS:
                        await _insert(session, chunk)
                        count, chunk = count + len(chunk), []
            await _insert(session, chunk)
            receipt["archive"] = None
            if spool is not None:
                receipt["archive"] = await _archive(client, archive_to, table, receipt, spool)
            await savepoint.commit()
            receipt["rows_loaded"] = count + len(chunk)
            receipt["attempt"] = attempt + 1
            return count + len(chunk)
        except (httpx.HTTPError, vizier.VizierError):
            await savepoint.rollback()
            if attempt == BAND_ATTEMPTS - 1:
                raise
            logger.warning("VizieR read of %s %s failed, retrying", table, constraints)
            await sleep(RETRY_PAUSE_S * (attempt + 1))
        finally:
            if spool is not None:
                spool.close()
    return 0


async def _archive(
    client: httpx.AsyncClient,
    cfg: archive.ArchiveConfig,
    table: str,
    receipt: dict[str, Any],
    spool: archive.RawSpool,
) -> dict[str, Any]:
    """Store one read's exact response; checks the spool against the receipt first."""
    if spool.raw_bytes != receipt["response_bytes"]:
        raise archive.ArchiveError(
            f"{table}: spooled {spool.raw_bytes} bytes, the response had {receipt['response_bytes']}"
        )
    key = archive.object_key(cfg, table, receipt["response_sha256"], datetime.now(UTC))
    meta = {"response-sha256": receipt["response_sha256"], "data-sha256": receipt["data_sha256"]}
    return await archive.put_object(client, cfg, key, spool.finish(), metadata=meta)


async def load_catalogue(
    session: AsyncSession, catalogue: str, client: httpx.AsyncClient | None = None
) -> int:
    """Replace one catalogue's rows in a single transaction (readers see old or new, never half)."""
    table, cols, dec_col, banded, passes = SPECS[catalogue]
    archive_to = archive.ArchiveConfig.from_env() if catalogue in ARCHIVED_CATALOGUES else None
    own = client is None
    client = client or httpx.AsyncClient(timeout=vizier.TIMEOUT)
    total, receipts, rows_by_pass = 0, [], []
    try:
        await session.execute(delete(VariableStar).where(VariableStar.catalogue == catalogue))
        for p in passes:
            p_table, p_cols, loaded = p.table or table, p.columns or cols, 0
            for band in _bands(banded):
                constraints = {**p.filters, **_band_filter(dec_col, band)}
                receipt: dict[str, Any] = {}
                loaded += await _load_band(
                    session,
                    client,
                    p_table,
                    p_cols,
                    constraints,
                    p.parse,
                    receipt=receipt,
                    archive_to=archive_to,
                )
                receipts.append({"table": p_table, **receipt})
            if p.expected_rows is not None and loaded != p.expected_rows:
                raise ValueError(
                    f"{catalogue}: {p_table} gave {loaded} rows, the release has {p.expected_rows}"
                )
            rows_by_pass.append(
                {"selection": p.selection, "table": p_table, "filters": p.filters, "rows": loaded}
            )
            total += loaded
        if total == 0:
            raise ValueError(f"{catalogue}: VizieR returned no rows")
        now = datetime.now(UTC)
        session.add(
            PublishedSnapshot(
                source_name=f"variables:{catalogue}",
                snapshot_utc=now,
                record_count=total,
                status="validated",
                validation_metrics=provenance(catalogue, receipts, rows_by_pass, archive_to),
                published_at=now,
            )
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        if own:
            await client.aclose()
    return total


# Facts the response preamble states once per catalogue rather than per request
_CATALOGUE_FACTS = (
    "resource_title",
    "table_title",
    "publication_date",
    "cites",
    "rights_uri",
    "reference_url",
)
_REQUEST_FACTS = (
    "table",
    "constraints",
    "mirror",
    "url",
    "request_date",
    "rows",
    "rows_loaded",
    "attempt",
    "response_sha256",
    "response_bytes",
    "data_sha256",
    "archive",
)


def raw_archive_status(catalogue: str, cfg: archive.ArchiveConfig | None) -> dict[str, Any]:
    if catalogue not in ARCHIVED_CATALOGUES:
        return {
            "status": "not_archived",
            "reason": "fixed published release: a re-fetch reproduces each request's "
            "data_sha256 (decision 68be9ea3)",
        }
    if cfg is None:
        return {
            "status": "not_configured",
            "reason": "VizieR replaces this table in place; raw responses are archived only "
            "when RAW_ARCHIVE_S3_* is set, and this load ran without it",
        }
    return {"status": "archived", **cfg.describe()}


def provenance(
    catalogue: str,
    receipts: list[dict[str, Any]],
    rows_by_pass: list[dict[str, Any]],
    archive_to: archive.ArchiveConfig | None = None,
) -> dict[str, Any]:
    """validation_metrics for one load: what was asked, of whom, and what came back."""
    table, cols, _, _, passes = SPECS[catalogue]
    cols = cols or tuple(c for p in passes for c in (p.columns or ()))
    facts: dict[str, Any] = {}
    for r in receipts:
        for key in _CATALOGUE_FACTS:
            if r.get(key) and key not in facts:
                facts[key] = r[key]
    title = facts.get("table_title") or ""
    version = title.split("Version", 1)[1].split("(")[0].strip(" ,") if "Version" in title else None
    return {
        "loader_version": loader_version(catalogue),
        "vizier_table": table,
        "columns": list(cols),
        "protocol": "ASU-TSV (TAPVizieR offline since 2026-11)",
        "selection": "; ".join(f"{p['selection']}: {p['rows']}" for p in rows_by_pass),
        "passes": rows_by_pass,
        "catalogue_version": version,
        "citation": CITATIONS[catalogue],
        **TERMS.get(catalogue, {}),
        **facts,
        "data_sha256_rule": vizier.DATA_SHA256_RULE,
        "raw_archive": raw_archive_status(catalogue, archive_to),
        "requests": [{k: r.get(k) for k in _REQUEST_FACTS} for r in receipts],
    }


async def refresh_catalogues(session: AsyncSession, force: bool = False) -> dict[str, Any]:
    """Load each catalogue that is missing, older than REFRESH_DAYS, or loaded by an older
    LOADER_VERSION (all of them if force)."""
    out: dict[str, Any] = {}
    cutoff = datetime.now(UTC) - timedelta(days=REFRESH_DAYS)
    async with httpx.AsyncClient(timeout=vizier.TIMEOUT) as client:
        for catalogue in SPECS:
            snap = (
                await session.execute(
                    select(PublishedSnapshot)
                    .where(PublishedSnapshot.source_name == f"variables:{catalogue}")
                    .order_by(PublishedSnapshot.snapshot_utc.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            last = snap.snapshot_utc if snap else None
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
            current = snap and (snap.validation_metrics or {}).get(
                "loader_version"
            ) == loader_version(catalogue)
            present = (
                await session.execute(
                    select(VariableStar.id).where(VariableStar.catalogue == catalogue).limit(1)
                )
            ).first()
            if not force and present and current and last and last > cutoff:
                out[catalogue] = f"fresh ({last.date()})"
                continue
            out[catalogue] = await load_catalogue(session, catalogue, client)
    return out
