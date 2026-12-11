"""Deterministic client tests: no live API, credentials, or network required."""

import asyncio
import base64
import json

import httpx
import pytest

from pecan_mcp.client import (
    MAX_FILE_BYTES,
    PecanAPIError,
    PecanClient,
    validate_filename,
    validate_id,
    validate_limit,
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in (
        "PECAN_API_URL", "PECAN_API_USER", "PECAN_API_PASSWORD",
        "PECAN_TIMEOUT_SECONDS", "PECAN_ALLOW_WRITES", "PECAN_CACHE_TTL_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)


def run(coroutine):
    return asyncio.run(coroutine)


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.consumed = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.consumed += len(chunk)
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("value", ["true", "True", "TRUE", "1", "yes", " true", "true ", "false", ""])
def test_writes_require_exact_environment_value(monkeypatch, value):
    monkeypatch.setenv("PECAN_ALLOW_WRITES", value)
    assert PecanClient.from_env().allow_writes is (value == "true")


def test_environment_defaults_are_read_only():
    assert not PecanClient.from_env().allow_writes


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "secret-invalid-timeout", ""])
def test_invalid_timeout_is_sanitized(monkeypatch, value):
    monkeypatch.setenv("PECAN_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError, match="finite positive") as error:
        PecanClient.from_env()
    assert "secret-invalid-timeout" not in str(error.value)


@pytest.mark.parametrize("url", [
    "ftp://example.test", "http://user:secret@example.test", "http://example.test?secret=x",
    "http://example.test#secret", "http://", "http://example.test:bad", "https://example.test?",
    "https://example.test#", "http://example.test/\nsecret", "http://example.test\\secret",
])
def test_invalid_base_urls_are_sanitized(url):
    with pytest.raises(ValueError, match="HTTP") as error:
        PecanClient(base_url=url)
    assert "secret" not in str(error.value)
    assert url not in str(error.value)


@pytest.mark.parametrize("username,password", [("user", None), (None, "secret"), ("", "secret"), ("user", "")])
def test_credentials_must_be_paired(username, password):
    with pytest.raises(ValueError, match="both") as error:
        PecanClient(username=username, password=password)
    assert "secret" not in str(error.value)


def test_basic_auth_environment_and_none_query_filter(monkeypatch):
    monkeypatch.setenv("PECAN_API_USER", "alice")
    monkeypatch.setenv("PECAN_API_PASSWORD", "private-password")
    monkeypatch.setenv("PECAN_TIMEOUT_SECONDS", "7.5")
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={"models": [], "count": 0})

    async def scenario():
        client = PecanClient.from_env()
        client._transport = httpx.MockTransport(handle)
        async with client:
            await client.get_json("/api/models/", {"missing": None, "offset": 0, "name": "SIPNET"}, list_key="models")

    run(scenario())
    request = seen[0]
    expected = base64.b64encode(b"alice:private-password").decode()
    assert request.headers["authorization"] == f"Basic {expected}"
    assert dict(request.url.params) == {"offset": "0", "name": "SIPNET"}
    assert request.extensions["timeout"]["read"] == 7.5
    assert request.url.host == "localhost"
    assert request.url.port == 8001


def test_anonymous_requests_do_not_add_auth():
    def handle(request):
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            assert await client.get_json("/api/status") == {"ok": True}

    run(scenario())


def test_list_404_normalizes_but_detail_404_fails():
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(404, text="secret"))) as client:
            assert await client.get_json("/api/models/", list_key="models") == {"models": [], "count": 0}
            with pytest.raises(PecanAPIError) as error:
                await client.get_json("/api/models/12")
            assert error.value.status_code == 404
            assert "404" in str(error.value)
            assert "secret" not in str(error.value)

    run(scenario())


@pytest.mark.parametrize("body,expected", [
    ([{"id": "1"}], {"models": [{"id": "1"}], "count": 1}),
    ([], {"models": [], "count": 0}),
    ({"models": [{"id": "1"}], "count": 10}, {"models": [{"id": "1"}], "count": 10}),
    ({"models": []}, {"models": [], "count": 0}),
])
def test_list_payload_normalization(body, expected):
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))) as client:
            assert await client.get_json("/api/availableModels/", list_key="models") == expected

    run(scenario())


@pytest.mark.parametrize("body", [{"models": "secret"}, {"models": ["secret"]}, {}, ["secret"], None])
def test_invalid_list_payload_is_sanitized(body):
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=json.dumps(body)))) as client:
            with pytest.raises(PecanAPIError, match="invalid list payload") as error:
                await client.get_json("/api/models/", list_key="models")
            assert "secret" not in str(error.value)

    run(scenario())


@pytest.mark.parametrize("body", [b"secret-not-json", b'{"secret":', b"\xff"])
def test_malformed_json_is_sanitized(body):
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as client:
            with pytest.raises(PecanAPIError, match="malformed JSON") as error:
                await client.get_json("/api/status")
            assert error.value.status_code == 200
            assert "secret" not in str(error.value)

    run(scenario())


