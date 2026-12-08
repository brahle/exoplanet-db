"""Decision 68be9ea3 (option B): VSX responses are archived as exact bytes; every receipt
also carries data_sha256, a hash of the data rows alone, so a fixed release can be checked
by re-fetching it.

Fixtures are real vizier.cfa.harvard.edu ASU-TSV answers (see test_vsx_provenance and
test_gaia_eb). Object storage is a MockTransport that keeps what was PUT.
"""

from __future__ import annotations

import gzip
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import exoplanet_db.ingest.variables as ingest
from exoplanet_db.ingest import archive, vizier
from exoplanet_db.models import Base, PublishedSnapshot, VariableStar

FIXTURES = Path(__file__).parents[1] / "fixtures"
VSX = (FIXTURES / "vizier_b_vsx_tic117942905.tsv").read_bytes()
GAIA = (FIXTURES / "vizier_i358_veb_tic117942905.tsv").read_bytes()
VSX_EMPTY = (
    b"#Table\tB_vsx_vsx:\n#Name: B/vsx/vsx\n#Title: Variable Star indeX, Version 2026-10-18\n"
)
GAIA_EMPTY = b"#Table\tI_358_veb:\n#Name: I/358/veb\n#Title: Properties of the eclipsing binaries\n"
BAND = ">=-20.0&<-15.0"
ENDPOINT = "http://minio.test:9000"
CFG = archive.ArchiveConfig(ENDPOINT, "exo-raw", "AKIDEXAMPLE", "secret-example")


def _shell_data_sha256(raw: bytes) -> str:
    """The documented rule, the same as `grep -v '^#' | grep -v '^[[:space:]]*$' | sha256sum`."""
    keep = [ln for ln in raw.split(b"\n") if ln.strip() and not ln.startswith(b"#")]
    return hashlib.sha256(b"".join(ln.rstrip(b"\r") + b"\n" for ln in keep)).hexdigest()


def _redated(
    raw: bytes, when: str = "2027-01-06T03:31:07", host: str = "vizier.idia.ac.za"
) -> bytes:
    """The same answer as VizieR would give it on another day from another mirror."""
    out = []
    for ln in raw.split(b"\n"):
        if ln.startswith(b"#INFO\trequest_date="):
            ln = b"#INFO\trequest_date=" + when.encode() + b"\t  Query execution date"
        elif ln.startswith(b"#    Date:"):
            ln = b"#    Date: " + when.encode() + b" [V7.6.1]"
        ln = ln.replace(b"vizier.cfa.harvard.edu", host.encode())
        out.append(ln)
    return b"\n".join(out)


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class Store:
    """VizieR on every mirror host, plus an S3 endpoint that keeps PUT objects."""

    def __init__(self, s3_status=(200,), vsx=VSX):
        self.objects: dict[str, bytes] = {}
        self.puts: list[httpx.Request] = []
        self.s3_status = list(s3_status)
        self.vsx = vsx

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "minio.test":
            self.puts.append(request)
            status = self.s3_status.pop(0) if len(self.s3_status) > 1 else self.s3_status[0]
            if status == 200:
                self.objects[request.url.path] = request.content
                return httpx.Response(200, headers={"ETag": '"abc"'})
            return httpx.Response(status, text="<Error><Code>AccessDenied</Code></Error>")
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        if q["-source"] == "B/vsx/vsx":
            hit = q.get("Period") == ">0" and q.get("DEJ2000") == BAND
            return httpx.Response(200, content=self.vsx if hit else VSX_EMPTY)
        if q["-source"] == "I/358/veb":
            return httpx.Response(200, content=GAIA if q.get("DE_ICRS") == BAND else GAIA_EMPTY)
        raise AssertionError(q)


