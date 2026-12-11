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
    assert result["workflow"] is None
    assert any("Workflow details unavailable" in note for note in result["notes"])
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


def enhanced_transport(*, files=(), listing=(), runs=(), runs_status=200, responses=None, seen=None):
    base = diagnostic_transport(state="finished")
    responses = responses or {}

    def respond(request):
        if seen is not None:
            seen.append(request)
        path = request.url.path
        if path in responses:
            return responses[path]
        if path == "/api/workflows/6":
            return httpx.Response(200, json={
                "id": "6", "name": "evidence", "model_id": "1", "files": list(files),
            })
        if path == "/api/workflows/6/files":
            return httpx.Response(200, json={"file_names": list(listing)})
        if path == "/api/runs/":
            return httpx.Response(runs_status, json={"runs": list(runs)})
        return base.handle_request(request)

    return httpx.MockTransport(respond)


async def test_workflow_metadata_survives_other_subcall_failures():
    transport = enhanced_transport(responses={
        "/api/workflows/6/status": httpx.Response(404),
        "/api/workflows/6/files": httpx.Response(404),
    })
    async with PecanClient(transport=transport) as client:
        report = await invoke(client, "pecan_diagnose_workflow", workflow_id="6")
    assert report["workflow"] == {
        "id": "6", "name": "evidence", "model_id": "1", "files": [],
    }
    assert report["overall_state"] == "UNKNOWN"
    assert report["error_lines"]
    assert any("status unavailable" in note for note in report["notes"])
    assert any("file listing unavailable" in note for note in report["notes"])


@pytest.mark.parametrize("from_details", [True, False])
async def test_manifest_fallback_reads_whole_csv_without_replacing_api_count(from_details):
    rows = [
        f'ENS-{index:05d}-676,10,{index},"trees, mixed",NA,NA,ensemble'
        for index in range(1, 86)
    ]
    manifest = "run_id,site_id,ens_num,pft_name,trait,quantile,type\n" + "\n".join(rows)
    seen = []
    transport = enhanced_transport(
        files=["runs_manifest.csv"] if from_details else [],
        listing=[] if from_details else ["runs_manifest.csv"],
        responses={"/api/workflows/6/file/runs_manifest.csv": httpx.Response(200, text=manifest)},
        seen=seen,
    )
    async with PecanClient(transport=transport) as client:
        report = await invoke(client, "pecan_diagnose_workflow", workflow_id="6", tail_lines=1)
    assert report["run_count"] == 0
    assert report["runs"] == []
    assert report["manifest_run_count"] == 85
    assert report["manifest_runs"][0] == {
        "run_id": "ENS-00001-676", "site_id": "10", "ens_num": "1",
        "pft_name": "trees, mixed", "trait": "NA", "quantile": "NA", "type": "ensemble",
    }
    assert report["manifest_runs"][-1]["run_id"] == "ENS-00085-676"
    assert any("API returned no runs" in note and "85" in note for note in report["notes"])
    assert sum(request.url.path.endswith("/file/runs_manifest.csv") for request in seen) == 1


@pytest.mark.parametrize("manifest,malformed", [
    ("", False),
    ("run_id,site_id\n", False),
    ('run_id,site_id\n"private-malformed-row,10\n', True),
])
async def test_empty_or_malformed_manifest_is_not_fabricated_run_evidence(manifest, malformed):
    transport = enhanced_transport(
        files=["runs_manifest.csv"],
        responses={"/api/workflows/6/file/runs_manifest.csv": httpx.Response(200, text=manifest)},
    )
    async with PecanClient(transport=transport) as client:
        report = await diagnose_workflow(client, "6")
    assert report["run_count"] == 0
    assert report["manifest_run_count"] == 0
    assert report["manifest_runs"] == []
    assert report["overall_state"] == "FINISHED"
    if malformed:
        assert report["notes"]
        assert "private-malformed-row" not in json.dumps(report)


@pytest.mark.parametrize("listed,runs,status,expected_count", [
    (True, [{"id": "7", "workflow_id": "6"}], 200, 1),
    (True, [], 401, None),
    (False, [], 200, 0),
])
async def test_manifest_is_not_fetched_without_known_empty_api_runs(listed, runs, status, expected_count):
    seen = []
    transport = enhanced_transport(
        files=["runs_manifest.csv"] if listed else [],
        runs=runs, runs_status=status, seen=seen,
    )
    async with PecanClient(transport=transport) as client:
        report = await diagnose_workflow(client, "6")
    assert report["run_count"] == expected_count
    assert report["runs"] == runs
    assert report["manifest_runs"] == []
    assert report["manifest_run_count"] is None
    assert not any(request.url.path.endswith("/file/runs_manifest.csv") for request in seen)


