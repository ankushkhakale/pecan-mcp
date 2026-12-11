"""Focused PEcAn tools. HTTP resources belong to the MCP application lifespan."""

from contextlib import asynccontextmanager
from typing import Any
import re

from mcp.server.fastmcp import Context, FastMCP

from .client import PecanAPIError, PecanClient, validate_id, validate_limit
from .parsers import parse_status_lines, tail_text


def _page(limit: int, offset: int) -> dict:
    validate_limit(limit)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    return {"limit": limit, "offset": offset}


def _slice(result: dict, key: str, maximum: int) -> dict:
    if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum < 1:
        raise ValueError("max_results must be a positive integer")
    rows = result.get(key, [])
    return {**result, key: rows[:maximum], "count": len(rows[:maximum]),
            "total_count": len(rows), "truncated": len(rows) > maximum}


def _at(config: dict, *keys: str) -> Any:
    value: Any = config
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _has_key(value: Any, name: str) -> bool:
    if isinstance(value, dict):
        return name in value or any(_has_key(v, name) for v in value.values())
    if isinstance(value, list):
        return any(_has_key(v, name) for v in value)
    return False


async def validate_workflow_config(client: PecanClient, config: dict) -> dict:
    """Resolve model, site, PFTs and compatible meteorology without writing."""
    errors: list[dict] = []
    warnings: list[dict] = []

    def error(field: str, message: str) -> None:
        errors.append({"field": field, "message": message})

    if _has_key(config, "nc_varfile_mode"):
        warnings.append({"field": "nc_varfile_mode", "message":
                         "nc_varfile_mode is set: the deployed workflow.R has a known "
                         "nc_varfile_mode bug. Remove this option before submission."})

    ids: dict[str, str] = {}
    for field, path, endpoint in (
        ("model.id", ("model", "id"), "models"),
        ("run.site.id", ("run", "site", "id"), "sites"),
    ):
        try:
            ident = validate_id(_at(config, *path))
            await client.get_json(f"/api/{endpoint}/{ident}")
            ids[field] = ident
        except (ValueError, PecanAPIError) as exc:
            error(field, str(exc))

    raw_pfts = config.get("pfts")
    if isinstance(raw_pfts, dict):
        raw_pfts = raw_pfts.get("pft")
    if isinstance(raw_pfts, (str, int, dict)):
        raw_pfts = [raw_pfts]
    if not isinstance(raw_pfts, list) or not raw_pfts:
        error("pfts", "Provide at least one PFT, e.g. {'pft': [{'name': 'temperate.deciduous'}]}.")
    else:
        for index, pft in enumerate(raw_pfts):
            field = f"pfts[{index}]"
            try:
                if isinstance(pft, int) and not isinstance(pft, bool):
                    pft = {"id": pft}
                elif isinstance(pft, str):
                    pft = {"name": pft}
                if not isinstance(pft, dict):
                    raise ValueError("PFT must have an id or name")
                if pft.get("id") is not None:
                    ident = validate_id(pft["id"])
                    await client.get_json(f"/api/pfts/{ident}")
                else:
                    name = pft.get("name")
                    if not isinstance(name, str) or not name.strip():
                        raise ValueError("PFT must have a nonempty name or numeric id")
                    result = await client.get_json("/api/pfts/", {
                        "pft_name": "^" + re.escape(name) + "$"}, list_key="pfts")
                    if not any(row.get("pft_name") == name for row in result["pfts"]):
                        raise ValueError("PFT name was not found in the live API")
            except (ValueError, PecanAPIError) as exc:
                error(field, str(exc))

    try:
        met_id = validate_id(_at(config, "run", "inputs", "met", "id"))
    except ValueError as exc:
        error("run.inputs.met.id", str(exc))
    else:
        if len(ids) != 2:
            error("run.inputs.met.id", "Cannot check meteorology compatibility until model and site are valid.")
        else:
            try:
                # There is no input metadata-by-id route: /inputs/{id} downloads a file.
                # Query compatible inputs, paging using our own fixed API path, never a returned URL.
                offset = 0
                found = False
                while True:
                    result = await client.get_json("/api/inputs/", {
                        "model_id": ids["model.id"], "site_id": ids["run.site.id"],
                        "limit": 500, "offset": offset}, list_key="inputs")
                    rows = result["inputs"]
                    found = any(str(row.get("id")) == met_id and
                                row.get("tag", "met") == "met" for row in rows)
                    if found or len(rows) < 500:
                        break
                    offset += 500
                if not found:
                    error("run.inputs.met.id", "Meteorology input was not found among inputs compatible with this model and site.")
            except PecanAPIError as exc:
                error("run.inputs.met.id", str(exc))

    return {"valid": not errors, "errors": errors, "warnings": warnings}


