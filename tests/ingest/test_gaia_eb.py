"""Gaia DR3 eclipsing binaries (I/358/veb): parsing, epochs, provenance, and the regression
that prompted Nexus 7eb6fac3: Gaia DR3 5706839117689149824, 23.8" from TIC 117942905 at
twice that signal's period, must come back from check_novelty at 60" with the 2P relation,
the original Gaia identifier and the load's provenance.

The fixture is a real vizier.cfa.harvard.edu ASU-TSV answer for I/358/veb with the columns
the loader asks for, trimmed (server-side) to a small box around the trigger.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from astropy.time import Time
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import exoplanet_db.ingest.variables as ingest
import exoplanet_db.mcp.server as mcp_module
from exoplanet_db.models import Base, PublishedSnapshot, VariableStar
from exoplanet_db.services import variables

FIXTURE = (Path(__file__).parents[1] / "fixtures" / "vizier_i358_veb_tic117942905.tsv").read_bytes()
EMPTY = (
    b"#Table\tI_358_veb:\n#Name: I/358/veb\n"
    b"#Title: Properties of the eclipsing binaries resulting from the variability analysis\n"
)
TRIGGER_BAND = ">=-20.0&<-15.0"
TIC_117942905 = (128.399721102, -19.5673403844)
TIC_PERIOD_D = 0.4267390299630928
GAIA_ID = "5706839117689149824"
# From the fixture row: TimeRef, Freq, PhaseE1
TIME_REF, FREQ, PHASE_E1 = 2302.2326151607163, 1.1716718218262192064, 0.3928170

ROW = {
    "Source": GAIA_ID,
    "RA_ICRS": "128.39606828508",
    "DE_ICRS": "-19.57298761248",
    "Freq": " 1.1716718218262192064",
    "magModRef": "17.0568770",
    "TimeRef": "2302.2326151607163",
    "PhaseE1": " 3.928170e-01",
}


def _parse(row):
    out = ingest._gaia_eb(row)
    return None if out is None else dict(zip(ingest.COLUMNS, out, strict=True))


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _vizier(request: httpx.Request) -> httpx.Response:
    q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
    assert q["-source"] == "I/358/veb"
    assert q["-out"] == "Source,RA_ICRS,DE_ICRS,Freq,magModRef,TimeRef,PhaseE1"
    if q.get("DE_ICRS") == TRIGGER_BAND:
        return httpx.Response(200, content=FIXTURE)
    return httpx.Response(200, content=EMPTY)


async def _load(session, handler=_vizier) -> int:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await ingest.load_catalogue(session, "gaia_dr3_eb", client)


def test_units_period_and_primary_eclipse_epoch():
    out = _parse(ROW)
    assert out["source_id"] == GAIA_ID and out["name"] == f"Gaia DR3 {GAIA_ID}"
    assert out["period_d"] == pytest.approx(1 / FREQ, rel=1e-15)
    assert out["period_d"] == pytest.approx(0.8534813088202088, rel=1e-12)
    assert out["mag"] == 17.056877 and out["mag_band"] == "G" and out["var_type"] == "EB"

    # Primary eclipse: reference_time + derived_primary_ecl_phase / frequency, on BJD_TCB
    jd_tcb = 2455197.5 + TIME_REF + PHASE_E1 / FREQ
    assert out["epoch_jd"] == pytest.approx(jd_tcb, abs=1e-9)
    assert out["epoch_scale"] == "BJD_TCB"
    # ...and converted to BJD_TDB, as astropy does it (TDB runs ~19.4 s behind TCB in 2016)
    tdb = Time(jd_tcb, format="jd", scale="tcb").tdb
    assert abs(out["epoch_bjd"] - tdb.jd1 - tdb.jd2) * 86400 < 1e-4  # one float64 JD: ~40 us
    assert (out["epoch_jd"] - out["epoch_bjd"]) * 86400 == pytest.approx(19.4, abs=0.2)


def test_tcb_to_tdb_matches_astropy_across_the_mission():
    for jd in (2443144.5003725, 2456000.0, 2457389.0, 2460000.5, 2470000.0):
        t = Time(jd, format="jd", scale="tcb").tdb
        assert abs(ingest.tcb_to_tdb(jd) - t.jd1 - t.jd2) * 86400 < 1e-4, jd  # float64 JD


def test_no_epoch_without_reference_time_or_eclipse_phase():
    # Models without a Gaussian (e.g. a cosine only) publish no PhaseE1; nothing is guessed
    for missing in ("TimeRef", "PhaseE1"):
        for bad in ("", "abc", "nan", "1e400"):
            out = _parse({**ROW, missing: bad})
            assert out["period_d"] is not None, (missing, bad)
            assert out["epoch_jd"] is None and out["epoch_bjd"] is None, (missing, bad)
            assert out["epoch_scale"] is None, (missing, bad)


def test_null_junk_overflow_and_non_positive_frequencies_are_dropped():
    for bad in ("", " ", "abc", "nan", "inf", "-inf", "1e400", "0", "-1.2", "1e-320"):
        assert _parse({**ROW, "Freq": bad}) is None, bad  # 1e-320: 1/Freq overflows
    assert _parse({**ROW, "Freq": None}) is None


def test_source_ids_are_exact_int64_strings():
    # never through a float: 2^53 is far below Gaia's ~6.9e18 ids
    big = "6917528443525529728"
    assert _parse({**ROW, "Source": big})["source_id"] == big
    assert float(big) != int(big)
    assert _parse({**ROW, "Source": str(ingest.INT64_MAX)})["source_id"] == str(ingest.INT64_MAX)
    # ASU right-aligns short ids with spaces (I19); they are kept as published
    assert _parse({**ROW, "Source": "  21912888784903552"})["source_id"] == "21912888784903552"
    for bad in (str(ingest.INT64_MAX + 1), "-5", "12a", "1.5e18", "", "0", "٣٤٥"):
        assert _parse({**ROW, "Source": bad}) is None, bad


async def test_trigger_regression_epoch_terms_and_provenance(factory, monkeypatch):
    async with factory() as s:
        assert await _load(s) == 1
        snap = (await s.execute(select(PublishedSnapshot))).scalar_one()
        m = snap.validation_metrics
        assert m["loader_version"] == ingest.loader_version("gaia_dr3_eb")
        assert m["vizier_table"] == "I/358/veb" and "TimeRef" in m["columns"]
        assert m["cites"] == "bibcode:2022yCat.1358....0G" and "Mowlavi" in m["citation"]
        assert m["licence"] == "CC BY-NC 3.0 IGO" and m["credit"] == "ESA/Gaia/DPAC"
        assert len(m["requests"]) == 36  # 5-degree declination bands
        (hit,) = [r for r in m["requests"] if r["rows"]]
        assert hit["response_sha256"] == hashlib.sha256(FIXTURE).hexdigest()
        assert hit["response_bytes"] == len(FIXTURE) and hit["rows_loaded"] == 1

    monkeypatch.setattr(mcp_module, "AsyncSessionLocal", factory)
    res = await mcp_module.check_novelty(
        ra_deg=TIC_117942905[0],
        dec_deg=TIC_117942905[1],
        period_d=TIC_PERIOD_D,
        cone_radius_arcsec=60,
    )
    assert res["status"] == "variable_star_match"
    (gaia,) = res["variable_matches"]
    assert gaia["catalogue"] == "gaia_dr3_eb" and gaia["source_id"] == GAIA_ID
    assert gaia["match_reason"] == "variable_harmonic" and gaia["period_ratio"] == 2.0
    assert gaia["catalog_period_d"] == pytest.approx(0.8534813088202088, rel=1e-12)
    assert gaia["separation_arcsec"] == 23.81
    assert gaia["binary_class"] == "eclipsing" and gaia["eclipsing"] is True
    assert gaia["epoch_time_scale"] == "BJD_TCB"
    assert gaia["catalog_epoch_jd"] == pytest.approx(2455197.5 + TIME_REF + PHASE_E1 / FREQ)
    assert gaia["catalog_epoch_bjd_tdb"] < gaia["catalog_epoch_jd"]
    src = next(c for c in res["checked_sources"] if c["source_name"] == "variables:gaia_dr3_eb")
    assert src["variable_stars"] == 1
    prov = src["provenance"]
    assert prov["snapshot_id"] == snap.id and prov["vizier_table"] == "I/358/veb"
    assert prov["rights_uri"] == "https://cds.unistra.fr/vizier-org/licences_vizier.html"
    assert prov["licence"] == "CC BY-NC 3.0 IGO" and prov["credit"] == "ESA/Gaia/DPAC"
    assert prov["acknowledgement"].startswith("This work has made use of data from the European")


async def test_terms_are_served_for_a_load_made_before_they_were_recorded(factory, monkeypatch):
    async with factory() as s:
        s.add(
            VariableStar(
                catalogue="gaia_dr3_eb",
                source_id=GAIA_ID,
                name=f"Gaia DR3 {GAIA_ID}",
                ra_deg=128.39606828508,
                dec_deg=-19.57298761248,
                period_d=0.8534813088202088,
                var_type="EB",
            )
        )
        s.add(
            PublishedSnapshot(
                source_name="variables:gaia_dr3_eb",
                snapshot_utc=datetime(2026, 12, 6, 3, 40),
                record_count=1,
                status="validated",
                validation_metrics={"loader_version": 2, "requests": [{"rows": 1}]},
                published_at=datetime(2026, 12, 6, 3, 40),
            )
        )
        await s.commit()
        (entry,) = await variables.catalogue_status(s)
    assert entry["provenance"]["licence"] == "CC BY-NC 3.0 IGO"
    assert entry["provenance"]["credit"] == "ESA/Gaia/DPAC"


async def test_duplicate_load_is_idempotent(factory):
    async with factory() as s:
        assert await _load(s) == 1
        assert await _load(s) == 1
        rows = (await s.execute(select(VariableStar))).scalars().all()
        assert [r.source_id for r in rows] == [GAIA_ID]
        snaps = (await s.execute(select(PublishedSnapshot))).scalars().all()
        assert len(snaps) == 2
        hashes = {
            r["response_sha256"]
            for x in snaps
            for r in x.validation_metrics["requests"]
            if r["rows"]
        }
        assert hashes == {hashlib.sha256(FIXTURE).hexdigest()}


async def test_lost_response_mid_stream_is_retried_without_partial_rows(factory, monkeypatch):
    """The trigger band breaks off after its header and first row on the first attempt; the
    band is read again, and only the complete second answer's row and receipt remain."""
    monkeypatch.setattr(ingest, "RETRY_PAUSE_S", 0.0)
    calls = {"n": 0}
    head, row = FIXTURE.rsplit(GAIA_ID.encode(), 1)

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield head + GAIA_ID.encode() + row  # the whole row, then the connection drops
            raise httpx.ReadError("connection reset")

    def handler(request: httpx.Request) -> httpx.Response:
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        if q.get("DE_ICRS") == TRIGGER_BAND:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(200, stream=Broken())
        return _vizier(request)

    async with factory() as s:
        assert await _load(s, handler) == 1
        assert (await s.execute(select(func.count(VariableStar.id)))).scalar() == 1
        m = (await s.execute(select(PublishedSnapshot))).scalar_one().validation_metrics
    (hit,) = [r for r in m["requests"] if r["rows"]]
    assert hit["attempt"] == 2 and hit["response_sha256"] == hashlib.sha256(FIXTURE).hexdigest()


