"""Read-only workflow comparisons through registered tool handlers."""

import asyncio
import json
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest

from pecan_mcp.client import PecanClient
from pecan_mcp.server import create_server


async def invoke(client, **kwargs):
    server = create_server(client)
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context={"client": client}))
    return await server._tool_manager.get_tool("pecan_compare_workflows").fn(ctx, **kwargs)


def comparison_response(request, workflows):
    path = request.url.path
    if path == "/api/runs/":
        workflow = workflows.get(request.url.params["workflow_id"])
        if workflow is None:
            return httpx.Response(404)
        return httpx.Response(200, json={"runs": workflow.get("runs", [])})
    parts = path.strip("/").split("/")
    assert parts[:2] == ["api", "workflows"]
    ident = parts[2]
    workflow = workflows.get(ident)
    if workflow is None:
        return httpx.Response(404)
    if len(parts) == 3:
        return httpx.Response(200, json={"id": ident, "files": workflow.get("files", [])})
    if parts[3] == "status":
        return httpx.Response(200, json={"status": workflow.get("status", [])})
    if parts[3] == "files":
        return httpx.Response(200, json={"file_names": workflow.get("listing", [])})
    if parts[3] == "file":
        filename = parts[4]
        if filename in workflow.get("contents", {}):
            return httpx.Response(200, text=workflow["contents"][filename])
        if filename in {"workflow.Rout", "rabbitmq.out"}:
            return httpx.Response(200, text="worker ready\n")
    return httpx.Response(404)


async def test_comparison_collects_config_stage_and_sorted_file_differences():
    workflows = {
        "6": {
            "files": ["pecan.xml", "runs_manifest.csv", "z.txt", "a.txt"],
            "status": [
                "MODEL  2026-12-11 17:10:18  2026-12-11 17:10:28  DONE",
                "MODEL  2026-12-11 17:10:29  ERROR",
                "MODEL  2026-12-11 17:10:30  DONE",
                "  2026-12-11 17:10:30  ERROR",
            ],
            "contents": {
                "pecan.xml": "<pecan><model><id>1</id></model><ensemble><size>1</size></ensemble></pecan>",
                "runs_manifest.csv": "run_id,site_id\nENS-00001-676,10\n",
                "workflow.Rout": "Error: configuration failed\n",
            },
        },
        "7": {
            "files": ["pecan.xml", "b.txt"],
            "runs": [{"id": "99", "workflow_id": "7"}],
            "status": [
                "MODEL  2026-12-12 17:10:18  2026-12-12 17:10:28  DONE",
                "MODEL  2026-12-12 17:10:29  2026-12-12 17:10:30  DONE",
                "OUTPUT  2026-12-12 17:10:31  2026-12-12 17:10:32  DONE",
                "FINISHED  2026-12-12 17:10:33  DONE",
            ],
            "contents": {
                "pecan.xml": "<pecan><model><id>2</id></model><ensemble><size>2</size></ensemble></pecan>",
            },
        },
    }
    seen = []

    def respond(request):
        seen.append(request)
        return comparison_response(request, workflows)

    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        report = await invoke(client, workflow_id_a="6", workflow_id_b="7")
    assert set(report["workflow_a"]) == {
        "workflow_id", "overall_state", "failed_stage", "stages", "run_count",
        "manifest_run_count", "config_summary", "error_lines",
    }
    assert report["workflow_a"]["overall_state"] == "ERROR"
    assert report["workflow_a"]["failed_stage"] is None
    assert report["workflow_a"]["run_count"] == 0
    assert report["workflow_a"]["manifest_run_count"] == 1
    assert report["workflow_a"]["error_lines"] == [
        {"file": "workflow.Rout", "line": "Error: configuration failed"},
    ]
    assert report["workflow_b"]["overall_state"] == "FINISHED"
    assert report["workflow_b"]["run_count"] == 1
    assert report["workflow_b"]["manifest_run_count"] is None
    assert report["config_diffs"] == {
        "model_id": {"a": "1", "b": "2"}, "ensemble_size": {"a": "1", "b": "2"},
    }
    assert report["stage_diffs"] == [
        {"stage": "MODEL", "occurrence": 2, "a": "ERROR", "b": "DONE"},
        {"stage": "MODEL", "occurrence": 3, "a": "DONE", "b": None},
        {"stage": None, "occurrence": 1, "a": "ERROR", "b": None},
        {"stage": "OUTPUT", "occurrence": 1, "a": None, "b": "DONE"},
        {"stage": "FINISHED", "occurrence": 1, "a": None, "b": "DONE"},
    ]
    assert report["file_diffs"] == {
        "files_only_in_a": ["a.txt", "runs_manifest.csv", "z.txt"],
        "files_only_in_b": ["b.txt"],
    }
    assert any(note.startswith("6:") and "manifest" in note for note in report["notes"])
    assert all(note.startswith(("6:", "7:")) for note in report["notes"])
    assert all(request.method == "GET" for request in seen)
    assert all(count == 1 for count in Counter(str(request.url) for request in seen).values())
    assert not any(request.url.path.startswith(("/api/models", "/api/sites", "/api/pfts")) for request in seen)


