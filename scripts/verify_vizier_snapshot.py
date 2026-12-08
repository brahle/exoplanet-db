"""Re-fetch the VizieR requests of one variable-catalogue load and compare data_sha256.

Usage:

    uv run python scripts/verify_vizier_snapshot.py <snapshot.json | https://.../v1/snapshots/ID>

The snapshot is the JSON that /v1/snapshots/{id} serves. Each recorded request is run again
(any mirror) and its data rows hashed as ingest.vizier.DATA_SHA256_RULE says. For a fixed
release (Gaia DR3, TESS EB, T10K) every request should match. A VSX request matches only
until VizieR replaces B/vsx; its past input is the archived object named in the receipt.
Loads made before v0.1.42 recorded no data_sha256 and are reported as unverifiable.
Exits non-zero on any mismatch.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

from exoplanet_db.ingest import vizier


async def main(source: str) -> int:
    async with httpx.AsyncClient(timeout=vizier.TIMEOUT) as client:
        if source.startswith(("http://", "https://")):
            snapshot = (await client.get(source)).raise_for_status().json()
        else:
            snapshot = json.loads(Path(source).read_text())
        metrics = snapshot.get("validation_metrics") or snapshot
        requests = metrics.get("requests") or []
        bad = 0
        for request in requests:
            if not request.get("data_sha256"):
                print(f"UNVERIFIABLE (no data_sha256 recorded) {request.get('url')}")
                continue
            out = await vizier.verify_request(client, request)
            bad += not out["match"]
            status = "OK" if out["match"] else "MISMATCH"
            print(f"{status} rows={out['rows']} mirror={out['mirror']} {out['url']}")
    print(f"{len(requests)} requests, {bad} mismatched")
    return 1 if bad else 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sys.exit(asyncio.run(main(sys.argv[1])))
