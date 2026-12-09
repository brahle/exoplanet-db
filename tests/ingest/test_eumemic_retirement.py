"""Retiring eumemic/exoplanets reports whose key no pinned table publishes any more.

The stored "old" state mirrors live on 2026-12-07 (task 4fa6098a): pre-v0.1.38 code keyed
reports by P_d rounded to 3 decimals, so a refit across a rounding boundary left a second
report (TIC343942488_P0.653 and _P0.654 on one signal), an older rounding stayed behind
(TIC389581705_P6.486 next to _P6.487), and the allsky row with an empty T0_BJD kept the report
from before its epoch was dropped (TIC201862011_P1.116). Current tables are the e2eee928
excerpt (see test_eumemic_reports).
"""

from __future__ import annotations

import csv
import io

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_eumemic_reports import EXCERPT, EXCERPT_SHA, by_tic, parsed, run_fetch

from exoplanet_db.ingest.eumemic import (
    ALLSKY_FILE,
    EumemicIngest,
    parse_table,
    rejected_row_keys,
)
from exoplanet_db.models import Base, EphemerisFit, PublishedSnapshot, Report, Signal
from exoplanet_db.services.catalog import CatalogService
from exoplanet_db.services.dedup import dedupe_signals


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def current_tables(extra=None):
    def tables():
        rows, rejected = parsed()
        rows = rows + (extra or [])
        meta = {"sha256": EXCERPT_SHA, "bytes": len(EXCERPT), "rows": 7, "rejected": rejected}
        return [(ALLSKY_FILE, rows, meta)]

    return tables


def stored(r, key, **changes):
    """A record as pre-v0.1.38 code stored it: under `key`, with no adoption to do."""
    return dict(r, source_key=key, legacy_key=None, **changes)


def rejected_row_with_its_old_t0():
    _, rejected = parsed()
    raw = dict(rejected[0]["raw"], T0_BJD="2459000.5")
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(raw))
    writer.writeheader()
    writer.writerow(raw)
    rows, bad = parse_table(buf.getvalue(), ALLSKY_FILE)
    assert not bad
    return rows[0]


async def seed_live_state(factory):
    rows, _ = parsed()
    refit = by_tic(rows, "343942488")
    single = by_tic(rows, "358089076", 4.264247)
    async with factory() as session:
        ingest = EumemicIngest(session)
        await ingest.ingest_candidates(
            [
                stored(refit, "TIC343942488_P0.653"),
                # the post-refit report the old code added, which eumemic had as tier C then
                stored(refit, "TIC343942488_P0.654", tier="C"),
                stored(single, "TIC358089076_P4.264"),
                stored(single, "TIC358089076_P4.265"),  # an older rounding
                rejected_row_with_its_old_t0(),
                # a row eumemic dropped: its own signal, nothing published replaces it
                stored(
                    by_tic(rows, "61754177"),
                    "TIC61754177_P3.756",
                    period_d=3.756346,
                    t0_bjd_tdb=2458493.15534,
                ),
            ],
            commit_sha="old",
        )


async def latest_snapshot(session):
    return (
        (
            await session.execute(
                select(PublishedSnapshot).order_by(PublishedSnapshot.snapshot_utc.desc())
            )
        )
        .scalars()
        .first()
    )


