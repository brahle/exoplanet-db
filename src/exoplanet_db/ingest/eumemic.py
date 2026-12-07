from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exoplanet_db.ingest.common import (
    EUMEMIC_LIMIT_PREFIX,
    EUMEMIC_TESS_ONLY_LIMIT,
    signal_for_existing_report,
    upsert_fit,
    upsert_report,
)
from exoplanet_db.models import (
    EphemerisFit,
    PublishedSnapshot,
    Report,
    Signal,
    Target,
)
from exoplanet_db.services.reconciliation import match_signal_to_existing

logger = logging.getLogger(__name__)

EUMEMIC_DATA_ATTRIBUTION = (
    "Results, tables, and figures from eumemic/exoplanets licensed under CC BY 4.0 "
    "(Creative Commons Attribution 4.0 International). Source: https://github.com/eumemic/exoplanets"
)


BJD_OFFSET = 2457000.0
# Column conventions from results_public/README.md at the pinned commit ("Time" and "Units"):
# candidate tables give TIC, P_d and P_err in days, T0_BJD as a full BJD_TDB, T14_h in hours
# and depth_ppm in ppm; the signal tables (vetted_signals*) give t0 in BTJD. Values are read by
# column name with these conventions; a value that contradicts its column (a T0_BJD that is
# not a full Julian date) rejects the row instead of being reinterpreted by its magnitude.
REQUIRED_CANDIDATE_COLUMNS = ("TIC", "P_d", "T0_BJD")
MIN_FULL_JD = 2400000.0
# eumemic's own tolerance when it matches rows across its tables (tiers_earlier_candidates)
SAME_SIGNAL_REL_PERIOD = 2e-4


def row_seal(row: dict[str, Any]) -> str:
    """SHA-256 of a CSV row as parsed (column -> text), independent of column order."""
    canonical = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _number(row: dict[str, Any], column: str, required: bool) -> float | None:
    text = (row.get(column) or "").strip()
    if not text:
        if required:
            raise ValueError(f"{column} is empty")
        return None
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{column} {text!r} is not a number") from None
    if not math.isfinite(value):
        raise ValueError(f"{column} {text!r} is not finite")
    return value


