"""Read-only diagnostic aggregation and new tool safety with isolated HTTP."""

import json
from types import SimpleNamespace

import httpx
import pytest

from pecan_mcp.client import MAX_FILE_BYTES, PecanAPIError, PecanClient
from pecan_mcp.server import create_server, diagnose_workflow, validate_workflow_config


async def invoke(client, name, **kwargs):
    server = create_server(client)
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context={"client": client}))
    return await server._tool_manager.get_tool(name).fn(ctx, **kwargs)


def diagnostic_transport(*, state="error", failures=(), seen=None):
    def respond(request):
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if path in failures:
            return httpx.Response(404, json={"error": "missing"})
        if path == "/api/workflows/6":
            return httpx.Response(200, json={"id": "6", "files": ["workflow.Rout", "pecan.xml"]})
        if path == "/api/workflows/6/status":
            rows = ["MODEL  2026-12-11 17:10:18  2026-12-11 17:10:28  DONE"]
            if state == "error":
                rows.append("  2026-12-11 17:10:28  ERROR  ")
            elif state == "named_error":
                rows.append("OUTPUT  2026-12-11 17:10:28  ERROR")
            else:
                rows.append("FINISHED  2026-12-11 17:10:28  DONE")
            return httpx.Response(200, json={"status": rows})
        if path == "/api/workflows/6/files":
            return httpx.Response(200, json={"file_names": ["rabbitmq.out", "pecan.xml"]})
        if path == "/api/runs/":
            return httpx.Response(404, json={"error": "Run(s) not found"})
        if path == "/api/workflows/6/file/workflow.Rout":
            return httpx.Response(200, text="old log\nError: object 'nc_varfile_mode' not found\nExecution halted\n")
        if path == "/api/workflows/6/file/rabbitmq.out":
            return httpx.Response(200, text="INFO worker starting\nERROR worker failed\n")
        return httpx.Response(404, json={"error": "missing"})
    return httpx.MockTransport(respond)


async def test_blank_stage_error_collects_log_evidence_without_guessing_stage():
    seen = []
    async with PecanClient(transport=diagnostic_transport(seen=seen)) as client:
        result = await invoke(client, "pecan_diagnose_workflow", workflow_id="6", tail_lines=2)
    assert result["overall_state"] == "ERROR"
    assert result["failed_stage"] is None
    assert result["stages"][-1]["stage"] is None
    assert result["run_count"] == 0
    assert set(result["files"]) == {"workflow.Rout", "pecan.xml", "rabbitmq.out"}
    assert result["log_excerpts"]["workflow.Rout"]["text"] == "Error: object 'nc_varfile_mode' not found\nExecution halted"
    assert any("nc_varfile_mode" in error["line"] for error in result["error_lines"])
    assert any("blank-stage ERROR" in note for note in result["notes"])
    assert all(request.method == "GET" for request in seen)
    runs = next(request for request in seen if request.url.path == "/api/runs/")
    assert dict(runs.url.params) == {"workflow_id": "6", "limit": "50"}


@pytest.mark.parametrize("state,expected,stage", [("finished", "FINISHED", None), ("named_error", "ERROR", "OUTPUT")])
async def test_diagnostic_status_precedence(state, expected, stage):
    async with PecanClient(transport=diagnostic_transport(state=state)) as client:
        result = await diagnose_workflow(client, "6")
    assert result["overall_state"] == expected
    assert result["failed_stage"] == stage


async def test_partial_failures_keep_other_diagnostic_evidence():
    failures = {"/api/workflows/6", "/api/workflows/6/files", "/api/runs/", "/api/workflows/6/file/rabbitmq.out"}
    async with PecanClient(transport=diagnostic_transport(failures=failures)) as client:
        result = await diagnose_workflow(client, "6")
    assert result["overall_state"] == "ERROR"
    assert "workflow.Rout" in result["log_excerpts"]
    assert "rabbitmq.out" not in result["log_excerpts"]
    assert len(result["notes"]) >= 3