@pytest.mark.asyncio
async def test_superseded_and_dropped_reports_are_retired_with_provenance(factory, monkeypatch):
    await seed_live_state(factory)
    async with factory() as session:
        ids_before = set((await session.execute(select(Report.id))).scalars())

    await run_fetch(factory, monkeypatch, current_tables())

    async with factory() as session:
        snap = await latest_snapshot(session)
        m = snap.validation_metrics
        assert m["legacy_keys_adopted"] == 1
        retired = {x["key"]: x for x in m["reports_retired"]}
        assert {k: (x["status"], x["reason"], x["superseded_by"]) for k, x in retired.items()} == {
            "TIC343942488_P0.654": ("superseded", "legacy_key", ["TIC343942488_P0.653"]),
            "TIC358089076_P4.265": ("superseded", "key_not_published", ["TIC358089076_P4.264"]),
            "TIC61754177_P3.756": ("retracted", "key_not_published", []),
        }
        assert [(x["key"], x["why"]) for x in m["reports_held"]] == [
            ("TIC201862011_P1.116", f"{ALLSKY_FILE} row 6: T0_BJD is empty")
        ]
        assert m["retirement_refused"] is None

        # Nothing deleted; retired rows carry when, why and the retiring snapshot
        assert ids_before <= set((await session.execute(select(Report.id))).scalars())
        old = (
            await session.execute(select(Report).where(Report.source_key == "TIC343942488_P0.654"))
        ).scalar_one()
        assert old.valid_to is not None
        assert old.retirement["snapshot_id"] == snap.id
        assert old.retirement["snapshot_commit"] == snap.commit_sha
        assert old.retirement["last_commit"] == "old"
        held = (
            await session.execute(select(Report).where(Report.source_key == "TIC201862011_P1.116"))
        ).scalar_one()
        assert held.valid_to is None

        # eumemic no longer conflicts with itself; the old report is history
        detail = await CatalogService(session).get_candidate_detail(old.signal_id)
        assert [s["source_key"] for s in detail["sources"]] == ["TIC343942488_P0.653"]
        assert detail["disposition_conflicts"] == []
        assert [
            (r["source_key"], r["retirement"]["status"]) for r in detail["retired_sources"]
        ] == [("TIC343942488_P0.654", "superseded")]

        dropped = (
            await session.execute(select(Report).where(Report.source_key == "TIC61754177_P3.756"))
        ).scalar_one()
        sig = await session.get(Signal, dropped.signal_id)
        eumemic_lines = [x for x in sig.scientific_limits if x.startswith("eumemic/exoplanets")]
        assert eumemic_lines == [
            "eumemic/exoplanets: no longer listed at e2eee928 (TIC61754177_P3.756 retired)"
        ]


@pytest.mark.asyncio
async def test_reruns_retire_nothing_more_and_keep_the_first_valid_to(factory, monkeypatch):
    await seed_live_state(factory)
    await run_fetch(factory, monkeypatch, current_tables())
    async with factory() as session:
        first = dict((await session.execute(select(Report.source_key, Report.valid_to))).all())
    await run_fetch(factory, monkeypatch, current_tables())
    async with factory() as session:
        assert dict((await session.execute(select(Report.source_key, Report.valid_to))).all()) == (
            first
        )
        m = (await latest_snapshot(session)).validation_metrics
        assert m["legacy_keys_adopted"] == 0
        assert m["reports_retired"] == []
        assert [x["key"] for x in m["reports_held"]] == ["TIC201862011_P1.116"]


@pytest.mark.asyncio
async def test_a_retired_key_published_again_is_reinstated(factory, monkeypatch):
    await seed_live_state(factory)
    await run_fetch(factory, monkeypatch, current_tables())
    rows, _ = parsed()
    back = stored(
        by_tic(rows, "61754177"),
        "TIC61754177_P3.756",
        period_d=3.756346,
        t0_bjd_tdb=2458493.15534,
    )
    await run_fetch(factory, monkeypatch, current_tables([back]))
    async with factory() as session:
        r = (
            await session.execute(select(Report).where(Report.source_key == "TIC61754177_P3.756"))
        ).scalar_one()
        assert r.valid_to is None
        assert r.retirement["status"] == "retracted"  # the history stays
        assert r.retirement["reinstated_commit"] == r.commit_sha


@pytest.mark.asyncio
async def test_a_retired_fit_is_no_longer_preferred_even_after_dedup(factory, monkeypatch):
    await seed_live_state(factory)
    async with factory() as session:
        old = (
            await session.execute(select(Report).where(Report.source_key == "TIC358089076_P4.265"))
        ).scalar_one()
        old_fit = (
            await session.execute(select(EphemerisFit.id).where(EphemerisFit.report_id == old.id))
        ).scalar_one()
        sig = await session.get(Signal, old.signal_id)
        sig.preferred_ephemeris_fit_id = old_fit
        await session.commit()
    await run_fetch(factory, monkeypatch, current_tables())
    async with factory() as session:
        await dedupe_signals(session)
        await session.commit()
    async with factory() as session:
        sig = await session.get(Signal, old.signal_id)
        assert sig.preferred_ephemeris_fit_id is not None
        assert sig.preferred_ephemeris_fit_id != old_fit


# Null, duplicate and collision cases on the key


def test_rejected_rows_name_the_keys_they_hold():
    _, rejected = parsed()
    by_key, by_tic_, unidentifiable = rejected_row_keys(rejected)
    assert set(by_key) == {"TIC201862011_P1.116"}  # candidate_id = rounded P_d here
    assert by_tic_ == {} and not unidentifiable

    keyless = dict(rejected[0], raw=dict(rejected[0]["raw"], candidate_id="", P_d=""))
    assert rejected_row_keys([keyless])[:2] == ({}, {"201862011": keyless_why(keyless)})
    no_tic = dict(rejected[0], raw=dict(rejected[0]["raw"], candidate_id="", P_d="", TIC=""))
    assert rejected_row_keys([no_tic])[2] is True


