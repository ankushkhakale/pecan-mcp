"""Consumer-visible, read-only configuration construction against an isolated API."""

from copy import deepcopy
import re
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import httpx
import pytest

from pecan_mcp.builder import build_workflow_config
from pecan_mcp.client import PecanAPIError, PecanClient
from pecan_mcp.configs import parse_config_input
from pecan_mcp.server import create_server, validate_workflow_config


class Catalog:
    def __init__(self):
        self.models = [{"model_id": 17, "model_name": "SIPNET", "revision": "2.2.0"}]
        self.sites = [{"id": 676, "sitename": "Forest"}]
        self.pfts = [{"pft_id": 4, "pft_name": "temperate.deciduous"}]
        self.installed = [{"model_id": 17}]
        self.inputs = [{"id": 38, "tag": "met", "hostname": "docker", "file_name": "met.nc", "file_path": "met"}]
        self.details = {}
        self.failures = {}
        self.seen = []
        self.input_pages = None

    def respond(self, request):
        self.seen.append(request)
        assert request.method == "GET", "The builder must never submit a workflow"
        path = request.url.path
        if path in self.failures:
            return httpx.Response(self.failures[path], json={"error": "private_upstream_marker"})
        if path in self.details:
            return httpx.Response(200, json=self.details[path])
        if path == "/api/availableModels/":
            return httpx.Response(200, json={"models": self.installed})
        if path == "/api/inputs/":
            offset = int(request.url.params.get("offset", "0"))
            rows = self.input_pages[offset] if self.input_pages is not None else self.inputs[offset:offset + 500]
            return httpx.Response(200, json={"inputs": rows, "next_page": "https://untrusted.invalid/steal"})
        for endpoint, rows, id_key in (("models", self.models, "model_id"),
                                       ("sites", self.sites, "id"),
                                       ("pfts", self.pfts, "pft_id")):
            if path == f"/api/{endpoint}/":
                # Deliberately return near matches too, just as permissive APIs can.
                return httpx.Response(200, json={endpoint: rows})
            prefix = f"/api/{endpoint}/"
            if path.startswith(prefix):
                ident = path[len(prefix):]
                found = next((row for row in rows if str(row[id_key]) == ident), None)
                return httpx.Response(200, json=found) if found else httpx.Response(404)
        return httpx.Response(404)


async def build(catalog, *, callback=validate_workflow_config, **changes):
    arguments = {
        "model_name": "SIPNET", "site_id": "676", "pft_names": ["temperate.deciduous"],
        "start_date": "2004-01-01", "end_date": "2004/12/31", "ensemble_size": 2,
        "ensemble_variable": "NPP", "host_name": "docker", "output_format": "json",
    }
    arguments.update(changes)
    async with PecanClient(transport=httpx.MockTransport(catalog.respond), cache_ttl_seconds=0) as client:
        return await build_workflow_config(client, callback, **arguments)


def expected_config():
    return {
        "model": {"id": "17"},
        "run": {"site": {"id": "676"}, "inputs": {"met": {"id": "38"}},
                "start": {"date": "2004/01/01"}, "end": {"date": "2004/12/31"}},
        "pfts": {"pft": [{"name": "temperate.deciduous"}]},
        "ensemble": {"size": 2, "variable": "NPP"}, "host": {"name": "docker"},
    }


async def test_json_configuration_resolves_live_ids_and_validates_without_posting():
    catalog = Catalog()
    result = await build(catalog)
    assert result["ready"] is True
    assert result["config"] == expected_config()
    assert result["validation"] == {"valid": True, "errors": [], "warnings": []}
    assert result["resolved"]["model"]["id"] == "17"
    assert result["resolved"]["pfts"][0]["id"] == "4"
    assert result["resolved"]["met_input"]["id"] == "38"
    assert result["ambiguities"] == {}
    assert "formatted_xml" not in result
    assert all(request.method == "GET" for request in catalog.seen)


