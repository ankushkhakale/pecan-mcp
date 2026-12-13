"""Bounded raw output and explicit posterior-file client contracts."""

import asyncio

import httpx
import pytest

from pecan_mcp.client import MAX_FILE_BYTES, MAX_RUN_OUTPUT_BYTES, PecanAPIError, PecanClient


def run(coroutine):
    return asyncio.run(coroutine)


class TrackingStream(httpx.AsyncByteStream):
    def __init__(self, chunks=(), error=None):
        self.chunks = chunks
        self.error = error
        self.consumed = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.consumed += len(chunk)
            yield chunk
        if self.error is not None:
            raise self.error

    async def aclose(self):
        self.closed = True


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    async def sleep(_delay):
        pass

    monkeypatch.setattr("pecan_mcp.client.asyncio.sleep", sleep)


def test_raw_output_exact_encoded_path_and_uncached_bytes():
    seen = []
    streams = []
    payload = b"CDF\x01\x00\xff\x80\n"

    def handle(request):
        seen.append(request)
        stream = TrackingStream([payload])
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            for _ in range(2):
                result = await client.read_run_output_bytes("123", "output data+.nc")
                assert type(result) is bytes
                assert result == payload
            assert not client._cache

    run(scenario())
    assert len(seen) == 2
    assert all(request.method == "GET" for request in seen)
    assert all(request.url.raw_path == b"/api/runs/123/output/output%20data%2B.nc" for request in seen)
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize("method,args", [
    ("read_run_output_bytes", ("../7", "data.nc")),
    ("read_run_output_bytes", (True, "data.nc")),
    ("read_run_output_bytes", ("7", "../data.nc")),
    ("read_run_output_bytes", ("7", "a%2Fb.nc")),
    ("read_posterior", ("../7",)),
    ("read_posterior", ("7", "../data.csv")),
    ("read_posterior", ("7", "a%2Fb.csv")),
    ("read_posterior", ("7", "")),
])
def test_invalid_identifiers_and_filenames_fail_before_http(method, args):
    def handle(_request):
        pytest.fail("Invalid inputs must not reach HTTP")

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(ValueError):
                await getattr(client, method)(*args)

    run(scenario())


@pytest.mark.parametrize("limit", [0, -1, True, False, 1.5, "10", None])
def test_invalid_raw_limit_fails_before_http(limit):
    def handle(_request):
        pytest.fail("Invalid limits must not reach HTTP")

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(ValueError, match="positive integer"):
                await client.read_run_output_bytes("7", "data.nc", max_bytes=limit)

    run(scenario())


def test_raw_default_ten_mib_and_old_text_limit_are_independent():
    payload = b"a" * (MAX_FILE_BYTES + 1)
    streams = []

    def handle(_request):
        stream = TrackingStream([payload])
        streams.append(stream)
        return httpx.Response(200, headers={"content-length": str(len(payload))}, stream=stream)

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            assert await client.read_run_output_bytes("7", "data.nc") == payload
            result = await client.read_file("7", "data.txt")
            assert "1 MiB" in result["notice"]
            with pytest.raises(ValueError, match="1048576"):
                await client.read_file("7", "data.txt", max_bytes=MAX_FILE_BYTES + 1)

    run(scenario())
    assert streams[0].consumed == len(payload)
    assert streams[1].consumed == 0
    assert all(stream.closed for stream in streams)


def test_raw_default_declared_oversize_aborts_before_body():
    stream = TrackingStream([b"private body"])

    async def scenario():
        transport = httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"content-length": str(MAX_RUN_OUTPUT_BYTES + 1)}, stream=stream,
        ))
        async with PecanClient(transport=transport) as client:
            with pytest.raises(PecanAPIError, match="byte limit") as error:
                await client.read_run_output_bytes("7", "data.nc")
            assert "private" not in str(error.value)

    run(scenario())
    assert stream.consumed == 0
    assert stream.closed


@pytest.mark.parametrize("headers", [{}, {"content-length": "2"}, {"content-length": "invalid"}])
def test_raw_stream_limit_uses_actual_bytes_and_one_sentinel(headers):
    stream = TrackingStream([b"x"] * 100)

    async def scenario():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, headers=headers, stream=stream))
        async with PecanClient(transport=transport) as client:
            with pytest.raises(PecanAPIError, match="byte limit"):
                await client.read_run_output_bytes("7", "data.nc", max_bytes=8)

    run(scenario())
    assert stream.consumed == 9
    assert stream.closed