async def test_timestamps_alone_do_not_change_stage_state_comparison():
    workflows = {
        ident: {
            "files": ["pecan.xml"],
            "status": [
                f"MODEL  2026-12-{day} 17:10:18  2026-12-{day} 17:10:28  DONE",
                f"MODEL  2026-12-{day} 17:10:29  2026-12-{day} 17:10:30  DONE",
                f"FINISHED  2026-12-{day} 17:10:31  DONE",
            ],
            "contents": {"pecan.xml": "<pecan/>"},
        }
        for ident, day in (("6", "11"), ("7", "12"))
    }
    async with PecanClient(transport=httpx.MockTransport(
        lambda request: comparison_response(request, workflows),
    )) as client:
        report = await invoke(client, workflow_id_a="6", workflow_id_b="7")
    assert report["workflow_a"]["stages"] != report["workflow_b"]["stages"]
    assert report["stage_diffs"] == []
    assert report["config_diffs"] == {}
    assert report["file_diffs"] == {"files_only_in_a": [], "files_only_in_b": []}


async def test_missing_workflow_retains_prefixed_errors_and_other_finished_evidence():
    workflows = {"7": {
        "status": ["FINISHED  2026-12-11 17:10:28  DONE"],
        "files": ["pecan.xml"],
        "contents": {"pecan.xml": "<pecan><model><id>2</id></model></pecan>"},
    }}
    async with PecanClient(transport=httpx.MockTransport(
        lambda request: comparison_response(request, workflows),
    )) as client:
        report = await invoke(client, workflow_id_a="6", workflow_id_b="7")
    assert report["workflow_a"]["overall_state"] == "UNKNOWN"
    assert report["workflow_a"]["config_summary"] is None
    assert report["workflow_b"]["overall_state"] == "FINISHED"
    assert report["config_diffs"] == {}
    assert any(note.startswith("6:") and "404" in note for note in report["notes"])
    assert any(diff["stage"] == "FINISHED" and diff["a"] is None for diff in report["stage_diffs"])


async def test_comparison_diagnoses_cross_async_barrier_before_either_continues():
    arrivals = set()
    both_started = asyncio.Event()
    workflows = {
        ident: {"status": ["FINISHED  2026-12-11 17:10:28  DONE"]}
        for ident in ("6", "7")
    }

    async def respond(request):
        if request.url.path in {"/api/workflows/6", "/api/workflows/7"}:
            arrivals.add(request.url.path)
            if len(arrivals) == 2:
                both_started.set()
            await both_started.wait()
        else:
            assert both_started.is_set(), "neither diagnosis can advance before both enter HTTP"
        return comparison_response(request, workflows)

    async with PecanClient(transport=httpx.MockTransport(respond)) as client:
        report = await asyncio.wait_for(
            invoke(client, workflow_id_a="6", workflow_id_b="7"), timeout=2,
        )
    assert arrivals == {"/api/workflows/6", "/api/workflows/7"}
    assert report["workflow_a"]["overall_state"] == report["workflow_b"]["overall_state"] == "FINISHED"


@pytest.mark.parametrize("kwargs", [
    {"workflow_id_a": "../6"}, {"workflow_id_b": "invalid"},
    {"tail_lines": -1}, {"tail_lines": True}, {"tail_lines": 1.5},
])
async def test_comparison_validates_both_ids_and_tail_before_http(kwargs):
    args = {"workflow_id_a": "6", "workflow_id_b": "7", **kwargs}
    async with PecanClient(transport=httpx.MockTransport(
        lambda request: pytest.fail("invalid comparison must not reach HTTP"),
    )) as client:
        with pytest.raises(ValueError):
            await invoke(client, **args)


async def test_comparison_default_log_tail_is_forty_lines():
    workflows = {
        ident: {"contents": {
            "workflow.Rout": "\n".join(f"ERROR line {index}" for index in range(60)),
        }} for ident in ("6", "7")
    }
    async with PecanClient(transport=httpx.MockTransport(
        lambda request: comparison_response(request, workflows),
    )) as client:
        report = await invoke(client, workflow_id_a="6", workflow_id_b="7")
    for key in ("workflow_a", "workflow_b"):
        lines = report[key]["error_lines"]
        assert len(lines) == 40
        assert lines[0]["line"] == "ERROR line 20"
        assert lines[-1]["line"] == "ERROR line 59"


async def test_comparison_prompt_starts_with_the_single_comparison_tool():
    result = await create_server().get_prompt("compare_workflows", {
        "workflow_id_a": "6", "workflow_id_b": "7",
    })
    plan = json.loads(result.messages[0].content.text)
    assert plan["calls"] == [{
        "tool": "pecan_compare_workflows",
        "arguments": {"workflow_id_a": "6", "workflow_id_b": "7"},
    }]