async def test_registered_tool_builds_xml_that_reparses_and_passes_real_validation():
    catalog = Catalog()
    catalog.pfts.append({"pft_id": 5, "pft_name": "A & B < C"})
    async with PecanClient(transport=httpx.MockTransport(catalog.respond)) as client:
        server = create_server(client)
        tool = server._tool_manager.get_tool("pecan_build_workflow_config")
        context = SimpleNamespace(request_context=SimpleNamespace(lifespan_context={"client": client}))
        result = await tool.fn(
            context, model_id="17", site_name="Forest", pft_names=["temperate.deciduous", "A & B < C"],
            start_date="2004-01-01", end_date="2004-12-31", ensemble_size=2, output_format="xml",
        )
    assert result["ready"] is True
    assert result["formatted_xml"].startswith('<?xml version="1.0" encoding="UTF-8"?>\n')
    root = ET.fromstring(result["formatted_xml"])
    assert [element.findtext("name") for element in root.findall("pfts/pft")] == ["temperate.deciduous", "A & B < C"]
    parsed, warnings = parse_config_input(result["formatted_xml"])
    expected = deepcopy(result["config"])
    expected["ensemble"]["size"] = "2"
    assert parsed == expected
    assert warnings == []
    assert result["validation"]["valid"] is True
    assert all(request.method == "GET" for request in catalog.seen)


async def test_xml_single_pft_preserves_semantics_without_an_extra_list_wrapper():
    result = await build(Catalog(), output_format="xml")
    parsed, warnings = parse_config_input(result["formatted_xml"])
    expected = deepcopy(result["config"])
    expected["pfts"]["pft"] = expected["pfts"]["pft"][0]
    expected["ensemble"]["size"] = "2"
    assert parsed == expected
    assert warnings == []
    assert result["ready"] is True


async def test_exact_names_escape_regex_and_ignore_case_and_pattern_near_matches():
    catalog = Catalog()
    catalog.models = [{"model_id": 17, "model_name": "SIP.NET+(x)"},
                      {"model_id": 18, "model_name": "sip.net+(x)"},
                      {"model_id": 19, "model_name": "SIPXNET+(x)"}]
    catalog.sites += [{"id": 677, "sitename": "forest"}, {"id": 678, "sitename": "Forest extra"}]
    catalog.pfts += [{"pft_id": 5, "pft_name": "temperateXdeciduous"},
                     {"pft_id": 6, "pft_name": "Temperate.deciduous"}]
    result = await build(catalog, model_name="SIP.NET+(x)", site_id=None, site_name="Forest")
    assert result["ready"] is True
    assert result["resolved"]["model"]["id"] == "17"
    assert result["resolved"]["site"]["id"] == "676"
    assert result["resolved"]["pfts"][0]["id"] == "4"
    model_query = next(request for request in catalog.seen if request.url.path == "/api/models/")
    assert model_query.url.params["model_name"] == "^" + re.escape("SIP.NET+(x)") + "$"


async def test_detail_singleton_fields_are_normalized_and_names_must_agree():
    catalog = Catalog()
    catalog.details = {
        "/api/models/17": {"model_id": [17], "model_name": ["SIPNET"], "revision": ["2.2.0"]},
        "/api/sites/676": {"id": [676], "sitename": ["Forest"]},
    }
    result = await build(catalog, model_id=17, site_name="Forest")
    assert result["ready"] is True
    assert result["resolved"]["model"]["model_id"] == 17
    assert result["resolved"]["model"]["model_name"] == "SIPNET"
    assert result["resolved"]["site"]["sitename"] == "Forest"


@pytest.mark.parametrize("changes,field", [
    ({"model_id": "17", "model_name": "sipnet"}, "model_name"),
    ({"site_name": "Different"}, "site_name"),
])
async def test_id_name_disagreement_never_produces_a_config(changes, field):
    result = await build(Catalog(), **changes)
    assert result["ready"] is False
    assert result["config"] is None
    assert any(error["field"] == field for error in result["validation"]["errors"])


@pytest.mark.parametrize("changes,field", [
    ({"model_id": "../17"}, "model_id"),
    ({"site_id": True}, "site_id"),
    ({"met_input_id": 1.5}, "met_input_id"),
    ({"model_name": None}, "model"),
    ({"model_name": " "}, "model_name"),
    ({"site_id": None}, "site"),
    ({"site_name": "", "site_id": None}, "site_name"),
    ({"pft_names": []}, "pft_names"),
    ({"pft_names": "temperate.deciduous"}, "pft_names"),
    ({"pft_names": [" "]}, "pft_names"),
    ({"pft_names": [None]}, "pft_names"),
    ({"start_date": "2003-02-29"}, "start_date"),
    ({"start_date": "2004-02/29"}, "start_date"),
    ({"start_date": "2004-1-01"}, "start_date"),
    ({"end_date": "2003-12-31"}, "end_date"),
    ({"end_date": "2004-13-01"}, "end_date"),
    ({"ensemble_size": True}, "ensemble_size"),
    ({"ensemble_size": 0}, "ensemble_size"),
    ({"ensemble_size": 1.5}, "ensemble_size"),
    ({"host_name": " "}, "host_name"),
    ({"ensemble_variable": ""}, "ensemble_variable"),
    ({"output_format": "yaml"}, "output_format"),
])
async def test_invalid_inputs_return_structured_errors_without_network(changes, field):
    catalog = Catalog()
    result = await build(catalog, **changes)
    assert result["ready"] is False
    assert result["config"] is None
    assert result["validation"]["valid"] is False
    assert any(error["field"] == field for error in result["validation"]["errors"])
    assert catalog.seen == []


