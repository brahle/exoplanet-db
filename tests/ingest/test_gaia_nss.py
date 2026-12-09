"""Gaia DR3 non-single-star orbits (I/357, nss_two_body_orbit) as counter-evidence, and the
regression behind Nexus 89c604c1: TIC 410395660 at P = 11.194432972 d in a 120" cone came
back no_match_in_checked_sources, although Gaia DR3 3551231212629997312 (the host itself,
0.88" away) has an SB1 orbit at 11.195273988 +/- 0.002920556 d. It must now be listed, with
an unknown epoch relation, while the status and the stored scores stay as they were.

The fixture is a real vizier.cfa.harvard.edu ASU-TSV answer for I/357/tbosb1 with the
loader's columns, trimmed server-side to a box around the host (two SB1 orbits).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import exoplanet_db.api.app as api_module
import exoplanet_db.ingest.gaia_nss as ingest
import exoplanet_db.mcp.server as mcp_module
from exoplanet_db.models import Base, GaiaNssOrbit, PublishedSnapshot, Signal, Target
from exoplanet_db.services import nss
from exoplanet_db.services.planet_score import score_signals

FIXTURE = (
    Path(__file__).parents[1] / "fixtures" / "vizier_i357_tbosb1_tic410395660.tsv"
).read_bytes()
TIC = "410395660"
TIC_RA, TIC_DEC = 166.645791205764, -21.2367306811759  # TIC v8, J2000
PERIOD_D = 11.194432972
GAIA_ID = "3551231212629997312"
NSS_PERIOD, NSS_PERIOD_ERR = 11.19527398801388074, 2.9205563e-03

SB1_ROW = {
    "Source": GAIA_ID,
    "NSSmodel": "SB1",
    "RA_ICRS": "166.64557509350",
    "DE_ICRS": "-21.23659143813",
    "Per": "  11.19527398801388074",
    "e_Per": " 2.9205563e-03",
    "Tperi": "-3.614181669544376e+00",
    "e_Tperi": "   0.1054464360",
    "ecc": " 0.4267303707874700036",
    "e_ecc": " 0.0480862700",
    "K1": " 35.38063723830524054",
    "e_K1": " 2.436028000",
    "Signi": " 14.5239050",
    "goodness": " 1.1299621e+00",
    "Flags": "       0",
}
SB1 = next(t for t in ingest.TABLES if t.model_type == "SB1")


def _empty(table: str) -> bytes:
    name = table.replace("/", "_")
    return f"#Table\t{name}:\n#Name: {table}\n#Title: Non-single-star orbital models\n".encode()


def _vizier(request: httpx.Request) -> httpx.Response:
    q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
    table = next(t for t in ingest.TABLES if t.vizier_table == q["-source"])
    assert q["-out"] == ",".join(table.columns)
    assert set(q) == {"-source", "-out", "-out.max"}  # whole tables, no cone or band
    if table.vizier_table == SB1.vizier_table:
        return httpx.Response(200, content=FIXTURE)
    return httpx.Response(200, content=_empty(table.vizier_table))


@pytest.fixture
def fixture_counts(monkeypatch):
    """The real tables are checked against Gaia DR3's row counts; the fixture has 2 SB1s."""
    monkeypatch.setattr(
        ingest,
        "TABLES",
        tuple(t._replace(expected_rows=2 if t is SB1 else 0) for t in ingest.TABLES),
    )


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _load(session, handler=_vizier) -> int:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await ingest.load(session, client)


def _row(**over):
    out = ingest.parse({**SB1_ROW, **over}, SB1)
    return None if out is None else dict(zip(ingest.COLUMNS, out, strict=True))


def test_release_counts_cover_every_two_body_orbit():
    assert sum(t.expected_rows for t in ingest.TABLES) == ingest.EXPECTED_TOTAL == 443205
    assert len({t.model_type for t in ingest.TABLES}) == 12
    for t in ingest.TABLES:
        assert t.columns[:5] == ("Source", "NSSmodel", "RA_ICRS", "DE_ICRS", "Per")
        assert len(set(t.columns)) == len(t.columns)


def test_parse_keeps_the_published_values_and_errors():
    r = _row()
    assert r["source_id"] == GAIA_ID and r["model_type"] == "SB1" and r["vizier_table"] == "tbosb1"
    assert r["period_d"] == pytest.approx(NSS_PERIOD, rel=1e-15)
    assert r["period_err_d"] == NSS_PERIOD_ERR
    assert r["t_periastron_d"] == pytest.approx(-3.614181669544376)
    assert r["k1_km_s"] == pytest.approx(35.38063723830524) and r["k1_err_km_s"] == 2.436028
    assert r["eccentricity"] == pytest.approx(0.42673037078747) and r["flags"] == 0
    assert r["k2_km_s"] is None  # not an SB2: no value, not zero


def test_parse_drops_unusable_rows_and_rejects_a_foreign_model():
    for bad in ("", "abc", "nan", "0", "-1"):
        assert _row(Per=bad) is None, bad
    assert _row(Source="9" * 20) is None  # beyond int64
    assert _row(RA_ICRS="") is None
    big = "6917528443525529728"
    assert _row(Source=big)["source_id"] == big  # exact, never through a float
    with pytest.raises(ingest.NssLoadError):
        _row(NSSmodel="SB2")


