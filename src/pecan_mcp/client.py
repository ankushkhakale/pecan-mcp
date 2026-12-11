"""Bounded, credential-safe access to the PEcAn HTTP API."""

from __future__ import annotations

import math
import os
import re
import unicodedata
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

MAX_FILE_BYTES = 1024 * 1024
_ALLOWED_LIMITS = (10, 20, 50, 100, 500)
_BINARY_SUFFIXES = frozenset({
    ".nc", ".nc4", ".cdf", ".h5", ".hdf", ".hdf5", ".rdata", ".rda",
    ".rds", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff",
    ".bmp", ".ico", ".zip", ".gz", ".bz2", ".xz", ".tar", ".7z",
    ".sqlite", ".db", ".parquet", ".arrow", ".feather", ".bin", ".exe",
})


class PecanAPIError(RuntimeError):
    """An API failure whose public message never includes upstream content."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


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
    ) -> None:
        self._base_url = _validated_url(base_url)
        if (username is None) != (password is None) or (
            username is not None and (not username or not password)
        ):
            raise ValueError("PECAN_API_USER and PECAN_API_PASSWORD must both be provided or both omitted")
        self._auth = httpx.BasicAuth(username, password) if username is not None else None
        self._timeout = _validated_timeout(timeout)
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
    ) -> httpx.Response:
        if self._client is None:
            raise PecanAPIError("API client must be used within an async context")
        url = self._url(path)
        clean_params = {key: value for key, value in (params or {}).items() if value is not None}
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
            return response
        except httpx.HTTPError:
            raise PecanAPIError(f"API {method} failed due to a network or protocol error") from None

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
        response = await self._request("GET", path, params=params)
        try:
            if response.status_code == 404 and list_key is not None:
                return {list_key: [], "count": 0}
            self._check_status(response, "GET")
            return self._json(response, "GET", list_key=list_key)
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

    async def read_file(self, workflow_id: str | int, filename: str) -> dict[str, Any]:
        workflow_id = validate_id(workflow_id)
        filename = validate_filename(filename)
        response = await self._request(
            "GET", f"/api/workflows/{workflow_id}/file/{quote(filename, safe='')}", stream=True
        )
        try:
            self._check_status(response, "file download")
            try:
                declared_size = int(response.headers.get("content-length", ""))
                if declared_size < 0:
                    declared_size = None
            except ValueError:
                declared_size = None
            if declared_size is not None and declared_size > MAX_FILE_BYTES:
                return self._file_notice(filename, declared_size, "File exceeds the 1 MiB download limit; content was not read.")
            binary_extension = PurePosixPath(filename).suffix.lower() in _BINARY_SUFFIXES
            size = 0
            content = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                size += len(chunk)
                if size > MAX_FILE_BYTES or (
                    size == MAX_FILE_BYTES and declared_size != MAX_FILE_BYTES
                ):
                    return self._file_notice(
                        filename, size,
                        "File reaches the 1 MiB download limit; download stopped. size_bytes is a lower bound.",
                    )
                if not binary_extension:
                    content.extend(chunk)
                if size == MAX_FILE_BYTES:
                    break
            if binary_extension or any(
                (byte < 32 and byte not in (9, 10, 13)) or byte == 127 for byte in content
            ):
                return self._file_notice(filename, size, "Binary file; content is not displayed.")
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                return self._file_notice(filename, size, "Binary or non-UTF-8 file; content is not displayed.")
            return {"text": text, "filename": filename, "size_bytes": size}
        except httpx.HTTPError:
            raise PecanAPIError("API file download failed due to a network or protocol error") from None
        finally:
            await response.aclose()

    @staticmethod
    def _file_notice(filename: str, size: int, notice: str) -> dict[str, Any]:
        return {"filename": filename, "size_bytes": size, "notice": notice}