async def test_missing_status_does_not_infer_state_from_log_text():
    async with PecanClient(transport=diagnostic_transport(failures={"/api/workflows/6/status"})) as client:
        result = await diagnose_workflow(client, "6")
    assert result["overall_state"] == "UNKNOWN"
    assert result["error_lines"]
    assert any("inconclusive" in note for note in result["notes"])


async def test_failed_runs_call_is_unknown_count_not_zero():
    base = diagnostic_transport()
    def respond(request):
        if request.url.path == "/api/runs/":
            return httpx.Response(401, json={"error": "private upstream text"})
        return base.handle_request(request)
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await diagnose_workflow(client, "6")
    assert result["run_count"] is None
    assert any("HTTP 401" in note for note in result["notes"])
    assert "private upstream text" not in json.dumps(result)


async def test_malformed_status_is_partial_error():
    base = diagnostic_transport()
    def respond(request):
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"status": [42]})
        return base.handle_request(request)
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await diagnose_workflow(client, "6")
    assert result["overall_state"] == "UNKNOWN"
    assert any("invalid status payload" in note for note in result["notes"])


async def test_diagnostic_probes_logs_when_api_file_list_is_incomplete():
    base = diagnostic_transport()
    def respond(request):
        if request.url.path in {"/api/workflows/6", "/api/workflows/6/files"}:
            return httpx.Response(200, json={"file_names": []})
        return base.handle_request(request)
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await diagnose_workflow(client, "6")
    assert "nc_varfile_mode" in result["log_excerpts"]["workflow.Rout"]["text"]


async def test_error_line_report_is_bounded():
    base = diagnostic_transport()
    def respond(request):
        if "/file/" in request.url.path:
            return httpx.Response(200, text="\n".join("ERROR " + "x" * 2000 for _ in range(100)))
        return base.handle_request(request)
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await diagnose_workflow(client, "6", tail_lines=100)
    assert len(result["error_lines"]) <= 40
    assert all(len(error["line"]) <= 1000 for error in result["error_lines"])
    assert all(len(excerpt["text"]) <= 65536 for excerpt in result["log_excerpts"].values())


async def test_first_page_run_count_is_not_claimed_as_total():
    base = diagnostic_transport()
    def respond(request):
        if request.url.path == "/api/runs/":
            return httpx.Response(200, json={"runs": [{"id": n} for n in range(50)], "next_page": "ignored"})
        return base.handle_request(request)
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await diagnose_workflow(client, "6")
    assert result["run_count"] == 50
    assert any("first 50" in note for note in result["notes"])


async def test_posterior_search_empty_list_and_filters():
    seen = []
    def respond(request):
        seen.append(request)
        return httpx.Response(404, json={"error": "not found"})
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await invoke(client, "pecan_search_posteriors", pft_id="41", host_id="99", offset=10, limit=10)
    assert result == {"posteriors": [], "count": 0}
    assert dict(seen[0].url.params) == {"pft_id": "41", "host_id": "99", "offset": "10", "limit": "10"}


@pytest.mark.parametrize("kwargs", [{"limit": 25}, {"offset": -1}, {"pft_id": "../x"}])
async def test_invalid_posterior_queries_refuse_before_http(kwargs):
    def forbidden(request):
        pytest.fail("invalid input must not reach HTTP")
    async with PecanClient(transport=httpx.MockTransport(forbidden)) as client:
        with pytest.raises(ValueError):
            await invoke(client, "pecan_search_posteriors", **kwargs)


async def test_posterior_download_binary_notice_is_safe():
    def respond(request):
        assert request.url.path == "/api/posteriors/41"
        return httpx.Response(200, content=b"RDX3\n\x00private-binary", headers={"content-type": "application/octet-stream"})
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await invoke(client, "pecan_get_posterior", posterior_id="41")
    assert result["posterior_id"] == "41"
    assert "notice" in result and "text" not in result
    assert "private-binary" not in json.dumps(result)