async def test_load_records_a_dated_versioned_snapshot(factory, fixture_counts):
    async with factory() as s:
        assert await _load(s) == 2
        snap = (await s.execute(select(PublishedSnapshot))).scalar_one()
    assert snap.source_name == nss.SNAPSHOT_SOURCE and snap.record_count == 2
    m = snap.validation_metrics
    assert m["loader_version"] == ingest.LOADER_VERSION
    assert m["catalogue_version"].startswith("Gaia DR3")
    assert m["retrieved_utc"][:19] == snap.snapshot_utc.isoformat()[:19]
    assert m["cites"] == "bibcode:2022yCat.1357....0G"
    assert m["vizier_publication_date"] == "2025-03-25"
    assert m["licence"] == "CC BY-NC 3.0 IGO" and m["credit"] == "ESA/Gaia/DPAC"
    assert len(m["requests"]) == 12 and len(m["passes"]) == 12
    (hit,) = [r for r in m["requests"] if r["rows"]]
    assert hit["table"] == "I/357/tbosb1" and hit["rows_loaded"] == 2
    assert hit["response_sha256"] == hashlib.sha256(FIXTURE).hexdigest()
    assert hit["data_sha256"] and hit["mirror"]


async def test_a_short_table_fails_the_load_and_keeps_the_previous_one(factory, fixture_counts):
    async with factory() as s:
        assert await _load(s) == 2
        ingest.TABLES = tuple(
            t._replace(expected_rows=3) if t.model_type == "SB1" else t for t in ingest.TABLES
        )
        with pytest.raises(ingest.NssLoadError):
            await _load(s)
        assert (await s.execute(select(func.count(GaiaNssOrbit.id)))).scalar() == 2
        assert (await s.execute(select(func.count(PublishedSnapshot.id)))).scalar() == 1


async def test_refresh_loads_once_per_loader_version(factory, fixture_counts, monkeypatch):
    calls = []
    real_load = ingest.load

    async def fake_load(session, client=None, sleep=None):
        calls.append(1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(_vizier)) as c:
            return await real_load(session, c)

    monkeypatch.setattr(ingest, "load", fake_load)
    async with factory() as s:
        assert await ingest.refresh(s) == "2 orbits"
        assert (await ingest.refresh(s)).startswith("fresh (")
        monkeypatch.setattr(ingest, "LOADER_VERSION", ingest.LOADER_VERSION + 1)
        assert await ingest.refresh(s) == "2 orbits"
        assert (await ingest.refresh(s, force=False)).startswith("fresh (")
        assert await ingest.refresh(s, force=True) == "2 orbits"
    assert len(calls) == 3


async def _seed_host(s) -> None:
    s.add(
        Target(
            id="t-410395660",
            primary_name=f"TIC {TIC}",
            tic_id=TIC,
            gaia_dr3_id=GAIA_ID,
            ra_deg=TIC_RA,
            dec_deg=TIC_DEC,
        )
    )
    s.add(
        Signal(
            id="s-410395660",
            target_id="t-410395660",
            display_name=f"TIC {TIC} P11.194",
            primary_period_d=PERIOD_D,
            primary_epoch_bjd=2459000.0,
            current_disposition="unclassified_transit_like_signal",
            scientific_limits=[],
        )
    )
    await s.commit()