def parse_table(
    csv_text: str, source_file: str = "", file_sha256: str | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(rows, rejected) of one eumemic candidate table.

    Every data row is accounted for: it parses, or it is returned in `rejected` with its
    position, seal, reason and raw fields. A table without the required columns raises.
    """
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    missing = [c for c in REQUIRED_CANDIDATE_COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"{source_file or 'table'} lacks columns {missing}")
    rows: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for n, r in enumerate(reader, start=1):
        raw = {k: v for k, v in r.items() if k is not None}
        position = {
            "file": source_file,
            "row": n,
            "line": reader.line_num,
            "row_sha256": row_seal(raw),
            "file_sha256": file_sha256,
        }
        tic = (raw.get("TIC") or "").strip()
        try:
            if not tic.isdigit():
                raise ValueError(f"TIC {tic!r} is not a TIC number")
            period = _number(raw, "P_d", required=True)
            t0 = _number(raw, "T0_BJD", required=True)
            assert period is not None and t0 is not None
            if period <= 0:
                raise ValueError(f"P_d {period} is not positive")
            if t0 < MIN_FULL_JD:
                raise ValueError(f"T0_BJD {t0} is not a full BJD_TDB")
            period_err = _number(raw, "P_err", required=False)
            duration = _number(raw, "T14_h", required=False)
            depth = _number(raw, "depth_ppm", required=False)
        except ValueError as exc:
            rejected.append({**position, "reason": str(exc), "raw": raw})
            continue
        tier_label = (raw.get("tier") or "").strip()
        legacy_key = f"TIC{tic}_P{period:.3f}"
        label = (raw.get("label") or "").strip()
        rows.append(
            {
                "tic": tic,
                # eumemic's published identifier (candidates/TIC<id>_P<period> naming). It stays
                # with a signal when a refit moves P_d across a rounding boundary, unlike a key
                # rounded from P_d; tables without it fall back to that rounding.
                "source_key": (raw.get("candidate_id") or "").strip() or legacy_key,
                "legacy_key": legacy_key,
                "candidate_id": label or f"TIC {tic} ({period:.3f} d)",
                "period_d": period,
                "period_err_d": period_err,
                "t0_btjd": t0 - BJD_OFFSET,
                "t0_bjd_tdb": t0,
                "t0_err_d": None,  # candidate tables publish no T0 uncertainty
                "depth_ppm": depth,
                "duration_h": duration,
                "tier": tier_label.upper(),
                "status": raw.get("status") or "planet_candidate",
                "ra_deg": None,
                "dec_deg": None,
                "raw": raw,
                "provenance": {**position, "tier_as_published": tier_label or None},
            }
        )
    return rows, rejected


class EumemicIngest:
    """
    Community adapter for eumemic/exoplanets catalog.
    Ingests candidate tables, ephemerides, predictions, and vetting tiers (M, S, N, L1, C, ...).
    Enforces CC BY 4.0 attribution and normalises BJD_TDB to BTJD (BJD - 2457000).
    """

    def __init__(self, session: AsyncSession):
        self.session = session
        self._touched: set[str] = set()
        self._best: dict[str, str] = {}
        # Tier labels outside eumemic's documented set: our mapping is out of date
        self.unknown_tiers: dict[str, int] = {}
        self.adopted_keys = 0

    async def _settle_disposition(self, signal: Signal, disposition: str) -> None:
        """eumemic sets the disposition only of signals no NASA or ExoFOP table and no
        exoplanet-candidates dossier reports.

        Its verdict on a dossier's signal is an external report, kept on the report and shown
        as a disposition conflict, not a falsification that overwrites our own assessment
        (plan 4619b17a precedence: local dossier, NASA, then community catalogues). Within one
        run the most favourable eumemic verdict wins, so a signal counted in one release and
        dropped in another stays a candidate.
        """
        best = self._best.get(signal.id)
        if best is not None and DISPOSITION_ORDER[best] <= DISPOSITION_ORDER[disposition]:
            return
        self._best[signal.id] = disposition
        stronger = (
            await self.session.execute(
                select(Report.id)
                .where(
                    Report.signal_id == signal.id,
                    Report.source_name.in_(("nasa_pscomppars", "nasa_toi", "exofop_ctoi"))
                    | Report.source_name.startswith("git:"),
                )
                .limit(1)
            )
        ).first()
        if stronger is None:
            signal.current_disposition = disposition

    def parse_candidates_csv(self, csv_content: str) -> list[dict[str, Any]]:
        """Rows of one eumemic candidate table (rejected rows dropped; see parse_table)."""
        return parse_table(csv_content)[0]

    async def ingest_candidates(
        self,
        records: list[dict[str, Any]],
        commit_sha: str = "HEAD",
        source_file: str = "results_public/candidates.csv",
        record_snapshot: bool = True,
    ) -> int:
        """Ingests candidates parsed from eumemic/exoplanets (one file's worth of records)."""
        now = datetime.now(UTC)
        count = 0

        for r in records:
            tic = str(r["tic"])
            target_name = f"TIC {tic}"

            target_stmt = select(Target).where(
                (Target.tic_id == tic) | (Target.primary_name == target_name)
            )
            res = await self.session.execute(target_stmt)
            target = res.scalars().first()

            if not target:
                target = Target(
                    primary_name=target_name,
                    tic_id=tic,
                    # eumemic publishes no coordinates; enrich_tic_targets fills them from TIC 8.2
                    ra_deg=r["ra_deg"] or 0.0,
                    dec_deg=r["dec_deg"] or 0.0,
                    teff_k=_num(r["raw"].get("Teff")),
                    radius_rsun=_num(r["raw"].get("Rstar")),
                    tess_mag=_num(r["raw"].get("Tmag")),
                    aliases=[f"TIC {tic}"],
                )
                self.session.add(target)
                await self.session.flush()

            if r.get("legacy_key") and r["legacy_key"] != r["source_key"]:
                await self._adopt_legacy_key(r["legacy_key"], r["source_key"])
            if r["tier"] not in KNOWN_TIERS:
                self.unknown_tiers[r["tier"]] = self.unknown_tiers.get(r["tier"], 0) + 1

            # Signal reconciliation
            signals_stmt = select(Signal).where(Signal.target_id == target.id)
            existing_signals = list((await self.session.execute(signals_stmt)).scalars().all())

            matched_signal = await signal_for_existing_report(
                self.session, "eumemic/exoplanets", r["source_key"]
            ) or match_signal_to_existing(
                existing_signals=existing_signals,
                cand_period=r["period_d"],
                cand_epoch=r["t0_bjd_tdb"],
                period_err=r["period_err_d"],
                epoch_err=r["t0_err_d"],
                duration_h=r["duration_h"],
            )

            tier_disposition, verdict = tier_verdict(r["tier"], r["raw"].get("c_reason"))
            if r["tier"] in COUNTED_TIERS:
                limits = [
                    f"{EUMEMIC_LIMIT_PREFIX} tier {r['tier']} candidate ({source_file})",
                    EUMEMIC_TESS_ONLY_LIMIT,
                ]
            else:
                limits = [f"{EUMEMIC_LIMIT_PREFIX}: {verdict} ({source_file})"]

            if matched_signal:
                signal = matched_signal
                previous = signal.scientific_limits or []
                if signal.id not in self._touched:
                    # Drop the previous run's eumemic verdicts, so a re-tiered signal shows the
                    # current one only
                    previous = [x for x in previous if not x.startswith(EUMEMIC_LIMIT_PREFIX)]
                signal.scientific_limits = list(dict.fromkeys(previous + limits))
                await self._settle_disposition(signal, tier_disposition)
            else:
                signal = Signal(
                    target_id=target.id,
                    display_name=r["candidate_id"],
                    primary_period_d=r["period_d"],
                    primary_period_err_d=r["period_err_d"],
                    primary_epoch_bjd=r["t0_bjd_tdb"],
                    primary_duration_h=r["duration_h"],
                    primary_depth_ppm=r["depth_ppm"],
                    current_disposition=tier_disposition,
                    source_localisation_status="unresolved",
                    timing_consistency_status="unresolved",
                    scientific_limits=limits,
                )
                self.session.add(signal)
                await self.session.flush()
                self._best[signal.id] = tier_disposition
            self._touched.add(signal.id)

            # Report
            report = Report(
                target_id=target.id,
                signal_id=signal.id,
                source_name="eumemic/exoplanets",
                source_key=r["source_key"],
                retrieval_utc=now,
                commit_sha=commit_sha,
                author_or_team="eumemic",
                bibcode_or_url=f"https://github.com/eumemic/exoplanets/blob/{commit_sha}/{source_file}",
                reported_disposition=tier_disposition,
                period_d=r["period_d"],
                period_err_d=r["period_err_d"],
                epoch_bjd=r["t0_bjd_tdb"],
                epoch_err_d=r["t0_err_d"],
                duration_h=r["duration_h"],
                depth_ppm=r["depth_ppm"],
                # The tier comes from tiers_earlier_candidates.csv for earlier releases.
                # _source: where the row is (repository, commit, file, row, line) and the
                # SHA-256 of the row and of the file; _occurrences: every table row with this
                # identifier when the signal is listed in more than one table.
                raw_payload={
                    **r["raw"],
                    "tier": r["tier"],
                    "_source": {
                        "repository": EUMEMIC_REPO,
                        "commit": commit_sha,
                        **(r.get("provenance") or {"file": source_file}),
                    },
                    **({"_occurrences": r["occurrences"]} if r.get("occurrences") else {}),
                },
                license="CC BY 4.0",
            )
            report = await upsert_report(self.session, report)

            # EphemerisFit
            ephem_fit = EphemerisFit(
                report_id=report.id,
                signal_id=signal.id,
                period_d=r["period_d"],
                period_err_d=r["period_err_d"],
                epoch_bjd_tdb=r["t0_bjd_tdb"],
                epoch_err_d=r["t0_err_d"],
                duration_h=r["duration_h"],
                depth_ppm=r["depth_ppm"],
                time_scale="TDB",
                fit_model=f"eumemic_tier_{r['tier']}",
                is_coherent=True,
            )
            ephem_fit = await upsert_fit(self.session, ephem_fit)
            count += 1

        if record_snapshot:
            self.session.add(
                PublishedSnapshot(
                    source_name="eumemic/exoplanets",
                    snapshot_utc=now,
                    commit_sha=commit_sha,
                    record_count=count,
                    status="validated",
                    validation_metrics={
                        "source_file": source_file,
                        "ingested_candidates": count,
                        "license": "CC BY 4.0",
                    },
                    published_at=now,
                )
            )
        await self.session.commit()
        return count

    async def _adopt_legacy_key(self, legacy_key: str, key: str) -> None:
        """Re-key a report stored under the P_d-rounded key to eumemic's own identifier."""
        reports = (
            (
                await self.session.execute(
                    select(Report).where(
                        Report.source_name == "eumemic/exoplanets",
                        Report.source_key.in_((legacy_key, key)),
                    )
                )
            )
            .scalars()
            .all()
        )
        if len(reports) == 1 and reports[0].source_key == legacy_key:
            reports[0].source_key = key
            await self.session.flush()
            self.adopted_keys += 1


# The tier labels documented in results_public/README.md ("Tier labels") at the pinned commit.
# Tiers M (several counted candidates on the star), S (single), N (crowded field) and L1 (low
# SNR) are eumemic's counted planet candidates. M and S were called A and B until 27 October 2026
# (upstream 2bd8b926, a rename: no candidate changed tier). No table at the current commit and no
# stored report uses A or B any more, so the old names are unknown labels like any other: they
# fail the step here and the planet score refuses them (services/planet_score.py).
COUNTED_TIERS = {"M", "S", "N", "L1"}
PUBLISHED_TIERS = COUNTED_TIERS  # kept for callers of the old name
# Everything else eumemic documents but does not count: (disposition, what it means)
DISCARDED_TIERS = {
    "C": ("unclassified_transit_like_signal", "tier C, listed but not counted"),
    "L": (
        "unclassified_transit_like_signal",
        "tier L, passes the false-alarm classifier but not the binary, grazing, literature "
        "and TRICERATOPS checks; not counted",
    ),
    "LIKELY EB": ("false_positive", "likely eclipsing binary; not counted"),
    "LIKELY NEARBY FP": (
        "false_positive",
        "likely false positive from a nearby star (centroid offset or a neighbour that can "
        "produce the dip); not counted",
    ),
    "LIKELY FALSE ALARM": ("false_positive", "likely false alarm (systematics); not counted"),
    "REPORTED": (
        "unclassified_transit_like_signal",
        "already reported elsewhere (literature or Zenodo); not counted",
    ),
    "UNTIERED": (
        "unclassified_transit_like_signal",
        "listed in an earlier release but not tiered (passes everything except the check for a "
        "TIC star within 15\u2033 that could produce the dip); not counted",
    ),
}
KNOWN_TIERS = COUNTED_TIERS | set(DISCARDED_TIERS)
DISPOSITION_ORDER = {
    "planet_candidate": 0,
    "unclassified_transit_like_signal": 1,
    "false_positive": 2,
}


def tier_verdict(tier: str, reason: str | None = None) -> tuple[str, str]:
    """(disposition, human-readable verdict) for an eumemic tier."""
    if tier in COUNTED_TIERS:
        return "planet_candidate", f"tier {tier} candidate"
    disposition, verdict = DISCARDED_TIERS.get(
        tier, ("unclassified_transit_like_signal", f"tier {tier}; not counted")
    )
    reason = (reason or "").strip()
    return disposition, f"{verdict} ({reason})" if reason else verdict


EUMEMIC_REPO = "eumemic/exoplanets"
ALLSKY_FILE = "results_public/candidates_allsky.csv"
EARLIER_TIERS_FILE = "results_public/tiers_earlier_candidates.csv"


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _earlier_tier(tiers: list[dict[str, str]], tic: str, period: float) -> str | None:
    for t in tiers:
        p = _num(t.get("P_d"))
        if t.get("TIC", "").strip() == tic and p and abs(p - period) / period < 2e-4:
            return (t.get("tier") or "").strip().upper()
    return None


async def fetch_eumemic_candidates(
    sha: str,
) -> list[tuple[str, list[dict[str, Any]], dict[str, Any]]]:
    """The published candidate tables at commit `sha`: (source_file, records, file_meta).

    Every documented row, counted or not: discarded signals carry eumemic's verdict.
    - candidates_allsky.csv: the full-sky release with its tier for every row (M, S, N, L1
      counted; C, L, likely EB / nearby FP / false alarm, reported elsewhere not).
    - candidates.csv and candidates_<date>.csv: earlier releases, re-tiered in
      tiers_earlier_candidates.csv; rows it does not list are "untiered".
    file_meta has the SHA-256 and size of the bytes read, the row count and rejected rows.
    """
    import httpx

    raw_base = f"https://raw.githubusercontent.com/{EUMEMIC_REPO}/{sha}/"
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        listing = await client.get(
            f"https://api.github.com/repos/{EUMEMIC_REPO}/contents/results_public",
            params={"ref": sha},
        )
        listing.raise_for_status()
        names = [e["name"] for e in listing.json() if e.get("type") == "file"]
        earlier_files = sorted(
            f"results_public/{n}"
            for n in names
            if n.startswith("candidates") and n.endswith(".csv") and n != "candidates_allsky.csv"
        )

        async def get(path: str) -> tuple[str, dict[str, Any]]:
            resp = await client.get(raw_base + path)
            resp.raise_for_status()
            body = resp.content
            return body.decode("utf-8"), {
                "sha256": hashlib.sha256(body).hexdigest(),
                "bytes": len(body),
            }

        def table(path: str, text: str, meta: dict[str, Any]):
            rows, rejected = parse_table(text, path, meta["sha256"])
            meta.update(rows=len(rows) + len(rejected), rejected=rejected)
            return rows

        out: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        text, meta = await get(ALLSKY_FILE)
        allsky_all = table(ALLSKY_FILE, text, meta)
        if not allsky_all:
            raise ValueError(f"{ALLSKY_FILE} at {sha} parsed to 0 rows")
        for r in allsky_all:
            r["tier"] = r["tier"] or "UNTIERED"
        out.append((ALLSKY_FILE, allsky_all, meta))

        tiers_text, _ = await get(EARLIER_TIERS_FILE)
        tiers = list(csv.DictReader(io.StringIO(tiers_text.strip())))
        for path in earlier_files:
            text, meta = await get(path)
            kept = []
            for r in table(path, text, meta):
                r["tier"] = _earlier_tier(tiers, r["tic"], r["period_d"]) or "UNTIERED"
                kept.append(r)
            out.append((path, kept, meta))
    return out


def group_occurrences(
    tables: list[tuple[str, list[dict[str, Any]], dict[str, Any]]],
) -> tuple[list[tuple[str, list[dict[str, Any]]]], list[dict[str, Any]]]:
    """One record per eumemic signal identifier, in table order, and the key collisions.

    A row whose identifier was already seen with a period within eumemic's own matching
    tolerance is the same signal listed in another table: it becomes an occurrence of the
    first row. One with the same identifier but a different period is a different signal: it
    is keyed by TIC and its P_d as published (eumemic: "rows are identified by TIC and P_d").
    """
    first: dict[str, dict[str, Any]] = {}
    collisions: list[dict[str, Any]] = []
    out: list[tuple[str, list[dict[str, Any]]]] = []
    for source_file, records, _meta in tables:
        kept = []
        for r in records:
            prior = first.get(r["source_key"])
            if prior is not None:
                rel = abs(prior["period_d"] - r["period_d"]) / prior["period_d"]
                if rel < SAME_SIGNAL_REL_PERIOD:
                    prior.setdefault("occurrences", [prior["provenance"]])
                    prior["occurrences"].append({**r["provenance"], "tier": r["tier"]})
                    continue
                key = f"TIC{r['tic']}_P{(r['raw'].get('P_d') or '').strip()}"
                collisions.append(
                    {
                        "key": r["source_key"],
                        "rekeyed_as": key,
                        "file": r["provenance"].get("file") or source_file,
                        "row": r["provenance"]["row"],
                    }
                )
                r = {**r, "source_key": key, "legacy_key": None}
            first[r["source_key"]] = r
            kept.append(r)
        out.append((source_file, kept))
    return out, collisions


async def fetch_and_ingest_eumemic(session: AsyncSession) -> int:
    """Ingests the published eumemic/exoplanets candidates, pinned to the current commit.

    The snapshot records each table's hash, size and row count, every rejected row with its
    position and reason, identifier collisions and re-keyed legacy reports. Tier labels our
    mapping does not know fail the step after the rows are stored, so the job alerts.
    """
    from exoplanet_db.ingest.common import github_head_sha

    sha = await github_head_sha(EUMEMIC_REPO)
    tables = await fetch_eumemic_candidates(sha)
    grouped, collisions = group_occurrences(tables)
    ingest = EumemicIngest(session)
    total = 0
    files: dict[str, dict[str, Any]] = {}
    rejected: list[dict[str, Any]] = []
    for (source_file, records), (_, _, meta) in zip(grouped, tables, strict=True):
        n = await ingest.ingest_candidates(
            records, commit_sha=sha, source_file=source_file, record_snapshot=False
        )
        files[source_file] = {
            "sha256": meta["sha256"],
            "bytes": meta["bytes"],
            "rows": meta["rows"],
            "ingested": n,
            "rejected": len(meta["rejected"]),
        }
        rejected.extend(meta["rejected"])
        total += n
    now = datetime.now(UTC)
    clean = not rejected and not ingest.unknown_tiers
    session.add(
        PublishedSnapshot(
            source_name="eumemic/exoplanets",
            snapshot_utc=now,
            commit_sha=sha,
            record_count=total,
            status="validated" if clean else "partial",
            validation_metrics={
                "files": files,
                "rejected_rows": rejected[:200],
                "unknown_tiers": ingest.unknown_tiers,
                "key_collisions": collisions,
                "legacy_keys_adopted": ingest.adopted_keys,
                "license": "CC BY 4.0",
            },
            published_at=now,
        )
    )
    await session.commit()
    logger.info(
        "eumemic/exoplanets @ %s: %d documented signals, %d rows rejected",
        sha[:8],
        total,
        len(rejected),
    )
    if ingest.unknown_tiers:
        raise ValueError(
            f"eumemic/exoplanets @ {sha[:8]}: tier labels not in the documented set "
            f"{ingest.unknown_tiers}; update COUNTED_TIERS / DISCARDED_TIERS"
        )
    return total


VETTING_SOURCE = "eumemic/exoplanets:vetting"
VETTING_PREFIX = "results_public/vetted_signals"


def parse_vetting_rows(csv_text: str, stem: str) -> list[dict[str, Any]]:
    """Rows of a vetted_signals*.csv: every signal eumemic's search put through LEO-Vetter."""
    rows = []
    for r in csv.DictReader(io.StringIO(csv_text)):
        tic = (r.get("tic") or "").strip()
        period, t0 = _num(r.get("period")), _num(r.get("t0"))
        # A t0 that is already a full Julian date contradicts the documented BTJD column
        if not tic or not period or period <= 0 or t0 is None or t0 >= MIN_FULL_JD:
            continue
        fails = [f.strip() for f in (r.get("fails") or "").split(";") if f.strip()]
        rows.append(
            {
                "tic": tic,
                "period_d": period,
                "epoch_bjd": t0 + BJD_OFFSET,  # t0 is BTJD in the signal tables (README)
                "duration_h": _num(r.get("duration_h")),
                "depth_ppm": _num(r.get("depth_ppm")),
                "fails": fails,
                "source_key": f"{stem}:TIC{tic}_P{period:.4f}",
                "raw": {
                    "file": stem,
                    "fails": fails,
                    "n_fail": len(fails),
                    **{
                        k: r.get(k)
                        for k in (
                            "rank",
                            "MES",
                            "snr",
                            "rp",
                            "method",
                            "known_status",
                            "known_detail",
                        )
                    },
                },
            }
        )
    return rows


async def attach_vetting_evidence(session: AsyncSession) -> dict[str, int]:
    """Attach eumemic's per-signal vetting results to signals already in the catalogue.

    The vetted_signals tables list ~18k automated detections, most of them noise, so they never
    create signals: a row only becomes a report on an existing signal of the same star and
    period, recording that eumemic examined it and which LEO-Vetter tests it failed. Runs after
    de-duplication so evidence lands on the merged signals.
    """
    import gzip

    import httpx

    from exoplanet_db.ingest.common import github_head_sha

    sha = await github_head_sha(EUMEMIC_REPO)
    raw_base = f"https://raw.githubusercontent.com/{EUMEMIC_REPO}/{sha}/"
    async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
        listing = await client.get(
            f"https://api.github.com/repos/{EUMEMIC_REPO}/contents/results_public",
            params={"ref": sha},
        )
        listing.raise_for_status()
        paths = sorted(
            f"results_public/{e['name']}"
            for e in listing.json()
            if e.get("type") == "file"
            and f"results_public/{e['name']}".startswith(VETTING_PREFIX)
            and e["name"].endswith(".csv.gz")
        )
        rows: list[dict[str, Any]] = []
        for path in paths:
            resp = await client.get(raw_base + path)
            resp.raise_for_status()
            stem = path.rsplit("/", 1)[1].removesuffix(".csv.gz")
            rows.extend(parse_vetting_rows(gzip.decompress(resp.content).decode(), stem))
    if not rows:
        raise ValueError(f"no vetted_signals rows at {sha}")
    return await attach_vetting_rows(session, rows, sha, [p.rsplit("/", 1)[1] for p in paths])


async def attach_vetting_rows(
    session: AsyncSession, rows: list[dict[str, Any]], sha: str, files: list[str]
) -> dict[str, int]:
    tics = sorted({r["tic"] for r in rows})
    targets: dict[str, str] = {}
    for i in range(0, len(tics), 1000):
        for tic_id, tid in (
            await session.execute(
                select(Target.tic_id, Target.id).where(Target.tic_id.in_(tics[i : i + 1000]))
            )
        ).all():
            targets.setdefault(tic_id, tid)
    signals_by_target: dict[str, list[Signal]] = {}
    target_ids = sorted(set(targets.values()))
    for i in range(0, len(target_ids), 1000):
        for sig in (
            await session.execute(
                select(Signal).where(Signal.target_id.in_(target_ids[i : i + 1000]))
            )
        ).scalars():
            signals_by_target.setdefault(sig.target_id, []).append(sig)

    now = datetime.now(UTC)
    attached = failed = 0
    for r in rows:
        tid = targets.get(r["tic"])
        if tid is None:
            continue
        signal = match_signal_to_existing(
            existing_signals=signals_by_target.get(tid, []),
            cand_period=r["period_d"],
            cand_epoch=r["epoch_bjd"],
            duration_h=r["duration_h"],
        )
        if signal is None:
            continue
        await upsert_report(
            session,
            Report(
                target_id=tid,
                signal_id=signal.id,
                source_name=VETTING_SOURCE,
                source_key=r["source_key"],
                retrieval_utc=now,
                commit_sha=sha,
                author_or_team="eumemic",
                bibcode_or_url=f"https://github.com/{EUMEMIC_REPO}/blob/{sha}/results_public/{r['raw']['file']}.csv.gz",
                reported_disposition="unclassified_transit_like_signal",
                period_d=r["period_d"],
                epoch_bjd=r["epoch_bjd"],
                duration_h=r["duration_h"],
                depth_ppm=r["depth_ppm"],
                raw_payload=r["raw"],
                license="CC BY 4.0",
            ),
        )
        if signal.current_disposition not in ("confirmed_planet", "validated_planet"):
            verdict = (
                "failed " + "; ".join(r["fails"])
                if r["fails"]
                else "passed, but not promoted to a candidate"
            )
            line = f"{EUMEMIC_LIMIT_PREFIX} automated vetting ({r['raw']['file']}): {verdict}"
            if line not in (signal.scientific_limits or []):
                signal.scientific_limits = [*(signal.scientific_limits or []), line]
        attached += 1
        failed += bool(r["fails"])
    session.add(
        PublishedSnapshot(
            source_name=VETTING_SOURCE,
            snapshot_utc=now,
            commit_sha=sha,
            record_count=attached,
            status="validated",
            validation_metrics={
                "files": files,
                "rows": len(rows),
                "attached": attached,
                "attached_with_failed_tests": failed,
                "license": "CC BY 4.0",
            },
            published_at=now,
        )
    )
    await session.commit()
    return {"rows": len(rows), "attached": attached, "with_failed_tests": failed}
