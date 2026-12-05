"""VizieR table reads over ASU-TSV, with failover across the official VizieR mirrors.

The ingest used to query TAPVizieR at tapvizier.cds.unistra.fr only. CDS took that host
offline during its November 2026 security incident, and every nightly run from 2026-11-07
lost the TIC and variable-star steps to connect timeouts. TAPVizieR has no mirror, but
plain VizieR (ASU) does: CfA and IDIA serve the same catalogues. Every mirror speaks the
same ASU protocol, so the ingest reads tables that way and tries the next mirror when one
is unreachable, answers 5xx/404, or does not return the columns asked for.

ASU reports problems in-band: an unknown table is an HTTP 200 with an `#INFO Error=` line,
and an unknown column is silently dropped. Both are checked before any row is yielded.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

# CDS first; the mirrors CDS lists at https://cds.unistra.fr/ (NAOJ and China-VO are
# left out: they do not carry the large catalogues and NAOJ is unreachable from marica).
MIRRORS: tuple[str, ...] = (
    "https://vizier.cds.unistra.fr",
    "https://vizier.cfa.harvard.edu",
    "https://vizier.idia.ac.za",
)
ASU_PATH = "/viz-bin/asu-tsv"
# A dead host should cost seconds, not the whole read timeout, before the next mirror.
TIMEOUT = httpx.Timeout(600.0, connect=15.0)
_ERROR_PREFIXES = ("#INFO\tError=", "#INFO Error=")


class VizierError(RuntimeError):
    """A mirror answered, but not with the table asked for."""


class VizierUnavailable(httpx.TransportError):
    """No mirror could serve the request. A TransportError, so callers retry it."""


def _params(table: str, columns: Sequence[str], constraints: dict[str, str]) -> dict[str, str]:
    return {
        "-source": table,
        "-out": ",".join(columns),
        "-out.max": "unlimited",
        **constraints,
    }


async def stream_rows(
    client: httpx.AsyncClient,
    table: str,
    columns: Sequence[str],
    constraints: dict[str, str] | None = None,
    mirrors: Sequence[str] = MIRRORS,
) -> AsyncIterator[dict[str, str]]:
    """Yield rows of `table` (values stripped) from the first mirror that serves it.

    Failover happens only before the first row: once rows flow, an error is raised so the
    caller can roll back what it inserted and retry the whole read.
    """
    params = _params(table, columns, constraints or {})
    errors: list[str] = []
    for base in mirrors:
        host = urlsplit(base).hostname
        started = False
        try:
            async with client.stream("GET", base + ASU_PATH, params=params) as resp:
                resp.raise_for_status()
                lines = resp.aiter_lines()
                header = await _read_header(lines, table, columns)
                logger.info("VizieR %s from %s", table, host)
                if header is None:
                    return  # the table exists and no row matched
                async for line in lines:
                    if line.startswith(_ERROR_PREFIXES):  # e.g. a server-side timeout
                        raise VizierError(f"{table}: {line.split('=', 1)[1].strip()}")
                    if not line.strip() or line.startswith("#"):
                        continue
                    started = True
                    yield dict(zip(header, (v.strip() for v in line.split("\t")), strict=False))
                return
        except (httpx.TransportError, httpx.HTTPStatusError, VizierError) as exc:
            if started:
                raise
            errors.append(f"{host}: {exc!r}")
            logger.warning("VizieR mirror %s failed for %s: %r", host, table, exc)
    raise VizierUnavailable(f"no VizieR mirror served {table}: {'; '.join(errors)}")


async def _read_header(
    lines: AsyncIterator[str], table: str, columns: Sequence[str]
) -> list[str] | None:
    """Consume the preamble through the dashes line under the header; return the header.

    None means an empty result: ASU then sends the table's description and no header."""
    header: list[str] | None = None
    described = False
    async for line in lines:
        if line.startswith("#"):
            if line.startswith(_ERROR_PREFIXES):
                raise VizierError(f"{table}: {line.split('=', 1)[1].strip()}")
            described = described or line.startswith("#Table")
            continue
        if header is None:
            if not line.strip():
                continue
            header = [h.strip() for h in line.split("\t")]
            if header != list(columns):
                raise VizierError(f"{table}: asked for columns {list(columns)}, got {header}")
        elif line.strip() and set(line) <= {"-", "\t", " "}:
            return header  # the units line (often blank) sits between header and dashes
    if header is None and described:
        return None
    raise VizierError(f"{table}: response had no table")