@pytest.mark.parametrize("filename", ["pecan.xml", "runs_manifest.csv"])
@pytest.mark.parametrize("kind", ["binary", "oversize", "missing"])
async def test_diagnostic_evidence_file_failures_are_notes(filename, kind):
    if kind == "binary":
        response = httpx.Response(200, content=b"\x00private-binary-evidence")
        expected_note = "Binary"
    elif kind == "oversize":
        response = httpx.Response(200, content=b"not read", headers={
            "content-length": str(MAX_FILE_BYTES + 1),
        })
        expected_note = "1 MiB"
    else:
        response = httpx.Response(404, text="private-response-evidence")
        expected_note = "404"
    transport = enhanced_transport(
        files=[filename], responses={f"/api/workflows/6/file/{filename}": response},
    )
    async with PecanClient(transport=transport) as client:
        report = await diagnose_workflow(client, "6")
    assert report["config_summary"] is None
    assert report["manifest_run_count"] is None
    assert report["manifest_runs"] == []
    assert report["overall_state"] == "FINISHED"
    assert report["error_lines"]
    assert any(filename in note and expected_note in note for note in report["notes"])
    assert "private-binary-evidence" not in json.dumps(report)
    assert "private-response-evidence" not in json.dumps(report)


@pytest.mark.parametrize("mode_xml,expected_mode", [
    ("", None), ("<nc_varfile_mode/>", ""),
    ("<nc_varfile_mode> paired </nc_varfile_mode>", "paired"),
])
async def test_config_summary_is_allowlisted_and_needs_no_catalog_calls(mode_xml, expected_mode):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?><pecan>'
        "<model><id> 1 </id><type> ED2 </type></model>"
        "<run><site><id> 10 </id><name> Forest </name></site>"
        "<start.date>2001-01-01</start.date><end.date>2002-01-01</end.date></run>"
        "<pfts><pft><name> trees </name></pft><pft><name> grass </name></pft></pfts>"
        "<ensemble><size> 005 </size><variable> NPP </variable></ensemble>"
        "<host><name> worker </name></host>"
        "<database><password>private-config-value</password><host>private-db-host</host></database>"
        f"{mode_xml}</pecan>"
    )
    seen = []
    transport = enhanced_transport(
        files=["pecan.xml"], seen=seen,
        responses={"/api/workflows/6/file/pecan.xml": httpx.Response(200, text=xml)},
    )
    async with PecanClient(transport=transport) as client:
        report = await invoke(client, "pecan_diagnose_workflow", workflow_id="6", tail_lines=1)
    assert report["config_summary"] == {
        "model_id": "1", "model_type": "ED2", "site_id": "10", "site_name": "Forest",
        "pfts": ["trees", "grass"], "ensemble_size": "005", "ensemble_variable": "NPP",
        "start_date": "2001-01-01", "end_date": "2002-01-01", "host_name": "worker",
        "nc_varfile_mode": expected_mode,
    }
    assert any("workflow.R" in note and "nc_varfile_mode" in note for note in report["notes"]) == bool(mode_xml)
    assert not any(request.url.path.startswith(("/api/models", "/api/sites", "/api/pfts")) for request in seen)
    assert "private-config-value" not in json.dumps(report)
    assert "private-db-host" not in json.dumps(report)


async def test_malformed_xml_summary_keeps_status_and_logs():
    transport = enhanced_transport(
        files=["pecan.xml"],
        responses={"/api/workflows/6/file/pecan.xml": httpx.Response(
            200, text="<pecan><private-xml-value></pecan>",
        )},
    )
    async with PecanClient(transport=transport) as client:
        report = await diagnose_workflow(client, "6")
    assert report["config_summary"] is None
    assert report["overall_state"] == "FINISHED"
    assert report["error_lines"]
    assert report["notes"]
    assert "private-xml-value" not in json.dumps(report)


async def test_unlisted_xml_is_not_probed_and_summary_is_unknown():
    seen = []
    async with PecanClient(transport=enhanced_transport(seen=seen)) as client:
        report = await diagnose_workflow(client, "6")
    assert report["config_summary"] is None
    assert not any(request.url.path.endswith("/file/pecan.xml") for request in seen)


async def test_sparse_xml_summary_does_not_resolve_missing_fields_from_catalogs():
    seen = []
    transport = enhanced_transport(
        files=["pecan.xml"], seen=seen,
        responses={"/api/workflows/6/file/pecan.xml": httpx.Response(200, text="<pecan/>")},
    )
    async with PecanClient(transport=transport) as client:
        report = await diagnose_workflow(client, "6")
    assert report["config_summary"] == {
        "model_id": None, "model_type": None, "site_id": None, "site_name": None,
        "pfts": [], "ensemble_size": None, "ensemble_variable": None,
        "start_date": None, "end_date": None, "host_name": None, "nc_varfile_mode": None,
    }
    assert not any(request.url.path.startswith(("/api/models", "/api/sites", "/api/pfts")) for request in seen)
