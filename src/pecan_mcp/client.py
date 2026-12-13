"""Bounded, credential-safe access to the PEcAn HTTP API."""

from __future__ import annotations

import asyncio
import codecs
import math
import os
import re
import unicodedata
import time
from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

MAX_FILE_BYTES = 1024 * 1024
MAX_RUN_OUTPUT_BYTES = 10 * 1024 * 1024
_ALLOWED_LIMITS = (10, 20, 50, 100, 500)
_CACHE_MAX_ENTRIES = 128
_CATALOG_PATHS = frozenset({
    "/api/models", "/api/sites", "/api/pfts", "/api/formats", "/api/availableModels",
})
_RETRY_DELAYS = (0.1, 0.2)
_RETRY_STATUSES = frozenset({502, 503, 504})
_BINARY_SUFFIXES = frozenset({
    ".nc", ".nc4", ".cdf", ".h5", ".hdf", ".hdf5", ".rdata", ".rda",
    ".rds", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff",
    ".bmp", ".ico", ".zip", ".gz", ".bz2", ".xz", ".tar", ".7z",
    ".sqlite", ".db", ".parquet", ".arrow", ".feather", ".bin", ".exe",
})


class PecanAPIError(RuntimeError):
    """An API failure whose public message never includes upstream content."""

    def __init__(
        self, message: str, status_code: int | None = None, hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.hint = hint


def validate_id(value: str | int) -> str:
    """Accept only decimal PEcAn identifiers, without coercing floats or booleans."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("ID must contain only ASCII decimal digits")
    result = str(value)
    if not re.fullmatch(r"[0-9]+", result):
        raise ValueError("ID must contain only ASCII decimal digits")
    return result


def validate_filename(filename: str) -> str:
    """Accept a single literal filename, never a path or percent-encoded path."""
    if (
        not isinstance(filename, str)
        or not filename
        or filename in {".", ".."}
        or ".." in filename
        or any(char in filename for char in "/\\%?#")
        or any(unicodedata.category(char).startswith("C") for char in filename)
    ):
        raise ValueError("filename must be a safe single filename without traversal or control characters")
    return filename


def validate_limit(limit: int) -> int:
    """Validate the discrete page sizes supported by PEcAn."""
    if type(limit) is not int or limit not in _ALLOWED_LIMITS:
        raise ValueError("limit must be one of 10, 20, 50, 100, 500")
    return limit


def _validated_url(value: str) -> httpx.URL:
    try:
        if not isinstance(value, str) or not value or any(char.isspace() for char in value):
            raise ValueError
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "?" in value
            or "#" in value
            or "\\" in value
            or any(unicodedata.category(char).startswith("C") for char in value)
        ):
            raise ValueError
        url = httpx.URL(value)
        _ = url.port
        return url
    except (ValueError, TypeError, httpx.InvalidURL):
        raise ValueError("PECAN_API_URL must be an HTTP(S) URL without credentials, query, or fragment") from None


def _validated_timeout(value: Any) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        timeout = float(value)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
        return timeout
    except (TypeError, ValueError, OverflowError):
        raise ValueError("PECAN_TIMEOUT_SECONDS must be a finite positive number") from None


def _validated_cache_ttl(value: Any) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        ttl = float(value)
        if not math.isfinite(ttl) or ttl < 0:
            raise ValueError
        return ttl
    except (TypeError, ValueError, OverflowError):
        raise ValueError("PECAN_CACHE_TTL_SECONDS must be a finite nonnegative number") from None


def _validated_max_bytes(value: int) -> int:
    if type(value) is not int or not 0 < value <= MAX_FILE_BYTES:
        raise ValueError("max_bytes must be a positive integer no greater than 1048576")
    return value



class PecanClient:
    """An async API client; enter its context before issuing requests."""

    def __init__(
        self,
        base_url: str = "http://localhost:8001",
        username: str | None = None,
        password: str | None = None,
        timeout: float = 30.0,
        allow_writes: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        cache_ttl_seconds: float = 60,
    ) -> None:
        self._base_url = _validated_url(base_url)
        if (username is None) != (password is None) or (
            username is not None and (not username or not password)
        ):
            raise ValueError("PECAN_API_USER and PECAN_API_PASSWORD must both be provided or both omitted")
        self._auth = httpx.BasicAuth(username, password) if username is not None else None
        self._timeout = _validated_timeout(timeout)
        self._cache_ttl_seconds = _validated_cache_ttl(cache_ttl_seconds)
        self._cache: OrderedDict[
            tuple[str, tuple[tuple[str, str], ...], str | None],
            tuple[float, dict[str, Any]],
        ] = OrderedDict()
        self.allow_writes = allow_writes is True
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    @classmethod
    def from_env(cls) -> PecanClient:
        return cls(
            base_url=os.environ.get("PECAN_API_URL", "http://localhost:8001"),
            username=os.environ.get("PECAN_API_USER") or None,
            password=os.environ.get("PECAN_API_PASSWORD") or None,
            timeout=os.environ.get("PECAN_TIMEOUT_SECONDS", "30"),
            allow_writes=os.environ.get("PECAN_ALLOW_WRITES") == "true",
            cache_ttl_seconds=os.environ.get("PECAN_CACHE_TTL_SECONDS", "60"),
        )

    async def __aenter__(self) -> PecanClient:
        if self._client is not None:
            raise PecanAPIError("API client context is already open")
        self._client = httpx.AsyncClient(
            auth=self._auth,
            timeout=self._timeout,
            transport=self._transport,
            follow_redirects=False,
        )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        client, self._client = self._client, None
        self._cache.clear()
        if client is not None:
            await client.aclose()

    def _url(self, path: str) -> httpx.URL:
        try:
            parsed = urlsplit(path)
            decoded = unquote(path)
            if (
                not isinstance(path, str)
                or parsed.scheme
                or parsed.netloc
                or parsed.query
                or parsed.fragment
                or "?" in path
                or "#" in path
                or "\\" in decoded
                or ".." in decoded.split("/")
                or any(unicodedata.category(char).startswith("C") for char in decoded)
            ):
                raise ValueError
            return httpx.URL(str(self._base_url).rstrip("/") + "/" + path.lstrip("/"))
        except (TypeError, ValueError, httpx.InvalidURL):
            raise ValueError("API path must be a local path without traversal, query, or fragment") from None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        stream: bool = False,
        _retry_offset: int = 0,
    ) -> httpx.Response:
        if self._client is None:
            raise PecanAPIError("API client must be used within an async context")
        url = self._url(path)
        clean_params = {key: value for key, value in (params or {}).items() if value is not None}
        attempts = 3 if method == "GET" else 1
        for attempt in range(_retry_offset, attempts):
            try:
                request = self._client.build_request(method, url, params=clean_params, json=config)
                response = await self._client.send(request, stream=stream)
                if method == "GET" and response.status_code in {301, 302, 307, 308}:
                    try:
                        target = request.url.join(response.headers.get("location", ""))
                        safe_redirect = (
                            target.scheme == request.url.scheme
                            and target.host == request.url.host
                            and target.port == request.url.port
                            and not target.username
                            and not target.password
                            and not target.fragment
                            and target.path == request.url.path.rstrip("/") + "/"
                            and target.path != request.url.path
                            and target.query == request.url.query
                        )
                    except (ValueError, httpx.InvalidURL):
                        safe_redirect = False
                    if safe_redirect:
                        await response.aclose()
                        request = self._client.build_request("GET", target)
                        response = await self._client.send(request, stream=stream)
            except (httpx.ConnectError, httpx.TimeoutException):
                if attempt + 1 == attempts:
                    raise PecanAPIError(f"API {method} failed due to a network or protocol error") from None
            except httpx.HTTPError:
                raise PecanAPIError(f"API {method} failed due to a network or protocol error") from None
            else:
                if response.status_code not in _RETRY_STATUSES or attempt + 1 == attempts:
                    response.extensions["pecan_retry_attempt"] = attempt
                    return response
                await response.aclose()
            await asyncio.sleep(_RETRY_DELAYS[attempt])
        raise AssertionError("Unreachable request retry state")

    @staticmethod
    def _check_status(response: httpx.Response, operation: str) -> None:
        if not 200 <= response.status_code < 300:
            raise PecanAPIError(
                f"API {operation} failed with HTTP {response.status_code}",
                status_code=response.status_code,
            )

    @staticmethod
    def _json(
        response: httpx.Response, operation: str, list_key: str | None = None
    ) -> dict[str, Any]:
        try:
            result = response.json()
        except (ValueError, UnicodeError):
            raise PecanAPIError(
                f"API {operation} returned malformed JSON", status_code=response.status_code
            ) from None
        if list_key is not None:
            if isinstance(result, list):
                result = {list_key: result, "count": len(result)}
            if (
                not isinstance(result, dict)
                or not isinstance(result.get(list_key), list)
                or any(not isinstance(item, dict) for item in result[list_key])
            ):
                raise PecanAPIError(
                    f"API {operation} returned an invalid list payload", status_code=response.status_code
                )
            result.setdefault("count", len(result[list_key]))
        if not isinstance(result, dict):
            raise PecanAPIError(
                f"API {operation} returned JSON that is not an object", status_code=response.status_code
            )
        return result

    async def get_json(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
        list_key: str | None = None,
    ) -> dict[str, Any]:
        if params is not None and params.get("limit") is not None:
            validate_limit(params["limit"])
        if self._client is None:
            raise PecanAPIError("API client must be used within an async context")
        self._url(path)
        canonical_path = path[:-1] if path.endswith("/") else path
        cache_key = None
        if self._cache_ttl_seconds and canonical_path in _CATALOG_PATHS:
            query = httpx.QueryParams({
                key: value for key, value in (params or {}).items() if value is not None
            })
            cache_key = (canonical_path, tuple(sorted(query.multi_items())), list_key)
            now = time.monotonic()
            for key, (expires_at, _) in list(self._cache.items()):
                if expires_at <= now:
                    del self._cache[key]
            if cache_key in self._cache:
                return deepcopy(self._cache[cache_key][1])
        response = await self._request("GET", path, params=params)
        try:
            if response.status_code == 404 and list_key is not None:
                return {list_key: [], "count": 0}
            self._check_status(response, "GET")
            result = self._json(response, "GET", list_key=list_key)
            if cache_key is not None:
                if len(self._cache) >= _CACHE_MAX_ENTRIES:
                    self._cache.popitem(last=False)
                self._cache[cache_key] = (
                    time.monotonic() + self._cache_ttl_seconds, deepcopy(result),
                )
            return result
        finally:
            await response.aclose()

    async def post_json(self, path: str, config: dict[str, Any]) -> dict[str, Any]:
        if not self.allow_writes:
            raise PecanAPIError("API writes are disabled; set PECAN_ALLOW_WRITES=true to enable workflow submission")
        response = await self._request("POST", path, config=config)
        try:
            self._check_status(response, "POST")
            return self._json(response, "POST")
        finally:
            await response.aclose()

    async def read_file(
        self, workflow_id: str | int, filename: str, max_bytes: int = MAX_FILE_BYTES,
    ) -> dict[str, Any]:
        workflow_id = validate_id(workflow_id)
        filename = validate_filename(filename)
        return await self._download(
            f"/api/workflows/{workflow_id}/file/{quote(filename, safe='')}", filename, max_bytes,
        )

    async def read_run_file(
        self, run_id: str | int, filename: str, scope: str = "output", max_bytes: int = 262144,
    ) -> dict[str, Any]:
        run_id = validate_id(run_id)
        filename = validate_filename(filename)
        if scope not in ("input", "output"):
            raise ValueError("scope must be input or output")
        return await self._download(
            f"/api/runs/{run_id}/{scope}/{quote(filename, safe='')}", filename, max_bytes,
        )

    async def read_run_output_bytes(
        self, run_id: str | int, filename: str, max_bytes: int = MAX_RUN_OUTPUT_BYTES,
    ) -> bytes:
        """Read a bounded binary run output without text decoding or caching."""
        run_id = validate_id(run_id)
        filename = validate_filename(filename)
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        path = f"/api/runs/{run_id}/output/{quote(filename, safe='')}"
        attempt = 0
        while attempt < 3:
            response = await self._request("GET", path, stream=True, _retry_offset=attempt)
            attempt = response.extensions["pecan_retry_attempt"]
            try:
                self._check_status(response, "run output download")
                try:
                    declared_size = int(response.headers.get("content-length", ""))
                except ValueError:
                    declared_size = None
                if declared_size is not None and declared_size > max_bytes:
                    raise PecanAPIError("API run output exceeds the requested byte limit")
                # One chunk holds at most the limit plus an overflow sentinel.
                # Each retry starts a fresh iterator and discards its partial body.
                async for content in response.aiter_bytes(chunk_size=max_bytes + 1):
                    if len(content) > max_bytes:
                        raise PecanAPIError("API run output exceeds the requested byte limit")
                    return content
                return b""
            except (httpx.ConnectError, httpx.TimeoutException):
                if attempt == 2:
                    raise PecanAPIError("API run output download failed due to a network or protocol error") from None
            except httpx.HTTPError:
                raise PecanAPIError("API run output download failed due to a network or protocol error") from None
            finally:
                await response.aclose()
            await asyncio.sleep(_RETRY_DELAYS[attempt])
            attempt += 1
        raise AssertionError("Unreachable download retry state")

    async def read_posterior(
        self, posterior_id: str | int, filename: str | None = None,
    ) -> dict[str, Any]:
        posterior_id = validate_id(posterior_id)
        if filename is not None:
            filename = validate_filename(filename)
        return await self._download(
            f"/api/posteriors/{posterior_id}", filename or f"posterior-{posterior_id}", MAX_FILE_BYTES,
            allow_json=True, params={"filename": filename} if filename is not None else None,
            posterior_hint=filename is None,
        )

    async def _download(
        self, path: str, filename: str, max_bytes: int, *, allow_json: bool = False,
        params: Mapping[str, Any] | None = None, posterior_hint: bool = False,
    ) -> dict[str, Any]:
        max_bytes = _validated_max_bytes(max_bytes)
        # Header failures and buffered body failures share the same three-attempt budget.
        attempt = 0
        while attempt < 3:
            response = await self._request("GET", path, params=params, stream=True, _retry_offset=attempt)
            attempt = response.extensions["pecan_retry_attempt"]
            try:
                if posterior_hint and response.status_code == 400:
                    async for chunk in response.aiter_bytes(chunk_size=4096):
                        if b"Multiple matches. Please specify filename" in chunk:
                            raise PecanAPIError(
                                "API posterior download requires an explicit filename",
                                status_code=400,
                                hint="Call pecan_search_posteriors to find the available files, then retry with an explicit filename.",
                            )
                        break
                return await self._read_download(response, filename, max_bytes, allow_json=allow_json)
            except (httpx.ConnectError, httpx.TimeoutException):
                if attempt == 2:
                    raise PecanAPIError("API file download failed due to a network or protocol error") from None
            except httpx.HTTPError:
                raise PecanAPIError("API file download failed due to a network or protocol error") from None
            finally:
                await response.aclose()
            await asyncio.sleep(_RETRY_DELAYS[attempt])
            attempt += 1
        raise AssertionError("Unreachable download retry state")

    async def _read_download(
        self, response: httpx.Response, filename: str, max_bytes: int, *, allow_json: bool,
    ) -> dict[str, Any]:
        self._check_status(response, "file download")
        try:
            declared_size = int(response.headers.get("content-length", ""))
            if declared_size < 0:
                declared_size = None
        except ValueError:
            declared_size = None
        limit_label = "1 MiB" if max_bytes == MAX_FILE_BYTES else f"{max_bytes} byte"
        if declared_size is not None and declared_size > max_bytes:
            return self._file_notice(
                filename, declared_size,
                f"File exceeds the {limit_label} download limit; content was not read.",
            )
        if PurePosixPath(filename).suffix.lower() in _BINARY_SUFFIXES:
            return self._file_notice(
                filename, declared_size or 0,
                "Binary file; content was not read. size_bytes is a lower bound when unknown.",
            )
        size = 0
        content = bytearray()
        decoder = codecs.getincrementaldecoder("utf-8")()
        async for chunk in response.aiter_bytes(chunk_size=min(4096, max_bytes)):
            size += len(chunk)
            if size > max_bytes or (size == max_bytes and declared_size != max_bytes):
                return self._file_notice(
                    filename, min(size, max_bytes),
                    f"File reaches the {limit_label} download limit; download stopped. size_bytes is a lower bound.",
                )
            content.extend(chunk)
            if any((byte < 32 and byte not in (9, 10, 13)) or byte == 127 for byte in chunk):
                return self._file_notice(
                    filename, size,
                    "Binary file; content is not displayed. size_bytes is a lower bound.",
                )
            try:
                decoder.decode(chunk)
            except UnicodeDecodeError:
                return self._file_notice(
                    filename, size,
                    "Binary or non-UTF-8 file; content is not displayed. size_bytes is a lower bound.",
                )
            if size == max_bytes:
                break
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if allow_json and (content_type == "application/json" or content_type.endswith("+json")):
            json_response = httpx.Response(200, content=bytes(content))
            return self._json(json_response, "posterior download")
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            return self._file_notice(filename, size, "Binary or non-UTF-8 file; content is not displayed.")
        return {"text": text, "filename": filename, "size_bytes": size}

    @staticmethod
    def _file_notice(filename: str, size: int, notice: str) -> dict[str, Any]:
        return {"filename": filename, "size_bytes": size, "notice": notice}
