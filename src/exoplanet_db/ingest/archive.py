"""Raw-response archive for the one VizieR catalogue whose past state cannot be fetched again.

VizieR replaces B/vsx in place each month and keeps no old versions, so a VSX load is the
only input that is gone once the table changes. Owner decision 68be9ea3 (option B): archive
the exact bytes of every VSX response, gzipped, in S3-compatible object storage (MinIO on
marica); the fixed releases (Gaia DR3, TESS EB, T10K) are not archived, because their
receipts' data_sha256 can be checked against a re-fetch (see ingest.vizier).

Objects are content-addressed, `<prefix>/<table>/<YYYY-MM-DD>/<response_sha256>.tsv.gz`, and
gzipped with a zero mtime, so the same response always makes the same object. The receipt
records bucket, key, size and SHA-256 of the stored object.

Configured from RAW_ARCHIVE_S3_* (see ArchiveConfig.from_env). Unset means no archive, and
the snapshot says so; partly set is an error. Uploads are a single signed PutObject
(AWS Signature V4, path-style), retried a few times; a failed upload fails the load, so the
previous load stays served instead of an unarchived one.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import logging
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

logger = logging.getLogger(__name__)

ENV_PREFIX = "RAW_ARCHIVE_S3_"
_REQUIRED = ("ENDPOINT", "BUCKET", "ACCESS_KEY", "SECRET_KEY")
PUT_ATTEMPTS = 3
RETRY_PAUSE_S = 5.0
CONTENT_TYPE = "application/gzip"


class ArchiveError(RuntimeError):
    """A raw response could not be stored; the load that read it must not commit."""


@dataclass(frozen=True)
class ArchiveConfig:
    endpoint: str
    bucket: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    region: str = "us-east-1"
    prefix: str = "vizier"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ArchiveConfig | None:
        """None when no RAW_ARCHIVE_S3_* variable is set; ValueError when only some are."""
        env = os.environ if env is None else env
        values = {k: (env.get(ENV_PREFIX + k) or "").strip() for k in _REQUIRED}
        if not any(values.values()):
            return None
        missing = [ENV_PREFIX + k for k, v in values.items() if not v]
        if missing:
            raise ValueError(f"raw archive partly configured, missing {', '.join(missing)}")
        return cls(
            endpoint=values["ENDPOINT"].rstrip("/"),
            bucket=values["BUCKET"],
            access_key=values["ACCESS_KEY"],
            secret_key=values["SECRET_KEY"],
            region=(env.get(ENV_PREFIX + "REGION") or "us-east-1").strip(),
            prefix=(env.get(ENV_PREFIX + "PREFIX") or "vizier").strip("/ "),
        )

    def describe(self) -> dict[str, str]:
        """What a snapshot records about where its raw responses went (no credentials)."""
        return {
            "endpoint": self.endpoint,
            "bucket": self.bucket,
            "key_layout": f"{self.prefix}/<table>/<YYYY-MM-DD>/<response_sha256>.tsv.gz",
        }


class RawSpool:
    """Gzips one response's bytes to a temporary file as they stream in.

    begin() starts over, so bytes from a mirror that failed before its first row never end
    up in the archived object."""

    SPOOL_MAX_MEMORY = 16 * 1024 * 1024

    def __init__(self) -> None:
        self._file = tempfile.SpooledTemporaryFile(max_size=self.SPOOL_MAX_MEMORY)
        self._gz: gzip.GzipFile | None = None
        self.raw_bytes = 0

    def begin(self) -> None:
        if self._gz is not None:
            self._gz.close()
        self._file.seek(0)
        self._file.truncate()
        self.raw_bytes = 0
        self._gz = gzip.GzipFile(filename="", mode="wb", fileobj=self._file, mtime=0)

    def write(self, chunk: bytes) -> None:
        if self._gz is None:
            self.begin()
        self._gz.write(chunk)
        self.raw_bytes += len(chunk)

    def finish(self) -> bytes:
        """The complete gzip member."""
        if self._gz is None:
            self.begin()
        self._gz.close()
        self._gz = None
        self._file.seek(0)
        return self._file.read()

    def close(self) -> None:
        if self._gz is not None:
            self._gz.close()
            self._gz = None
        self._file.close()


def object_key(cfg: ArchiveConfig, table: str, response_sha256: str, when: datetime) -> str:
    return f"{cfg.prefix}/{table.replace('/', '_')}/{when:%Y-%m-%d}/{response_sha256}.tsv.gz"


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sigv4_authorization(
    method: str,
    url: str,
    headers: Mapping[str, str],
    payload_sha256: str,
    access_key: str,
    secret_key: str,
    region: str,
    amz_date: str,
    service: str = "s3",
) -> str:
    """Authorization header value for an AWS Signature Version 4 request.

    `headers` are the headers to sign (host and x-amz-date included); the path is used as
    given, already URI-encoded, and the query must be empty or already canonical."""
    parts = urlsplit(url)
    signed = sorted((k.lower().strip(), " ".join(str(v).split())) for k, v in headers.items())
    canonical_headers = "".join(f"{k}:{v}\n" for k, v in signed)
    signed_names = ";".join(k for k, _ in signed)
    canonical_request = "\n".join(
        [
            method,
            parts.path or "/",
            parts.query,
            canonical_headers,
            signed_names,
            payload_sha256,
        ]
    )
    date = amz_date[:8]
    scope = f"{date}/{region}/{service}/aws4_request"
    to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    key = _hmac(("AWS4" + secret_key).encode("utf-8"), date)
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_names}, Signature={signature}"
    )


async def put_object(
    client: httpx.AsyncClient,
    cfg: ArchiveConfig,
    key: str,
    body: bytes,
    metadata: Mapping[str, str] | None = None,
    now: datetime | None = None,
    sleep=None,
) -> dict[str, Any]:
    """Store `body` at `key`; return what the receipt records about the stored object."""
    sleep = sleep or asyncio.sleep
    url = f"{cfg.endpoint}/{quote(cfg.bucket, safe='')}/{quote(key, safe='/')}"
    payload_sha256 = hashlib.sha256(body).hexdigest()
    errors: list[str] = []
    for attempt in range(PUT_ATTEMPTS):
        amz_date = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
        headers = {
            "host": urlsplit(url).netloc,
            "content-type": CONTENT_TYPE,
            "x-amz-content-sha256": payload_sha256,
            "x-amz-date": amz_date,
            **{f"x-amz-meta-{k}": v for k, v in (metadata or {}).items()},
        }
        auth = sigv4_authorization(
            "PUT",
            url,
            headers,
            payload_sha256,
            cfg.access_key,
            cfg.secret_key,
            cfg.region,
            amz_date,
        )
        try:
            resp = await client.put(url, content=body, headers={**headers, "authorization": auth})
            if resp.status_code < 300:
                return {
                    "bucket": cfg.bucket,
                    "key": key,
                    "bytes": len(body),
                    "sha256": payload_sha256,
                    "etag": resp.headers.get("etag", "").strip('"') or None,
                    "attempt": attempt + 1,
                }
            # S3 error bodies are XML with a code and message, never credentials
            errors.append(f"HTTP {resp.status_code}: {resp.text[:300]}")
            if resp.status_code < 500 and resp.status_code not in (408, 429):
                break
        except httpx.TransportError as exc:
            errors.append(repr(exc))
        if attempt < PUT_ATTEMPTS - 1:
            logger.warning("raw archive PUT of %s failed, retrying: %s", key, errors[-1])
            await sleep(RETRY_PAUSE_S * (attempt + 1))
    raise ArchiveError(f"could not archive {key} in {cfg.bucket}: {'; '.join(errors)}")
