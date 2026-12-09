"""Regressions from transit-search survey run 6 (2026-10-12, Nexus 04bcb40a).

Default cone: four run-6 passes have a same-period TOI/CTOI 36-102" away, which the old 30"
default missed. The default stays 120" (a TESS pixel is 21", apertures and blends reach about
2'); matches within a reason come back nearest first. Host positions and periods are as the
live DB holds them (v0.1.43); pass positions are the TIC's (MAST).

resolve: /v1/systems/resolve returned signal_ids [] for star-level matches; TIC 101277696 has
the eumemic signal at 3.266 d.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import exoplanet_db.api.app as api_module
import exoplanet_db.mcp.server as mcp_module
from exoplanet_db.models import Base
from exoplanet_db.models.entities import Report, Signal, Target
from exoplanet_db.services import novelty

# pass TIC: (ra, dec, run-6 period, neighbour signal, host TIC, host ra, host dec, host period,
# source, separation ")
RUN6_NEIGHBOURS = {
    "260776123": (
        189.17762829328,
        -52.0450579935612,
        10.6962843,
        "TOI-3234.01",
        "260776145",
        189.182345,
        -52.057029,
        10.7012764,
        "nasa_toi",
        44.34,
    ),
    "331297693": (
        212.586503811888,
        -60.1286544193238,
        4.9811116,
        "TOI-3196.01",
        "331297805",
        212.596515,
        -60.138326,
        4.9816829,
        "nasa_toi",
        39.17,
    ),
    "406861908": (
        226.797336836893,
        -79.3553994075182,
        4.0360143,
        "TOI-3473.01",
        "406861922",
        226.825037,
        -79.364112,
        4.0358074,
        "nasa_toi",
        36.37,
    ),
    "379289846": (
        283.380117863782,
        -57.6772436753907,
        2.4305207,
        "CTOI 379294386.01",
        "379294386",
        283.401444,
        -57.651298,
        2.43057,
        "exofop_ctoi",
        102.03,
    ),
}
EUMEMIC_SIGNAL = "267f83e2-6270-47af-80ee-d9536a4893bd"


def _add(session, tid, sid, *, name, tic, ra, dec, period, source, key, display):
    session.add(Target(id=tid, primary_name=name, tic_id=tic, ra_deg=ra, dec_deg=dec))
    session.add(
        Signal(
            id=sid,
            target_id=tid,
            display_name=display,
            primary_period_d=period,
            primary_epoch_bjd=2459000.5,
            current_disposition="planet_candidate",
            scientific_limits=[],
        )
    )
    session.add(
        Report(
            target_id=tid,
            signal_id=sid,
            source_name=source,
            source_key=key,
            retrieval_utc=datetime.now(UTC),
            author_or_team="x",
            reported_disposition="planet_candidate",
            raw_payload={},
        )
    )


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        for i, (_, _, _, key, tic, ra, dec, period, source, _) in enumerate(
            RUN6_NEIGHBOURS.values()
        ):
            _add(
                s,
                f"host{i}",
                f"00000000-0000-4000-8000-00000000000{i}",
                name=f"TIC {tic}",
                tic=tic,
                ra=ra,
                dec=dec,
                period=period,
                source=source,
                key=key,
                display=key,
            )
        _add(
            s,
            "e5e4e682-8b42-4ffc-b976-e687ec21ea8a",
            EUMEMIC_SIGNAL,
            name="TIC 101277696",
            tic="101277696",
            ra=299.85212939412,
            dec=-50.25568358362,
            period=3.266137,
            source="eumemic/exoplanets",
            key="TIC101277696_P3.266",
            display="TIC 101277696 (3.266 d)",
        )
        await s.commit()
    yield factory
    api_module.app.dependency_overrides.clear()
    await engine.dispose()


@pytest.fixture
async def api(factory):
    async def override():
        async with factory() as session:
            yield session

    api_module.app.dependency_overrides[api_module.get_session] = override
    async with AsyncClient(
        transport=ASGITransport(app=api_module.app), base_url="http://testserver"
    ) as client:
        yield client


def _query(tic: str) -> dict:
    ra, dec, period = RUN6_NEIGHBOURS[tic][:3]
    return {"ra_deg": ra, "dec_deg": dec, "period_d": period, "label": tic}


def test_one_default_everywhere():
    assert novelty.DEFAULT_CONE_ARCSEC == 120.0
    assert api_module.NoveltyBatchRequest.model_fields["cone_radius_arcsec"].default == 120.0
    for tool in (mcp_module.check_novelty, mcp_module.check_novelty_bulk):
        fn = getattr(tool, "fn", tool)
        assert fn.__defaults__[0] == novelty.DEFAULT_CONE_ARCSEC


async def test_rest_batch_default_cone_finds_the_four_neighbours(api):
    resp = await api.post(
        "/v1/novelty/batch", json={"signals": [_query(t) for t in RUN6_NEIGHBOURS]}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["query"]["cone_radius_arcsec"] == 120.0
    for r in body["results"]:
        _, _, _, key, tic, _, _, _, source, sep = RUN6_NEIGHBOURS[r["label"]]
        assert r["status"] == "near_matches_found", r["label"]
        (m,) = r["near_matches"]
        assert m["display_name"] == key and m["tic_id"] == tic and m["sources"] == [source]
        assert m["match_reason"] == "period_match"
        assert m["angular_separation_arcsec"] == pytest.approx(sep, abs=0.05)

    narrow = await api.post(
        "/v1/novelty/batch",
        json={"signals": [_query(t) for t in RUN6_NEIGHBOURS], "cone_radius_arcsec": 30},
    )
    assert {r["status"] for r in narrow.json()["results"]} == {"no_match_in_checked_sources"}


async def test_mcp_default_cone_and_ranking(factory, monkeypatch):
    monkeypatch.setattr(mcp_module, "AsyncSessionLocal", factory)
    res = await mcp_module.check_novelty_bulk([_query(t) for t in RUN6_NEIGHBOURS], format="full")
    assert [r["status"] for r in res["results"]] == ["near_matches_found"] * 4

    # A second same-period neighbour, nearer than the CTOI: listed first.
    ra, dec, period = RUN6_NEIGHBOURS["379289846"][:3]
    async with factory() as s:
        _add(
            s,
            "nearer",
            "11111111-0000-4000-8000-000000000000",
            name="TIC 1",
            tic="1",
            ra=ra,
            dec=dec + 60.0 / 3600.0,
            period=period,
            source="nasa_toi",
            key="TOI-9999.01",
            display="TOI-9999.01",
        )
        await s.commit()
    one = await mcp_module.check_novelty(ra_deg=ra, dec_deg=dec, period_d=period)
    assert one["query"]["cone_radius_arcsec"] == 120.0
    seps = [m["angular_separation_arcsec"] for m in one["near_matches"]]
    assert [m["display_name"] for m in one["near_matches"]] == [
        "TOI-9999.01",
        "CTOI 379294386.01",
    ]
    assert seps == sorted(seps) and seps[0] == pytest.approx(60.0, abs=0.05)


async def test_rest_cone_default(api):
    ra, dec = RUN6_NEIGHBOURS["379289846"][:2]
    body = (await api.get("/v1/cone", params={"ra_deg": ra, "dec_deg": dec})).json()
    assert body["radius_arcsec"] == 120.0
    assert [i["tic_id"] for i in body["items"]] == ["379294386"]


async def test_resolve_fills_signal_ids(api):
    resp = await api.post(
        "/v1/systems/resolve", json={"identifiers": ["TIC 101277696", "TIC101277696_P3.266"]}
    )
    assert resp.status_code == 200
    body = resp.json()
    by = {r["query"]: r for r in body["resolved"]}
    assert by["TIC 101277696"]["matched_by"] == "tic"
    assert by["TIC 101277696"]["signal_ids"] == [EUMEMIC_SIGNAL]
    assert by["TIC101277696_P3.266"]["matched_by"] == "source_key"
    assert by["TIC101277696_P3.266"]["signal_ids"] == [EUMEMIC_SIGNAL]
    (target,) = body["targets"]
    assert [s["id"] for s in target["signals"]] == [EUMEMIC_SIGNAL]