async def _load(session, catalogue, handler, monkeypatch, cfg=CFG):
    monkeypatch.setattr(ingest, "RETRY_PAUSE_S", 0.0)
    monkeypatch.setattr(archive, "RETRY_PAUSE_S", 0.0)
    monkeypatch.setattr(archive.ArchiveConfig, "from_env", classmethod(lambda cls, env=None: cfg))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await ingest.load_catalogue(session, catalogue, client)


async def _metrics(session) -> dict:
    snap = (await session.execute(select(PublishedSnapshot))).scalars().all()[-1]
    return snap.validation_metrics


# --- data_sha256 -------------------------------------------------------------------------


async def _receipt(raw: bytes, columns, table="B/vsx/vsx") -> dict:
    receipt: dict = {}

    def handler(request):
        return httpx.Response(200, content=raw)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async for _ in vizier.stream_rows(
            client, table, columns, {}, mirrors=("https://a.example",), receipt=receipt
        ):
            pass
    return receipt


VSX_COLUMNS = ingest.SPECS["vsx"][1]


async def test_data_hash_follows_the_documented_rule_and_ignores_the_dated_preamble():
    first = await _receipt(VSX, VSX_COLUMNS)
    later = await _receipt(_redated(VSX), VSX_COLUMNS)
    assert first["data_sha256"] == _shell_data_sha256(VSX) == vizier.data_sha256(VSX)
    assert first["response_sha256"] == hashlib.sha256(VSX).hexdigest()
    # a re-fetch on another day from another mirror: same data, different bytes
    assert later["response_sha256"] != first["response_sha256"]
    assert later["data_sha256"] == first["data_sha256"]
    assert later["rows"] == first["rows"] > 0


async def test_data_hash_sees_any_change_in_a_data_row():
    lines = VSX.split(b"\n")
    i = next(i for i, ln in enumerate(lines) if b"3835360" in ln)
    lines[i] = lines[i].replace(b"3835360", b"3835361")
    changed = await _receipt(b"\n".join(lines), VSX_COLUMNS)
    assert changed["data_sha256"] != (await _receipt(VSX, VSX_COLUMNS))["data_sha256"]


async def test_data_hash_of_an_empty_result_and_crlf_lines():
    empty = await _receipt(VSX_EMPTY, VSX_COLUMNS)
    assert empty["rows"] == 0 and empty["data_sha256"] == hashlib.sha256(b"").hexdigest()
    crlf = await _receipt(VSX.replace(b"\n", b"\r\n"), VSX_COLUMNS)
    assert crlf["data_sha256"] == vizier.data_sha256(VSX)


