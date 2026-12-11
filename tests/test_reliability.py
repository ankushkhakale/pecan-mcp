"""Cache, retry, and bounded-download coverage using in-memory transports."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

import pecan_mcp.client as client_module
from pecan_mcp.client import MAX_FILE_BYTES, PecanAPIError, PecanClient


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=100.0)
    monkeypatch.setattr(client_module, "time", SimpleNamespace(monotonic=lambda: state.now))
    return state


@pytest.fixture
def sleeps(monkeypatch):
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(client_module.asyncio, "sleep", sleep)
    return delays


class Stream(httpx.AsyncByteStream):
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
            raise self.error("private upstream details")

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), float("-inf"), True, None, "private-invalid"])
def test_invalid_cache_ttl_is_sanitized(value):
    with pytest.raises(ValueError, match="finite nonnegative") as error:
        PecanClient(cache_ttl_seconds=value)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("value,expected", [("0", 0.0), ("2.5", 2.5), ("60", 60.0)])
def test_cache_ttl_environment(monkeypatch, value, expected):
    monkeypatch.setenv("PECAN_CACHE_TTL_SECONDS", value)
    assert PecanClient.from_env()._cache_ttl_seconds == expected


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "", "private-invalid"])
def test_invalid_cache_ttl_environment(monkeypatch, value):
    monkeypatch.setenv("PECAN_CACHE_TTL_SECONDS", value)
    with pytest.raises(ValueError, match="finite nonnegative") as error:
        PecanClient.from_env()
    assert "private" not in str(error.value)


def test_cache_ttl_default(monkeypatch):
    monkeypatch.delenv("PECAN_CACHE_TTL_SECONDS", raising=False)
    assert PecanClient.from_env()._cache_ttl_seconds == 60


@pytest.mark.parametrize("path", ["/api/models", "/api/sites", "/api/pfts", "/api/formats", "/api/availableModels"])
async def test_catalog_cache_ttl_boundary_and_slash_alias(clock, path):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={"request": len(seen)})

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        assert await client.get_json(path) == {"request": 1}
        clock.now += 59.999
        assert await client.get_json(path + "/") == {"request": 1}
        clock.now = 160.0
        assert await client.get_json(path) == {"request": 2}
    assert len(seen) == 2


async def test_cache_normalizes_query_and_separates_representation(clock):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={"models": [{"id": len(seen)}]})

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        first = await client.get_json("/api/models", {"name": "a", "offset": 0, "unused": None}, "models")
        assert await client.get_json("/api/models/", {"offset": 0, "name": "a"}, "models") == first
        await client.get_json("/api/models", {"name": "b", "offset": 0}, "models")
        await client.get_json("/api/models", {"name": "a", "offset": 0})
    assert len(seen) == 3


async def test_cache_does_not_share_mutable_results(clock):
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, json={"models": [{"nested": {"name": "original"}}]},
    ))) as client:
        first = await client.get_json("/api/models", list_key="models")
        first["models"][0]["nested"]["name"] = "poison"
        second = await client.get_json("/api/models", list_key="models")
        assert second["models"][0]["nested"]["name"] == "original"
        second["models"].clear()
        assert len((await client.get_json("/api/models", list_key="models"))["models"]) == 1


async def test_zero_ttl_disables_cache(clock):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={})

    async with PecanClient(cache_ttl_seconds=0, transport=httpx.MockTransport(handle)) as client:
        await client.get_json("/api/sites")
        await client.get_json("/api/sites")
        assert not client._cache
    assert len(seen) == 2


async def test_cache_is_bounded_evicts_oldest_and_discards_expired(clock):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={})

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        for offset in range(client_module._CACHE_MAX_ENTRIES + 1):
            await client.get_json("/api/models", {"offset": offset})
        assert len(client._cache) == client_module._CACHE_MAX_ENTRIES
        await client.get_json("/api/models", {"offset": 0})
        assert len(seen) == client_module._CACHE_MAX_ENTRIES + 2
        clock.now += 60
        await client.get_json("/api/sites")
        assert len(client._cache) == 1
    assert not client._cache


@pytest.mark.parametrize("path", [
    "/api/status", "/api/workflows", "/api/runs", "/api/models/12", "/api/sites/1",
    "/api/pfts/1", "/api/formats/1", "/api/availableModels/1", "/api/models//",
    "/api/models-extra", "/api/workflows/1/file/STATUS",
])
async def test_non_catalog_routes_are_never_cached(clock, path):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={})

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        await client.get_json(path)
        await client.get_json(path)
    assert len(seen) == 2


@pytest.mark.parametrize("kind", ["404", "500", "malformed", "invalid-list"])
async def test_errors_and_missing_lists_are_never_cached(clock, kind):
    seen = []

    def handle(request):
        seen.append(request)
        if kind.isdecimal():
            return httpx.Response(int(kind), text="private")
        return httpx.Response(200, content=b"private" if kind == "malformed" else b"{}")

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        for _ in range(2):
            if kind == "404":
                assert await client.get_json("/api/models", list_key="models") == {"models": [], "count": 0}
            else:
                with pytest.raises(PecanAPIError):
                    await client.get_json("/api/models", list_key="models")
        assert not client._cache
    assert len(seen) == 2


async def test_cache_is_per_client_and_auth_and_cleared_on_close(clock):
    seen = []

    def handle(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"authorization": request.headers["authorization"]})

    first = PecanClient(username="first", password="private", transport=httpx.MockTransport(handle))
    second = PecanClient(username="second", password="private", transport=httpx.MockTransport(handle))
    async with first, second:
        a = await first.get_json("/api/sites")
        b = await second.get_json("/api/sites")
        assert a != b
        assert await first.get_json("/api/sites") == a
        assert await second.get_json("/api/sites") == b
    assert not first._cache and not second._cache
    with pytest.raises(PecanAPIError, match="async context"):
        await first.get_json("/api/sites")
    async with first:
        await first.get_json("/api/sites")
    assert len(seen) == 3


@pytest.mark.parametrize("exception", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout])
async def test_retryable_transport_failure_recovers(exception, sleeps):
    seen = []

    def handle(request):
        seen.append(request)
        if len(seen) < 3:
            raise exception("private", request=request)
        return httpx.Response(200, json={"ok": True})

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        assert await client.get_json("/api/status") == {"ok": True}
    assert len(seen) == 3
    assert sleeps == [0.1, 0.2]


@pytest.mark.parametrize("exception", [httpx.ConnectError, httpx.ReadTimeout])
async def test_retryable_transport_exhaustion_is_sanitized(exception, sleeps):
    seen = []

    def handle(request):
        seen.append(request)
        raise exception("private", request=request)

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PecanAPIError, match="network or protocol") as error:
            await client.get_json("/api/status")
        assert "private" not in str(error.value)
    assert len(seen) == 3
    assert sleeps == [0.1, 0.2]


@pytest.mark.parametrize("exception", [httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError, httpx.UnsupportedProtocol])
async def test_other_transport_errors_are_not_retried(exception, sleeps):
    seen = []

    def handle(request):
        seen.append(request)
        raise exception("private", request=request)

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PecanAPIError):
            await client.get_json("/api/status")
    assert len(seen) == 1
    assert sleeps == []


@pytest.mark.parametrize("status", [502, 503, 504])
@pytest.mark.parametrize("recover", [True, False])
async def test_gateway_status_retry_and_response_close(status, recover, sleeps):
    responses = []

    def handle(request):
        code = 200 if recover and len(responses) == 2 else status
        response = httpx.Response(code, json={"ok": True})
        responses.append(response)
        return response

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        if recover:
            assert await client.get_json("/api/status") == {"ok": True}
        else:
            with pytest.raises(PecanAPIError) as error:
                await client.get_json("/api/status")
            assert error.value.status_code == status
    assert len(responses) == 3
    assert all(response.is_closed for response in responses)
    assert sleeps == [0.1, 0.2]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 429, 500])
async def test_other_http_statuses_are_not_retried(status, sleeps):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(status, text="private")

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PecanAPIError) as error:
            await client.get_json("/api/status")
        assert error.value.status_code == status
    assert len(seen) == 1
    assert sleeps == []


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout, 502, 503, 504])
async def test_post_never_retries(failure, sleeps):
    seen = []

    def handle(request):
        seen.append(request)
        if isinstance(failure, int):
            return httpx.Response(failure, text="private")
        raise failure("private", request=request)

    async with PecanClient(allow_writes=True, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PecanAPIError):
            await client.post_json("/api/workflows", {})
    assert len(seen) == 1
    assert sleeps == []


async def test_malformed_json_is_not_retried(sleeps):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, text="private invalid JSON")

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PecanAPIError, match="malformed JSON"):
            await client.get_json("/api/status")
    assert len(seen) == 1
    assert sleeps == []


async def test_cancellation_is_not_swallowed_or_retried(sleeps):
    seen = []

    def handle(request):
        seen.append(request)
        raise asyncio.CancelledError

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(asyncio.CancelledError):
            await client.get_json("/api/status")
    assert len(seen) == 1
    assert sleeps == []


@pytest.mark.parametrize("scope", ["input", "output"])
async def test_run_file_uses_scope_path_and_encoded_filename(scope):
    seen = []

    def handle(request):
        seen.append(request)
        assert request.url.path == f"/api/runs/001/{scope}/settings final.xml"
        assert b"settings%20final.xml" in request.url.raw_path
        assert not request.url.query
        return httpx.Response(200, text="<pecan/>")

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        assert (await client.read_run_file("001", "settings final.xml", scope))["text"] == "<pecan/>"
    assert len(seen) == 1


@pytest.mark.parametrize("kwargs", [
    {"run_id": "../1"}, {"filename": "../secret"}, {"scope": "../output"},
    {"scope": "invalid"}, {"scope": None}, {"max_bytes": 0}, {"max_bytes": -1},
    {"max_bytes": MAX_FILE_BYTES + 1}, {"max_bytes": True}, {"max_bytes": 1.0}, {"max_bytes": "1"},
])
async def test_run_file_guards_precede_network(kwargs):
    options = {"run_id": "1", "filename": "workflow.log", **kwargs}
    async with PecanClient(transport=httpx.MockTransport(lambda request: pytest.fail("unexpected HTTP"))) as client:
        with pytest.raises(ValueError):
            await client.read_run_file(**options)


@pytest.mark.parametrize("max_bytes", [0, -1, MAX_FILE_BYTES + 1, True, 1.0, "1", None])
async def test_workflow_byte_guards_precede_network(max_bytes):
    async with PecanClient(transport=httpx.MockTransport(lambda request: pytest.fail("unexpected HTTP"))) as client:
        with pytest.raises(ValueError, match="max_bytes"):
            await client.read_file("1", "workflow.log", max_bytes=max_bytes)


@pytest.mark.parametrize("max_bytes", [1, 17, 4096, 5000, MAX_FILE_BYTES])
async def test_declared_file_exact_byte_cap_is_allowed(max_bytes):
    body = b"x" * max_bytes
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as client:
        result = await client.read_run_file("1", "workflow.log", max_bytes=max_bytes)
        assert result["text"] == body.decode()
        assert result["size_bytes"] == max_bytes


async def test_run_default_byte_cap_rejects_declared_oversize_without_reading():
    stream = Stream([b"private"])
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, stream=stream, headers={"content-length": "262145"},
    ))) as client:
        result = await client.read_run_file("1", "workflow.log")
        assert "notice" in result and "text" not in result
    assert stream.consumed == 0
    assert stream.closed


@pytest.mark.parametrize("max_bytes", [1, 17, 4096, 5000])
async def test_unknown_size_download_stops_and_reports_bounded_size(max_bytes):
    stream = Stream([b"x" * 4096] * 4)
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))) as client:
        result = await client.read_run_file("1", "workflow.log", max_bytes=max_bytes)
        assert "text" not in result
        assert result["size_bytes"] == max_bytes
        assert "lower bound" in result["notice"]
    assert stream.consumed < 16384
    assert stream.closed


async def test_known_binary_file_is_not_downloaded():
    stream = Stream([b"x" * 4096] * 128)
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))) as client:
        result = await client.read_run_file("1", "output.nc")
        assert "Binary" in result["notice"]
        assert "text" not in result
    assert stream.consumed == 0
    assert stream.closed


async def test_detected_binary_stops_without_downloading_entire_file():
    stream = Stream([b"\x00" * 4096] * 128)
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))) as client:
        result = await client.read_run_file("1", "unknown")
        assert "Binary" in result["notice"]
    assert stream.consumed == 4096
    assert stream.closed


async def test_stream_retry_discards_prefix_and_closes_all_responses(sleeps):
    streams = [Stream([b"discarded" * 600], httpx.ReadTimeout), Stream([b"final payload"])]
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, stream=streams[len(seen) - 1])

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        result = await client.read_run_file("1", "workflow.log")
        assert result["text"] == "final payload"
        assert result["size_bytes"] == len(b"final payload")
    assert all(stream.closed for stream in streams)
    assert sleeps == [0.1]


async def test_stream_and_header_failures_share_retry_budget(sleeps):
    streams = []
    seen = []

    def handle(request):
        seen.append(request)
        if len(seen) == 1:
            raise httpx.ConnectError("private", request=request)
        stream = Stream([b"partial"], httpx.ReadTimeout)
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PecanAPIError, match="network or protocol") as error:
            await client.read_run_file("1", "workflow.log")
        assert "private" not in str(error.value)
    assert len(seen) == 3
    assert all(stream.closed for stream in streams)
    assert sleeps == [0.1, 0.2]


async def test_stream_gateway_response_is_closed_before_retry(sleeps):
    streams = [Stream([b"private"]), Stream([b"ok"])]
    seen = []

    def handle(request):
        if seen:
            assert streams[0].closed
        seen.append(request)
        return httpx.Response(503 if len(seen) == 1 else 200, stream=streams[len(seen) - 1])

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        assert (await client.read_run_file("1", "workflow.log"))["text"] == "ok"
    assert streams[0].consumed == 0
    assert all(stream.closed for stream in streams)
    assert sleeps == [0.1]


@pytest.mark.parametrize("content_type,body,expected", [
    ("application/octet-stream", b"posterior text", {"text": "posterior text"}),
    ("text/plain", b"alpha\n", {"text": "alpha\n"}),
    ("application/json; charset=utf-8", b'{"id":"2"}', {"id": "2"}),
    ("application/problem+json", b'{"id":"2"}', {"id": "2"}),
])
async def test_posterior_download_handles_text_and_json(content_type, body, expected):
    def handle(request):
        assert request.url.path == "/api/posteriors/2"
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        result = await client.read_posterior("2")
        for key, value in expected.items():
            assert result[key] == value


@pytest.mark.parametrize("body", [b"not json", b"[]", b"null"])
async def test_posterior_json_must_be_a_valid_object(body, sleeps):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PecanAPIError):
            await client.read_posterior("1")
    assert len(seen) == 1
    assert sleeps == []


async def test_binary_posterior_returns_bounded_notice():
    stream = Stream([b"\x00" * 4096] * 512)
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, stream=stream, headers={"content-type": "application/octet-stream"},
    ))) as client:
        result = await client.read_posterior("1")
        assert "Binary" in result["notice"]
        assert "text" not in result
    assert stream.consumed == 4096
    assert stream.closed


async def test_posterior_cap_rejects_declared_oversize_without_reading():
    stream = Stream([b"private"])
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, stream=stream, headers={"content-length": str(MAX_FILE_BYTES + 1)},
    ))) as client:
        assert "notice" in await client.read_posterior("1")
    assert stream.consumed == 0
    assert stream.closed


@pytest.mark.parametrize("posterior_id", ["../1", True, 1.0, "1?private"])
async def test_posterior_id_guard_precedes_network(posterior_id):
    async with PecanClient(transport=httpx.MockTransport(lambda request: pytest.fail("unexpected HTTP"))) as client:
        with pytest.raises(ValueError):
            await client.read_posterior(posterior_id)


async def test_downloads_are_never_cached(clock):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, text="fresh")

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        for _ in range(2):
            await client.read_file("1", "workflow.log")
            await client.read_run_file("1", "workflow.log")
            await client.read_posterior("1")
        assert not client._cache
    assert len(seen) == 6


async def test_configured_fractional_ttl_expires_at_exact_boundary(clock):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={"request": len(seen)})

    async with PecanClient(cache_ttl_seconds=2.5, transport=httpx.MockTransport(handle)) as client:
        assert await client.get_json("/api/models") == {"request": 1}
        clock.now = 102.499
        assert await client.get_json("/api/models") == {"request": 1}
        clock.now = 102.5
        assert await client.get_json("/api/models") == {"request": 2}


async def test_query_multivalues_are_order_independent(clock):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={})

    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        await client.get_json("/api/models", {"name": ["a", "b"], "enabled": True})
        await client.get_json("/api/models", {"enabled": True, "name": ["b", "a"]})
        await client.get_json("/api/models", {"enabled": False, "name": ["b", "a"]})
    assert len(seen) == 2


@pytest.mark.parametrize("exception", [httpx.ReadError, httpx.RemoteProtocolError, asyncio.CancelledError])
async def test_nonretryable_stream_errors_close_and_do_not_retry(exception, sleeps):
    streams = []

    def handle(request):
        stream = Stream([b"prefix"], exception)
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    expected = asyncio.CancelledError if exception is asyncio.CancelledError else PecanAPIError
    async with PecanClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(expected):
            await client.read_run_file("1", "workflow.log")
    assert len(streams) == 1
    assert streams[0].closed
    assert sleeps == []


async def test_retry_preserves_safe_trailing_slash_redirect_and_auth(sleeps):
    seen = []
    responses = []

    def handle(request):
        seen.append(request)
        if request.url.path == "/api/models":
            response = httpx.Response(301, headers={"location": "/api/models/?limit=10"})
        elif len(seen) == 2:
            response = httpx.Response(503, text="private")
        else:
            response = httpx.Response(200, json={"models": []})
        responses.append(response)
        return response

    async with PecanClient(
        username="user", password="private", transport=httpx.MockTransport(handle),
    ) as client:
        assert await client.get_json("/api/models", {"limit": 10}, "models") == {
            "models": [], "count": 0,
        }
    assert len(seen) == 4
    assert all(request.headers["authorization"] == seen[0].headers["authorization"] for request in seen)
    assert all(str(request.url.query, "ascii") == "limit=10" for request in seen)
    assert all(response.is_closed for response in responses)
    assert sleeps == [0.1]


async def test_invalid_utf8_binary_stops_without_downloading_entire_file():
    stream = Stream([b"\xff" * 4096] * 128)
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, stream=stream, headers={"content-type": "application/octet-stream"},
    ))) as client:
        result = await client.read_posterior("1")
        assert "Binary" in result["notice"]
        assert "text" not in result
    assert stream.consumed == 4096
    assert stream.closed


async def test_utf8_character_split_across_decoder_chunks_is_preserved():
    body = ("x" * 4095 + "α tree").encode()
    stream = Stream([body[:4096], body[4096:]])
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, stream=stream, headers={"content-type": "application/octet-stream"},
    ))) as client:
        assert (await client.read_run_file("1", "workflow.log"))["text"] == body.decode()
    assert stream.closed
