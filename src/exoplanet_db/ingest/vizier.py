"""VizieR table reads over ASU-TSV, with failover across the official VizieR mirrors.

The ingest used to query TAPVizieR at tapvizier.cds.unistra.fr only. CDS took that host
offline during its November 2026 security incident, and every nightly run from 2026-11-07
lost the TIC and variable-star steps to connect timeouts. TAPVizieR has no mirror, but
plain VizieR (ASU) does: CfA and IDIA serve the same catalogues. Every mirror speaks the
same ASU protocol, so the ingest reads tables that way and tries the next mirror when one
is unreachable, answers 5xx/404, or does not return the columns asked for.

ASU reports problems in-band: an unknown table is an HTTP 200 with an `#INFO Error=` line,
and an unknown column is silently dropped. Both are checked before any row is yielded.

A caller that passes `receipt` gets the provenance of a completed read: the mirror and the
full request URL, the SHA-256 and size of the exact response bytes, the row count, and what
the response's own preamble says about the data (catalogue title and version, publication
date, citation, licence URI, VizieR's request date).

The response hash never repeats, because VizieR writes the request date, mirror and URL into
the preamble. So the receipt also carries data_sha256 (DATA_SHA256_RULE): a hash of the
lines that are not preamble, which a later re-fetch of the same release reproduces from any
mirror (checked on CfA and IDIA, 2026-12-08). verify_request does that re-fetch.

A caller that passes `spool` (ingest.archive.RawSpool) also gets the exact response bytes
of the mirror that served the read, for archiving.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any
from urllib.parse import parse_qsl, urlsplit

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


DATA_SHA256_RULE = (
    "SHA-256 over the response lines that are not blank and do not start with '#' (column "
    "header, units, dashes and data rows; the dated preamble is left out), each ended by LF "
    "with any CR dropped. Same as: grep -v '^#' | grep -v '^[[:space:]]*$' | sha256sum"
)


def _data_line(line: bytes) -> bool:
    return bool(line.strip()) and not line.startswith(b"#")


def data_sha256(raw: bytes) -> str:
    """data_sha256 of a whole response (an archived object, say); see DATA_SHA256_RULE."""
    digest = hashlib.sha256()
    for line in raw.split(b"\n"):
        if _data_line(line):
            digest.update(line.rstrip(b"\r") + b"\n")
    return digest.hexdigest()


class _Body:
    """Lines of a streamed response, hashing the exact bytes and the data lines as they arrive.

    Lines are split on LF in bytes (VizieR answers in UTF-8 or ASCII, where LF never sits
    inside a character) and decoded one at a time."""

    def __init__(self, resp: httpx.Response, spool: Any = None) -> None:
        self.resp = resp
        self.sha256 = hashlib.sha256()
        self.data_sha256 = hashlib.sha256()
        self.bytes = 0
        self.spool = spool
        self.encoding = resp.encoding or "utf-8"

    def _line(self, raw: bytes) -> str:
        raw = raw.removesuffix(b"\r")
        if _data_line(raw):
            self.data_sha256.update(raw + b"\n")
        return raw.decode(self.encoding, errors="replace")

    async def lines(self) -> AsyncIterator[str]:
        pending = b""
        async for chunk in self.resp.aiter_bytes():
            self.sha256.update(chunk)
            self.bytes += len(chunk)
            if self.spool is not None:
                self.spool.write(chunk)
            pending += chunk
            *complete, pending = pending.split(b"\n")
            for line in complete:
                yield self._line(line)
        if pending:
            yield self._line(pending)


async def stream_rows(
    client: httpx.AsyncClient,
    table: str,
    columns: Sequence[str],
    constraints: dict[str, str] | None = None,
    mirrors: Sequence[str] = MIRRORS,
    receipt: dict[str, Any] | None = None,
    spool: Any = None,
) -> AsyncIterator[dict[str, str]]:
    """Yield rows of `table` (values stripped) from the first mirror that serves it.

    Failover happens only before the first row: once rows flow, an error is raised so the
    caller can roll back what it inserted and retry the whole read. `receipt`, if given, is
    filled in once the whole response has been read (see the module docstring). `spool`,
    if given, is restarted for each mirror tried and ends up holding the serving mirror's
    exact response bytes.
    """
    params = _params(table, columns, constraints or {})
    errors: list[str] = []
    for base in mirrors:
        host = urlsplit(base).hostname
        started = False
        rows = 0
        try:
            async with client.stream("GET", base + ASU_PATH, params=params) as resp:
                resp.raise_for_status()
                if spool is not None:
                    spool.begin()
                body = _Body(resp, spool)
                lines = body.lines()
                meta: dict[str, str] = {}
                header = await _read_header(lines, table, columns, meta)
                logger.info("VizieR %s from %s", table, host)
                if header is not None:
                    async for line in lines:
                        if line.startswith(_ERROR_PREFIXES):  # e.g. a server-side timeout
                            raise VizierError(f"{table}: {line.split('=', 1)[1].strip()}")
                        if not line.strip() or line.startswith("#"):
                            continue
                        started = True
                        rows += 1
                        yield dict(zip(header, (v.strip() for v in line.split("\t")), strict=False))
                else:  # the table exists and no row matched; read the rest for the hash
                    async for _ in lines:
                        pass
                if receipt is not None:
                    receipt.update(
                        {
                            "protocol": "ASU-TSV",
                            "mirror": host,
                            "url": str(resp.url),
                            "constraints": dict(constraints or {}),
                            "rows": rows,
                            "response_sha256": body.sha256.hexdigest(),
                            "response_bytes": body.bytes,
                            "data_sha256": body.data_sha256.hexdigest(),
                            **meta,
                        }
                    )
                return
        except (httpx.TransportError, httpx.HTTPStatusError, VizierError) as exc:
            if started:
                raise
            errors.append(f"{host}: {exc!r}")
            logger.warning("VizieR mirror %s failed for %s: %r", host, table, exc)
    raise VizierUnavailable(f"no VizieR mirror served {table}: {'; '.join(errors)}")


# Preamble facts kept in a receipt: `#INFO key=value` lines and the `#Title:` lines
_META_KEYS = {
    "request_date": "request_date",
    "publication_date": "publication_date",
    "cites": "cites",
    "rights_uri": "rights_uri",
    "reference_url": "reference_url",
    "server_software": "server_software",
}


def _preamble_fact(line: str, meta: dict[str, str]) -> None:
    if line.startswith("#INFO"):
        parts = line.split("\t")
        if len(parts) > 1 and "=" in parts[1]:
            key, value = parts[1].split("=", 1)
            if key.strip() in _META_KEYS:
                meta[_META_KEYS[key.strip()]] = value.strip()
    elif line.startswith("#Title:"):
        # the resource title first, then the table's own (which carries VSX's version)
        meta["table_title" if "resource_title" in meta else "resource_title"] = line[7:].strip()


async def _read_header(
    lines: AsyncIterator[str],
    table: str,
    columns: Sequence[str],
    meta: dict[str, str] | None = None,
) -> list[str] | None:
    """Consume the preamble through the dashes line under the header; return the header.

    None means an empty result: ASU then sends the table's description and no header."""
    header: list[str] | None = None
    described = False
    meta = {} if meta is None else meta
    async for line in lines:
        if line.startswith("#"):
            if line.startswith(_ERROR_PREFIXES):
                raise VizierError(f"{table}: {line.split('=', 1)[1].strip()}")
            described = described or line.startswith("#Table")
            _preamble_fact(line, meta)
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


def _query(url: str) -> tuple[str, list[str], dict[str, str]]:
    """Table, columns and constraints of an ASU request URL."""
    params = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    table = params.pop("-source")
    columns = params.pop("-out").split(",")
    params.pop("-out.max", None)
    return table, columns, params


async def verify_request(
    client: httpx.AsyncClient, request: dict[str, Any], mirrors: Sequence[str] = MIRRORS
) -> dict[str, Any]:
    """Re-run one recorded request (from any mirror) and compare its data_sha256.

    Meaningful for the fixed releases; a VSX request matches only until VizieR replaces
    B/vsx, which is why VSX responses are archived instead (ingest.archive)."""
    table, columns, constraints = _query(request["url"])
    receipt: dict[str, Any] = {}
    async for _ in stream_rows(client, table, columns, constraints, mirrors, receipt=receipt):
        pass
    return {
        "url": request["url"],
        "mirror": receipt["mirror"],
        "rows": receipt["rows"],
        "data_sha256": receipt["data_sha256"],
        "recorded_data_sha256": request.get("data_sha256"),
        "match": receipt["data_sha256"] == request.get("data_sha256"),
    }