@pytest.mark.parametrize("body", [[], "secret", 1, None])
def test_detail_requires_json_object(body):
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=json.dumps(body)))) as client:
            with pytest.raises(PecanAPIError, match="not an object"):
                await client.get_json("/api/status")

    run(scenario())


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_http_failures_hide_body_url_and_credentials(status):
    async def scenario():
        async with PecanClient(
            base_url="https://private-host.test", username="private-user", password="private-password",
            transport=httpx.MockTransport(lambda request: httpx.Response(status, text="private-response")),
        ) as client:
            with pytest.raises(PecanAPIError) as error:
                await client.get_json("/api/private-path")
            assert error.value.status_code == status
            for secret in ("private-host", "private-user", "private-password", "private-response", "private-path"):
                assert secret not in str(error.value)

    run(scenario())


@pytest.mark.parametrize("exception", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError])
def test_network_failures_are_sanitized(exception):
    def handle(request):
        raise exception("secret URL https://user:password@private.test", request=request)

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(PecanAPIError, match="network or protocol") as error:
                await client.get_json("/api/status")
            assert error.value.status_code is None
            assert "secret" not in str(error.value)
            assert "private" not in str(error.value)
            assert error.value.__suppress_context__

    run(scenario())


def test_post_guard_prevents_direct_http_request():
    def unexpected(request):
        pytest.fail("read-only client issued a request")

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(unexpected)) as client:
            with pytest.raises(PecanAPIError, match="writes are disabled"):
                await client.post_json("/api/workflows/", {"model": {"id": "1"}})

    run(scenario())


def test_enabled_post_sends_json_and_does_not_follow_redirects():
    seen = []

    def handle(request):
        seen.append(request)
        if len(seen) == 1:
            assert request.method == "POST"
            assert request.headers["content-type"] == "application/json"
            assert request.content == b'{"model":{"id":"1"}}'
            return httpx.Response(201, json={"workflow_id": "2"})
        return httpx.Response(307, headers={"location": "/api/workflows/"})

    async def scenario():
        async with PecanClient(allow_writes=True, transport=httpx.MockTransport(handle)) as client:
            assert await client.post_json("/api/workflows/", {"model": {"id": "1"}}) == {"workflow_id": "2"}
            with pytest.raises(PecanAPIError) as error:
                await client.post_json("/api/workflows", {})
            assert error.value.status_code == 307

    run(scenario())
    assert len(seen) == 2


def test_safe_trailing_slash_redirect_preserves_auth_and_query():
    seen = []

    def handle(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(301, headers={"location": "/api/models/?limit=10"})
        return httpx.Response(200, json={"models": []})

    async def scenario():
        async with PecanClient(username="user", password="password", transport=httpx.MockTransport(handle)) as client:
            assert await client.get_json("/api/models", {"limit": 10}, list_key="models") == {"models": [], "count": 0}

    run(scenario())
    assert len(seen) == 2
    assert seen[1].url.path == "/api/models/"
    assert str(seen[1].url.query, "ascii") == "limit=10"
    assert seen[0].headers["authorization"] == seen[1].headers["authorization"]


@pytest.mark.parametrize("location", [
    "https://evil.test/api/models/", "http://localhost:9000/api/models/",
    "http://user:secret@localhost:8001/api/models/", "/api/other/", "/api/models/?secret=x",
])
def test_unsafe_redirects_are_not_followed(location):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(302, headers={"location": location})

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(PecanAPIError) as error:
                await client.get_json("/api/models")
            assert error.value.status_code == 302
            assert "secret" not in str(error.value)

    run(scenario())
    assert len(seen) == 1


@pytest.mark.parametrize("path", ["https://evil.test/api/status", "//evil.test/api/status", "/api/../secret", "/api/%2e%2e/secret", "/api/status?secret=x"])
def test_external_or_unsafe_request_paths_are_rejected(path):
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: pytest.fail("unexpected request"))) as client:
            with pytest.raises(ValueError, match="local path"):
                await client.get_json(path)

    run(scenario())


@pytest.mark.parametrize("value", ["12", 12, "00012", "0"])
def test_decimal_ids_are_preserved(value):
    assert validate_id(value) == str(value)


@pytest.mark.parametrize("value", [True, False, 1.0, -1, "-1", "1/2", "..", "1?x", "１", "1\n", None])
def test_unsafe_ids_are_rejected(value):
    with pytest.raises(ValueError, match="ASCII decimal"):
        validate_id(value)


@pytest.mark.parametrize("filename", ["pecan.xml", "workflow.log", "STATUS", "settings final.xml", "é.log"])
def test_safe_filenames_are_preserved(filename):
    assert validate_filename(filename) == filename