async def test_real_leap_day_and_equal_dates_are_accepted():
    result = await build(Catalog(), start_date="2004/02/29", end_date="2004-02-29")
    assert result["ready"] is True
    assert result["config"]["run"]["start"]["date"] == "2004/02/29"
    assert result["config"]["run"]["end"]["date"] == "2004/02/29"


@pytest.mark.parametrize("kind,changes", [
    ("model", {"model_name": "Missing"}),
    ("site", {"site_id": None, "site_name": "Missing"}),
    ("pft", {"pft_names": ["Missing"]}),
])
async def test_missing_catalog_names_do_not_fall_back_to_near_matches(kind, changes):
    result = await build(Catalog(), **changes)
    assert result["ready"] is False
    assert result["config"] is None
    assert any(error["field"] == kind + "_name" and error["candidates"] == []
               for error in result["validation"]["errors"])


async def test_installed_model_uniquely_resolves_exact_name_ambiguity():
    catalog = Catalog()
    catalog.models += [{"model_id": 18, "model_name": "SIPNET", "revision": "9.9.9"}]
    result = await build(catalog)
    assert result["ready"] is True
    assert result["config"]["model"]["id"] == "17"
    assert any("installed" in note and "17" in note for note in result["notes"])
    assert next(request for request in catalog.seen if request.url.path == "/api/availableModels/").url.params["machine_name"] == "docker"


@pytest.mark.parametrize("installed", [[], [{"model_id": 17}, {"model_id": 18}]])
async def test_model_ambiguity_never_chooses_first_or_latest(installed):
    catalog = Catalog()
    catalog.models += [{"model_id": 18, "model_name": "SIPNET", "revision": "9.9.9"}]
    catalog.installed = installed
    result = await build(catalog)
    assert result["ready"] is False
    assert result["config"] is None
    assert {row["id"] for row in result["ambiguities"]["model"]} == {"17", "18"}


async def test_explicit_model_id_resolves_catalog_ambiguity_without_installed_guess():
    catalog = Catalog()
    catalog.models += [{"model_id": 18, "model_name": "SIPNET"}]
    result = await build(catalog, model_id=18)
    assert result["ready"] is True
    assert result["config"]["model"]["id"] == "18"


@pytest.mark.parametrize("kind", ["site", "pft"])
async def test_site_and_pft_ambiguities_expose_exact_candidates(kind):
    catalog = Catalog()
    changes = {}
    if kind == "site":
        catalog.sites.append({"id": 677, "sitename": "Forest"})
        changes = {"site_id": None, "site_name": "Forest"}
    else:
        catalog.pfts.append({"pft_id": 5, "pft_name": "temperate.deciduous"})
    result = await build(catalog, **changes)
    assert result["ready"] is False
    assert result["config"] is None
    candidates = result["ambiguities"]["site"] if kind == "site" else result["ambiguities"]["pfts"]["temperate.deciduous"]
    assert len(candidates) == 2


async def test_met_ambiguity_exposes_distinct_ids_instead_of_choosing_first():
    catalog = Catalog()
    catalog.inputs.append({"id": 39, "tag": "met", "hostname": "docker"})
    result = await build(catalog)
    assert result["ready"] is False
    assert result["config"] is None
    assert {row["id"] for row in result["ambiguities"]["met_input"]} == {"38", "39"}


async def test_met_exact_host_preference_can_identify_one_input():
    catalog = Catalog()
    catalog.inputs.insert(0, {"id": 39, "tag": "met", "hostname": "docker-extra"})
    result = await build(catalog)
    assert result["ready"] is True
    assert result["config"]["run"]["inputs"]["met"]["id"] == "38"
    assert any("host docker" in note for note in result["notes"])


async def test_met_without_any_exact_host_match_remains_ambiguous():
    catalog = Catalog()
    catalog.inputs[0]["hostname"] = "docker-extra"
    catalog.inputs.append({"id": 39, "tag": "met", "hostname": "other"})
    result = await build(catalog)
    assert result["ready"] is False
    assert len(result["ambiguities"]["met_input"]) == 2