def keyless_why(x):
    return f"{x['file']} row {x['row']}: {x['reason']}"


@pytest.mark.asyncio
async def test_a_keyless_rejected_row_holds_every_report_on_its_star(factory, monkeypatch):
    await seed_live_state(factory)

    def tables():
        rows, rejected = parsed()
        rejected = [dict(x, raw=dict(x["raw"], candidate_id="", P_d="")) for x in rejected]
        meta = {"sha256": EXCERPT_SHA, "bytes": len(EXCERPT), "rows": 7, "rejected": rejected}
        return [(ALLSKY_FILE, rows, meta)]

    await run_fetch(factory, monkeypatch, tables)
    async with factory() as session:
        m = (await latest_snapshot(session)).validation_metrics
        assert [x["key"] for x in m["reports_held"]] == ["TIC201862011_P1.116"]
        assert "TIC201862011_P1.116" not in {x["key"] for x in m["reports_retired"]}


@pytest.mark.asyncio
async def test_a_rejected_row_without_a_tic_stops_retirement(factory, monkeypatch):
    await seed_live_state(factory)

    def tables():
        rows, rejected = parsed()
        rejected = [dict(x, raw=dict(x["raw"], candidate_id="", P_d="", TIC="")) for x in rejected]
        meta = {"sha256": EXCERPT_SHA, "bytes": len(EXCERPT), "rows": 7, "rejected": rejected}
        return [(ALLSKY_FILE, rows, meta)]

    with pytest.raises(ValueError, match="retired nothing"):
        await run_fetch(factory, monkeypatch, tables)
    async with factory() as session:
        snap = await latest_snapshot(session)
        assert snap.status == "partial"
        assert snap.validation_metrics["retirement_refused"] == {
            "unidentifiable_rejected_rows": True
        }
        # Only the legacy fold (both keys stored, one published) went ahead
        assert [x["key"] for x in snap.validation_metrics["reports_retired"]] == [
            "TIC343942488_P0.654"
        ]


@pytest.mark.asyncio
async def test_a_table_without_candidate_id_keeps_its_rounded_keys(factory, monkeypatch):
    def tables():
        rows, rejected = parsed()
        for r in rows:  # earlier-release tables carry no candidate_id column
            r["source_key"] = r["legacy_key"]
        meta = {"sha256": EXCERPT_SHA, "bytes": len(EXCERPT), "rows": 7, "rejected": rejected}
        return [(ALLSKY_FILE, rows, meta)]

    await run_fetch(factory, monkeypatch, tables)
    await run_fetch(factory, monkeypatch, tables)
    async with factory() as session:
        assert (
            await session.execute(select(func.count(Report.id)).where(Report.valid_to.is_not(None)))
        ).scalar() == 0
        m = (await latest_snapshot(session)).validation_metrics
        assert m["legacy_keys_adopted"] == 0 and m["reports_retired"] == []


@pytest.mark.asyncio
async def test_a_key_listed_in_two_tables_is_one_live_report(factory, monkeypatch):
    def tables():
        rows, rejected = parsed()
        s = by_tic(rows, "358089076", 4.264247)
        again = dict(s, provenance=dict(s["provenance"], file="results_public/candidates.csv"))
        meta = {"sha256": EXCERPT_SHA, "bytes": len(EXCERPT), "rows": 7, "rejected": rejected}
        return [
            (ALLSKY_FILE, rows, meta),
            ("results_public/candidates.csv", [again], dict(meta, rows=1, rejected=[])),
        ]

    for _ in range(2):
        await run_fetch(factory, monkeypatch, tables)
    async with factory() as session:
        reps = (
            await session.execute(
                select(Report.valid_to).where(Report.source_key == "TIC358089076_P4.264")
            )
        ).all()
        assert reps == [(None,)]
        assert (await latest_snapshot(session)).validation_metrics["reports_retired"] == []


