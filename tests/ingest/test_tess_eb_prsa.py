"""TESS EBs (Prša et al. 2022, J/ApJS/258/16): every entry stays an eclipsing binary, the load
is checked against the release's 4584 rows, and reloading replaces rather than adds.

Regression for Nexus 04bcb40a: five transit-search run-6 passes (2026-10-12) sit 68-117" from
a Prša EB at the same period or twice it, and the DB used to answer
no_match_in_checked_sources for all five. Pass positions are the TIC's (MAST); periods are
the run-6 BLS periods (transit-search 231c6cb, classes.json).

The fixture is a real vizier.cfa.harvard.edu ASU-TSV answer (2026-12-09) for the whole
table, cut to the five neighbours and the two entries without a period.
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
from exoplanet_db.models import Base, PublishedSnapshot, Report, Signal, Target, VariableStar
from exoplanet_db.services import variables

FIXTURES = Path(__file__).parents[1] / "fixtures"
EXCERPT = (FIXTURES / "vizier_j_apjs_258_16_tess_ebs_excerpt.tsv").read_bytes()
EXCERPT_ROWS = 7

# pass TIC: (ra, dec, run-6 period, Prša neighbour TIC, separation ", period ratio)
RUN6_EB_NEIGHBOURS = {
    "102691185": (155.553970332626, -43.185106596111, 1.2098671, "102691227", 117.45, 2.0),
    "158329698": (163.101905815805, -36.2774589292902, 1.5338597, "158329676", 99.13, 2.0),
    "310554986": (185.212834143083, -65.8334288296082, 1.5550056, "310556491", 111.09, 1.0),
    "343757319": (273.303333799206, -74.2634385179098, 5.8192387, "343757299", 117.42, 1.0),
    "360571092": (263.841053225865, -55.7552123686415, 2.4625713, "360571125", 67.58, 1.0),
}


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
    assert q["-source"] == "J/ApJS/258/16/tess-ebs"
    assert q["-out"] == "TIC,RAJ2000,DEJ2000,Tmag,BJD0,Per"
    return httpx.Response(200, content=EXCERPT)


def _release_of(monkeypatch, rows: int) -> None:
    table, cols, dec, banded, passes = ingest.SPECS["tess_eb"]
    monkeypatch.setitem(
        ingest.SPECS,
        "tess_eb",
        (table, cols, dec, banded, (passes[0]._replace(expected_rows=rows),)),
    )


async def _load(session) -> int:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_vizier)) as client:
        return await ingest.load_catalogue(session, "tess_eb", client)


def test_every_entry_is_kept_as_an_eclipsing_binary():
    _, _, _, banded, (only,) = ingest.SPECS["tess_eb"]
    assert not banded and only.expected_rows == 4584
    assert ingest.loader_version("tess_eb") > ingest.LOADER_VERSION  # reloads at the next nightly
    no_period = dict(
        zip(
            ingest.COLUMNS,
            ingest._tess_eb(
                {
                    "TIC": "0430000969",
                    "RAJ2000": "323.6435032853",
                    "DEJ2000": "+59.3944197914",
                    "Tmag": "12.714",
                    "BJD0": "           ",
                    "Per": "",
                }
            ),
            strict=True,
        )
    )
    assert no_period["source_id"] == "430000969" and no_period["period_d"] is None
    assert no_period["var_type"] == "EB" and no_period["epoch_bjd"] is None
    assert variables.binary_class("tess_eb", no_period["var_type"]) == "eclipsing"
    for bad in ("0", "-2.5"):
        assert ingest._tess_eb({"TIC": "1", "RAJ2000": "1", "DEJ2000": "1", "Per": bad}) is None


async def test_short_release_fails_and_keeps_the_old_rows(factory):
    async with factory() as s:
        s.add(VariableStar(catalogue="tess_eb", source_id="old", ra_deg=1, dec_deg=1, period_d=1.0))
        await s.commit()
        with pytest.raises(ValueError, match="tess-ebs gave 7 rows, the release has 4584"):
            await _load(s)
        assert (await s.execute(select(VariableStar.source_id))).scalars().all() == ["old"]
        assert not (await s.execute(select(PublishedSnapshot))).first()


async def test_load_is_idempotent_and_never_creates_signals(factory, monkeypatch):
    _release_of(monkeypatch, EXCERPT_ROWS)
    async with factory() as s:
        assert await _load(s) == EXCERPT_ROWS
        assert await _load(s) == EXCERPT_ROWS  # replaced, not added
        rows = (await s.execute(select(VariableStar))).scalars().all()
        assert len(rows) == EXCERPT_ROWS
        assert {(v.catalogue, v.var_type) for v in rows} == {("tess_eb", "EB")}
        assert sorted(v.source_id for v in rows if v.period_d is None) == ["233866651", "430000969"]
        # reference data only: nothing becomes a target, signal or report
        for model in (Target, Signal, Report):
            assert (await s.execute(select(func.count()).select_from(model))).scalar() == 0
        snap = (
            (await s.execute(select(PublishedSnapshot).order_by(PublishedSnapshot.snapshot_utc)))
            .scalars()
            .all()[-1]
        )
        m = snap.validation_metrics
        assert m["cites"] == "bibcode:2022ApJS..258...16P" and "Prša" in m["citation"]
        assert m["loader_version"] == ingest.loader_version("tess_eb")
        assert m["passes"][0]["rows"] == EXCERPT_ROWS


@pytest.mark.parametrize("tic", sorted(RUN6_EB_NEIGHBOURS))
async def test_run6_passes_match_their_prsa_neighbour(factory, monkeypatch, tic):
    _release_of(monkeypatch, EXCERPT_ROWS)
    async with factory() as s:
        await _load(s)
    monkeypatch.setattr(mcp_module, "AsyncSessionLocal", factory)

    ra, dec, period, eb_tic, sep, ratio = RUN6_EB_NEIGHBOURS[tic]
    res = await mcp_module.check_novelty(ra_deg=ra, dec_deg=dec, period_d=period)  # default cone
    assert res["status"] == "variable_star_match"
    assert res["near_matches"] == []  # an EB is never reported as a catalogued planet signal
    (eb,) = [m for m in res["variable_matches"] if m["source_id"] == eb_tic]
    assert eb["catalogue"] == "tess_eb" and eb["name"] == f"TIC {eb_tic}"
    assert eb["var_type"] == "EB" and eb["binary_class"] == "eclipsing" and eb["eclipsing"]
    assert eb["separation_arcsec"] == pytest.approx(sep, abs=0.05)
    assert eb["period_ratio"] == pytest.approx(ratio, abs=0.001)
    assert eb["match_reason"] == ("variable_period_match" if ratio == 1.0 else "variable_harmonic")
    assert any(c["source_name"] == "variables:tess_eb" for c in res["checked_sources"])

    # the 30" cone the DB used to default to misses it
    narrow = await mcp_module.check_novelty(
        ra_deg=ra, dec_deg=dec, period_d=period, cone_radius_arcsec=30.0
    )
    assert narrow["status"] == "no_match_in_checked_sources"
