"""Normalize bounded, server-local UTF-8 PEcAn XML for workflow preflight."""

from __future__ import annotations

import io
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET

MAX_CONFIG_BYTES = 1_048_576
_XML_WHITESPACE = " \t\r\n"
_UNSAFE_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_XML_DECLARATION = re.compile(r"<\?xml(?:\s|\?>)")
_ENCODING = re.compile(r"\bencoding\s*=\s*(['\"])([^'\"]*)\1")


def _xml_text(config: str) -> str:
    try:
        if len(config) > MAX_CONFIG_BYTES or len(config.encode("utf-8")) > MAX_CONFIG_BYTES:
            raise ValueError("XML configuration exceeds the 1 MiB size limit.")
    except UnicodeError:
        raise ValueError("XML configuration must use UTF-8 encoding.") from None

    candidate = config.lstrip(_XML_WHITESPACE).removeprefix("\ufeff").lstrip(_XML_WHITESPACE)
    if candidate.startswith("<"):
        return candidate

    try:
        path = Path(config.strip()).expanduser()
        if path.suffix.lower() != ".xml" or "://" in config:
            raise ValueError("Expected raw XML or a server-local .xml file path.")
        with path.open("rb") as source:
            data = source.read(MAX_CONFIG_BYTES + 1)
    except (OSError, RuntimeError):
        raise ValueError("Unable to read the server-local XML configuration file.") from None
    except ValueError:
        raise ValueError("Expected raw XML or a readable server-local .xml file path.") from None

    if len(data) > MAX_CONFIG_BYTES:
        raise ValueError("XML configuration exceeds the 1 MiB size limit.")
    try:
        return data.decode("utf-8-sig").lstrip(_XML_WHITESPACE)
    except UnicodeError:
        raise ValueError("XML configuration must use UTF-8 encoding.") from None


def _element_values(root: ET.Element) -> dict[str, Any]:
    # Iterative postorder conversion also handles deeply nested bounded XML
    # without exposing a Python recursion failure to the caller.
    values: dict[ET.Element, Any] = {}
    for element in reversed(list(root.iter())):
        if element.attrib:
            raise ValueError("XML attributes are not supported in workflow configurations.")
        children = list(element)
        if not children:
            values[element] = (element.text or "").strip()
            continue
        if (element.text or "").strip() or any((child.tail or "").strip() for child in children):
            raise ValueError("Mixed XML text and child elements are not supported.")
        result: dict[str, Any] = {}
        repeated: set[str] = set()
        for child in children:
            name = child.tag
            value = values.pop(child)
            if name in repeated:
                result[name].append(value)
            elif name in result:
                result[name] = [result[name], value]
                repeated.add(name)
            else:
                result[name] = value
        values[element] = result
    value = values[root]
    if isinstance(value, dict):
        return value
    if value:
        raise ValueError("The pecan XML root must contain configuration elements.")
    return {}


def parse_config_input(config: dict | str) -> tuple[dict, list[dict]]:
    """Return a JSON-equivalent workflow configuration and preflight warnings.

    Dictionaries are returned unchanged, with no XML-specific validation. Strings
    must be raw XML or a server-local .xml path (case-insensitive, with ~ expanded),
    never JSON text or a remote URL. Both XML text and file bytes are capped at
    1 MiB. Files must be UTF-8; an optional UTF-8 BOM and leading XML whitespace
    are accepted. An explicit encoding declaration must also specify UTF-8.

    The pecan root is removed. Child tags become keys, repeated sibling tags
    become lists, and leaf values remain stripped strings, including empty tags
    as empty strings. Attributes, mixed text/children, namespaces, DTDs and entity
    declarations are rejected. No includes or external resources are resolved.
    Missing XML declarations produce a warning for the PEcAn API parsing quirk.
    All input failures raise ValueError without source contents or file paths.
    """
    if isinstance(config, dict):
        return config, []
    if not isinstance(config, str):
        raise ValueError("Configuration must be a dictionary, raw XML, or a server-local .xml file path.")

    text = _xml_text(config)
    if _UNSAFE_DECLARATION.search(text):
        raise ValueError("XML DTD and entity declarations are not supported.")

    has_declaration = _XML_DECLARATION.match(text) is not None
    if has_declaration:
        declaration = text.partition("?>")[0]
        encoding = _ENCODING.search(declaration)
        if encoding and encoding.group(2).lower() not in {"utf-8", "utf8"}:
            raise ValueError("XML configuration must use UTF-8 encoding.")
    try:
        parser = ET.iterparse(io.StringIO(text), events=("start-ns",))
        for _event, _namespace in parser:
            raise ValueError("XML namespaces are not supported in workflow configurations.")
        root = parser.root
    except ET.ParseError:
        raise ValueError("Malformed XML configuration.") from None

    if root.tag != "pecan":
        raise ValueError("XML configuration must have a pecan root element.")
    normalized = _element_values(root)
    warnings: list[dict] = []
    if not has_declaration:
        warnings.append({
            "field": "xml_declaration",
            "message": "XML declaration is missing. The PEcAn API has an XML parsing quirk; "
                       "include a UTF-8 XML declaration before submitting XML directly to the API.",
        })
    return normalized, warnings
