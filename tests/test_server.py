"""Consumer-visible tool behavior with isolated HTTP responses; no live writes."""

import copy
from types import SimpleNamespace

import httpx
import pytest

from pecan_mcp.client import PecanAPIError, PecanClient
from pecan_mcp.server import create_server, validate_workflow_config


@pytest.fixture
def config():
    return {"model": {"id": "99000000001"}, "run": {"site": {"id": 676},
            "inputs": {"met": {"id": 2000000001}}},
            "pfts": {"pft": [{"name": "temperate.deciduous"}]}}


def transport_for(*, pfts=None, inputs=None, fail_path=None, seen=None):
    def respond(request):
        if seen is not None:
            seen.append(request)
        if request.url.path == fail_path:
            return httpx.Response(503, json={"error": "database offline"})
        if request.method == "POST":
            return httpx.Response(200, json={"workflow_id": "123", "status": "Submitted successfully"})
        if request.url.path == "/api/models/99000000001":
            return httpx.Response(200, json={"model_id": "99000000001"})
        if request.url.path == "/api/sites/676":
            return httpx.Response(200, json={"id": 676})
        if request.url.path == "/api/pfts/":
            return httpx.Response(200, json={"pfts": pfts if pfts is not None else
                                  [{"pft_name": "temperate.deciduous", "pft_id": 4}]})
        if request.url.path == "/api/pfts/4":
            return httpx.Response(200, json={"pft_id": 4})
        if request.url.path == "/api/inputs/":
            return httpx.Response(200, json={"inputs": inputs if inputs is not None else
                                  [{"id": 2000000001, "tag": "met"}]})
        return httpx.Response(404, json={"error": "not found"})
    return httpx.MockTransport(respond)


async def invoke(client, name, **kwargs):
    # Unit tests exercise registered handlers; live tests exercise the full MCP wire.
    server = create_server(client)
    tool = server._tool_manager.get_tool(name)
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context={"client": client}))
    return await tool.fn(ctx, **kwargs)


async def test_valid_preflight_is_read_only_and_checks_compatibility(config):
    seen = []
    async with PecanClient(transport=transport_for(seen=seen)) as client:
        result = await validate_workflow_config(client, config)
    assert result == {"valid": True, "errors": [], "warnings": []}
    assert all(r.method == "GET" for r in seen)
    inputs = next(r for r in seen if r.url.path == "/api/inputs/")
    assert inputs.url.params["site_id"] == "676"
    assert inputs.url.params["model_id"] == "99000000001"


@pytest.mark.parametrize("field", ["model", "site", "met", "pfts"])
async def test_missing_required_field_rejected(config, field):
    if field == "model":
        config.pop("model")
    elif field == "site":
        config["run"].pop("site")
    elif field == "met":
        config["run"]["inputs"].pop("met")
    else:
        config["pfts"] = []
    async with PecanClient(transport=transport_for()) as client:
        result = await validate_workflow_config(client, config)
    assert result["valid"] is False
    assert any(field in e["field"] for e in result["errors"])


async def test_pft_search_requires_exact_name(config):
    async with PecanClient(transport=transport_for(pfts=[{"pft_name": "temperateXdeciduous"}])) as client:
        result = await validate_workflow_config(client, config)
    assert result["valid"] is False
    assert result["errors"][0]["field"] == "pfts[0]"


async def test_id_based_pft(config):
    config["pfts"] = {"pft": {"id": 4}}
    async with PecanClient(transport=transport_for()) as client:
        assert (await validate_workflow_config(client, config))["valid"] is True


@pytest.mark.parametrize("rows", [[], [{"id": 235, "tag": "met"}], [{"id": 2000000001, "tag": "soil"}]])
async def test_met_must_exist_and_be_compatible(config, rows):
    async with PecanClient(transport=transport_for(inputs=rows)) as client:
        result = await validate_workflow_config(client, config)
    assert result["valid"] is False
    assert any(e["field"] == "run.inputs.met.id" for e in result["errors"])


async def test_met_search_pages_without_following_server_urls(config):
    offsets = []
    def respond(request):
        if request.url.path == "/api/inputs/":
            offset = int(request.url.params["offset"])
            offsets.append(offset)
            rows = [{"id": n, "tag": "met"} for n in range(500)] if offset == 0 else [{"id": 2000000001}]
            return httpx.Response(200, json={"inputs": rows, "next_page": "https://untrusted.invalid/steal"})
        return transport_for().handle_request(request)
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        assert (await validate_workflow_config(client, config))["valid"] is True
    assert offsets == [0, 500]