async def test_trigger_regression_tic410395660(factory, fixture_counts, monkeypatch):
    monkeypatch.setattr(mcp_module, "AsyncSessionLocal", factory)
    query = {"ra_deg": TIC_RA, "dec_deg": TIC_DEC, "period_d": PERIOD_D, "cone_radius_arcsec": 120}

    # Before the load: the original answer, which this change must not rewrite
    before = await mcp_module.check_novelty(**query)
    assert before["status"] == "no_match_in_checked_sources"
    assert before["counter_evidence"] == []
    async with factory() as s:
        s.add(
            PublishedSnapshot(
                source_name="nasa_toi",
                snapshot_utc=datetime(2026, 10, 18, 21, 0, tzinfo=UTC),
                record_count=1,
                status="validated",
                validation_metrics={"note": "the snapshot the no-match answer was made from"},
                published_at=datetime(2026, 10, 18, 21, 0, tzinfo=UTC),
            )
        )
        await s.commit()
        assert await _load(s) == 2
        snap = (
            await s.execute(
                select(PublishedSnapshot).where(
                    PublishedSnapshot.source_name == nss.SNAPSHOT_SOURCE
                )
            )
        ).scalar_one()
        old = (
            await s.execute(
                select(PublishedSnapshot).where(PublishedSnapshot.source_name == "nasa_toi")
            )
        ).scalar_one()
        assert old.validation_metrics == {"note": "the snapshot the no-match answer was made from"}

    res = await mcp_module.check_novelty(**query)
    # Counter-evidence is listed; it is not a match and does not adjudicate
    assert res["status"] == "no_match_in_checked_sources"
    assert res["near_matches"] == [] and res["variable_matches"] == []
    (hit,) = res["counter_evidence"]  # the other SB1 in the fixture is 21' away
    assert hit["source_id"] == GAIA_ID and hit["name"] == f"Gaia DR3 {GAIA_ID}"
    assert hit["model_type"] == "SB1" and hit["vizier_table"] == "I/357/tbosb1"
    assert hit["match_reason"] == "nss_period_match"
    assert hit["catalog_period_d"] == pytest.approx(NSS_PERIOD, rel=1e-15)
    assert hit["catalog_period_err_d"] == NSS_PERIOD_ERR
    assert hit["period_ratio"] == pytest.approx(NSS_PERIOD / PERIOD_D, abs=1e-6)
    assert hit["period_difference_sigma"] == pytest.approx(0.29, abs=0.01)
    assert hit["separation_arcsec"] == pytest.approx(0.88, abs=0.01)
    assert hit["k1_km_s"] == pytest.approx(35.3806, abs=1e-4)
    assert hit["epoch_relation"] == "unknown" and hit["catalog_epoch_bjd_tdb"] is None
    assert hit["evidence_role"] == "counter_evidence"
    assert hit["snapshot_id"] == snap.id
    assert hit["retrieved_utc"][:19] == snap.snapshot_utc.isoformat()[:19]
    assert hit["retrieved_utc"].endswith("+00:00")
    assert "not a planet probability" in res["counter_evidence_note"]
    src = next(c for c in res["checked_sources"] if c["source_name"] == "gaia_dr3_nss")
    assert src["role"] == "counter_evidence" and src["affects_status"] is False
    assert src["nss_orbits"] == 2 and src["provenance"]["snapshot_id"] == snap.id
    assert src["provenance"]["catalogue_version"].startswith("Gaia DR3")

    compact = await mcp_module.check_novelty(**query, format="compact")
    assert compact["status"] == "no_match_in_checked_sources"
    row = dict(zip(compact["nss"]["cols"], compact["nss"]["rows"][0], strict=True))
    assert row["name"] == f"Gaia DR3 {GAIA_ID}" and row["model"] == "SB1"
    assert row["match"] == "nss_period_match" and row["P_err_d"] == 0.00292

    bulk = await mcp_module.check_novelty_bulk(
        [{"ra_deg": TIC_RA, "dec_deg": TIC_DEC, "period_d": PERIOD_D, "label": f"TIC{TIC}"}],
        cone_radius_arcsec=120,
    )
    summary = dict(zip(bulk["results"]["cols"], bulk["results"]["rows"][0], strict=True))
    assert summary["status"] == "no_match_in_checked_sources" and summary["nss"] == 1
    nss_row = dict(zip(bulk["nss"]["cols"], bulk["nss"]["rows"][0], strict=True))
    assert nss_row["label"] == f"TIC{TIC}" and nss_row["name"] == f"Gaia DR3 {GAIA_ID}"


async def test_unrelated_period_off_the_star_is_not_listed(factory, fixture_counts, monkeypatch):
    monkeypatch.setattr(mcp_module, "AsyncSessionLocal", factory)
    async with factory() as s:
        await _load(s)
    # 30" away from the SB1, at another period: nothing to list
    res = await mcp_module.check_novelty(
        ra_deg=TIC_RA + 30 / 3600, dec_deg=TIC_DEC, period_d=3.3, cone_radius_arcsec=120
    )
    assert res["counter_evidence"] == [] and res["nss_orbits_searched"] == 1
    # on the star itself it is listed whatever the period
    res = await mcp_module.check_novelty(ra_deg=TIC_RA, dec_deg=TIC_DEC, period_d=3.3)
    assert [m["match_reason"] for m in res["counter_evidence"]] == ["same_star_nss_orbit"]


async def test_candidate_detail_lists_it_and_the_score_ignores_it(factory, fixture_counts):
    async with factory() as s:
        await _seed_host(s)
        await score_signals(s)
        before = (await s.execute(select(Signal))).scalar_one()
        score, factors = before.planet_score, before.score_factors
        await _load(s)
        await score_signals(s)
        after = (await s.execute(select(Signal))).scalar_one()
        assert (after.planet_score, after.score_factors) == (score, factors)
        assert after.variable_matches in (None, [])

    async def override():
        async with factory() as session:
            yield session

    api_module.app.dependency_overrides[api_module.get_session] = override
    try:
        async with AsyncClient(
            transport=ASGITransport(app=api_module.app), base_url="http://test"
        ) as c:
            body = (await c.get("/v1/candidates/s-410395660")).json()
    finally:
        api_module.app.dependency_overrides.clear()
    ce = body["counter_evidence"]
    assert ce["epoch_relation"] == "unknown"
    (hit,) = ce["gaia_dr3_nss"]
    assert hit["source_id"] == GAIA_ID and hit["host_gaia_dr3_id_match"] is True
    assert hit["match_reason"] == "nss_period_match"
    assert body["planet_score"] == score
