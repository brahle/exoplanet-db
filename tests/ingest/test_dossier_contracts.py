"""Dossier contracts 1.0-1.4 end to end: validation, storage, REST and MCP.

Fixtures are real exoplanet-candidates records, unchanged, from the commits in their names:
TIC 101909456 s01 as schema 1.1 (4360ff9f), 1.2 (53b1c3eb), 1.3 at release run5-v0.3.0
(96f9b8d7) and 1.3 current (d9778f1c); TIC 407263232 s01 as 1.4 (d9778f1c, fixed hypothesis
with unavailable ephemeris errors); and the legacy TIC 464547401 s01 as strict 1.0. Variants
for cases the live repository has no record of (ambiguous Gaia association, a second signal on
one star) are derived from them and must still satisfy the upstream schema.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import exoplanet_db.api.app as api_module
import exoplanet_db.mcp.server as mcp_module
from exoplanet_db.api.app import app, get_session
from exoplanet_db.ingest.git_dossier import DossierValidationError, GitDossierIngest
from exoplanet_db.models import Base, EphemerisFit, PublishedSnapshot, Report, Signal, Target
from exoplanet_db.schemas.contracts import (
    KNOWN_CANDIDATE_SCHEMAS,
    ContractError,
    contract_source,
    validate_candidate,
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "dossiers"
SHA = "d9778f1c665417c906f01001628ef23202aca3d1"
GAIA_101909456 = "5415211319331147904"  # > 2**53: must stay a decimal string


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def all_fixtures() -> list[str]:
    return sorted(p.name for p in FIXTURES.glob("*.json"))


def ambiguous_association() -> dict:
    """The 1.2 record re-pointed at a star whose Gaia DR3 association is ambiguous."""
    d = load("tic-101909456-s01.1.2.json")
    d["target"]["gaia_dr3"] = None
    d["target"]["catalogue_association"].update(status="ambiguous_dr3", gaia_dr2=None)
    d["host"]["catalogue_target"]["gaia_dr3"] = None
    return d


def second_signal() -> dict:
    """A second, independent signal on TIC 101909456 (schema 1.3)."""
    d = load("tic-101909456-s01.1.3-current.json")
    d["id"] = "tic-101909456-s02"
    d["signal"]["period_d"]["value"] = 4.4321
    d["signal"]["epoch_btjd"]["value"] = 1546.2
    d["signal"]["epoch_bjd_tdb"] = 2458546.2
    return d


def write_dossier(root: Path, record: dict) -> Path:
    d = root / record["id"]
    d.mkdir(parents=True, exist_ok=True)
    (d / "candidate.json").write_text(json.dumps(record))
    (d / "evidence-manifest.json").write_text(json.dumps({"files": []}))
    return d


# --- contracts --------------------------------------------------------------------------------


def test_pinned_schema_files_match_their_recorded_hashes():
    lock = contract_source()
    assert lock["commit"] == SHA
    assert {f"candidate-{v}.schema.json" for v in KNOWN_CANDIDATE_SCHEMAS} <= set(lock["files"])


@pytest.mark.parametrize("name", all_fixtures())
def test_every_fixture_satisfies_the_contract_it_declares(name):
    record = load(name)
    assert validate_candidate(record) == record["schema_version"]


def test_derived_variants_still_satisfy_the_upstream_schema():
    assert validate_candidate(ambiguous_association()) == "1.2"
    assert validate_candidate(second_signal()) == "1.3"


@pytest.mark.parametrize("version", ["1.5", "2.0", "1", None])
def test_unknown_or_missing_versions_are_rejected(version):
    record = load("tic-101909456-s01.1.3-current.json")
    if version is None:
        del record["schema_version"]
    else:
        record["schema_version"] = version
    with pytest.raises(ContractError, match="unknown candidate schema_version"):
        validate_candidate(record)


def test_dispatch_is_by_declared_version_not_best_fit():
    # The legacy record relabelled 1.3 lacks host and fit, which 1.3 requires
    legacy = load("tic-464547401-s01.1.0.json")
    legacy["schema_version"] = "1.3"
    with pytest.raises(ContractError, match="schema 1.3"):
        validate_candidate(legacy)
    # A 1.1 record's null duration error is illegal under strict 1.0
    provisional = load("tic-101909456-s01.1.1.json")
    provisional["schema_version"] = "1.0"
    with pytest.raises(ContractError, match="schema 1.0"):
        validate_candidate(provisional)
    # 1.4's unavailable period/epoch errors are illegal under 1.3
    fixed = load("tic-407263232-s01.1.4.json")
    fixed["schema_version"] = "1.3"
    with pytest.raises(ContractError):
        validate_candidate(fixed)


# --- storage, REST, MCP --------------------------------------------------------------------


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    f = async_sessionmaker(engine, expire_on_commit=False)
    previous = mcp_module.AsyncSessionLocal
    mcp_module.AsyncSessionLocal = f
    yield f
    mcp_module.AsyncSessionLocal = previous
    await engine.dispose()


async def ingest(factory, root: Path, *records: dict) -> None:
    for record in records:
        async with factory() as session:
            await GitDossierIngest(session).ingest_dossier_directory(
                write_dossier(root, record), commit_sha=SHA
            )


async def signal_id(factory, dossier_id: str) -> str:
    async with factory() as session:
        return (
            await session.execute(select(Report.signal_id).where(Report.source_key == dossier_id))
        ).scalar_one()


async def rest_detail(factory, sid: str) -> dict:
    async def override():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_session] = override
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            resp = await c.get(f"/v1/candidates/{sid}")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_schema_1_3_context_survives_db_rest_and_mcp(factory, tmp_path):
    src = load("tic-101909456-s01.1.3-current.json")
    await ingest(factory, tmp_path, src)
    sid = await signal_id(factory, src["id"])

    mcp = await mcp_module.get_candidate_dossier(sid)
    rest = await rest_detail(factory, sid)

    # The original observation: Gaia id and epoch error were null through MCP
    assert mcp["host_star"]["gaia_dr3"] == GAIA_101909456
    assert rest["host_star"]["gaia_dr3_id"] == GAIA_101909456
    sig = mcp["signal"]
    assert sig["epoch_err_d"] == src["signal"]["epoch_btjd"]["error"] == 0.0044502843894514785
    assert sig["period_err_d"] == src["signal"]["period_d"]["error"]
    assert sig["duration_h"] == 2.0584873418511123
    assert sig["duration_err_h"] == 0.1510720674952965
    assert sig["depth_err_ppm"] == src["signal"]["depth_ppm"]["error"]
    assert rest["planet"]["duration_err_h"] == 0.1510720674952965

    for view in (mcp["dossiers"], rest["dossiers"]):
        assert len(view) == 1
        ctx = view[0]
        assert ctx["schema_version"] == "1.3" and ctx["dossier_version"] == src["version"]
        assert ctx["commit_sha"] == SHA
        assert ctx["target"]["gaia_dr3"] == GAIA_101909456
        assert ctx["target"]["catalogue_association"] == src["target"]["catalogue_association"]
        assert (
            ctx["signal"]["covariance_epoch_period_d2"]
            == src["signal"]["covariance_epoch_period_d2"]
        )
        assert ctx["signal"]["covariance_method"] == src["signal"]["covariance_method"]
        # Full 4x4 shape covariance, order, units, method, rank, bound, scaling, limits
        assert ctx["fit"] == src["fit"]
        assert ctx["physical_parameters_status"] == "not_fitted"
        assert ctx["fit"]["shape_uncertainty"]["errors_calibrated"] is False
        # Host context stays aperture-target scoped, dilution unresolved
        assert ctx["host"] == src["host"]
        assert ctx["host"]["parameter_scope"] == "catalogue_aperture_target"
        assert ctx["host"]["dilution"]["target_flux_fraction"] is None
        assert ctx["uncertainty"] == {
            "period_d": "reported",
            "epoch_btjd": "reported",
            "duration_h": "reported",
            "depth_ppm": "reported",
            "covariance_epoch_period_d2": "reported",
        }
    # A depth-derived radius is labelled as resting on aperture-target values
    assert mcp["signal"]["radius_basis"] == "transit_depth"
    assert mcp["signal"]["stellar_parameter_scope"] == "catalogue_aperture_target"

    async with factory() as session:
        fit = (await session.execute(select(EphemerisFit))).scalar_one()
        assert fit.covariance_matrix == src["signal"]["covariance_epoch_period_d2"]
        assert fit.epoch_err_d == 0.0044502843894514785
        target = (await session.execute(select(Target))).scalar_one()
        assert target.gaia_dr3_id == GAIA_101909456


@pytest.mark.asyncio
async def test_schema_1_4_unavailable_errors_stay_null_not_zero(factory, tmp_path):
    src = load("tic-407263232-s01.1.4.json")
    await ingest(factory, tmp_path, src)
    sid = await signal_id(factory, src["id"])
    mcp = await mcp_module.get_candidate_dossier(sid)
    sig = mcp["signal"]
    assert sig["period_err_d"] is None and sig["epoch_err_d"] is None
    assert sig["duration_err_h"] is None
    assert mcp["host_star"]["gaia_dr3"] is None
    ctx = mcp["dossiers"][0]
    assert ctx["schema_version"] == "1.4"
    assert ctx["signal"]["covariance_epoch_period_d2"] is None
    assert ctx["uncertainty"]["period_d"] == "unavailable"
    assert ctx["uncertainty"]["epoch_btjd"] == "unavailable"
    assert ctx["uncertainty"]["covariance_epoch_period_d2"] == "unavailable"
    assert ctx["fit"] is None and ctx["host"] is None
    async with factory() as session:
        s = (await session.execute(select(Signal))).scalar_one()
        assert s.primary_period_err_d is None and s.primary_epoch_err_d is None
        fit = (await session.execute(select(EphemerisFit))).scalar_one()
        assert fit.period_err_d is None and fit.epoch_err_d is None
        assert fit.covariance_matrix is None


@pytest.mark.asyncio
async def test_ambiguous_association_and_second_signal_on_one_star(factory, tmp_path):
    await ingest(
        factory,
        tmp_path,
        load("tic-101909456-s01.1.3-current.json"),
        second_signal(),
        load("tic-464547401-s01.1.0.json"),
    )
    s1 = await signal_id(factory, "tic-101909456-s01")
    s2 = await signal_id(factory, "tic-101909456-s02")
    assert s1 != s2
    d2 = await mcp_module.get_candidate_dossier(s2)
    assert d2["display_name"] == "TIC 101909456.02"
    assert [c["dossier_id"] for c in d2["dossiers"]] == ["tic-101909456-s02"]
    assert d2["signal"]["period_d"] == 4.4321
    legacy = await mcp_module.get_candidate_dossier(await signal_id(factory, "tic-464547401-s01"))
    assert legacy["dossiers"][0]["schema_version"] == "1.0"
    assert legacy["dossiers"][0]["fit"] is None

    # A different star with an ambiguous Gaia association keeps it null and says why
    amb = ambiguous_association()
    for key in ("id", "title"):
        amb[key] = amb[key].replace("101909456", "900000001")
    amb["target"]["tic"] = amb["host"]["catalogue_target"]["tic"] = "900000001"
    amb["target"]["aliases"] = ["TIC 900000001"]
    assert validate_candidate(amb) == "1.2"
    await ingest(factory, tmp_path, amb)
    d = await mcp_module.get_candidate_dossier(await signal_id(factory, "tic-900000001-s01"))
    assert d["host_star"]["gaia_dr3"] is None
    assert d["dossiers"][0]["target"]["catalogue_association"]["status"] == "ambiguous_dr3"


@pytest.mark.asyncio
async def test_superseded_dossier_limits_do_not_linger(factory, tmp_path):
    old = load("tic-101909456-s01.1.1.json")
    stale = "Duration uncertainty unavailable; null is intentional."
    assert stale in old["signal"]["limits"]
    await ingest(factory, tmp_path, old)
    async with factory() as session:
        s = (await session.execute(select(Signal))).scalar_one()
        assert stale in s.scientific_limits and s.primary_epoch_err_d is not None
    await ingest(factory, tmp_path, load("tic-101909456-s01.1.2.json"))
    # Live state: ingests before v0.1.28 accumulated lines instead of replacing them, so the
    # 1.1 line survived next to a stored 1.2 payload that no longer has it
    async with factory() as session:
        s = (await session.execute(select(Signal))).scalar_one()
        s.scientific_limits = [*s.scientific_limits, stale]
        await session.commit()
    await ingest(factory, tmp_path, load("tic-101909456-s01.1.3-current.json"))
    new = load("tic-101909456-s01.1.3-current.json")
    async with factory() as session:
        s = (await session.execute(select(Signal))).scalar_one()
        assert stale not in s.scientific_limits
        assert set(new["signal"]["limits"]) <= set(s.scientific_limits)
        assert s.primary_epoch_err_d == new["signal"]["epoch_btjd"]["error"]
        assert (await session.execute(select(Report))).scalars().all()[0].raw_payload[
            "version"
        ] == new["version"]


def on_star(record: dict, tic: str, period: float, t0_bjd: float) -> dict:
    """A TIC 101909456 record moved to another star and ephemeris, still schema-valid."""
    d = copy.deepcopy(record)
    for key in ("id", "title"):
        d[key] = d[key].replace("101909456", tic)
    d["target"]["tic"] = tic
    d["target"]["aliases"] = [f"TIC {tic}"]
    if d.get("host"):
        d["host"]["catalogue_target"]["tic"] = tic
    d["signal"]["period_d"]["value"] = period
    d["signal"]["epoch_bjd_tdb"] = t0_bjd
    d["signal"]["epoch_btjd"]["value"] = t0_bjd - d["signal"]["bjd_offset"]
    return d


def dossier_lines(record: dict) -> set[str]:
    return {
        line
        for section in ("signal", "novelty", "reproducibility")
        for line in (record.get(section) or {}).get("limits") or []
    }


@pytest.mark.asyncio
async def test_superseded_dossier_limits_do_not_linger_on_a_shared_signal(factory, tmp_path):
    """7c1a688e: a signal eumemic, ExoFOP and the TOI table also report keeps their lines,
    while every line a superseded dossier version left behind goes."""
    from exoplanet_db.ingest.common import is_catalogue_limit
    from exoplanet_db.ingest.eumemic import ALLSKY_FILE, EumemicIngest, parse_table
    from exoplanet_db.ingest.exofop import ExoFOPIngest
    from exoplanet_db.ingest.runner import IngestionRunner

    excerpt = (FIXTURES.parent / "eumemic_allsky_e2eee928_excerpt.csv").read_bytes()
    rows, _ = parse_table(excerpt.decode(), ALLSKY_FILE, hashlib.sha256(excerpt).hexdigest())
    eb = next(r for r in rows if r["tic"] == "61754177")  # real eumemic row: likely EB
    tic, period, t0 = eb["tic"], eb["period_d"], eb["t0_bjd_tdb"]
    old, new = (
        on_star(load(f"tic-101909456-s01.{v}.json"), tic, period, t0)
        for v in ("1.1", "1.3-current")
    )
    assert validate_candidate(old) == "1.1" and validate_candidate(new) == "1.3"
    stale = "Duration uncertainty unavailable; null is intentional."
    assert stale in dossier_lines(old) and stale not in dossier_lines(new)
    assert new["signal"]["duration_h"]["error"] is not None

    await ingest(factory, tmp_path, old)
    async with factory() as session:
        await EumemicIngest(session).ingest_candidates([eb], commit_sha=SHA)
    async with factory() as session:
        await ExoFOPIngest(session).ingest_ctois(
            [
                {
                    "ctoi_id": f"CTOI {tic}.01",
                    "tic": tic,
                    "period_d": period,
                    "period_err_d": None,
                    "epoch_bjd": t0,
                    "epoch_err_d": None,
                    "depth_ppm": None,
                    "duration_h": None,
                    "ra_deg": None,
                    "dec_deg": None,
                    "teff_k": None,
                    "radius_rsun": None,
                    "tess_mag": None,
                    "disposition": "planet_candidate",
                    "reported": "PC",
                    "promoted_toi": "9999.01",
                    "user": "someone",
                    "notes": "",
                    "raw": {},
                }
            ]
        )
    async with factory() as session:
        await IngestionRunner(session).ingest_nasa_toi(
            [
                {
                    "toi": "9999.01",
                    "toidisplay": "TOI-9999.01",
                    "tid": int(tic),
                    "tfopwg_disp": "PC",
                    "pl_orbper": period,
                    "pl_tranmid": t0,
                }
            ]
        )
    await ingest(factory, tmp_path, new)
    async with factory() as session:
        s = (await session.execute(select(Signal))).scalar_one()
        sources = set((await session.execute(select(Report.source_name))).scalars())
        assert sources == {
            "git:brahle/exoplanet-candidates",
            "eumemic/exoplanets",
            "exofop_ctoi",
            "nasa_toi",
        }
        catalogue = [x for x in s.scientific_limits if is_catalogue_limit(x)]
        # one line each from eumemic, ExoFOP (CTOI + promoted) and the TOI table (2)
        assert len(catalogue) == 5
        # Live state: ingests before v0.1.28 accumulated lines instead of replacing them, so
        # the 1.1 line survived next to a stored 1.3 payload that no longer has it, and the
        # nightly re-ingest of the unchanged 1.3 record kept it
        s.scientific_limits = [*s.scientific_limits, stale]
        await session.commit()

    await ingest(factory, tmp_path, new)
    async with factory() as session:
        s = (await session.execute(select(Signal))).scalar_one()
        assert stale not in s.scientific_limits
        assert set(s.scientific_limits) == set(catalogue) | dossier_lines(new)
        assert s.scientific_limits[: len(catalogue)] == catalogue


@pytest.mark.asyncio
async def test_unknown_version_is_rejected_without_blocking_the_rest(factory, tmp_path):
    good = load("tic-101909456-s01.1.3-current.json")
    bad = copy.deepcopy(load("tic-407263232-s01.1.4.json"))
    bad["schema_version"] = "1.5"
    candidates = tmp_path / "candidates"
    write_dossier(candidates, good)
    write_dossier(candidates, bad)
    async with factory() as session:
        with pytest.raises(DossierValidationError, match="1 of 2 dossiers rejected"):
            await GitDossierIngest(session).ingest_repository(tmp_path, commit_sha=SHA)
    async with factory() as session:
        keys = (await session.execute(select(Report.source_key))).scalars().all()
        assert keys == [good["id"]]
        snap = (await session.execute(select(PublishedSnapshot))).scalar_one()
        assert snap.status == "partial"
        assert "unknown candidate schema_version '1.5'" in snap.validation_metrics["rejected"][0]


@pytest.mark.asyncio
async def test_mcp_http_fallback_carries_the_same_context(factory, tmp_path, monkeypatch):
    src = load("tic-101909456-s01.1.3-current.json")
    await ingest(factory, tmp_path, src)
    sid = await signal_id(factory, src["id"])
    direct = await mcp_module.get_candidate_dossier(sid)

    api_module.AsyncSessionLocal = factory
    mcp_module.AsyncSessionLocal = None
    transport = ASGITransport(app=api_module.app)

    class Client(AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs.update(transport=transport, base_url="http://testserver")
            super().__init__(*args, **kwargs)

    async def override():
        async with factory() as s:
            yield s

    monkeypatch.setattr(mcp_module.httpx, "AsyncClient", Client)
    app.dependency_overrides[get_session] = override
    try:
        via_http = await mcp_module.get_candidate_dossier(sid)
    finally:
        app.dependency_overrides.clear()
    assert via_http["dossiers"] == json.loads(json.dumps(direct["dossiers"], default=str))
    for key in ("epoch_err_d", "duration_err_h", "stellar_parameter_scope"):
        assert via_http["signal"][key] == direct["signal"][key]