async def test_posterior_id_error_is_not_empty_search_success():
    async with PecanClient(transport=httpx.MockTransport(lambda request: httpx.Response(404))) as client:
        with pytest.raises(PecanAPIError) as caught:
            await invoke(client, "pecan_get_posterior", posterior_id="999")
    assert caught.value.status_code == 404


@pytest.mark.parametrize("scope", ["input", "output"])
async def test_run_file_scope_route_and_tail(scope):
    def respond(request):
        assert request.url.path == f"/api/runs/7/{scope}/log.txt"
        return httpx.Response(200, text="one\ntwo\nthree\n")
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await invoke(client, "pecan_read_run_file", run_id="7", filename="log.txt", scope=scope, tail_lines=2, max_bytes=100)
    assert result["text"] == "two\nthree"
    assert result["total_lines"] == 3


@pytest.mark.parametrize("kwargs", [{"scope": "../output"}, {"filename": "../log.txt"}, {"tail_lines": -1}, {"max_bytes": 0}, {"max_bytes": MAX_FILE_BYTES + 1}])
async def test_run_file_guards_precede_network(kwargs):
    def forbidden(request):
        pytest.fail("invalid run file request must not reach HTTP")
    args = {"run_id": "7", "filename": "log.txt", **kwargs}
    async with PecanClient(transport=httpx.MockTransport(forbidden)) as client:
        with pytest.raises(ValueError):
            await invoke(client, "pecan_read_run_file", **args)


@pytest.mark.parametrize("use_path", [False, True])
async def test_xml_preflight_still_checks_live_references(tmp_path, use_path):
    xml = '<pecan><model><id>1</id></model><run><site><id>2</id></site><inputs><met><id>3</id></met></inputs></run><pfts><pft><name>trees</name></pft></pfts><nc_varfile_mode>paired</nc_varfile_mode></pecan>'
    if use_path:
        path = tmp_path / "workflow.xml"
        path.write_text(xml, encoding="utf-8")
        xml = str(path)
    paths = []
    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/api/pfts/":
            return httpx.Response(200, json={"pfts": [{"pft_name": "trees"}]})
        if request.url.path == "/api/inputs/":
            return httpx.Response(200, json={"inputs": [{"id": 3, "tag": "met"}]})
        return httpx.Response(200, json={"id": 1})
    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await validate_workflow_config(client, xml)
    assert result["valid"] is True
    assert {warning["field"] for warning in result["warnings"]} == {"xml_declaration", "nc_varfile_mode"}
    assert set(paths) == {"/api/models/1", "/api/sites/2", "/api/pfts/", "/api/inputs/"}


async def test_malformed_xml_returns_structured_errors_without_http():
    def forbidden(request):
        pytest.fail("malformed XML should fail before HTTP")
    async with PecanClient(transport=httpx.MockTransport(forbidden)) as client:
        result = await invoke(client, "pecan_validate_workflow_config", config="<pecan><broken></pecan>")
    assert result["valid"] is False
    assert result["errors"][0]["field"] == "config"
    assert result["warnings"] == []


async def test_deep_xml_warning_scan_returns_structured_errors_without_recursion_failure():
    xml = "<pecan>" + "<nested>" * 1200 + "<nc_varfile_mode/>" + "</nested>" * 1200 + "</pecan>"
    def forbidden(request):
        pytest.fail("missing references should not reach HTTP")
    async with PecanClient(transport=httpx.MockTransport(forbidden)) as client:
        result = await validate_workflow_config(client, xml)
    assert result["valid"] is False
    assert any(warning["field"] == "nc_varfile_mode" for warning in result["warnings"])
    assert {error["field"] for error in result["errors"]} >= {"model.id", "run.site.id"}
