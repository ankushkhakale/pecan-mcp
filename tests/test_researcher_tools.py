"""Consumer-facing posterior selection and error behavior through the MCP tools."""

from types import SimpleNamespace

import httpx
import pytest

from pecan_mcp.client import PecanAPIError, PecanClient
from pecan_mcp.server import create_server


async def posterior_tool(client, **arguments):
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context={"client": client}))
    tool = create_server(client)._tool_manager.get_tool("pecan_get_posterior")
    return await tool.fn(ctx, **arguments)


async def test_multiple_posterior_files_can_be_resolved_without_hiding_the_error():
    files = {"summary.json": {"NPP_mean": 1.25}, "diagnostics.json": {"converged": True}}

    def respond(request):
        if request.url.path != "/api/posteriors/42":
            return httpx.Response(404)
        filename = request.url.params.get("filename")
        if filename is None:
            return httpx.Response(400, json={"error": "Multiple matches. Please specify filename"})
        if filename not in files:
            return httpx.Response(404)
        return httpx.Response(200, json=files[filename])

    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        unresolved = await posterior_tool(client, posterior_id="42")
        assert unresolved["status_code"] == 400
        assert "pecan_search_posteriors" in unresolved["hint"]
        assert "filename" in unresolved["hint"]
        assert "text" not in unresolved
        summary = await posterior_tool(client, posterior_id="42", filename="summary.json")
        diagnostics = await posterior_tool(client, posterior_id="42", filename="diagnostics.json")
    assert summary["NPP_mean"] == 1.25
    assert diagnostics["converged"] is True


@pytest.mark.parametrize("status", [400, 404])
async def test_unrelated_posterior_errors_still_surface_as_errors(status):
    async with PecanClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(status, text="private upstream diagnostic")
    )) as client:
        with pytest.raises(PecanAPIError) as caught:
            await posterior_tool(client, posterior_id="42")
    assert caught.value.status_code == status
    assert "private upstream diagnostic" not in str(caught.value)
    assert caught.value.hint is None
