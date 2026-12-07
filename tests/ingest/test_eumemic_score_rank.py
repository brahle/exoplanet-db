"""Regression for be084582: eumemic's counted tiers M and S rank above N and L1.

After the A/B -> M/S rename (eumemic 2bd8b926, 27 October 2026) the planet score knew only
A, B, N and L1, so every M and S candidate lost its tier base and took a "tier S, not counted"
penalty, ranking below the N and L1 candidates.

Real rows of results_public/candidates_allsky.csv at eumemic/exoplanets
e2eee928fd621f75c1621f6b4206d34bb222ae59, byte for byte (CC BY 4.0,
https://github.com/eumemic/exoplanets):
- fixtures/eumemic_allsky_e2eee928_excerpt.csv: tiers S, C, M, likely EB, likely nearby FP,
  likely false alarm (empty T0_BJD, rejected) and S (see test_eumemic_reports.py);
- fixtures/eumemic_allsky_e2eee928_n_l1_excerpt.csv: data rows 1047 (TIC 84336314, tier N) and
  931 (TIC 308026772, tier L1).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from exoplanet_db.ingest.eumemic import ALLSKY_FILE, EumemicIngest, parse_table
from exoplanet_db.models import Base, Report, Signal
from exoplanet_db.services.planet_score import UnknownEumemicTierError, score_signals

SHA = "e2eee928fd621f75c1621f6b4206d34bb222ae59"
FIXTURES = Path(__file__).parents[1] / "fixtures"


def rows():
    out = []
    for name in ("eumemic_allsky_e2eee928_excerpt.csv", "eumemic_allsky_e2eee928_n_l1_excerpt.csv"):
        parsed, _ = parse_table((FIXTURES / name).read_text(), ALLSKY_FILE)
        out += parsed
    return out


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def scored(factory) -> dict[str, tuple[str, int, list[dict]]]:
    """source_key -> (tier, planet score, factors)."""
    async with factory() as session:
        await score_signals(session)
    async with factory() as session:
        return {
            key: (tier, value, factors)
            for key, tier, value, factors in (
                await session.execute(
                    select(
                        Report.source_key,
                        Report.raw_payload["tier"].as_string(),
                        Signal.planet_score,
                        Signal.score_factors,
                    ).join(Signal, Signal.id == Report.signal_id)
                )
            ).all()
        }


@pytest.mark.asyncio
async def test_counted_m_and_s_candidates_rank_above_n_and_l1(factory):
    async with factory() as session:
        assert await EumemicIngest(session).ingest_candidates(rows(), commit_sha=SHA) == 8
    by_key = await scored(factory)

    assert {k: (t, v) for k, (t, v, _) in by_key.items()} == {
        # S, with tier C TIC358089076_P17.174 on the same star: 45 + 10 multiplicity
        "TIC358089076_P4.264": ("S", 55),
        "TIC358089076_P17.174": ("C", 25),
        "TIC137499615_P0.992": ("M", 55),
        "TIC343942488_P0.653": ("S", 45),
        "TIC84336314_P0.665": ("N", 35),
        "TIC308026772_P1.326": ("L1", 30),
        "TIC61754177_P1.878": ("LIKELY EB", 1),
        "TIC310418454_P0.571": ("LIKELY NEARBY FP", 1),
    }
    ranked = [t for t, _, _ in sorted(by_key.values(), key=lambda x: -x[1])]
    assert sorted(ranked[:3]) == ["M", "S", "S"] and ranked[3:5] == ["N", "L1"]
    for tier, _, factors in by_key.values():
        if tier in {"M", "S", "N", "L1"}:
            assert factors[0]["label"] == f"eumemic/exoplanets tier {tier} candidate"
            assert not any("not counted" in f["label"] for f in factors)


@pytest.mark.asyncio
async def test_an_unmapped_tier_fails_the_step_and_keeps_the_stored_scores(factory):
    async with factory() as session:
        await EumemicIngest(session).ingest_candidates(rows(), commit_sha=SHA)
    before = await scored(factory)
    async with factory() as session:
        rep = (
            await session.execute(select(Report).where(Report.source_key == "TIC137499615_P0.992"))
        ).scalar_one()
        # The next rename, or a stale report under a retired name
        rep.raw_payload = {**rep.raw_payload, "tier": "A"}
        rep.retrieval_utc = datetime.now(UTC)
        await session.commit()
    async with factory() as session:
        with pytest.raises(UnknownEumemicTierError, match=r"\{'A': 1\}"):
            await score_signals(session)
    async with factory() as session:
        values = dict(
            (await session.execute(select(Signal.display_name, Signal.planet_score))).all()
        )
    assert sorted(values.values()) == sorted(v for _, v, _ in before.values())