async def test_receipt_rechecks_against_a_refetch(monkeypatch):
    """verify_request re-reads the receipt's query (any mirror) and compares data hashes."""
    receipt = await _receipt(VSX, VSX_COLUMNS)
    receipt["url"] = (
        "https://vizier.cfa.harvard.edu/viz-bin/asu-tsv?-source=B/vsx/vsx"
        "&-out=" + ",".join(VSX_COLUMNS) + "&-out.max=unlimited&Period=%3E0"
    )
    seen = []

    def same(request):
        seen.append(request)
        return httpx.Response(200, content=_redated(VSX))

    async with httpx.AsyncClient(transport=httpx.MockTransport(same)) as client:
        ok = await vizier.verify_request(client, receipt, mirrors=("https://b.example",))
    assert ok["match"] is True and ok["rows"] == receipt["rows"]
    q = parse_qs(urlsplit(str(seen[0].url)).query)
    assert q["-source"] == ["B/vsx/vsx"] and q["Period"] == [">0"]
    assert seen[0].url.host == "b.example"

    def changed(request):
        return httpx.Response(200, content=VSX.replace(b"3835360", b"3835361"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(changed)) as client:
        bad = await vizier.verify_request(client, receipt, mirrors=("https://b.example",))
    assert bad["match"] is False and bad["data_sha256"] != receipt["data_sha256"]


async def test_fixed_release_receipts_carry_the_data_hash_and_are_not_archived(
    factory, monkeypatch
):
    store = Store()
    async with factory() as s:
        assert await _load(s, "gaia_dr3_eb", store, monkeypatch) == 1
        m = await _metrics(s)
    assert store.puts == []  # archive configured, but Gaia DR3 is a fixed release
    hit = [r for r in m["requests"] if r["constraints"]["DE_ICRS"] == BAND]
    assert hit[0]["data_sha256"] == _shell_data_sha256(GAIA)
    assert all(r["data_sha256"] and r["archive"] is None for r in m["requests"])
    assert m["raw_archive"]["status"] == "not_archived"
    assert "re-fetch" in m["raw_archive"]["reason"]
    assert "grep -v '^#'" in m["data_sha256_rule"]


# --- VSX archive -------------------------------------------------------------------------


async def test_vsx_responses_are_archived_byte_for_byte(factory, monkeypatch):
    store = Store()
    async with factory() as s:
        assert await _load(s, "vsx", store, monkeypatch) > 0
        m = await _metrics(s)
    assert m["raw_archive"]["status"] == "archived"
    assert m["raw_archive"]["bucket"] == "exo-raw"
    assert "secret" not in str(m) and "AKIDEXAMPLE" not in str(m)
    # one PUT per request, empty bands included (the mock's empty answers are identical,
    # so their content-addressed keys coincide)
    assert len(store.puts) == len(m["requests"]) == 72
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    for r in m["requests"]:
        a = r["archive"]
        assert a["key"] == f"vizier/B_vsx_vsx/{day}/{r['response_sha256']}.tsv.gz"
        stored = store.objects[f"/exo-raw/{a['key']}"]
        raw = gzip.decompress(stored)
        assert hashlib.sha256(raw).hexdigest() == r["response_sha256"]
        assert len(raw) == r["response_bytes"]
        assert a["sha256"] == hashlib.sha256(stored).hexdigest() and a["bytes"] == len(stored)
    hit = next(r for r in m["requests"] if r["rows"])
    assert gzip.decompress(store.objects[f"/exo-raw/{hit['archive']['key']}"]) == VSX
    put = store.puts[0]
    auth = put.headers["authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-east-1/s3/aws4_request" in auth
    assert put.headers["x-amz-content-sha256"] == hashlib.sha256(put.content).hexdigest()


async def test_gzip_is_deterministic():
    one, two = archive.RawSpool(), archive.RawSpool()
    for spool in (one, two):
        spool.begin()
        spool.write(VSX[:1000])
        spool.write(VSX[1000:])
    assert one.finish() == two.finish()


async def test_only_the_serving_mirrors_bytes_are_archived(factory, monkeypatch):
    """A mirror that answers with an error page before any row must not leak into the object."""
    store = Store()

    def handler(request):  # CDS answers first, with an in-band error
        if request.url.host == "vizier.cds.unistra.fr":
            return httpx.Response(200, content=b"#INFO\tError=service unavailable\n")
        return store(request)

    async with factory() as s:
        await _load(s, "vsx", handler, monkeypatch)
        m = await _metrics(s)
    hit = next(r for r in m["requests"] if r["rows"])
    assert hit["mirror"] == "vizier.cfa.harvard.edu"
    assert gzip.decompress(store.objects[f"/exo-raw/{hit['archive']['key']}"]) == VSX


async def test_vsx_without_archive_config_loads_and_says_so(factory, monkeypatch):
    store = Store()
    async with factory() as s:
        assert await _load(s, "vsx", store, monkeypatch, cfg=None) > 0
        m = await _metrics(s)
    assert store.puts == []
    assert m["raw_archive"]["status"] == "not_configured"
    assert all(r["archive"] is None and r["data_sha256"] for r in m["requests"])


async def test_failed_upload_fails_the_load_and_keeps_the_previous_one(factory, monkeypatch):
    async with factory() as s:
        await _load(s, "vsx", Store(), monkeypatch)
        before = (await s.execute(select(func.count(VariableStar.id)))).scalar()
        (first,) = (await s.execute(select(PublishedSnapshot))).scalars().all()
        denied = Store(s3_status=(403,))
        with pytest.raises(archive.ArchiveError):
            await _load(s, "vsx", denied, monkeypatch)
        assert len(denied.puts) == 1  # a 403 is not retried
        assert (await s.execute(select(func.count(VariableStar.id)))).scalar() == before
        assert [x.id for x in (await s.execute(select(PublishedSnapshot))).scalars()] == [first.id]


async def test_server_errors_are_retried():
    sleeps = []

    async def sleep(s):
        sleeps.append(s)

    store = Store(s3_status=(503, 500, 200))
    async with httpx.AsyncClient(transport=httpx.MockTransport(store)) as client:
        out = await archive.put_object(client, CFG, "k/x.tsv.gz", b"abc", sleep=sleep)
    assert (
        out["attempt"] == 3 and len(sleeps) == 2 and store.objects["/exo-raw/k/x.tsv.gz"] == b"abc"
    )


# --- configuration and signing -----------------------------------------------------------


def test_config_from_env():
    assert archive.ArchiveConfig.from_env({}) is None
    with pytest.raises(ValueError, match="RAW_ARCHIVE_S3_SECRET_KEY"):
        archive.ArchiveConfig.from_env(
            {
                "RAW_ARCHIVE_S3_ENDPOINT": ENDPOINT,
                "RAW_ARCHIVE_S3_BUCKET": "b",
                "RAW_ARCHIVE_S3_ACCESS_KEY": "a",
            }
        )
    cfg = archive.ArchiveConfig.from_env(
        {
            "RAW_ARCHIVE_S3_ENDPOINT": ENDPOINT + "/",
            "RAW_ARCHIVE_S3_BUCKET": "b",
            "RAW_ARCHIVE_S3_ACCESS_KEY": "a",
            "RAW_ARCHIVE_S3_SECRET_KEY": "s",
        }
    )
    assert cfg.endpoint == ENDPOINT and cfg.region == "us-east-1" and cfg.prefix == "vizier"
    assert "'s'" not in repr(cfg) and "'a'" not in repr(cfg)  # credentials stay out of logs


def test_sigv4_matches_the_aws_s3_documentation_example():
    """GET Object example from the AWS S3 SigV4 documentation (header-based auth)."""
    empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    auth = archive.sigv4_authorization(
        "GET",
        "https://examplebucket.s3.amazonaws.com/test.txt",
        {
            "host": "examplebucket.s3.amazonaws.com",
            "range": "bytes=0-9",
            "x-amz-content-sha256": empty,
            "x-amz-date": "20130524T000000Z",
        },
        empty,
        "AKIAIOSFODNN7EXAMPLE",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "us-east-1",
        "20130524T000000Z",
    )
    assert auth == (
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_sigv4_put_matches_botocore():
    """The PutObject this module sends, signed by botocore 1.43.103 (S3SigV4Auth) for the
    same request; pins path-style URL, metadata header and payload hash handling."""
    body = b"exoplanet-db archive test body\n"
    sha = hashlib.sha256(body).hexdigest()
    url = "http://minio.minio.svc.cluster.local:9000/exo-raw/vizier/B_vsx_vsx/2026-12-08/abc.tsv.gz"
    auth = archive.sigv4_authorization(
        "PUT",
        url,
        {
            "host": "minio.minio.svc.cluster.local:9000",
            "content-type": "application/gzip",
            "x-amz-content-sha256": sha,
            "x-amz-date": "20261208T000042Z",
            "x-amz-meta-response-sha256": "abc",
        },
        sha,
        "AKIDEXAMPLE",
        "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
        "us-east-1",
        "20261208T000042Z",
    )
    assert auth.endswith(
        "Signature=2e851e1090c09fd328af710e66b3661e58b473bf65006dd7f6e9625a55d8d7cd"
    )