async def test_failed_reload_keeps_previous_rows_and_snapshot(factory, monkeypatch):
    """Every mirror down on every attempt: the load fails loudly (the ingest job alerts) and
    novelty keeps answering from the previous load, whose date shows its age."""
    monkeypatch.setattr(ingest, "RETRY_PAUSE_S", 0.0)
    async with factory() as s:
        assert await _load(s) == 1
        first = (await s.execute(select(PublishedSnapshot))).scalar_one()

        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("unreachable")

        with pytest.raises(httpx.TransportError):
            await _load(s, down)
        assert (await s.execute(select(func.count(VariableStar.id)))).scalar() == 1
        snaps = (await s.execute(select(PublishedSnapshot))).scalars().all()
        assert [x.id for x in snaps] == [first.id]
        (entry,) = await variables.catalogue_status(s)
    assert entry["provenance"]["snapshot_id"] == first.id


async def test_one_catalogue_can_be_reloaded_alone(factory, monkeypatch):
    """A per-catalogue loader version reloads that catalogue only; the rest stay fresh."""
    loads = []

    async def fake_load(session, catalogue, client=None):
        loads.append(catalogue)
        return 1

    async with factory() as s:
        for cat in ingest.SPECS:
            s.add(VariableStar(catalogue=cat, source_id="x", ra_deg=1, dec_deg=1, period_d=1.0))
            s.add(
                PublishedSnapshot(
                    source_name=f"variables:{cat}",
                    snapshot_utc=datetime.now(UTC),
                    record_count=1,
                    status="validated",
                    validation_metrics={"loader_version": ingest.LOADER_VERSION},
                    published_at=datetime.now(UTC),
                )
            )
        await s.commit()
        monkeypatch.setattr(ingest, "load_catalogue", fake_load)
        await ingest.refresh_catalogues(s)
        # as shipped: only tess_eb (v0.1.44 keeps its two period-less entries) reloads early
        assert loads == ["tess_eb"]
        loads.clear()
        monkeypatch.setattr(ingest, "LOADER_VERSIONS", {"gaia_dr3_eb": ingest.LOADER_VERSION + 1})
        await ingest.refresh_catalogues(s)
    assert loads == ["gaia_dr3_eb"]
