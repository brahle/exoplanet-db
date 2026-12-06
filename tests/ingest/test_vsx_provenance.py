"""VSX eclipsing / ellipsoidal reports: parsing, provenance receipts, and the regression that
prompted the work (Nexus f21afcc7): VSX OID 3835360, a type-E binary 23.8" from
TIC 117942905 at twice that signal's period, must come back from check_novelty with the
2P relation and the original VSX entry.

The fixture is a real vizier.cfa.harvard.edu ASU-TSV answer for B/vsx/vsx (version
2026-10-18), trimmed to a small box around the trigger.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import exoplanet_db.api.app as api_module
import exoplanet_db.ingest.variables as ingest
import exoplanet_db.mcp.server as mcp_module
from exoplanet_db.ingest import vizier
from exoplanet_db.models import Base, PublishedSnapshot, VariableStar
from exoplanet_db.services import novelty, variables

FIXTURE = (Path(__file__).parents[1] / "fixtures" / "vizier_b_vsx_tic117942905.tsv").read_bytes()
EMPTY = b"#Table\tB_vsx_vsx:\n#Name: B/vsx/vsx\n#Title: Variable Star indeX, Version 2026-10-18\n"
TIC_117942905 = (128.399721102, -19.5673403844)  # TIC 8.2 position, as served live
TIC_PERIOD_D = 0.4267390299630928


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _vizier(request: httpx.Request) -> httpx.Response:
    """The trigger's band of the periodic pass holds the fixture; every other read is empty."""
    q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
    assert q["-source"] == "B/vsx/vsx"
    if q.get("Period") == ">0" and q.get("DEJ2000") == ">=-20.0&<-15.0":
        return httpx.Response(200, content=FIXTURE)
    return httpx.Response(200, content=EMPTY)


async def _load_vsx(session) -> int:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_vizier)) as client:
        return await ingest.load_catalogue(session, "vsx", client)


def test_type_classes_are_whole_tokens():
    cases = {
        "E": ("eclipsing", False),
        "EA": ("eclipsing", False),
        "EB/KE:": ("eclipsing", True),
        "EW|ROT": ("eclipsing", True),
        "EA+DSCT": ("eclipsing", False),
        "ELL": ("ellipsoidal", False),
        "ROT|ELL": ("ellipsoidal", True),
        "EP": ("transit", False),
        "EXOR": ("other", False),  # eruptive, not "E"
        "DSCT|GDOR|SXPHE": ("other", True),
        None: ("other", False),
    }
    for var_type, (cls, uncertain) in cases.items():
        assert variables.binary_class("vsx", var_type) == cls, var_type
        assert variables.type_uncertain(var_type) is uncertain, var_type
    assert not variables.is_eclipsing("vsx", "EXOR")
    assert variables.is_known_transit("EP:") and not variables.is_known_transit("EA")
    assert variables.binary_class("gaia_dr3_eb", None) == "eclipsing"


def test_vsx_parsers_keep_flags_and_time_scale_verbatim():
    row = {
        "OID": " 42",
        "Name": "V0001 Foo ",
        "V": "3",
        "RAJ2000": "1.5",
        "DEJ2000": "-2.5",
        "Type": "EA:",
        "l_Period": "<",
        "Period": "  1.25",
        "u_Period": ":",
        "max": "12.1",
        "n_max": "V",
        "Epoch": "2455000.12345",
    }
    out = dict(zip(ingest.COLUMNS, ingest._vsx(row), strict=True))
    assert out["source_id"] == "42" and out["name"] == "V0001 Foo"
    assert out["var_type"] == "EA:" and out["var_flag"] == 3  # possible duplicate, kept
    assert out["period_limit_flag"] == "<" and out["period_uncertainty_flag"] == ":"
    assert out["epoch_jd"] == 2455000.12345 and out["epoch_scale"] == "HJD"
    assert out["epoch_bjd"] is None  # HJD is never relabelled as BJD
    assert ingest._vsx_no_period(row) is None  # the periodic pass owns it

    for bad in ("", "abc", "nan", "1e400", "0", "-1"):  # null, junk, overflow, non-positive
        assert ingest._vsx({**row, "Period": bad}) is None, bad

    no_period = {**row, "Period": "", "l_Period": "", "u_Period": ""}
    kept = dict(zip(ingest.COLUMNS, ingest._vsx_no_period(no_period), strict=True))
    assert kept["period_d"] is None and kept["var_type"] == "EA:"
    assert ingest._vsx_no_period({**no_period, "Type": "ELL"}) is not None
    assert ingest._vsx_no_period({**no_period, "Type": "EXOR"}) is None


async def test_receipt_hashes_the_exact_response_bytes():
    receipt: dict = {}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=FIXTURE))
    ) as client:
        rows = [
            r
            async for r in vizier.stream_rows(
                client,
                "B/vsx/vsx",
                ingest.SPECS["vsx"][1],
                {"Period": ">0"},
                mirrors=("https://m.example",),
                receipt=receipt,
            )
        ]
    assert [r["OID"] for r in rows] == ["3835360"]
    assert receipt["response_sha256"] == hashlib.sha256(FIXTURE).hexdigest()
    assert receipt["response_bytes"] == len(FIXTURE) and receipt["rows"] == 1
    assert receipt["mirror"] == "m.example" and "Period=%3E0" in receipt["url"]
    assert receipt["table_title"].startswith("Variable Star indeX, Version 2026-10-18")
    assert receipt["cites"] == "bibcode:2006SASS...25...47W"
    assert receipt["rights_uri"] == "https://cds.unistra.fr/vizier-org/licences_vizier.html"
    assert receipt["publication_date"] == "2026-10-19"