async def test_explicit_met_id_selects_replicated_records_and_deduplicates_rows():
    catalog = Catalog()
    first = catalog.inputs[0]
    catalog.inputs = [first, dict(first), {**first, "hostname": "other"}, {"id": 39, "tag": "met"}]
    result = await build(catalog, met_input_id=38)
    assert result["ready"] is True
    assert result["resolved"]["met_input"]["hostname"] == "docker"
    assert result["ambiguities"] == {}
    assert any("2 distinct file/host records" in note for note in result["notes"])


async def test_replicated_same_met_id_is_unambiguous_without_explicit_selection():
    catalog = Catalog()
    catalog.inputs += [{**catalog.inputs[0], "hostname": "other"}]
    result = await build(catalog)
    assert result["ready"] is True
    assert result["config"]["run"]["inputs"]["met"]["id"] == "38"
    assert result["notes"]


@pytest.mark.parametrize("rows", [[], [{"id": 38, "tag": "soil"}], [{"id": 39, "tag": "met"}]])
async def test_explicit_met_must_be_compatible_meteorology(rows):
    catalog = Catalog()
    catalog.inputs = rows
    result = await build(catalog, met_input_id=38)
    assert result["ready"] is False
    assert result["config"] is None
    assert any(error["field"] == "met_input_id" for error in result["validation"]["errors"])


async def test_met_without_tag_is_supported_but_other_tag_is_not_selected():
    catalog = Catalog()
    catalog.inputs = [{"id": 38}, {"id": 39, "tag": "soil"}]
    result = await build(catalog)
    assert result["ready"] is True
    assert result["config"]["run"]["inputs"]["met"]["id"] == "38"


async def test_met_search_reads_all_pages_without_following_returned_urls():
    catalog = Catalog()
    catalog.input_pages = {
        0: [{"id": 38, "tag": "met", "hostname": "docker", "file_name": "met.nc"}] * 500,
        500: [{"id": 39, "tag": "met", "hostname": "docker"}],
    }
    result = await build(catalog)
    assert result["ready"] is False
    assert {row["id"] for row in result["ambiguities"]["met_input"]} == {"38", "39"}
    requests = [request for request in catalog.seen if request.url.path == "/api/inputs/"]
    assert [int(request.url.params["offset"]) for request in requests] == [0, 500]
    assert all(request.url.host == "localhost" for request in catalog.seen)


async def test_explicit_met_id_can_be_found_on_a_later_page():
    catalog = Catalog()
    catalog.input_pages = {0: [{"id": n, "tag": "soil"} for n in range(500)],
                           500: [{"id": 38, "tag": "met"}]}
    result = await build(catalog, met_input_id=38)
    assert result["ready"] is True
    assert result["resolved"]["met_input"]["id"] == "38"


@pytest.mark.parametrize("path", ["/api/models/", "/api/sites/676", "/api/pfts/", "/api/inputs/"])
async def test_api_failures_return_safe_structured_validation_errors(path):
    catalog = Catalog()
    catalog.failures[path] = 401
    result = await build(catalog)
    assert result["ready"] is False
    assert result["validation"]["valid"] is False
    assert result["validation"]["errors"]
    assert "private_upstream_marker" not in str(result)


async def test_existing_validator_rejection_keeps_generated_config_but_is_not_ready():
    catalog = Catalog()
    input_calls = 0
    original = catalog.respond

    def remove_input_before_validation(request):
        nonlocal input_calls
        if request.url.path == "/api/inputs/":
            input_calls += 1
            if input_calls > 1:
                catalog.inputs = []
        return original(request)

    catalog.respond = remove_input_before_validation
    result = await build(catalog)
    assert result["config"] == expected_config()
    assert result["ready"] is False
    assert result["validation"]["valid"] is False
    assert any(error["field"] == "run.inputs.met.id" for error in result["validation"]["errors"])


async def test_xml_is_validated_through_existing_xml_pipeline_not_as_json():
    # A control character is valid JSON text but invalid XML 1.0 content.
    result = await build(Catalog(), ensemble_variable="NPP\x00", output_format="xml")
    assert result["ready"] is False
    assert result["config"]["ensemble"]["variable"] == "NPP\x00"
    assert result["validation"]["valid"] is False
    assert result["validation"]["errors"][0]["field"] == "config"