async def test_upstream_failure_cannot_validate_successfully(config):
    async with PecanClient(transport=transport_for(fail_path="/api/models/99000000001")) as client:
        result = await validate_workflow_config(client, config)
    assert result["valid"] is False
    assert any(e["field"] == "model.id" for e in result["errors"])


async def test_nc_varfile_warning_does_not_mutate_config(config):
    config["ensemble"] = {"samplingspace": {"met": {"nc_varfile_mode": False}}}
    original = copy.deepcopy(config)
    async with PecanClient(transport=transport_for()) as client:
        result = await validate_workflow_config(client, config)
    assert result["valid"] is True
    assert result["warnings"][0]["field"] == "nc_varfile_mode"
    assert "workflow.R" in result["warnings"][0]["message"]
    assert config == original


async def test_write_guard_refuses_before_network(config):
    def forbidden(request):
        pytest.fail("Disabled submission must not make even preflight HTTP requests")
    async with PecanClient(transport=httpx.MockTransport(forbidden)) as client:
        result = await invoke(client, "pecan_submit_workflow", config=config)
    assert result["submitted"] is False
    assert "PECAN_ALLOW_WRITES=true" in result["error"]


async def test_enabled_submission_validates_then_sends_json(config):
    seen = []
    async with PecanClient(allow_writes=True, transport=transport_for(seen=seen)) as client:
        result = await invoke(client, "pecan_submit_workflow", config=config)
    assert result["submitted"] is True
    assert seen[-1].method == "POST"
    assert seen[-1].url.path == "/api/workflows/"
    assert seen[-1].headers["content-type"] == "application/json"
    import json
    assert json.loads(seen[-1].content) == config


async def test_enabled_submission_never_posts_invalid_config(config):
    config["run"]["inputs"]["met"]["id"] = 404
    seen = []
    async with PecanClient(allow_writes=True, transport=transport_for(seen=seen)) as client:
        result = await invoke(client, "pecan_submit_workflow", config=config)
    assert result["submitted"] is False
    assert result["validation"]["valid"] is False
    assert all(r.method == "GET" for r in seen)


async def test_submission_surfaces_application_level_failure(config):
    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, json={"status": "Error", "message": "Could not submit to RabbitMQ"})
        return transport_for().handle_request(request)
    async with PecanClient(allow_writes=True, transport=httpx.MockTransport(respond)) as client:
        result = await invoke(client, "pecan_submit_workflow", config=config)
    assert result["submitted"] is False
    assert result["response"]["status"] == "Error"


async def test_site_truncation_reports_returned_and_total_counts():
    rows = [{"id": n, "sitename": f"site{n}"} for n in range(5)]
    def respond(request):
        assert "limit" not in request.url.params
        return httpx.Response(200, json={"sites": rows, "count": 5})
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await invoke(client, "pecan_search_sites", max_results=2)
    assert result == {"sites": rows[:2], "count": 2, "total_count": 5, "truncated": True}


async def test_workflow_stages_detect_blank_error():
    def respond(request):
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"status": ["MODEL  2026-12-11 17:10:18  2026-12-11 17:10:28  DONE", "  2026-12-11 17:10:28  ERROR  "]})
        return httpx.Response(200, json={"id": "6"})
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await invoke(client, "pecan_get_workflow", workflow_id="6")
    assert result["overall_state"] == "ERROR"
    assert result["stages"][-1]["stage"] is None


async def test_specific_workflow_missing_is_not_empty_success():
    async with PecanClient(transport=transport_for()) as client:
        with pytest.raises(PecanAPIError) as caught:
            await invoke(client, "pecan_get_workflow", workflow_id="999")
    assert caught.value.status_code == 404


@pytest.mark.parametrize("kwargs", [{"limit": 5}, {"offset": -1}])
async def test_invalid_pagination_rejected_before_http(kwargs):
    def forbidden(request):
        pytest.fail("invalid pagination should not request the API")
    async with PecanClient(transport=httpx.MockTransport(forbidden)) as client:
        with pytest.raises(ValueError):
            await invoke(client, "pecan_list_runs", **kwargs)
