"""Command-line entry point; stdout is reserved for the MCP protocol."""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import re
import sys
from collections.abc import Sequence

from .server import create_server


class _ExcludeHTTPLogs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not any(
            record.name == name or record.name.startswith(name + ".")
            for name in ("httpx", "httpcore")
        )


def _configure_logging() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(_ExcludeHTTPLogs())
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.setLevel(logging.CRITICAL + 1)
        logger.disabled = True


def _host(value: str) -> str:
    if not value or len(value) > 253:
        raise ValueError("host must be an IP address or hostname")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        labels = value.removesuffix(".").split(".")
        if not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in labels
        ):
            raise ValueError("host must be an IP address or hostname") from None
    return value


def _port(value: str) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError("port must be an integer from 1 to 65535")
    try:
        number = int(value)
    except ValueError:
        raise ValueError("port must be an integer from 1 to 65535") from None
    if not 1 <= number <= 65535:
        raise ValueError("port must be an integer from 1 to 65535")
    return number


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Expose the PEcAn API through MCP.")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"))
    parser.add_argument("--host", help="HTTP bind address (default: 127.0.0.1)")
    parser.add_argument("--port", help="HTTP port (default: 8765)")
    args = parser.parse_args(argv)

    transport = args.transport if args.transport is not None else os.getenv("PECAN_MCP_TRANSPORT", "stdio")
    if transport not in ("stdio", "streamable-http"):
        parser.error("PECAN_MCP_TRANSPORT must be stdio or streamable-http")
    try:
        host = _host(args.host if args.host is not None else os.getenv("PECAN_MCP_HOST", "127.0.0.1"))
        port = _port(args.port if args.port is not None else os.getenv("PECAN_MCP_PORT", "8765"))
    except ValueError as exc:
        parser.error(str(exc))

    _configure_logging()
    try:
        server = create_server()
        if transport == "streamable-http" and not callable(
            getattr(server, "run_streamable_http_async", None)
        ):
            parser.error(
                "streamable-http requires MCP Python SDK >=1.8.0; "
                "run uv sync --upgrade-package mcp"
            )
        server.settings.host = host
        server.settings.port = port
        server.run(transport=transport)
    except KeyboardInterrupt:
        return
    except Exception:
        # SDK/client errors may contain upstream URLs, auth, or response bodies.
        # Do not print exception messages or tracebacks into client logs.
        logging.error("MCP server stopped unexpectedly; check PEcAn configuration and server availability.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
