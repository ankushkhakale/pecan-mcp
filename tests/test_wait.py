"""Deadline-bounded workflow waiting and shared live STATUS consumer contracts."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.fastmcp import Context

import pecan_mcp.server as server_module
from pecan_mcp.client import PecanAPIError, PecanClient
from pecan_mcp.parsers import parse_status_lines

START = "2026-12-11 17:00:00"
END = "2026-12-11 17:10:28"
RUNNING = f"MODEL\t{START}"
FINISHED = f"FINISHED\t{START}\t{END}\tDONE"
BLANK_ERROR = f"\t{END}\tERROR"
NAMED_ERROR = f"OUTPUT\t{END}\tERROR"


class WorkflowAPI:
    """Serve successive uncached status snapshots and real diagnostic evidence."""

    def __init__(self, statuses, *, exists=True):
        self.statuses = statuses
        self.exists = exists
        self.requests = []
        self.status_reads = 0

    @property
    def paths(self):
        return [request.url.path for request in self.requests]

    def respond(self, request):
        self.requests.append(request)
        path = request.url.path
        if path.startswith("/api/workflows/6") and not self.exists:
            return httpx.Response(404)
        if path == "/api/workflows/6/status":
            snapshot = self.statuses[min(self.status_reads, len(self.statuses) - 1)]
            self.status_reads += 1
            if isinstance(snapshot, int):
                return httpx.Response(snapshot)
            if isinstance(snapshot, dict):
                return httpx.Response(200, json=snapshot)
            return httpx.Response(200, json={"status": snapshot})
        if path == "/api/workflows/7/status":
            return httpx.Response(200, json={"status": FINISHED})
        if path in {"/api/workflows/6", "/api/workflows/7"}:
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[-1], "files": ["pecan.xml"]})
        if path.endswith("/files"):
            return httpx.Response(200, json={"file_names": ["workflow.Rout", "rabbitmq.out"]})
        if path == "/api/runs/":
            return httpx.Response(200, json={"runs": [{"id": "99", "workflow_id": request.url.params["workflow_id"]}]})
        if path.endswith("/file/pecan.xml"):
            return httpx.Response(200, text="<pecan><model><id>42</id></model></pecan>")
        if path.endswith("/file/workflow.Rout"):
            return httpx.Response(200, text="worker ready\nError: diagnostic evidence\n")
        if path.endswith("/file/rabbitmq.out"):
            return httpx.Response(200, text="worker stopped\n")
        return httpx.Response(404)

    def transport(self):
        return httpx.MockTransport(self.respond)


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    async def sleep(self, seconds):
        assert seconds > 0
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    # Patch the server's local alias, not the process-wide monotonic clock.
    monkeypatch.setattr(server_module, "monotonic", clock.monotonic)
    monkeypatch.setattr(server_module.asyncio, "sleep", clock.sleep)
    return clock


async def invoke(client, name="pecan_wait_for_workflow", **kwargs):
    app = server_module.create_server(client)
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context={"client": client}))
    return await app._tool_manager.get_tool(name).fn(ctx, **kwargs)


async def status_resource(client, monkeypatch, workflow_id="6"):
    app = server_module.create_server(client)
    ctx = Context(request_context=SimpleNamespace(lifespan_context={"client": client}), fastmcp=app)
    monkeypatch.setattr(app, "get_context", lambda: ctx)
    contents = list(await app.read_resource(f"pecan://workflows/{workflow_id}/status"))
    assert len(contents) == 1
    return json.loads(contents[0].content)


async def consume_status(client, surface, monkeypatch):
    if surface == "get":
        return await invoke(client, "pecan_get_workflow", workflow_id="6")
    if surface == "diagnosis":
        return await invoke(client, "pecan_diagnose_workflow", workflow_id="6")
    if surface == "comparison":
        comparison = await invoke(client, "pecan_compare_workflows", workflow_id_a="6", workflow_id_b="7")
        assert comparison["workflow_b"]["overall_state"] == "FINISHED"
        return comparison["workflow_a"]
    return await status_resource(client, monkeypatch)


@pytest.mark.parametrize("surface", ["get", "diagnosis", "comparison", "resource"])
@pytest.mark.parametrize("as_string", [True, False])
async def test_all_status_consumers_preserve_blank_error_and_finished_precedence(surface, as_string, monkeypatch):
    rows = [RUNNING, FINISHED, BLANK_ERROR]
    snapshot = "\r\n".join(rows) if as_string else rows
    api = WorkflowAPI([snapshot])
    async with PecanClient(transport=api.transport()) as client:
        result = await consume_status(client, surface, monkeypatch)
    assert result["overall_state"] == "ERROR"
    assert result["stages"] == parse_status_lines(rows)["stages"]
    assert result["stages"][-1]["stage"] is None
    if surface in {"diagnosis", "comparison"}:
        assert result["failed_stage"] is None
    if surface == "get":
        assert result["status"] == {"status": snapshot}


@pytest.mark.parametrize("surface", ["get", "diagnosis", "comparison", "resource"])
async def test_existing_workflow_without_status_is_pending(surface, monkeypatch):
    api = WorkflowAPI([404])
    async with PecanClient(transport=api.transport()) as client:
        result = await consume_status(client, surface, monkeypatch)
    assert result["overall_state"] == "PENDING"
    assert result["stages"] == []
    assert api.paths.count("/api/workflows/6") == 1
    assert api.paths.count("/api/workflows/6/status") == 1
    if surface == "get":
        assert result["status"]["status"] == []
        assert result["status"]["pending"] is True
    if surface == "resource":
        assert api.paths == ["/api/workflows/6/status", "/api/workflows/6"]


@pytest.mark.parametrize("surface", ["get", "resource", "wait"])
async def test_true_missing_workflow_remains_404(surface, monkeypatch):
    api = WorkflowAPI([404], exists=False)
    async with PecanClient(transport=api.transport()) as client:
        with pytest.raises((PecanAPIError, ValueError, RuntimeError), match="404"):
            if surface == "wait":
                await server_module.wait_for_workflow(client, "6", include_diagnosis=False)
            else:
                await consume_status(client, surface, monkeypatch)
    assert api.paths.count("/api/workflows/6") == 1
    assert len(api.paths) == (1 if surface == "get" else 2)


@pytest.mark.parametrize("surface", ["diagnosis", "comparison"])
async def test_missing_workflow_diagnostic_state_stays_unknown(surface, monkeypatch):
    api = WorkflowAPI([404], exists=False)
    async with PecanClient(transport=api.transport()) as client:
        result = await consume_status(client, surface, monkeypatch)
    assert result["overall_state"] == "UNKNOWN"
    assert result["stages"] == []
    assert api.paths.count("/api/workflows/6") == 1


async def test_successful_status_resource_never_fetches_details(monkeypatch):
    api = WorkflowAPI([RUNNING, FINISHED])
    async with PecanClient(transport=api.transport()) as client:
        first = await status_resource(client, monkeypatch)
        second = await status_resource(client, monkeypatch)
    assert first["overall_state"] == "RUNNING"
    assert second["overall_state"] == "FINISHED"
    assert api.paths == ["/api/workflows/6/status"] * 2


async def test_wait_immediate_completion_has_one_poll_and_no_extra_calls(clock):
    api = WorkflowAPI([FINISHED])
    async with PecanClient(transport=api.transport()) as client:
        result = await invoke(client, workflow_id="6", include_diagnosis=False)
    assert result == {
        "workflow_id": "6", "outcome": "finished", "elapsed_seconds": 0.0,
        "polls": 1, "stages": parse_status_lines(FINISHED)["stages"],
    }
    assert api.paths == ["/api/workflows/6/status"]
    assert clock.sleeps == []


async def test_wait_running_to_finished_uses_fresh_status_and_requested_interval(clock):
    api = WorkflowAPI([RUNNING, [RUNNING, FINISHED]])
    async with PecanClient(transport=api.transport()) as client:
        result = await server_module.wait_for_workflow(
            client, "6", poll_interval_seconds=3.5, include_diagnosis=False,
        )
    assert result["outcome"] == "finished"
    assert result["polls"] == 2
    assert result["elapsed_seconds"] == 3.5
    assert result["stages"] == parse_status_lines([RUNNING, FINISHED])["stages"]
    assert clock.sleeps == [3.5]
    assert api.paths == ["/api/workflows/6/status"] * 2


@pytest.mark.parametrize("error", [NAMED_ERROR, BLANK_ERROR])
@pytest.mark.parametrize("order", ["alone", "before_finished", "after_finished"])
async def test_wait_errors_fail_fast_even_when_finished_is_present(clock, error, order):
    rows = [error]
    if order == "before_finished":
        rows.append(FINISHED)
    elif order == "after_finished":
        rows.insert(0, FINISHED)
    api = WorkflowAPI(["\n".join(rows), FINISHED])
    async with PecanClient(transport=api.transport()) as client:
        result = await server_module.wait_for_workflow(client, "6", include_diagnosis=False)
    assert result["outcome"] == "error"
    assert result["polls"] == 1
    assert result["stages"] == parse_status_lines(rows)["stages"]
    assert clock.sleeps == []
    assert api.status_reads == 1


async def test_wait_repeated_early_404_confirms_existence_only_once(clock):
    api = WorkflowAPI([404, 404, FINISHED])
    async with PecanClient(transport=api.transport()) as client:
        result = await server_module.wait_for_workflow(
            client, "6", poll_interval_seconds=0.5, include_diagnosis=False,
        )
    assert result["outcome"] == "finished"
    assert result["polls"] == 3
    assert result["elapsed_seconds"] == 1.0
    assert clock.sleeps == [0.5, 0.5]
    assert api.paths == [
        "/api/workflows/6/status", "/api/workflows/6",
        "/api/workflows/6/status", "/api/workflows/6/status",
    ]


async def test_wait_successful_poll_also_confirms_existence_for_later_404(clock):
    api = WorkflowAPI([RUNNING, 404, FINISHED])
    async with PecanClient(transport=api.transport()) as client:
        result = await server_module.wait_for_workflow(client, "6", include_diagnosis=False)
    assert result["outcome"] == "finished"
    assert result["polls"] == 3
    assert "/api/workflows/6" not in api.paths
    assert clock.sleeps == [2.0, 2.0]


async def test_wait_timeout_keeps_latest_observed_stages_and_caps_final_sleep(clock):
    latest = [RUNNING, f"OUTPUT\t{START}"]
    api = WorkflowAPI([RUNNING, latest])
    async with PecanClient(transport=api.transport()) as client:
        result = await server_module.wait_for_workflow(
            client, "6", timeout_seconds=3, poll_interval_seconds=2, include_diagnosis=False,
        )
    assert result["outcome"] == "timeout"
    assert result["polls"] == 2
    assert result["elapsed_seconds"] == 3.0
    assert result["stages"] == parse_status_lines(latest)["stages"]
    assert clock.sleeps == [2.0, 1.0]


async def test_wait_all_404_timeout_is_empty_pending_not_workflow_error(clock):
    api = WorkflowAPI([404])
    async with PecanClient(transport=api.transport()) as client:
        result = await server_module.wait_for_workflow(
            client, "6", timeout_seconds=1, poll_interval_seconds=0.5, include_diagnosis=False,
        )
    assert result["outcome"] == "timeout"
    assert result["polls"] == 2
    assert result["elapsed_seconds"] == 1.0
    assert result["stages"] == []
    assert api.paths.count("/api/workflows/6") == 1
    assert api.status_reads == 2
    assert clock.sleeps == [0.5, 0.5]


@pytest.mark.parametrize("timeout,expected", [(-100, 1.0), (0, 1.0), (0.25, 1.0), (600, 600.0), (10000, 600.0)])
async def test_wait_timeout_clamps_and_interval_larger_than_remaining_is_bounded(clock, timeout, expected):
    api = WorkflowAPI([RUNNING])
    async with PecanClient(transport=api.transport()) as client:
        result = await server_module.wait_for_workflow(
            client, "6", timeout_seconds=timeout, poll_interval_seconds=10000, include_diagnosis=False,
        )
    assert result["outcome"] == "timeout"
    assert result["elapsed_seconds"] == expected
    assert result["polls"] == 1
    assert clock.sleeps == [expected]


@pytest.mark.parametrize("interval", [-10, 0, 0.1, 0.5])
async def test_wait_poll_interval_has_half_second_floor(clock, interval):
    api = WorkflowAPI([RUNNING, FINISHED])
    async with PecanClient(transport=api.transport()) as client:
        result = await server_module.wait_for_workflow(
            client, "6", poll_interval_seconds=interval, include_diagnosis=False,
        )
    assert result["outcome"] == "finished"
    assert result["polls"] == 2
    assert result["elapsed_seconds"] == 0.5
    assert clock.sleeps == [0.5]


@pytest.mark.parametrize("parameter", ["timeout_seconds", "poll_interval_seconds"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True, False, "2", None, [], {}])
async def test_wait_rejects_invalid_numeric_parameters_before_http(parameter, value):
    def forbidden(request):
        pytest.fail("Invalid wait parameters must not issue HTTP requests")

    async with PecanClient(transport=httpx.MockTransport(forbidden)) as client:
        with pytest.raises(ValueError):
            await server_module.wait_for_workflow(client, "6", **{parameter: value})


@pytest.mark.parametrize("workflow_id", ["", "../6", "6/status", "-1", "6.0", "６", True, 1.5, None])
async def test_wait_rejects_invalid_workflow_ids_before_http(workflow_id):
    def forbidden(request):
        pytest.fail("Invalid workflow IDs must not issue HTTP requests")

    async with PecanClient(transport=httpx.MockTransport(forbidden)) as client:
        with pytest.raises(ValueError):
            await server_module.wait_for_workflow(client, workflow_id)


@pytest.mark.parametrize("status", [400, 401, 403, 500])
async def test_wait_http_and_auth_failures_propagate_without_workflow_error(clock, status):
    api = WorkflowAPI([status])
    async with PecanClient(transport=api.transport()) as client:
        with pytest.raises(PecanAPIError) as error:
            await server_module.wait_for_workflow(client, "6")
    assert error.value.status_code == status
    assert api.paths == ["/api/workflows/6/status"]
    assert clock.sleeps == []


async def test_wait_existence_lookup_auth_failure_is_not_pending(clock):
    api = WorkflowAPI([404])

    def respond(request):
        if request.url.path == "/api/workflows/6":
            api.requests.append(request)
            return httpx.Response(403)
        return api.respond(request)

    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(PecanAPIError) as error:
            await server_module.wait_for_workflow(client, "6")
    assert error.value.status_code == 403
    assert api.paths == ["/api/workflows/6/status", "/api/workflows/6"]
    assert clock.sleeps == []


@pytest.mark.parametrize("payload", [{"status": None}, {"status": 42}, {"status": {}}, {"status": [42]}, {"status": [RUNNING, None]}])
async def test_wait_malformed_status_payload_propagates(clock, payload):
    api = WorkflowAPI([payload])
    async with PecanClient(transport=api.transport()) as client:
        with pytest.raises(PecanAPIError, match="invalid status payload"):
            await server_module.wait_for_workflow(client, "6")
    assert api.paths == ["/api/workflows/6/status"]
    assert clock.sleeps == []


async def test_wait_malformed_json_propagates(clock):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=b"not JSON")

    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(PecanAPIError, match="malformed JSON"):
            await server_module.wait_for_workflow(client, "6")
    assert len(requests) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("snapshot,outcome", [(FINISHED, "finished"), (BLANK_ERROR, "error"), (RUNNING, "timeout"), (404, "timeout")])
async def test_wait_includes_actual_diagnosis_after_polling_by_default(clock, snapshot, outcome):
    api = WorkflowAPI([snapshot])
    original = api.respond

    def respond(request):
        # Diagnosis is deliberately slower than the polling budget. It must not
        # be cancelled by that budget, and elapsed_seconds includes its work.
        if request.url.path == "/api/workflows/6/file/workflow.Rout":
            clock.now += 3.0
        return original(request)

    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await invoke(client, workflow_id="6", timeout_seconds=1)
    assert result["outcome"] == outcome
    assert result["polls"] == 1
    diagnosis = result["diagnosis"]
    expected_state = "PENDING" if snapshot == 404 else parse_status_lines(snapshot)["overall_state"]
    assert diagnosis["workflow_id"] == "6"
    assert diagnosis["overall_state"] == expected_state
    assert diagnosis["workflow"]["id"] == "6"
    assert diagnosis["run_count"] == 1
    assert diagnosis["config_summary"]["model_id"] == "42"
    assert diagnosis["log_excerpts"]["workflow.Rout"]["text"].endswith("Error: diagnostic evidence")
    assert diagnosis["error_lines"] == [{"file": "workflow.Rout", "line": "Error: diagnostic evidence"}]
    assert api.paths.count("/api/workflows/6/status") == 2
    assert api.paths.count("/api/workflows/6") == (2 if snapshot == 404 else 1)
    assert result["elapsed_seconds"] == (4.0 if outcome == "timeout" else 3.0)
    assert clock.sleeps == ([1.0] if outcome == "timeout" else [])
    assert all(request.method == "GET" for request in api.requests)


async def test_wait_cancellation_during_poll_propagates_without_diagnosis():
    started = asyncio.Event()
    cancelled = asyncio.Event()
    requests = []

    async def respond(request):
        requests.append(request)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        task = asyncio.create_task(server_module.wait_for_workflow(client, "6"))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert cancelled.is_set()
    assert len(requests) == 1
    assert requests[0].url.path == "/api/workflows/6/status"


async def test_wait_cancellation_during_sleep_propagates_without_diagnosis(monkeypatch):
    sleeping = asyncio.Event()
    api = WorkflowAPI([RUNNING])

    async def blocked_sleep(seconds):
        sleeping.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(server_module.asyncio, "sleep", blocked_sleep)
    async with PecanClient(transport=api.transport()) as client:
        task = asyncio.create_task(server_module.wait_for_workflow(client, "6"))
        try:
            await asyncio.wait_for(sleeping.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert api.paths == ["/api/workflows/6/status"]


async def test_wait_deadline_cancels_slow_inflight_poll_and_keeps_previous_stages():
    requests = []
    cancelled = asyncio.Event()

    async def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json={"status": RUNNING})
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        result = await asyncio.wait_for(server_module.wait_for_workflow(
            client, "6", timeout_seconds=1, poll_interval_seconds=0.5, include_diagnosis=False,
        ), timeout=5)
    assert result["outcome"] == "timeout"
    assert result["polls"] == 2
    assert result["stages"] == parse_status_lines(RUNNING)["stages"]
    assert 1 <= result["elapsed_seconds"] < 5
    assert cancelled.is_set()
    assert [request.url.path for request in requests] == ["/api/workflows/6/status"] * 2