@pytest.mark.parametrize("filename", [
    "", ".", "..", "../secret", "a/b", "a\\b", "a..b", "%2e%2e", "%252e%252e",
    "a%2fb", "a%5cb", "a%00", "a\x00b", "a\nb", "a\tb", "a?b", "a#b", "a\u202eb",
])
def test_unsafe_filenames_are_rejected(filename):
    with pytest.raises(ValueError, match="safe single filename"):
        validate_filename(filename)


@pytest.mark.parametrize("limit", [10, 20, 50, 100, 500])
def test_allowed_limits(limit):
    assert validate_limit(limit) == limit


@pytest.mark.parametrize("limit", [0, 1, 11, 1000, -10, True, 10.0, "10", None])
def test_invalid_limits_have_actionable_error(limit):
    with pytest.raises(ValueError, match="10, 20, 50, 100, 500"):
        validate_limit(limit)


@pytest.mark.parametrize("workflow_id,filename", [("../2", "STATUS"), ("1", "../STATUS"), ("1", "%252e%252e")])
def test_read_file_validates_before_http(workflow_id, filename):
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: pytest.fail("unexpected request"))) as client:
            with pytest.raises(ValueError):
                await client.read_file(workflow_id, filename)

    run(scenario())


def test_utf8_file_is_streamed_and_closed():
    body = "first\nα tree 🌳\n".encode()
    stream = ChunkStream([body[:8], body[8:10], body[10:]])

    def handle(request):
        assert request.url.path == "/api/workflows/12/file/workflow.log"
        return httpx.Response(200, stream=stream, headers={"content-type": "application/octet-stream"})

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(handle)) as client:
            assert await client.read_file("12", "workflow.log") == {
                "text": body.decode(), "filename": "workflow.log", "size_bytes": len(body),
            }

    run(scenario())
    assert stream.closed


@pytest.mark.parametrize("filename,body", [("output.nc", b"ASCII binary-container"), ("x.log", b"abc\x00xyz"), ("x.log", b"abc\xffxyz"), ("x.log", b"abc\x1b[0m")])
def test_binary_and_invalid_utf8_are_not_decoded(filename, body):
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as client:
            result = await client.read_file("1", filename)
            assert "text" not in result
            assert "Binary" in result["notice"]
            assert result["size_bytes"] == len(body)

    run(scenario())


def test_declared_oversize_file_is_not_downloaded():
    stream = ChunkStream([b"must not read"])

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, stream=stream, headers={"content-length": str(MAX_FILE_BYTES + 1)},
        ))) as client:
            result = await client.read_file("1", "workflow.log")
            assert result["size_bytes"] == MAX_FILE_BYTES + 1
            assert "1 MiB" in result["notice"]
            assert "text" not in result

    run(scenario())
    assert stream.consumed == 0
    assert stream.closed


def test_unknown_size_file_stops_at_stream_limit():
    stream = ChunkStream([b"a" * (64 * 1024)] * 32)

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))) as client:
            result = await client.read_file("1", "workflow.log")
            assert "text" not in result
            assert result["size_bytes"] == MAX_FILE_BYTES
            assert "lower bound" in result["notice"]

    run(scenario())
    assert stream.consumed == MAX_FILE_BYTES
    assert stream.closed


def test_file_at_declared_size_limit_is_allowed():
    body = b"x" * MAX_FILE_BYTES

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as client:
            result = await client.read_file("1", "workflow.log")
            assert result["text"] == body.decode()
            assert result["size_bytes"] == MAX_FILE_BYTES

    run(scenario())


def test_file_missing_error_is_not_empty_list():
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(404, text="secret"))) as client:
            with pytest.raises(PecanAPIError) as error:
                await client.read_file("1", "STATUS")
            assert error.value.status_code == 404
            assert "secret" not in str(error.value)

    run(scenario())


def test_midstream_failure_is_sanitized_and_closed():
    class BrokenStream(ChunkStream):
        async def __aiter__(self):
            yield b"prefix"
            raise httpx.ReadError("secret upstream URL")

    stream = BrokenStream([])

    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))) as client:
            with pytest.raises(PecanAPIError, match="file download") as error:
                await client.read_file("1", "workflow.log")
            assert "secret" not in str(error.value)

    run(scenario())
    assert stream.closed


def test_request_outside_context_fails_cleanly():
    async def scenario():
        with pytest.raises(PecanAPIError, match="async context"):
            await PecanClient().get_json("/api/status")

    run(scenario())


def test_get_json_rejects_invalid_limit_before_http():
    async def scenario():
        async with PecanClient(transport=httpx.MockTransport(lambda request: pytest.fail("unexpected request"))) as client:
            with pytest.raises(ValueError, match="10, 20, 50, 100, 500"):
                await client.get_json("/api/models/", params={"limit": 5}, list_key="models")

    run(scenario())