@pytest.mark.asyncio
async def test_a_legacy_key_that_is_another_rows_identifier_is_left_alone(factory, monkeypatch):
    rows, _ = parsed()
    base = by_tic(rows, "137499615")
    # Two signals on one star: X publishes P0.992 (rounded P_d 0.993), Y publishes P0.993
    x = dict(base, source_key="TIC137499615_P0.992", legacy_key="TIC137499615_P0.993")
    y = dict(
        base,
        source_key="TIC137499615_P0.993",
        legacy_key="TIC137499615_P0.993",
        period_d=0.993611,
        t0_bjd_tdb=base["t0_bjd_tdb"] + 0.3,
    )
    async with factory() as session:
        await EumemicIngest(session).ingest_candidates([stored(y, y["source_key"])])
    async with factory() as session:
        y_before = (
            await session.execute(
                select(Report.id, Report.signal_id).where(
                    Report.source_key == "TIC137499615_P0.993"
                )
            )
        ).one()

    def tables():
        meta = {"sha256": EXCERPT_SHA, "bytes": 1, "rows": 2, "rejected": []}
        return [(ALLSKY_FILE, [dict(x), dict(y)], meta)]

    await run_fetch(factory, monkeypatch, tables)
    async with factory() as session:
        live = dict(
            (
                await session.execute(
                    select(Report.source_key, Report.id).where(Report.valid_to.is_(None))
                )
            ).all()
        )
        assert live["TIC137499615_P0.993"] == y_before.id  # not re-keyed to X
        assert "TIC137499615_P0.992" in live
        m = (await latest_snapshot(session)).validation_metrics
        assert m["legacy_keys_adopted"] == 0 and m["reports_retired"] == []


@pytest.mark.asyncio
async def test_an_identifier_collision_keeps_both_reports_live(factory, monkeypatch):
    rows, _ = parsed()
    s = by_tic(rows, "358089076", 4.264247)
    clash = dict(by_tic(rows, "358089076", 17.173955), source_key=s["source_key"])

    def tables():
        meta = {"sha256": EXCERPT_SHA, "bytes": 1, "rows": 2, "rejected": []}
        return [(ALLSKY_FILE, [dict(s), dict(clash)], meta)]

    for _ in range(2):
        await run_fetch(factory, monkeypatch, tables)
    async with factory() as session:
        live = sorted(
            (
                await session.execute(select(Report.source_key).where(Report.valid_to.is_(None)))
            ).scalars()
        )
        assert live == ["TIC358089076_P17.173955", "TIC358089076_P4.264"]
        m = (await latest_snapshot(session)).validation_metrics
        assert [c["rekeyed_as"] for c in m["key_collisions"]] == ["TIC358089076_P17.173955"]
        assert m["reports_retired"] == []


@pytest.mark.asyncio
async def test_a_mass_disappearance_retires_nothing_and_fails_the_step(factory, monkeypatch):
    rows, _ = parsed()
    base = by_tic(rows, "310418454")
    many = [
        stored(base, f"TIC{9000 + i}_P1.000", tic=str(9000 + i), period_d=1.0 + i / 10)
        for i in range(30)
    ]
    async with factory() as session:
        await EumemicIngest(session).ingest_candidates(many, commit_sha="old")

    with pytest.raises(ValueError, match="retired nothing"):
        await run_fetch(factory, monkeypatch, current_tables())
    async with factory() as session:
        assert (
            await session.execute(select(func.count(Report.id)).where(Report.valid_to.is_not(None)))
        ).scalar() == 0
        refused = (await latest_snapshot(session)).validation_metrics["retirement_refused"]
        assert refused["orphans"] == 30 and refused["limit"] == 25


@pytest.mark.asyncio
async def test_a_retired_report_leaves_the_score_and_the_source_counts(factory, monkeypatch):
    from exoplanet_db.services.planet_score import score_signals

    await seed_live_state(factory)
    await run_fetch(factory, monkeypatch, current_tables())
    async with factory() as session:
        await score_signals(session)
        await session.commit()
    async with factory() as session:
        old = (
            await session.execute(select(Report).where(Report.source_key == "TIC343942488_P0.654"))
        ).scalar_one()
        sig = await session.get(Signal, old.signal_id)
        labels = [f["label"] for f in sig.score_factors]
        assert "eumemic/exoplanets: tier C, not counted" not in labels
        status = {s["source_name"]: s for s in await CatalogService(session).get_source_status()}
        live = (
            await session.execute(
                select(func.count(Report.id)).where(
                    Report.source_name == "eumemic/exoplanets", Report.valid_to.is_(None)
                )
            )
        ).scalar()
        assert status["eumemic/exoplanets"]["reports"] == live
