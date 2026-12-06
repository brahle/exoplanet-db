"""TESS Ten Thousand EBs (Kostov et al. 2025, J/ApJS/279/50): the two published tables only,
exact release row counts, BJD-2457000 epochs, and the regression that prompted the work
(Nexus 1e22ef73): TIC 80429442 at P = 11.244602 d must come back from check_novelty.

The fixture is a real vizier.cfa.harvard.edu ASU-TSV answer for table3, row TIC 80429442.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import exoplanet_db.ingest.variables as ingest
import exoplanet_db.mcp.server as mcp_module
from exoplanet_db.models import Base, PublishedSnapshot, VariableStar

FIXTURES = Path(__file__).parents[1] / "fixtures"
TABLE3 = (FIXTURES / "vizier_j_apjs_279_50_table3_tic80429442.tsv").read_bytes()
EMPTY4 = b"#Table\tJ_ApJS_279_50_table4:\n#Name: J/ApJS/279/50/table4\n"
TIC_80429442 = (11.05161359, -47.30113557)


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch):
    monkeypatch.setattr(ingest, "RETRY_PAUSE_S", 0.0)


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _vizier(request: httpx.Request) -> httpx.Response:
    q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
    if q["-source"] == "J/ApJS/279/50/table3":
        assert q["-out"] == "TIC,RAJ2000,DEJ2000,Tmag,Per,T0-pri"
        return httpx.Response(200, content=TABLE3)
    assert q["-source"] == "J/ApJS/279/50/table4" and q["-out"].startswith("TIC,RAJ2000")
    return httpx.Response(200, content=EMPTY4)


def _release_of(monkeypatch, new: int, known: int) -> None:
    """Pretend the release has this many rows per table (the fixture holds one row)."""
    table, cols, dec, banded, passes = ingest.SPECS["tess_ten_thousand"]
    monkeypatch.setitem(
        ingest.SPECS,
        "tess_ten_thousand",
        (
            table,
            cols,
            dec,
            banded,
            (passes[0]._replace(expected_rows=new), passes[1]._replace(expected_rows=known)),
        ),
    )


async def _load(session) -> int:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_vizier)) as client:
        return await ingest.load_catalogue(session, "tess_ten_thousand", client)


def test_parsers_and_published_counts():
    _, _, _, banded, passes = ingest.SPECS["tess_ten_thousand"]
    assert not banded and [p.expected_rows for p in passes] == [7936, 2065]
    assert [p.table for p in passes] == ["J/ApJS/279/50/table3", "J/ApJS/279/50/table4"]
    row = dict(
        zip(
            ingest.COLUMNS,
            ingest._t10k_known(
                {
                    "TIC": "  0010507",
                    "RAJ2000": "219.04301800",
                    "DEJ2000": "-24.33205152",
                    "Per-TESS": " 1.939769",
                    "T0-TESS": "2359.152100",
                }
            ),
            strict=True,
        )
    )
    assert row["source_id"] == "10507" and row["source_table"] == "table4"
    assert row["epoch_jd"] == 2459359.1521 and row["epoch_scale"] == "BJD"
    assert row["epoch_bjd"] is None and row["mag"] is None and row["mag_band"] is None
    for bad in ("", "x", "1e400", "-2"):  # null, malformed, overflow, non-positive
        assert ingest._t10k_new({"TIC": "1", "RAJ2000": "1", "DEJ2000": "1", "Per": bad}) is None


async def test_truncated_release_fails_and_keeps_the_old_rows(factory, monkeypatch):
    async with factory() as s:
        s.add(
            VariableStar(
                catalogue="tess_ten_thousand", source_id="old", ra_deg=1, dec_deg=1, period_d=1.0
            )
        )
        await s.commit()
        with pytest.raises(ValueError, match="table3 gave 1 rows, the release has 7936"):
            await _load(s)
        rows = (await s.execute(select(VariableStar.source_id))).scalars().all()
        assert rows == ["old"]
        assert not (await s.execute(select(PublishedSnapshot))).first()


async def test_trigger_regression_and_harmonic(factory, monkeypatch):
    _release_of(monkeypatch, new=1, known=0)
    async with factory() as s:
        assert await _load(s) == 1
        assert await _load(s) == 1  # idempotent: replaced, not added
        assert (await s.execute(select(func.count(VariableStar.id)))).scalar() == 1
        snap = (
            (await s.execute(select(PublishedSnapshot).order_by(PublishedSnapshot.snapshot_utc)))
            .scalars()
            .all()[-1]
        )
        m = snap.validation_metrics
        assert m["cites"] == "bibcode:2025ApJS..279...50K" and "Kostov" in m["citation"]
        assert [(p["table"], p["rows"]) for p in m["passes"]] == [
            ("J/ApJS/279/50/table3", 1),
            ("J/ApJS/279/50/table4", 0),
        ]
        assert [r["table"] for r in m["requests"]] == [
            "J/ApJS/279/50/table3",
            "J/ApJS/279/50/table4",
        ]

    monkeypatch.setattr(mcp_module, "AsyncSessionLocal", factory)
    res = await mcp_module.check_novelty(
        ra_deg=TIC_80429442[0], dec_deg=TIC_80429442[1], period_d=11.244602
    )
    assert res["status"] == "variable_star_match"
    (t10k,) = res["variable_matches"]
    assert t10k["catalogue"] == "tess_ten_thousand" and t10k["name"] == "TIC 80429442"
    assert t10k["match_reason"] == "same_star_eclipsing_binary" or t10k["period_ratio"] == 1.0
    assert t10k["catalogue_table"] == "table3" and t10k["binary_class"] == "eclipsing"
    assert t10k["catalog_epoch_jd"] == 2458365.1746 and t10k["epoch_time_scale"] == "BJD"
    assert any(c["source_name"] == "variables:tess_ten_thousand" for c in res["checked_sources"])

    half = await mcp_module.check_novelty(
        ra_deg=TIC_80429442[0], dec_deg=TIC_80429442[1], period_d=11.244602 / 2
    )
    assert half["variable_matches"][0]["period_ratio"] == 2.0
    assert half["variable_matches"][0]["match_reason"] == "variable_harmonic"
