"""Read-only, ambiguity-aware construction of minimal PEcAn configurations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date
import re
from typing import Any
from xml.etree import ElementTree as ET

from .client import PecanAPIError, PecanClient, validate_id

_XML_DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>'
_CATALOGS = {
    "model": ("models", "model_name", ("model_id", "id")),
    "site": ("sites", "sitename", ("id", "site_id")),
    "pft": ("pfts", "pft_name", ("pft_id", "id")),
}


def _scalar(value: Any) -> Any:
    """R serializers sometimes wrap every detail field in a singleton array."""
    while isinstance(value, list) and len(value) == 1:
        value = value[0]
    return value


def _record(row: dict) -> dict:
    return {key: _scalar(value) for key, value in row.items()}


def _identifier(row: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        if row.get(key) is not None:
            try:
                return validate_id(_scalar(row[key]))
            except ValueError:
                return None
    return None


def _candidates(rows: list[dict], keys: tuple[str, ...]) -> list[dict]:
    """Collapse duplicate catalog rows, never collapse different identifiers."""
    result = {}
    for raw in rows:
        row = _record(raw)
        ident = _identifier(row, keys)
        if ident is not None:
            result.setdefault(ident, {**row, "id": ident})
    return list(result.values())


def _calendar_date(value: Any) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}([-\/])[0-9]{2}\1[0-9]{2}", value):
        raise ValueError("Date must be a real calendar date in YYYY-MM-DD or YYYY/MM/DD format.")
    try:
        return date.fromisoformat(value.replace("/", "-"))
    except ValueError:
        raise ValueError("Date must be a real calendar date in YYYY-MM-DD or YYYY/MM/DD format.") from None


def _xml_config(config: dict) -> str:
    root = ET.Element("pecan")

    def append(parent: ET.Element, key: str, value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                append(parent, key, item)
            return
        child = ET.SubElement(parent, key)
        if isinstance(value, dict):
            for name, item in value.items():
                append(child, name, item)
        else:
            child.text = str(value)

    for name, value in config.items():
        append(root, name, value)
    return _XML_DECLARATION + "\n" + ET.tostring(root, encoding="unicode")


async def build_workflow_config(
    client: PecanClient,
    validate: Callable[[PecanClient, dict | str], Awaitable[dict]],
    *,
    pft_names: list[str],
    start_date: str,
    end_date: str,
    model_id: str | int | None = None,
    model_name: str | None = None,
    site_id: str | int | None = None,
    site_name: str | None = None,
    met_input_id: str | int | None = None,
    ensemble_size: int = 1,
    ensemble_variable: str = "NPP",
    host_name: str = "docker",
    output_format: str = "json",
) -> dict:
    """Resolve live references and validate a configuration without submitting it.

    Catalog matches are exact and case-sensitive. Installed models and input
    hosts can resolve ambiguity only when they identify exactly one candidate.
    """
    errors: list[dict] = []
    result = {
        "ready": False,
        "config": None,
        "resolved": {"model": None, "site": None, "pfts": [], "met_input": None},
        "ambiguities": {},
        "validation": {"valid": False, "errors": errors, "warnings": []},
        "notes": [],
    }

    def error(field: str, message: str, **details: Any) -> None:
        errors.append({"field": field, "message": message, **details})

    ids = {}
    for field, value in (("model_id", model_id), ("site_id", site_id), ("met_input_id", met_input_id)):
        if value is not None:
            try:
                ids[field] = validate_id(value)
            except ValueError as exc:
                error(field, str(exc))
    for kind, ident, name in (("model", model_id, model_name), ("site", site_id, site_name)):
        if ident is None and name is None:
            error(kind, f"Provide {kind}_id or {kind}_name.")
        if name is not None and (not isinstance(name, str) or not name.strip()):
            error(f"{kind}_name", "Name must be a nonempty string.")
    if not isinstance(pft_names, list) or not pft_names or any(
        not isinstance(name, str) or not name.strip() for name in pft_names
    ):
        error("pft_names", "Provide a nonempty list of nonempty PFT names.")
    dates = {}
    for field, value in (("start_date", start_date), ("end_date", end_date)):
        try:
            dates[field] = _calendar_date(value)
        except ValueError as exc:
            error(field, str(exc))
    if len(dates) == 2 and dates["end_date"] < dates["start_date"]:
        error("end_date", "End date must not precede start date.")
    if type(ensemble_size) is not int or ensemble_size <= 0:
        error("ensemble_size", "Ensemble size must be a positive integer, not a boolean.")
    for field, value in (("host_name", host_name), ("ensemble_variable", ensemble_variable)):
        if not isinstance(value, str) or not value.strip():
            error(field, "Value must be a nonempty string.")
    if output_format not in ("json", "xml"):
        error("output_format", "Output format must be 'json' or 'xml'.")
    if errors:
        return result

    async def resolve(kind: str, ident: str | None, name: str | None) -> dict | None:
        endpoint, name_key, id_keys = _CATALOGS[kind]
        field = f"{kind}_id" if ident is not None else f"{kind}_name"
        try:
            if ident is not None:
                row = _record(await client.get_json(f"/api/{endpoint}/{ident}"))
                actual_id = _identifier(row, id_keys)
                if any(row.get(key) is not None for key in id_keys) and actual_id != ident:
                    error(field, "Detail metadata does not match the requested identifier.")
                    return None
                if name is not None and row.get(name_key) != name:
                    error(f"{kind}_name", "Provided name does not exactly match the identifier's metadata.")
                    return None
                return {**row, "id": ident}
            search = {name_key: "^" + re.escape(name) + "$"}
            model_type = (result["resolved"]["model"] or {}).get("model_type") if kind == "pft" else None
            if model_type:
                search["model_type"] = "^" + re.escape(model_type) + "$"
            response = await client.get_json(f"/api/{endpoint}/", search, list_key=endpoint)
            matches = _candidates(
                [row for row in response[endpoint] if _scalar(row.get(name_key)) == name], id_keys,
            )
            if model_type:
                matches = [row for row in matches if row.get("model_type") == model_type]
            if len(matches) > 1 and kind == "model":
                installed = await client.get_json(
                    "/api/availableModels/", {"machine_name": host_name}, list_key="models",
                )
                installed_ids = {_identifier(row, id_keys) for row in installed["models"]}
                narrowed = [row for row in matches if row["id"] in installed_ids]
                if len(narrowed) == 1:
                    result["notes"].append(
                        f"Selected model {narrowed[0]['id']} from exact name matches because it is "
                        f"the only matching model installed on host {host_name}."
                    )
                    return narrowed[0]
                # Preserve all candidates if none is installed, rather than pretending no name matched.
                if narrowed:
                    matches = narrowed
            if len(matches) == 1:
                return matches[0]
            if matches:
                if kind == "pft":
                    result["ambiguities"].setdefault("pfts", {})[name] = matches
                else:
                    result["ambiguities"][kind] = matches
                error(field, "Multiple exact matches require an explicit identifier.", candidates=matches)
            else:
                error(field, "No exact name match with a numeric identifier was found.", candidates=[])
        except PecanAPIError as exc:
            error(field, str(exc))
        return None

    resolved = result["resolved"]
    resolved["model"] = await resolve("model", ids.get("model_id"), model_name)
    if resolved["model"] is not None and ids.get("model_id") is None:
        # List rows omit model_type. Read authoritative detail metadata before
        # resolving PFT names, which can be shared by unrelated model families.
        resolved["model"] = await resolve("model", resolved["model"]["id"], model_name)
    resolved["site"] = await resolve("site", ids.get("site_id"), site_name)
    for name in pft_names:
        pft = await resolve("pft", None, name)
        if pft is not None:
            resolved["pfts"].append(pft)

    if resolved["model"] is not None and resolved["site"] is not None:
        try:
            rows = []
            seen = set()
            offset = 0
            while True:
                page = await client.get_json("/api/inputs/", {
                    "model_id": resolved["model"]["id"], "site_id": resolved["site"]["id"],
                    "limit": 500, "offset": offset,
                }, list_key="inputs")
                for raw in page["inputs"]:
                    row = _record(raw)
                    ident = _identifier(row, ("id", "input_id"))
                    if ident is None or row.get("tag", "met") != "met":
                        continue
                    key = (ident, row.get("hostname"), row.get("file_name"), row.get("file_path"))
                    # File metadata must consist of scalar values, as in the live API.
                    if any(value is not None and not isinstance(value, (str, int, float, bool)) for value in key):
                        raise PecanAPIError("API inputs returned invalid file metadata")
                    if key not in seen:
                        seen.add(key)
                        rows.append({**row, "id": ident})
                if len(page["inputs"]) < 500:
                    break
                offset += 500
            explicit = ids.get("met_input_id")
            choices = [row for row in rows if row["id"] == explicit] if explicit is not None else rows
            if not choices:
                error("met_input_id", "Meteorology input was not found among inputs compatible with this model and site.", candidates=[])
            else:
                distinct_ids = {row["id"] for row in choices}
                if explicit is None and len(distinct_ids) > 1:
                    host_matches = [row for row in choices if row.get("hostname") == host_name]
                    if len({row["id"] for row in host_matches}) == 1:
                        choices = host_matches
                        distinct_ids = {row["id"] for row in choices}
                        result["notes"].append(
                            f"Selected meteorology input {choices[0]['id']} because it is the only "
                            f"compatible input identifier on host {host_name}."
                        )
                if len(distinct_ids) != 1:
                    result["ambiguities"]["met_input"] = choices
                    error("met_input_id", "Multiple compatible meteorology input identifiers require an explicit choice.", candidates=choices)
                else:
                    selected_id = choices[0]["id"]
                    records = [row for row in rows if row["id"] == selected_id]
                    host_records = [row for row in records if row.get("hostname") == host_name]
                    selected = (host_records or records)[0]
                    resolved["met_input"] = selected
                    if len(records) > 1:
                        result["notes"].append(
                            f"Meteorology input {selected_id} has {len(records)} distinct file/host records; "
                            "these share one input identifier and do not create an identifier ambiguity."
                        )
        except PecanAPIError as exc:
            error("met_input_id", str(exc))

    if errors or result["ambiguities"]:
        return result
    config = {
        "model": {"id": resolved["model"]["id"]},
        "run": {
            "site": {"id": resolved["site"]["id"]},
            "inputs": {"met": {"id": resolved["met_input"]["id"]}},
            "start": {"date": dates["start_date"].isoformat().replace("-", "/")},
            "end": {"date": dates["end_date"].isoformat().replace("-", "/")},
        },
        "pfts": {"pft": [{"name": name} for name in pft_names]},
        "ensemble": {"size": ensemble_size, "variable": ensemble_variable},
        "host": {"name": host_name},
    }
    result["config"] = config
    validation_input: dict | str = config
    if output_format == "xml":
        result["formatted_xml"] = _xml_config(config)
        validation_input = result["formatted_xml"]
    try:
        result["validation"] = await validate(client, validation_input)
    except PecanAPIError as exc:
        error("config", str(exc))
    result["ready"] = result["validation"].get("valid") is True and not result["ambiguities"]
    return result