@pytest.mark.parametrize("payload", [b"", b"12345678"])
def test_raw_empty_and_exact_limit_without_content_length(payload):
    stream = TrackingStream([payload])

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream),
        )) as client:
            assert await client.read_run_output_bytes("7", "data.nc", max_bytes=8) == payload

    run(scenario())
    assert stream.closed


def test_raw_larger_requested_limit_allows_previously_rejected_content():
    payload = b"x" * (MAX_RUN_OUTPUT_BYTES + 1)
    streams = []

    def handle(_request):
        stream = TrackingStream([payload])
        streams.append(stream)
        return httpx.Response(200, headers={"content-length": str(len(payload))}, stream=stream)

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(PecanAPIError):
                await client.read_run_output_bytes("7", "data.nc")
            assert await client.read_run_output_bytes("7", "data.nc", len(payload)) == payload

    run(scenario())
    assert streams[0].consumed == 0
    assert streams[1].consumed == len(payload)
    assert all(stream.closed for stream in streams)


def test_raw_header_and_stream_failures_share_three_attempts_and_fresh_buffer():
    seen = []
    streams = [
        TrackingStream([b"private unavailable"]),
        TrackingStream([b"discard me"], httpx.ReadTimeout("private timeout")),
        TrackingStream([b"CDF\x01", b"complete"]),
    ]

    def handle(request):
        index = len(seen)
        seen.append(request)
        return httpx.Response(503 if index == 0 else 200, stream=streams[index])

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            assert await client.read_run_output_bytes("7", "data.nc") == b"CDF\x01complete"

    run(scenario())
    assert len(seen) == 3
    assert streams[0].consumed == 0
    assert all(stream.closed for stream in streams)


def test_raw_exhausted_mixed_retry_budget_is_sanitized():
    seen = []
    streams = []

    def handle(request):
        seen.append(request)
        if len(seen) == 1:
            raise httpx.ConnectError("private connection")
        stream = TrackingStream([b"private partial"], httpx.ReadTimeout("private timeout"))
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(PecanAPIError, match="network or protocol") as error:
                await client.read_run_output_bytes("7", "data.nc")
            assert "private" not in str(error.value)

    run(scenario())
    assert len(seen) == 3
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize("status", [400, 404, 500, 503])
def test_raw_status_errors_close_streams_without_reading(status):
    streams = []

    def handle(_request):
        stream = TrackingStream([b"private server body"])
        streams.append(stream)
        return httpx.Response(status, stream=stream)

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(PecanAPIError) as error:
                await client.read_run_output_bytes("7", "data.nc")
            assert error.value.status_code == status
            assert "private" not in str(error.value)

    run(scenario())
    assert len(streams) == (3 if status == 503 else 1)
    assert all(stream.closed and stream.consumed == 0 for stream in streams)


def test_raw_nonretryable_protocol_error_closes_response():
    stream = TrackingStream([b"discard"], httpx.RemoteProtocolError("private protocol"))
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, stream=stream)

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(PecanAPIError, match="network or protocol") as error:
                await client.read_run_output_bytes("7", "data.nc")
            assert "private" not in str(error.value)

    run(scenario())
    assert len(seen) == 1
    assert stream.closed


