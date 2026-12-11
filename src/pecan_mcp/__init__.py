"""A standalone MCP interface to PEcAn's HTTP API."""

from .client import PecanAPIError, PecanClient, validate_filename, validate_id, validate_limit
from .parsers import parse_status_lines, tail_text

__version__ = "0.3.0"

__all__ = [
    "__version__",
    "PecanAPIError",
    "PecanClient",
    "parse_status_lines",
    "tail_text",
    "validate_filename",
    "validate_id",
    "validate_limit",
]
