"""VizieR mirror failover (ASU-TSV) and MAST TIC lookups, against canned HTTP responses."""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest

from exoplanet_db.ingest import common, vizier

MIRRORS = ("https://a.example", "https://b.example", "https://c.example")

# Shape of a real vizier.cfa.harvard.edu answer, trimmed: preamble, header, units, dashes
TSV = (
    "#\n#   VizieR Astronomical Server vizier.cfa.harvard.edu\n#\n"
    "#Column\tTIC\t(A10)\tTIC id\n"
    "TIC\tRAJ2000\tPer\n"
    " \tdeg\td\n"
    "----------\t---------\t-------\n"
    "0185259483\t175.1082987591\t  0.3105640\n"
    "0307990280\t129.2359834347\t  2.3159117\n"
    "\n"
)
COLUMNS = ("TIC", "RAJ2000", "Per")


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _read(handler, columns=COLUMNS, constraints=None):
    async with _client(handler) as client:
        return [
            r
            async for r in vizier.stream_rows(
                client, "J/ApJS/258/16/tess-ebs", columns, constraints, mirrors=MIRRORS
            )
        ]


async def test_fails_over_past_dead_and_404_mirrors():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "a.example":
            raise httpx.ConnectTimeout("timed out", request=request)
        if request.url.host == "b.example":
            return httpx.Response(404, text="<html>Page unavailable</html>")
        assert request.url.path == "/viz-bin/asu-tsv"
        assert request.url.params["-out"] == "TIC,RAJ2000,Per"
        assert request.url.params["-out.max"] == "unlimited"
        assert request.url.params["DEJ2000"] == ">=0.0&<5.0"
        return httpx.Response(200, text=TSV)

    rows = await _read(handler, constraints={"DEJ2000": ">=0.0&<5.0"})
    assert seen == ["a.example", "b.example", "c.example"]
    assert rows == [
        {"TIC": "0185259483", "RAJ2000": "175.1082987591", "Per": "0.3105640"},
        {"TIC": "0307990280", "RAJ2000": "129.2359834347", "Per": "2.3159117"},
    ]


async def test_blank_units_line_does_not_eat_the_first_row():
    body = "TIC\n\n--------\n  399757\n 2536602\n"
    rows = await _read(lambda r: httpx.Response(200, text=body), columns=("TIC",))
    assert rows == [{"TIC": "399757"}, {"TIC": "2536602"}]


async def test_empty_result_is_zero_rows_but_a_cut_off_response_is_not():
    empty = "#Table\tI_358_veb:\n#Name: I/358/veb\n#Column\tSource\t(I19)\tid\n"
    assert await _read(lambda r: httpx.Response(200, text=empty), columns=("TIC",)) == []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a.example":  # no table description, no header
            return httpx.Response(200, text="#\n#   VizieR Astronomical Server\n")
        if request.url.host == "b.example":  # header but the response ends before the dashes
            return httpx.Response(200, text="#Table\tX:\nTIC\tRAJ2000\tPer\n")
        return httpx.Response(200, text=TSV)

    assert len(await _read(handler)) == 2


async def test_in_band_error_and_dropped_column_fail_over():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a.example":  # unknown table: HTTP 200 with an #INFO Error
            return httpx.Response(200, text="#INFO\tError=Table or Catalog not found: X\n")
        if request.url.host == "b.example":  # unknown column: silently left out
            return httpx.Response(200, text="TIC\tRAJ2000\n \tdeg\n---\t---\n1\t2\n")
        return httpx.Response(200, text=TSV)

    assert len(await _read(handler)) == 2


async def test_all_mirrors_down_is_a_retryable_transport_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed", request=request)

    with pytest.raises(vizier.VizierUnavailable, match="a.example.*b.example.*c.example"):
        await _read(handler)
    assert issubclass(vizier.VizierUnavailable, httpx.TransportError)


async def test_error_after_rows_is_raised_not_failed_over():
    """Rows already handed out cannot be taken back, so the caller must retry the read."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(200, text=TSV + "#INFO\tError=timeout after 600 s\n")

    with pytest.raises(vizier.VizierError, match="timeout"):
        await _read(handler)
    assert seen == ["a.example"]


def _mast_row(tic: int) -> dict:
    return {
        "ID": tic,
        "ra": 175.108298759065,
        "dec": -6.10253019588716,
        "Tmag": 10.9183,
        "Vmag": 11.448,
        "Teff": 5419,
        "rad": 0.857868,
        "mass": None,
        "GAIA": "3593483417260319744",
        "pmRA": 5.76498,
        "pmDEC": -10.3473,
    }


def _mast_ok(request: httpx.Request) -> httpx.Response:
    req = json.loads(parse_qs(request.content.decode())["request"][0])
    assert req["service"] == "Mast.Catalogs.Filtered.Tic"
    ids = req["params"]["filters"][0]["values"]
    rows = [_mast_row(int(i)) for i in ids]
    paging = {"rowsFiltered": len(rows), "rowsTotal": len(rows)}
    return httpx.Response(200, json={"status": "COMPLETE", "data": rows, "paging": paging})


async def test_tic_rows_from_mast_retry_5xx_and_timeouts():
    calls, pauses = [], []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectTimeout("", request=request)
        if len(calls) == 2:
            return httpx.Response(503)
        return _mast_ok(request)

    async def sleep(seconds):
        pauses.append(seconds)

    rows = await common.fetch_tic_rows(
        ["185259483", "TIC x", ""], sleep=sleep, transport=httpx.MockTransport(handler)
    )
    assert pauses == [common.TIC_RETRY_PAUSE_S, 2 * common.TIC_RETRY_PAUSE_S]
    assert rows == {
        "185259483": {
            "ra_deg": 175.108298759065,
            "dec_deg": -6.10253019588716,
            "tess_mag": 10.9183,
            "v_mag": 11.448,
            "teff_k": 5419.0,
            "radius_rsun": 0.857868,
            "mass_msun": None,
            "gaia_dr2_id": "3593483417260319744",
            "pm_ra_mas_yr": 5.76498,
            "pm_dec_mas_yr": -10.3473,
        }
    }


async def test_tic_rows_batches_ids():
    batches = []

    def handler(request: httpx.Request) -> httpx.Response:
        req = json.loads(parse_qs(request.content.decode())["request"][0])
        batches.append(len(req["params"]["filters"][0]["values"]))
        return _mast_ok(request)

    ids = [str(i) for i in range(1, common.TIC_BATCH + 2)]
    rows = await common.fetch_tic_rows(ids, transport=httpx.MockTransport(handler))
    assert batches == [common.TIC_BATCH, 1] and len(rows) == len(ids)


async def test_tic_4xx_and_incomplete_status_are_not_masked():
    async def sleep(seconds):
        pass

    def bad_request(request):
        return httpx.Response(400, text="bad request")

    with pytest.raises(httpx.HTTPStatusError):
        await common.fetch_tic_rows(["1"], sleep=sleep, transport=httpx.MockTransport(bad_request))

    def error(request):
        return httpx.Response(200, json={"status": "ERROR", "msg": "Request failed."})

    with pytest.raises(ValueError, match="ERROR"):
        await common.fetch_tic_rows(["1"], sleep=sleep, transport=httpx.MockTransport(error))