def test_posterior_selection_returns_distinct_file_content_and_encoded_query():
    seen = []
    files = {
        "posterior data+1.csv": b"trait,value\nNPP,1.25\n",
        "posterior data+2.csv": b"trait,value\nNPP,9.75\n",
    }
    streams = []

    def handle(request):
        seen.append(request)
        selected = request.url.params.get("filename")
        if selected is None:
            stream = TrackingStream([b"Multiple matches. Please specify filename"])
            status = 400
        elif selected in files:
            stream = TrackingStream([files[selected]])
            status = 200
        else:
            stream = TrackingStream([b"Unknown filename"])
            status = 404
        streams.append(stream)
        return httpx.Response(status, stream=stream)

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(PecanAPIError) as error:
                await client.read_posterior("42")
            assert error.value.hint is not None
            result = await client.read_posterior("42", "posterior data+1.csv")
            assert result == {
                "text": "trait,value\nNPP,1.25\n", "filename": "posterior data+1.csv", "size_bytes": 21,
            }
            other = await client.read_posterior("42", "posterior data+2.csv")
            assert other["text"] == "trait,value\nNPP,9.75\n"
            with pytest.raises(PecanAPIError) as error:
                await client.read_posterior("42", "missing.csv")
            assert error.value.status_code == 404

    run(scenario())
    assert all(request.method == "GET" for request in seen)
    assert all(request.url.path == "/api/posteriors/42" for request in seen)
    assert dict(seen[1].url.params) == {"filename": "posterior data+1.csv"}
    assert seen[1].url.query == b"filename=posterior+data%2B1.csv"
    assert all(stream.closed for stream in streams)


def test_posterior_json_without_filename_remains_compatible():
    def handle(request):
        if request.url.params.get("filename") is not None:
            return httpx.Response(404)
        return httpx.Response(200, json={"posterior_id": "42", "data": [1, 2]})

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            assert await client.read_posterior("42") == {"posterior_id": "42", "data": [1, 2]}

    run(scenario())


@pytest.mark.parametrize("filename,payload,consumed", [
    ("posterior.RData", b"private binary", 0),
    ("posterior.dat", b"\x00\xffprivate binary", 16),
])
def test_posterior_binary_is_not_exposed(filename, payload, consumed):
    stream = TrackingStream([payload])

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream),
        )) as client:
            result = await client.read_posterior("42", filename)
            assert "Binary" in result["notice"]
            assert "text" not in result
            assert "private" not in str(result)

    run(scenario())
    assert stream.consumed == consumed
    assert stream.closed


def test_multiple_posterior_files_hint_is_bounded_sanitized_and_actionable():
    body = b"Multiple matches. Please specify filename\nprivate credentials\n"
    stream = TrackingStream([body + b"x" * (4096 - len(body)), b"never read"])

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(400, stream=stream),
        )) as client:
            with pytest.raises(PecanAPIError) as error:
                await client.read_posterior("42")
            assert error.value.status_code == 400
            assert "explicit filename" in str(error.value)
            assert "pecan_search_posteriors" in error.value.hint
            assert "filename" in error.value.hint
            assert "private" not in str(error.value)
            assert "private" not in error.value.hint

    run(scenario())
    assert stream.consumed == 4096
    assert stream.closed


@pytest.mark.parametrize("filename,status,body", [
    (None, 400, b"private unrelated invalid request"),
    ("chosen.csv", 400, b"Multiple matches. Please specify filename private"),
    (None, 404, b"Multiple matches. Please specify filename private"),
])
def test_other_posterior_errors_do_not_get_multiple_file_hint(filename, status, body):
    stream = TrackingStream([body])

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(status, stream=stream),
        )) as client:
            with pytest.raises(PecanAPIError) as error:
                await client.read_posterior("42", filename)
            assert error.value.status_code == status
            assert error.value.hint is None
            assert "private" not in str(error.value)

    run(scenario())
    assert stream.closed
    if filename is not None or status != 400:
        assert stream.consumed == 0


def test_posterior_hint_does_not_search_past_first_four_kib():
    stream = TrackingStream([b"x" * 4096, b"Multiple matches. Please specify filename private"])

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(400, stream=stream),
        )) as client:
            with pytest.raises(PecanAPIError) as error:
                await client.read_posterior("42")
            assert error.value.hint is None

    run(scenario())
    assert stream.consumed == 4096
    assert stream.closed


def test_post_does_not_inherit_download_retry_policy():
    seen = []
    streams = []

    def handle(request):
        seen.append(request)
        stream = TrackingStream([b"private failure"])
        streams.append(stream)
        return httpx.Response(503, stream=stream)

    async def scenario():
        async with PecanClient(allow_writes=True, transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(PecanAPIError) as error:
                await client.post_json("/api/workflows", {"example": True})
            assert error.value.status_code == 503
            assert error.value.hint is None

    run(scenario())
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert all(stream.closed for stream in streams)