async def test_callback_api_failure_becomes_structured_error():
    async def unavailable(client, config):
        raise PecanAPIError("API GET failed with HTTP 401", status_code=401)

    result = await build(Catalog(), callback=unavailable)
    assert result["ready"] is False
    assert result["config"] == expected_config()
    assert result["validation"]["valid"] is False
    assert result["validation"]["errors"][0]["field"] == "config"


@pytest.mark.parametrize("path,payload,changes,field", [
    ("/api/models/17", {"model_id": [18], "model_name": ["SIPNET"]}, {"model_id": 17}, "model_id"),
    ("/api/sites/676", {"id": [677], "sitename": ["Forest"]}, {}, "site_id"),
])
async def test_detail_metadata_cannot_redirect_a_requested_identifier(path, payload, changes, field):
    catalog = Catalog()
    catalog.details[path] = payload
    result = await build(catalog, **changes)
    assert result["ready"] is False
    assert result["config"] is None
    assert any(error["field"] == field for error in result["validation"]["errors"])


async def test_repeated_catalog_rows_for_one_identifier_do_not_create_ambiguity():
    catalog = Catalog()
    catalog.models += deepcopy(catalog.models)
    catalog.sites += deepcopy(catalog.sites)
    catalog.pfts += deepcopy(catalog.pfts)
    result = await build(catalog, site_id=None, site_name="Forest")
    assert result["ready"] is True
    assert result["ambiguities"] == {}
    assert result["config"] == expected_config()


async def test_installed_model_intersection_retains_only_remaining_ambiguous_ids():
    catalog = Catalog()
    catalog.models += [{"model_id": 18, "model_name": "SIPNET"}, {"model_id": 19, "model_name": "SIPNET"}]
    catalog.installed = [{"model_id": [18]}, {"model_id": [19]}]
    result = await build(catalog)
    assert result["ready"] is False
    assert {row["id"] for row in result["ambiguities"]["model"]} == {"18", "19"}


async def test_met_exact_full_page_requires_an_empty_page_before_selection():
    catalog = Catalog()
    catalog.input_pages = {0: [deepcopy(catalog.inputs[0]) for _ in range(500)], 500: []}
    result = await build(catalog)
    assert result["ready"] is True
    assert result["config"] == expected_config()
    offsets = [int(request.url.params["offset"]) for request in catalog.seen if request.url.path == "/api/inputs/"]
    assert offsets == [0, 500, 0]


async def test_date_serialization_preserves_four_digit_early_years():
    result = await build(Catalog(), start_date="0001-01-01", end_date="0001/12/31")
    assert result["ready"] is True
    assert result["config"]["run"]["start"]["date"] == "0001/01/01"
    assert result["config"]["run"]["end"]["date"] == "0001/12/31"


@pytest.mark.parametrize("use_model_id", [False, True])
async def test_shared_pft_names_resolve_with_model_type_not_display_name(use_model_id):
    catalog = Catalog()
    catalog.models[0]["model_name"] = "SIPNET-custom"
    catalog.details["/api/models/17"] = {
        "model_id": [17], "model_name": ["SIPNET-custom"], "model_type": ["SIPNET"],
    }
    catalog.pfts = [
        {"pft_id": 5, "pft_name": "temperate.deciduous", "model_type": "MAAT"},
        {"pft_id": 4, "pft_name": "temperate.deciduous", "model_type": "SIPNET"},
    ]
    result = await build(
        catalog, model_name="SIPNET-custom", model_id="17" if use_model_id else None,
    )
    assert result["ready"] is True
    assert result["validation"]["valid"] is True
    assert [pft["id"] for pft in result["resolved"]["pfts"]] == ["4"]
    assert result["ambiguities"] == {}


@pytest.mark.parametrize("model_types,ambiguous", [
    (["SIPNET", "SIPNET"], True),
    (["MAAT"], False),
])
async def test_model_type_filter_never_hides_real_pft_ambiguity_or_selects_wrong_family(model_types, ambiguous):
    catalog = Catalog()
    catalog.details["/api/models/17"] = {
        "model_id": 17, "model_name": "SIPNET", "model_type": "SIPNET",
    }
    catalog.pfts = [
        {"pft_id": index + 4, "pft_name": "temperate.deciduous", "model_type": model_type}
        for index, model_type in enumerate(model_types)
    ]
    result = await build(catalog)
    assert result["ready"] is False
    assert result["config"] is None
    assert result["validation"]["valid"] is False
    assert bool(result["ambiguities"].get("pfts")) is ambiguous
    assert result["resolved"]["pfts"] == []