def create_server(client: PecanClient | None = None) -> FastMCP:
    """Construct an isolated MCP application; no connections or writes at import time."""
    @asynccontextmanager
    async def lifespan(app: FastMCP):
        async with (client if client is not None else PecanClient.from_env()) as active:
            yield {"client": active}

    mcp = FastMCP("pecan-mcp", lifespan=lifespan)

    def api(ctx: Context) -> PecanClient:
        return ctx.request_context.lifespan_context["client"]

    @mcp.tool()
    async def pecan_health(ctx: Context) -> dict:
        """Check API connectivity and report PEcAn version, host and authentication status."""
        c = api(ctx)
        return {"ping": await c.get_json("/api/ping"), "status": await c.get_json("/api/status")}

    @mcp.tool()
    async def pecan_list_available_models(ctx: Context, machine_name: str = "docker") -> dict:
        """List model executables installed on a PEcAn machine, not all database models."""
        return await api(ctx).get_json("/api/availableModels/", {"machine_name": machine_name}, list_key="models")

    @mcp.tool()
    async def pecan_search_models(ctx: Context, model_name: str = "", revision: str = "", model_id: str | None = None) -> dict:
        """Search database models by name/revision; model_id instead retrieves one model."""
        if model_id is not None:
            return await api(ctx).get_json(f"/api/models/{validate_id(model_id)}")
        return await api(ctx).get_json("/api/models/", {"model_name": model_name, "revision": revision}, list_key="models")

    @mcp.tool()
    async def pecan_search_sites(ctx: Context, sitename: str = "", site_id: str | None = None, max_results: int = 25) -> dict:
        """Search sites by name regex; cap results locally. site_id retrieves one site."""
        if site_id is not None:
            return await api(ctx).get_json(f"/api/sites/{validate_id(site_id)}")
        result = await api(ctx).get_json("/api/sites/", {"sitename": sitename}, list_key="sites")
        return _slice(result, "sites", max_results)

    @mcp.tool()
    async def pecan_search_pfts(ctx: Context, pft_name: str = "", pft_type: str = "", model_type: str = "", pft_id: str | None = None, max_results: int = 25) -> dict:
        """Search PFTs; pft_type is empty, plant or cultivar. pft_id retrieves one PFT."""
        if pft_id is not None:
            return await api(ctx).get_json(f"/api/pfts/{validate_id(pft_id)}")
        if pft_type not in ("", "plant", "cultivar"):
            raise ValueError("pft_type must be empty, 'plant', or 'cultivar'")
        result = await api(ctx).get_json("/api/pfts/", {"pft_name": pft_name, "pft_type": pft_type, "model_type": model_type}, list_key="pfts")
        return _slice(result, "pfts", max_results)

    @mcp.tool()
    async def pecan_search_inputs(ctx: Context, model_id: str | None = None, site_id: str | None = None, format_id: str | None = None, limit: int = 50, offset: int = 0) -> dict:
        """List input metadata, optionally filtered. limit must be 10,20,50,100 or 500."""
        params = _page(limit, offset)
        params.update({key: validate_id(value) for key, value in
                       (("model_id", model_id), ("site_id", site_id), ("format_id", format_id)) if value is not None})
        return await api(ctx).get_json("/api/inputs/", params, list_key="inputs")

    @mcp.tool()
    async def pecan_search_formats(ctx: Context, format_name: str = "", mimetype: str = "", format_id: str | None = None, max_results: int = 25) -> dict:
        """Search file formats by name/MIME regex, or retrieve one format by ID."""
        if format_id is not None:
            return await api(ctx).get_json(f"/api/formats/{validate_id(format_id)}")
        result = await api(ctx).get_json("/api/formats/", {"format_name": format_name, "mimetype": mimetype}, list_key="formats")
        return _slice(result, "formats", max_results)

    @mcp.tool()
    async def pecan_list_workflows(ctx: Context, model_id: str | None = None, site_id: str | None = None, limit: int = 20, offset: int = 0) -> dict:
        """List workflows by model/site with API pagination; no matches is an empty list."""
        params = _page(limit, offset)
        params.update({key: validate_id(value) for key, value in
                       (("model_id", model_id), ("site_id", site_id)) if value is not None})
        return await api(ctx).get_json("/api/workflows/", params, list_key="workflows")

    @mcp.tool()
    async def pecan_get_workflow(ctx: Context, workflow_id: str) -> dict:
        """Get workflow details and parsed STATUS stages; ERROR overrides a FINISHED marker."""
        ident = validate_id(workflow_id)
        c = api(ctx)
        workflow = await c.get_json(f"/api/workflows/{ident}")
        status = await c.get_json(f"/api/workflows/{ident}/status")
        lines = status.get("status", [])
        if isinstance(lines, str):
            lines = [lines]
        return {"workflow": workflow, "status": status, **parse_status_lines(lines)}

    @mcp.tool()
    async def pecan_read_workflow_file(ctx: Context, workflow_id: str, filename: str = "workflow.Rout", tail_lines: int = 80) -> dict:
        """Read a safe workflow basename, returning bounded UTF-8 tail or binary/size notice."""
        tail_text("", tail_lines)  # Validate before any network request.
        result = await api(ctx).read_file(workflow_id, filename)
        if "text" in result:
            text = result["text"]
            result = {**result, "text": tail_text(text, tail_lines),
                      "tail_lines": tail_lines, "total_lines": len(text.splitlines())}
        return result

    @mcp.tool()
    async def pecan_list_runs(ctx: Context, workflow_id: str | None = None, limit: int = 20, offset: int = 0) -> dict:
        """List runs, optionally by workflow. A PEcAn no-runs 404 becomes count:0."""
        params = _page(limit, offset)
        if workflow_id is not None:
            params["workflow_id"] = validate_id(workflow_id)
        return await api(ctx).get_json("/api/runs/", params, list_key="runs")

    @mcp.tool()
    async def pecan_get_run(ctx: Context, run_id: str) -> dict:
        """Retrieve one run and its file metadata; missing run IDs remain errors."""
        return await api(ctx).get_json(f"/api/runs/{validate_id(run_id)}")

    @mcp.tool()
    async def pecan_validate_workflow_config(ctx: Context, config: dict) -> dict:
        """Read-only preflight of model.id, run.site.id, pfts and run.inputs.met.id against live API."""
        return await validate_workflow_config(api(ctx), config)

    @mcp.tool()
    async def pecan_submit_workflow(ctx: Context, config: dict) -> dict:
        """Submit JSON only with PECAN_ALLOW_WRITES=true and successful live preflight; never retries."""
        c = api(ctx)
        if not c.allow_writes:
            return {"submitted": False, "error": "Writes are disabled. Set PECAN_ALLOW_WRITES=true in the server environment and restart to enable submission."}
        validation = await validate_workflow_config(c, config)
        if not validation["valid"]:
            return {"submitted": False, "validation": validation}
        response = await c.post_json("/api/workflows/", config)
        submitted = bool(response.get("workflow_id")) and response.get("status") != "Error"
        return {"submitted": submitted, "validation": validation, "response": response}

    return mcp
