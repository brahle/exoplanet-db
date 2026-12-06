"""eumemic/exoplanets rows as attributed reports: tiers, provenance, rejections, identity,
and precedence against our own dossiers.

fixtures/eumemic_allsky_e2eee928_excerpt.csv is the header and seven rows of
results_public/candidates_allsky.csv at eumemic/exoplanets e2eee928fd621f75c1621f6b4206d34bb222ae59,
byte for byte (CC BY 4.0, https://github.com/eumemic/exoplanets): tiers S, C, M, likely EB,
likely nearby FP, a likely false alarm with an empty T0_BJD, and TIC 343942488 whose published
candidate_id (P0.653) differs from its rounded P_d (0.653612).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import exoplanet_db.ingest.common as common
import exoplanet_db.ingest.eumemic as eumemic
import exoplanet_db.mcp.server as mcp_module
from exoplanet_db.ingest.eumemic import (
    ALLSKY_FILE,
    EumemicIngest,
    group_occurrences,
    parse_table,
    parse_vetting_rows,
    row_seal,
)
from exoplanet_db.models import Base, PublishedSnapshot, Report, Signal, Target
from exoplanet_db.services.dedup import dedupe_signals

SHA = "e2eee928fd621f75c1621f6b4206d34bb222ae59"
EXCERPT = (
    Path(__file__).parents[1] / "fixtures" / "eumemic_allsky_e2eee928_excerpt.csv"
).read_bytes()
EXCERPT_SHA = hashlib.sha256(EXCERPT).hexdigest()


def parsed():
    rows, rejected = parse_table(EXCERPT.decode(), ALLSKY_FILE, EXCERPT_SHA)
    for r in rows:
        r["tier"] = r["tier"] or "UNTIERED"
    return rows, rejected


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


def by_tic(rows, tic, period=None):
    return next(r for r in rows if r["tic"] == tic and (period is None or r["period_d"] == period))


def test_every_row_is_parsed_or_rejected_with_its_position():
    rows, rejected = parsed()
    assert len(rows) + len(rejected) == 7
    assert [(x["row"], x["line"], x["raw"]["TIC"]) for x in rejected] == [(6, 7, "201862011")]
    assert rejected[0]["reason"] == "T0_BJD is empty"
    assert rejected[0]["row_sha256"] == row_seal(rejected[0]["raw"])
    s = by_tic(rows, "358089076", 4.264247)
    assert s["provenance"] == {
        "file": ALLSKY_FILE,
        "row": 1,
        "line": 2,
        "row_sha256": row_seal(s["raw"]),
        "file_sha256": EXCERPT_SHA,
        "tier_as_published": "S",
    }
    # Conventions by column: T0_BJD is BJD_TDB (no magnitude guessing), P in days
    assert s["t0_bjd_tdb"] == 2458491.66856
    assert s["t0_btjd"] == pytest.approx(1491.66856)
    assert s["period_err_d"] is not None and s["t0_err_d"] is None


def test_a_btjd_sized_t0_in_a_bjd_column_is_rejected_not_reinterpreted():
    text = "TIC,P_d,T0_BJD,tier\n1,2.0,1545.07,S\n2,2.0,2459000.5,S\n"
    rows, rejected = parse_table(text, "t.csv")
    assert [r["tic"] for r in rows] == ["2"]
    assert rejected[0]["reason"] == "T0_BJD 1545.07 is not a full BJD_TDB"
    with pytest.raises(ValueError, match="lacks columns"):
        parse_table("tic,period,t0\n1,2.0,1545.0\n", "old.csv")
    vet = parse_vetting_rows(
        "tic,period,t0,fails\n5,1.0,1500.5,\n6,1.0,2459000.5,\n", "vetted_signals"
    )
    assert [(r["tic"], r["epoch_bjd"]) for r in vet] == [("5", 2458500.5)]


def test_identity_is_eumemics_candidate_id_not_rounded_period():
    rows, _ = parsed()
    r = by_tic(rows, "343942488")
    assert r["source_key"] == "TIC343942488_P0.653"
    assert r["legacy_key"] == "TIC343942488_P0.654"


def test_same_identifier_in_two_tables_is_one_signal_with_two_occurrences():
    rows, _ = parsed()
    s = by_tic(rows, "358089076", 4.264247)
    earlier = dict(
        s, tier="S", provenance=dict(s["provenance"], file="results_public/candidates.csv", row=3)
    )
    clash = dict(
        by_tic(rows, "358089076", 17.173955),
        source_key=s["source_key"],
        provenance=dict(s["provenance"], file="results_public/candidates_2026-10-08.csv", row=9),
    )
    grouped, collisions = group_occurrences(
        [(ALLSKY_FILE, [s], {}), ("results_public/candidates.csv", [earlier, clash], {})]
    )
    assert [len(recs) for _, recs in grouped] == [1, 1]
    assert [o["file"] for o in s["occurrences"]] == [ALLSKY_FILE, "results_public/candidates.csv"]
    assert collisions == [
        {
            "key": "TIC358089076_P4.264",
            "rekeyed_as": "TIC358089076_P17.173955",
            "file": "results_public/candidates_2026-10-08.csv",
            "row": 9,
        }
    ]


@pytest.mark.asyncio
async def test_current_tier_labels_are_counted(factory):
    rows, _ = parsed()
    async with factory() as session:
        assert await EumemicIngest(session).ingest_candidates(rows, commit_sha=SHA) == 6
    async with factory() as session:
        disp = {
            (r.source_key, r.raw_payload["tier"]): r.reported_disposition
            for r in (await session.execute(select(Report))).scalars()
        }
    assert disp == {
        ("TIC358089076_P4.264", "S"): "planet_candidate",
        ("TIC358089076_P17.174", "C"): "unclassified_transit_like_signal",
        ("TIC137499615_P0.992", "M"): "planet_candidate",
        ("TIC61754177_P1.878", "LIKELY EB"): "false_positive",
        ("TIC310418454_P0.571", "LIKELY NEARBY FP"): "false_positive",
        ("TIC343942488_P0.653", "S"): "planet_candidate",
    }
    async with factory() as session:
        rep = (
            await session.execute(select(Report).where(Report.source_key == "TIC358089076_P4.264"))
        ).scalar_one()
        assert rep.raw_payload["_source"]["commit"] == SHA
        assert rep.raw_payload["_source"]["row_sha256"] == row_seal(
            by_tic(rows, "358089076", 4.264247)["raw"]
        )
        sig = await session.get(Signal, rep.signal_id)
        assert "eumemic/exoplanets tier S candidate (results_public/candidates.csv)" in (
            sig.scientific_limits
        )


@pytest.mark.asyncio
async def test_a_report_under_the_rounded_key_is_rekeyed_not_duplicated(factory):
    rows, _ = parsed()
    r = by_tic(rows, "343942488")
    legacy = dict(r, source_key=r["legacy_key"], legacy_key=None)
    async with factory() as session:
        await EumemicIngest(session).ingest_candidates([legacy], commit_sha="old")
    async with factory() as session:
        before = (await session.execute(select(Report.id, Report.signal_id))).one()
    for _ in range(2):
        async with factory() as session:
            ingest = EumemicIngest(session)
            await ingest.ingest_candidates([r], commit_sha=SHA)
    async with factory() as session:
        after = (
            await session.execute(select(Report.id, Report.signal_id, Report.source_key))
        ).all()
        assert [(a.id, a.signal_id) for a in after] == [tuple(before)]
        assert after[0].source_key == "TIC343942488_P0.653"
        assert (await session.execute(select(func.count(Signal.id)))).scalar() == 1


async def run_fetch(factory, monkeypatch, rows_meta):
    async def head(repo, ref="main"):
        return SHA

    async def tables(sha):
        return rows_meta()

    monkeypatch.setattr(common, "github_head_sha", head)
    monkeypatch.setattr(eumemic, "fetch_eumemic_candidates", tables)
    async with factory() as session:
        return await eumemic.fetch_and_ingest_eumemic(session)


@pytest.mark.asyncio
async def test_snapshot_accounts_for_every_row_and_reruns_are_idempotent(factory, monkeypatch):
    def tables():
        rows, rejected = parsed()
        meta = {"sha256": EXCERPT_SHA, "bytes": len(EXCERPT), "rows": 7, "rejected": rejected}
        return [(ALLSKY_FILE, rows, meta)]

    assert await run_fetch(factory, monkeypatch, tables) == 6
    async with factory() as session:
        ids = sorted((await session.execute(select(Report.id, Report.signal_id))).all())
    assert await run_fetch(factory, monkeypatch, tables) == 6
    async with factory() as session:
        assert sorted((await session.execute(select(Report.id, Report.signal_id))).all()) == ids
        snaps = (await session.execute(select(PublishedSnapshot))).scalars().all()
    snap = snaps[-1]
    assert snap.status == "partial"  # one upstream row has no T0
    assert snap.validation_metrics["files"][ALLSKY_FILE] == {
        "sha256": EXCERPT_SHA,
        "bytes": len(EXCERPT),
        "rows": 7,
        "ingested": 6,
        "rejected": 1,
    }
    assert snap.validation_metrics["rejected_rows"][0]["raw"]["TIC"] == "201862011"
    assert snap.validation_metrics["unknown_tiers"] == {}


@pytest.mark.asyncio
async def test_an_unknown_tier_label_is_stored_but_fails_the_step(factory, monkeypatch):
    def tables():
        rows, _ = parsed()
        rows[0]["tier"] = "T"  # a label eumemic's README does not define
        return [(ALLSKY_FILE, rows, {"sha256": EXCERPT_SHA, "bytes": 1, "rows": 6, "rejected": []})]

    with pytest.raises(ValueError, match=r"tier labels not in the documented set \{'T': 1\}"):
        await run_fetch(factory, monkeypatch, tables)
    async with factory() as session:
        assert (await session.execute(select(func.count(Report.id)))).scalar() == 6
        snap = (await session.execute(select(PublishedSnapshot))).scalar_one()
        assert snap.status == "partial" and snap.validation_metrics["unknown_tiers"] == {"T": 1}


async def dossier_signal(session, tic: str, period: float, epoch: float) -> Signal:
    session.add(Target(id=f"t{tic}", primary_name=f"TIC {tic}", tic_id=tic, ra_deg=1, dec_deg=1))
    sig = Signal(
        target_id=f"t{tic}",
        display_name=f"TIC {tic}.01",
        primary_period_d=period,
        primary_epoch_bjd=epoch,
        current_disposition="unclassified_transit_like_signal",
        scientific_limits=[],
    )
    session.add(sig)
    await session.flush()
    session.add(
        Report(
            target_id=f"t{tic}",
            signal_id=sig.id,
            source_name="git:brahle/exoplanet-candidates",
            source_key=f"tic-{tic}-s01",
            retrieval_utc=datetime.now(UTC),
            author_or_team="brahle/exoplanet-candidates",
            reported_disposition="unclassified_transit_like_signal",
            raw_payload={},
        )
    )
    await session.commit()
    return sig


@pytest.mark.asyncio
async def test_an_external_eb_verdict_does_not_overwrite_our_dossier(factory):
    rows, _ = parsed()
    eb = by_tic(rows, "61754177")
    async with factory() as session:
        sig = await dossier_signal(session, "61754177", eb["period_d"], eb["t0_bjd_tdb"])
    async with factory() as session:
        await EumemicIngest(session).ingest_candidates([eb], commit_sha=SHA)
        await dedupe_signals(session)
    async with factory() as session:
        s = await session.get(Signal, sig.id)
        assert s.current_disposition == "unclassified_transit_like_signal"
        assert any("likely eclipsing binary" in x for x in s.scientific_limits)

    out = await mcp_module.get_candidate_dossier(sig.id)
    assert out["assessment"]["disposition"] == "unclassified_transit_like_signal"
    [conflict] = out["assessment"]["disposition_conflicts"]
    assert conflict["source_name"] == "eumemic/exoplanets"
    assert conflict["source_key"] == "TIC61754177_P1.878"
    assert conflict["reported_disposition"] == "false_positive"
    assert conflict["tier"] == "likely EB"
    eum = next(s for s in out["sources"] if s["source_name"] == "eumemic/exoplanets")
    assert eum["provenance"]["commit"] == SHA and eum["provenance"]["row"] == 4
    assert eum["provenance"]["file_sha256"] == EXCERPT_SHA


@pytest.mark.asyncio
async def test_without_a_dossier_eumemics_verdict_still_classifies(factory):
    rows, _ = parsed()
    async with factory() as session:
        await EumemicIngest(session).ingest_candidates([by_tic(rows, "310418454")], commit_sha=SHA)
    async with factory() as session:
        s = (await session.execute(select(Signal))).scalar_one()
        assert s.current_disposition == "false_positive"
    out = await mcp_module.get_candidate_dossier(s.id)
    assert out["assessment"]["disposition_conflicts"] == []