async def test_trigger_regression_with_provenance_and_idempotent_reload(factory, monkeypatch):
    async with factory() as s:
        assert await _load_vsx(s) == 1
        first = (await s.execute(select(PublishedSnapshot))).scalar_one()
        m = first.validation_metrics
        assert m["loader_version"] == ingest.LOADER_VERSION and m["vizier_table"] == "B/vsx/vsx"
        assert m["catalogue_version"] == "2026-10-18"
        assert m["cites"] == "bibcode:2006SASS...25...47W" and "Watson" in m["citation"]
        assert len(m["requests"]) == 72  # 36 declination bands x (periodic, period-less E*)
        hit = [r for r in m["requests"] if r["rows"]]
        assert len(hit) == 1 and hit[0]["response_sha256"] == hashlib.sha256(FIXTURE).hexdigest()
        assert [p["rows"] for p in m["passes"]] == [1, 0]

        # Same answer again: same rows (replaced, not added) and the same receipt hash
        assert await _load_vsx(s) == 1
        assert (await s.execute(select(func.count(VariableStar.id)))).scalar() == 1
        snaps = (await s.execute(select(PublishedSnapshot))).scalars().all()
        assert len(snaps) == 2
        assert {
            r["response_sha256"]
            for snap in snaps
            for r in snap.validation_metrics["requests"]
            if r["rows"]
        } == {hashlib.sha256(FIXTURE).hexdigest()}

    monkeypatch.setattr(mcp_module, "AsyncSessionLocal", factory)
    res = await mcp_module.check_novelty(
        ra_deg=TIC_117942905[0],
        dec_deg=TIC_117942905[1],
        period_d=TIC_PERIOD_D,
        cone_radius_arcsec=60,
    )
    assert res["status"] == "variable_star_match"
    (vsx,) = res["variable_matches"]
    assert vsx["catalogue"] == "vsx" and vsx["source_id"] == "3835360"
    assert vsx["name"] == "Gaia DR3 5706839117689149824" and vsx["var_type"] == "E"
    assert vsx["match_reason"] == "variable_harmonic" and vsx["period_ratio"] == 2.0
    assert vsx["catalog_period_d"] == 0.85348 and 23.0 < vsx["separation_arcsec"] < 24.5
    assert vsx["binary_class"] == "eclipsing" and vsx["eclipsing"] is True
    assert vsx["vsx_var_flag"] == "variable" and not vsx["type_uncertain"]
    assert vsx["report_url"] == "https://vsx.aavso.org/index.php?view=detail.top&oid=3835360"
    src = next(c for c in res["checked_sources"] if c["source_name"] == "variables:vsx")
    assert src["provenance"]["catalogue_version"] == "2026-10-18"
    assert src["provenance"]["rights_uri"].startswith("https://cds.unistra.fr/")
    assert src["provenance"]["snapshot_id"] in {s.id for s in snaps}

    compact = await mcp_module.check_novelty(
        ra_deg=TIC_117942905[0],
        dec_deg=TIC_117942905[1],
        period_d=TIC_PERIOD_D,
        cone_radius_arcsec=60,
        format="compact",
    )
    assert compact["var"]["rows"][0][1] == "Gaia DR3 5706839117689149824"

    # The receipts behind snapshot_id are served whole
    async def override():
        async with factory() as session:
            yield session

    api_module.app.dependency_overrides[api_module.get_session] = override
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_module.app), base_url="http://t"
        ) as http:
            got = (await http.get(f"/v1/snapshots/{src['provenance']['snapshot_id']}")).json()
            missing = await http.get("/v1/snapshots/nope")
    finally:
        api_module.app.dependency_overrides.clear()
    assert got["source_name"] == "variables:vsx"
    assert len(got["validation_metrics"]["requests"]) == 72
    assert missing.status_code == 404


async def test_period_less_binary_is_listed_but_sets_no_status(factory):
    async with factory() as s:
        s.add_all(
            [
                VariableStar(
                    catalogue="vsx",
                    source_id="1",
                    name="EA no period",
                    ra_deg=10.0,
                    dec_deg=20.0 + 30 / 3600,
                    period_d=None,
                    var_type="EA",
                ),
                VariableStar(
                    catalogue="vsx",
                    source_id="2",
                    name="pulsator no period",
                    ra_deg=10.0,
                    dec_deg=20.0 + 20 / 3600,
                    period_d=None,
                    var_type="DSCT",
                ),
            ]
        )
        await s.commit()
        hits = await variables.cone(s, 10.0, 20.0, 60.0)
    out = variables.match(hits, 2.0, 1.0, 1.0)
    assert [(m["name"], m["match_reason"]) for m in out] == [
        ("EA no period", "eclipsing_period_unknown")
    ]
    assert out[0]["period_ratio"] is None and out[0]["catalog_period_d"] is None
    ev = novelty.evidence([], 2.0, 1.0, 1.0, out, len(hits))
    assert ev["status"] == "no_match_in_checked_sources" and ev["variable_matches"] == out


async def test_old_loader_version_is_reloaded(factory, monkeypatch):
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
                    validation_metrics={"vizier_table": "t"},  # loader 1 kept no version
                    published_at=datetime.now(UTC),
                )
            )
        await s.commit()
        monkeypatch.setattr(ingest, "load_catalogue", fake_load)
        await ingest.refresh_catalogues(s)
    assert loads == list(ingest.SPECS)
