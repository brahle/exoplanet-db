"""Staged import of an exoplanet-candidates checkout, then compare MCP output with the input.

Usage (DATABASE_URL must point at a scratch database migrated with `alembic upgrade head`):

    uv run python scripts/verify_dossier_roundtrip.py <repo-dir> <commit-sha>

<repo-dir> is an export of the repository at <commit-sha> (e.g. `git archive`), so the
evidence manifests are checked against the files on disk. Every candidates/*/candidate.json is
ingested, then read back through the MCP tool get_candidate_dossier and compared field by
field with the pinned input. Exits non-zero on any rejected dossier or mismatch.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import exoplanet_db.mcp.server as mcp
from exoplanet_db.ingest.git_dossier import GitDossierIngest
from exoplanet_db.models import Report


def expected_vs_actual(src: dict, out: dict) -> list[str]:
    problems: list[str] = []

    def check(label: str, want, got) -> None:
        if want != got:
            problems.append(f"{label}: input {want!r} != mcp {got!r}")

    s, sig = src["signal"], out["signal"]
    check("period", s["period_d"]["value"], sig["period_d"])
    check("period_err", s["period_d"]["error"], sig["period_err_d"])
    check("epoch_bjd", s["epoch_bjd_tdb"], sig["epoch_bjd"])
    check("epoch_err", s["epoch_btjd"]["error"], sig["epoch_err_d"])
    check("duration", s["duration_h"]["value"], sig["duration_h"])
    check("duration_err", s["duration_h"]["error"], sig["duration_err_h"])
    check("depth", s["depth_ppm"]["value"], sig["depth_ppm"])
    check("depth_err", s["depth_ppm"]["error"], sig["depth_err_ppm"])
    check("gaia_dr3", src["target"].get("gaia_dr3"), out["host_star"]["gaia_dr3"])
    mine = [c for c in out["dossiers"] if c["dossier_id"] == src["id"]]
    if len(mine) != 1:
        return [*problems, f"{len(mine)} dossier contexts for {src['id']}"]
    ctx = mine[0]
    check("schema_version", src["schema_version"], ctx["schema_version"])
    check("dossier_version", src["version"], ctx["dossier_version"])
    for key in ("covariance_epoch_period_d2", "covariance_method", "limits"):
        check(f"signal.{key}", s.get(key), ctx["signal"].get(key))
    for name in ("period_d", "epoch_btjd", "duration_h", "depth_ppm"):
        check(f"signal.{name}", s[name], ctx["signal"][name])
    check(
        "catalogue_association",
        src["target"].get("catalogue_association"),
        ctx["target"]["catalogue_association"],
    )
    check("host", src.get("host"), ctx["host"])
    check("fit", src.get("fit"), ctx["fit"])
    for name in ("period_d", "epoch_btjd", "duration_h", "depth_ppm"):
        want = "reported" if s[name]["error"] is not None else "unavailable"
        check(f"uncertainty.{name}", want, ctx["uncertainty"][name])
    return problems


async def main(repo: Path, sha: str) -> int:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    mcp.AsyncSessionLocal = factory
    async with factory() as session:
        signals = await GitDossierIngest(session).ingest_repository(repo, commit_sha=sha)
    print(f"ingested {len(signals)} dossiers @ {sha}")

    versions: Counter[str] = Counter()
    mismatches: dict[str, list[str]] = {}
    for path in sorted((repo / "candidates").glob("*/candidate.json")):
        src = json.loads(path.read_text())
        versions[src["schema_version"]] += 1
        async with factory() as session:
            sid = (
                await session.execute(
                    select(Report.signal_id).where(
                        Report.source_name == "git:brahle/exoplanet-candidates",
                        Report.source_key == src["id"],
                    )
                )
            ).scalar_one()
        out = json.loads(json.dumps(await mcp.get_candidate_dossier(sid), default=str))
        problems = expected_vs_actual(src, out)
        if problems:
            mismatches[src["id"]] = problems
    await engine.dispose()

    print("schema versions:", dict(sorted(versions.items())))
    print(f"compared {sum(versions.values())} dossiers through MCP, {len(mismatches)} mismatched")
    for key, problems in list(mismatches.items())[:20]:
        print(" ", key, "; ".join(problems[:3]))
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(Path(sys.argv[1]), sys.argv[2])))
