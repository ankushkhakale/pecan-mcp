# pecan-mcp

[![CI](https://img.shields.io/github/actions/workflow/status/ankushkhakale/pecan-mcp/ci.yml?branch=main&label=CI)](https://github.com/ankushkhakale/pecan-mcp/actions/workflows/ci.yml) [![PyPI](https://img.shields.io/pypi/v/pecan-mcp)](https://pypi.org/project/pecan-mcp/) [![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

**pecan-mcp** is an independent community MCP server for the [PEcAn REST API](https://github.com/PecanProject/pecan/tree/develop/apps/api). It gives your MCP client tools to look up models and inputs, build configs with reference preflight checks, collect workflow diagnostic evidence, and sanity-check NetCDF outputs. It's **not an official PecanProject package**, and it's **read-only by default**.

## Why I Built This

Debugging a PEcAn run usually means bouncing between Swagger, BETY IDs, SSH or `docker exec`, `STATUS`, `pecan.xml`, `runs_manifest.csv`, `rabbitmq.out`, and a 500-line `workflow.Rout`. Then you do it again for the run that worked. That gets old fast.

The idea here is simple: collect the useful evidence in one place, then let your MCP client help you make sense of it.

- **Modelers and grad students:** running PEcAn in Docker or on a lab server and wondering why a job failed? Ask for a diagnosis, or find inputs and posteriors for your site. Posterior searches filter by PFT or host, so start with the relevant PFT.
- **Researchers designing the next run:** describe the model, site, PFTs and dates, then review a config with real IDs and preflight results. Check output time coverage, missing values and flatlines before treating a finished workflow as a useful result.
- **PEcAn developers and contributors:** use `pecan_compare_workflows` for before/after differences in selected config fields, stage states, and filename sets. Run reference preflight checks from your IDE before submitting a configuration.
- **AI coding agents:** handle empty-list 404s, strict pagination limits, missing API run rows, and XML declaration quirks consistently. Diagnostics also warn about the `nc_varfile_mode` issue in affected PEcAn deployments.

> [!NOTE]
> **Best fit:** a Docker or server-based PEcAn installation with its REST API running.
> **Not for:** replacing local RStudio scripting, PEcAn's plotting UIs, or the ecosystem models themselves. This package connects to PEcAn. It doesn't install it or fix upstream code.

## How It Works

```mermaid
flowchart TD
    client["IDE / AI client<br/>Antigravity, Claude, Cursor, VS Code<br/>Gemini CLI, Codex, OMP"]
    mcp["pecan-mcp<br/>stdio or Streamable HTTP<br/>Read-only guard, TTL catalog cache, safe GET retries"]
    api["PEcAn REST API<br/>localhost:8001 or SSH tunnel"]
    data["Workflows and BETY catalogs<br/>STATUS, logs and manifests"]
    client --> mcp --> api --> data
```

- **stdio is the default.** Your client starts and stops the process. No background daemon to babysit, and stdout stays reserved for MCP messages.
- **Streamable HTTP** lets a client connect to a separately running MCP server, usually through an SSH tunnel. The endpoint is `/mcp`, not `/sse`.
- Catalog lists get a short TTL cache. Workflow status, runs, and files stay fresh. Transient GET failures get up to two retries. POST requests never get retried.

> [!IMPORTANT]
> Keep `PECAN_ALLOW_WRITES=false` for normal use. Only the exact lowercase value `true` enables `pecan_submit_workflow`, and submission still requires a successful preflight check. Client tool approval is not a replacement for this guard.

The CLI accepts `--transport stdio` or `--transport streamable-http`, plus `--host` and `--port` for the HTTP listener. Defaults are `127.0.0.1` and `8765`. Use `-h` or `--help` to see the options. Flags override the matching environment variables.

## Quickstart

You need a running PEcAn REST API and Python **3.11+**. The default API address is `http://localhost:8001`. For the uv options, install [uv](https://docs.astral.sh/uv/getting-started/installation/). Git is only needed for source installs. uv can provision Python if needed.

**Tested deployment:** a local Docker Compose stack whose API, Executor and SIPNET images record upstream PEcAn `develop` commit [`c15c509358ff9bad115d5f2ff54cf5ec02234899`](https://github.com/PecanProject/pecan/commit/c15c509358ff9bad115d5f2ff54cf5ec02234899) in their OCI revision labels. The stack uses `pecan/api:develop`, `pecan/executor:develop` and `pecan/model-sipnet-git:develop` with RabbitMQ and PostgreSQL/BETY. This identifies the tested image build, not today's mutable `develop` tags. Other PEcAn commits, releases and deployments are **unverified**.

> **Trust boundary:** use trusted MCP clients only.<br>
> Keep HTTP on loopback and use SSH for remote access. There is no MCP authentication.<br>
> Read-only does not redact secrets from raw `pecan.xml` or logs.

### Option 1: Run from PyPI without cloning

```sh
uvx pecan-mcp
```

### Option 2: Work from a source checkout

```sh
git clone https://github.com/ankushkhakale/pecan-mcp.git
cd pecan-mcp
uv sync
uv run pecan-mcp
```

### Option 3: Install with pip

Use a Python 3.11+ virtual environment, then run:

```sh
pip install pecan-mcp
pecan-mcp
```

### Optional: inspect NetCDF outputs

The base install stays light. `pecan_inspect_netcdf_output` needs the **`netcdf` extra**, which adds NumPy and netCDF4 for both NetCDF-3 and NetCDF-4/HDF5 files, plus h5py for HDF5 reference guards. Without it, the tool returns installation guidance rather than crashing.

Choose the command that matches your setup:

```sh
# From a checkout
uv sync --extra netcdf

# Without cloning
uvx --from "pecan-mcp[netcdf]" pecan-mcp

# With pip
pip install "pecan-mcp[netcdf]"
```

A stdio server waiting quietly in your terminal is normal. It expects an MCP client, not typed commands. Pick your client below to make the connection.

Want unreleased `main`? Use the source checkout above, or run `uvx --from git+https://github.com/ankushkhakale/pecan-mcp.git pecan-mcp`. Append `@<commit-sha>` to the Git URL to pin a reviewed commit.

### Things to ask first

Replace the workflow placeholders with IDs from your own PEcAn instance.

1. "Is PEcAn reachable, and which models are available on the docker machine?"
2. "Why did workflow `<workflow-id>` fail? Use `pecan_diagnose_workflow` once and show the config, manifest runs, failed stages, and relevant error lines."
3. "Compare workflows `<id-a>` and `<id-b>` with `pecan_compare_workflows`. What changed in the selected config fields, stage states, and filename sets?"
4. "Build a two-member SIPNET ensemble for `<site-id>` using PFT `temperate.deciduous`, meteorology input `<met-input-id>`, and dates 2004-01-01 to 2004-12-31. Return XML with reference preflight results, explain any ambiguities, and don't submit it."
5. "Inspect `<path-to-output.nc>`. Does the time axis cover the expected period, and do NPP or other outputs contain missing values, infinities, all zeros, or flatlines?"
6. "Wait up to five minutes for workflow `<workflow-id>` with `pecan_wait_for_workflow`. Tell me whether it finished, failed, or is still running, then use the diagnosis to explain what I should check before trusting the results."

## Client Setup

Choose one entry named `pecan` per client. Merge it into your existing config, then reload the client and approve tool access if prompted.

All stdio examples use `uvx`. Make sure your GUI can find it on PATH, or use the absolute path to the executable. On Windows that executable is `uvx.exe`.

Using a checkout instead? Set `command` to `uv` and `args` to `["--directory", "<path-to-pecan-mcp>", "run", "pecan-mcp"]`, keeping the existing `env` settings. Use an absolute checkout path. JSON paths on Windows can use forward slashes such as `C:/projects/pecan-mcp`, or doubled backslashes. JSON does not automatically expand `~` or shell variables.

For NetCDF inspection through a `uvx` config, set `args` to `["--from", "pecan-mcp[netcdf]", "pecan-mcp"]`. For a checkout, add `--extra`, `netcdf` after `run` in the argument list.

<details>
<summary><strong>Antigravity IDE</strong></summary>

Open **MCP Servers > Manage MCP Servers > View raw config** and edit the active `mcp_config.json`.

**Local stdio:**

```json
{
  "mcpServers": {
    "pecan": {
      "command": "uvx",
      "args": ["pecan-mcp"],
      "env": {
        "PECAN_API_URL": "http://127.0.0.1:8001",
        "PECAN_ALLOW_WRITES": "false"
      }
    }
  }
}
```

**PEcAn lives on a lab server?** Keep the MCP process local and forward the remote API through SSH:

```sh
ssh -N -L 127.0.0.1:8001:127.0.0.1:8001 user@pecan-host
```

Leave the tunnel open and use the same stdio config above. Local port `8001` must be free. If it isn't, choose another local port such as `18001` and change `PECAN_API_URL` to match.

**Remote MCP over Streamable HTTP:** start the remote MCP process and forward port `8765` using the generic setup below. Then replace the stdio entry with:

```json
{
  "mcpServers": {
    "pecan": {
      "serverUrl": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

Antigravity uses `serverUrl`, not Gemini CLI's `httpUrl`.

</details>

<details>
<summary><strong>Claude Desktop</strong></summary>

Open **Settings > Developer > Edit Config**. The file is `claude_desktop_config.json`, usually in `~/Library/Application Support/Claude/` on macOS or `%APPDATA%\Claude\` on Windows.

```json
{
  "mcpServers": {
    "pecan": {
      "command": "uvx",
      "args": ["pecan-mcp"],
      "env": {
        "PECAN_API_URL": "http://localhost:8001",
        "PECAN_ALLOW_WRITES": "false"
      }
    }
  }
}
```

For the tunneled HTTP endpoint, Desktop's local-server config needs a stdio bridge rather than a native URL entry. Install Node.js 18+ and make `npx` available to the GUI. This uses the third-party [mcp-remote](https://github.com/geelen/mcp-remote) bridge:

```json
{
  "mcpServers": {
    "pecan": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://127.0.0.1:8765/mcp", "--transport", "http-only", "--allow-http"]
    }
  }
}
```

On Windows, if Desktop cannot launch `npx` directly, use `"command": "cmd"` and prefix the args with `["/c", "npx", ...]`. The first launch downloads the bridge package.

</details>

<details>
<summary><strong>Claude Code</strong></summary>

Register a local stdio server:

```sh
claude mcp add --transport stdio pecan -- uvx pecan-mcp
```

For a local checkout instead:

```sh
claude mcp add --transport stdio pecan -- uv --directory "<path-to-pecan-mcp>" run pecan-mcp
```

Choose one, not both. These commands use the default API address and read-only setting. You can put a shared `mcpServers` entry with an `env` object in project `.mcp.json` when you need a different API address or authentication.

For the tunneled HTTP endpoint instead:

```sh
claude mcp add --transport http pecan http://127.0.0.1:8765/mcp
```

</details>

<details>
<summary><strong>Cursor</strong></summary>

Use project `.cursor/mcp.json` or user `~/.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "pecan": {
      "command": "uvx",
      "args": ["pecan-mcp"],
      "env": {
        "PECAN_API_URL": "http://localhost:8001",
        "PECAN_ALLOW_WRITES": "false"
      }
    }
  }
}
```

For the tunneled HTTP endpoint instead:

```json
{"mcpServers": {"pecan": {"url": "http://127.0.0.1:8765/mcp"}}}
```

</details>

<details>
<summary><strong>VS Code</strong></summary>

Use `.vscode/mcp.json`. This file uses `servers`, not `mcpServers`.

```json
{
  "servers": {
    "pecan": {
      "type": "stdio",
      "command": "uvx",
      "args": ["pecan-mcp"],
      "env": {
        "PECAN_API_URL": "http://localhost:8001",
        "PECAN_ALLOW_WRITES": "false"
      }
    }
  }
}
```

For the tunneled HTTP endpoint instead:

```json
{"servers": {"pecan": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}
```

Copilot's separate native config uses a different `mcpServers` root. Don't swap the two file formats.

</details>

<details>
<summary><strong>Gemini CLI</strong></summary>

Use project `.gemini/settings.json` or user `~/.gemini/settings.json`.

```json
{
  "mcpServers": {
    "pecan": {
      "command": "uvx",
      "args": ["pecan-mcp"],
      "env": {
        "PECAN_API_URL": "http://localhost:8001",
        "PECAN_ALLOW_WRITES": "false"
      }
    }
  }
}
```

For the tunneled HTTP endpoint, use `httpUrl`. Gemini's `url` option selects legacy SSE instead.

```json
{"mcpServers": {"pecan": {"httpUrl": "http://127.0.0.1:8765/mcp"}}}
```

Gemini sanitizes inherited password variables. If your PEcAn API needs Basic Auth, explicitly forward `PECAN_API_USER` and `PECAN_API_PASSWORD` through the server's `env` object using Gemini's variable expansion rules.

</details>

<details>
<summary><strong>Codex CLI</strong></summary>

Use user `~/.codex/config.toml` or trusted project `.codex/config.toml`.

```toml
[mcp_servers.pecan]
command = "uvx"
args = ["pecan-mcp"]

[mcp_servers.pecan.env]
PECAN_API_URL = "http://localhost:8001"
PECAN_ALLOW_WRITES = "false"
```

For the tunneled HTTP endpoint, replace the entire stdio entry, including its env table:

```toml
[mcp_servers.pecan]
url = "http://127.0.0.1:8765/mcp"
```

</details>

<details>
<summary><strong>Generic Streamable HTTP / SSH tunnel setup</strong></summary>

On the machine running PEcAn, set the upstream variables in the MCP process's environment and start the HTTP server:

```sh
uvx pecan-mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

From a checkout, the equivalent is:

```sh
uv --directory "<path-to-pecan-mcp>" run pecan-mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

On the workstation running your MCP client, keep this SSH tunnel open:

```sh
ssh -N -L 127.0.0.1:8765:127.0.0.1:8765 user@pecan-host
```

Select **Streamable HTTP** in your client and connect to **`http://127.0.0.1:8765/mcp`**. The OpenSSH commands also work with Windows OpenSSH. Replace `user@pecan-host` with your own login.

For **OMP**, use project `.omp/mcp.json` or user `~/.omp/agent/mcp.json`, then run `/mcp reload`:

```json
{"mcpServers": {"pecan": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}
```

OMP also accepts the `mcpServers` stdio entry shown for Cursor.

> [!WARNING]
> Upstream Basic Auth is not MCP authentication. This server has no public-facing MCP authentication. Keep the HTTP listener on loopback behind SSH, leave the public port closed, and don't add SSH's `-g` flag. PEcAn credentials and the write guard belong to the remote MCP process, not the connecting client.

If the client runs in a container, remote IDE host, or sandbox, its loopback address belongs to that environment. Put the tunnel where the client can actually reach it.

</details>

## What's Inside

### Tools

All **22 tools** are read-only except the explicitly guarded submission tool. These are the exact v0.5.0 tool names.

#### Health & Catalog

| Tool | What it does |
| --- | --- |
| `pecan_health` | Check ping, PEcAn version, host, and authentication status. |
| `pecan_list_available_models` | List model executables installed on a machine, defaulting to `docker`. |
| `pecan_search_models` | Search database models or retrieve one by ID. |
| `pecan_search_sites` | Search sites with a local result cap or retrieve one by ID. |
| `pecan_search_pfts` | Search plant functional types or retrieve one by ID. |
| `pecan_search_inputs` | Find input metadata by model, site, or format with pagination. |
| `pecan_search_formats` | Search file formats or retrieve one by ID. |
| `pecan_search_posteriors` | Search posterior file metadata by PFT or host with pagination. |
| `pecan_get_posterior` | Read a posterior download as bounded text/JSON or a binary notice. Pass `filename` when that posterior has multiple files. |

#### Workflows & Runs

| Tool | What it does |
| --- | --- |
| `pecan_list_workflows` | List workflows by model or site with pagination. |
| `pecan_get_workflow` | Get workflow metadata and parsed STATUS stages. |
| `pecan_wait_for_workflow` | Wait for a workflow to finish or fail within a polling deadline, with an optional diagnosis afterward. |
| `pecan_read_workflow_file` | Read a safe workflow-file tail, defaulting to 80 lines of `workflow.Rout`. |
| `pecan_list_runs` | List runs, optionally for one workflow. |
| `pecan_get_run` | Get one run and its file metadata. |
| `pecan_read_run_file` | Read an `input` or `output` file, defaulting to 200 lines and a 262144-byte cap. |

Use `pecan_wait_for_workflow` when you want an answer without repeatedly asking for status. It polls immediately, then waits between reads. `timeout_seconds` defaults to **120** and is clamped to **1 through 600** seconds. `poll_interval_seconds` defaults to **2** and has a **0.5-second minimum**. Both arguments must be finite numbers, not booleans.

The result contains `workflow_id`, an `outcome` of `finished`, `error`, or `timeout`, the latest `stages`, the number of polling attempts in `polls`, and total `elapsed_seconds`. A timeout keeps the latest observed stages rather than claiming the workflow failed. `include_diagnosis` defaults to `true` and adds a diagnosis after polling stops. That extra API fetch time is included in `elapsed_seconds`, but is outside the polling timeout. Set it to `false` if you only need the polling result.

#### Diagnostics & Comparison

| Tool | What it does |
| --- | --- |
| `pecan_diagnose_workflow` | Return a bounded workflow-level diagnostic report with metadata, STATUS, selected config fields, API/manifest runs, files, and log excerpts. |
| `pecan_compare_workflows` | Diagnose two workflows concurrently and compare selected config fields, stage states, and filename sets. |
| `pecan_inspect_netcdf_output` | Inspect a local or API run-output NetCDF file for dimensions, CF time coverage, variable statistics, and sanity flags. Requires the `netcdf` extra. |

Diagnosis reads listed `pecan.xml` and `runs_manifest.csv` files automatically. If the API has zero runs but the manifest lists two, the report keeps `run_count: 0` and gives you `manifest_run_count: 2` with an explanation. It doesn't pretend the database contains rows that aren't there.

Diagnosis is bounded, not a complete investigation:

- API run retrieval covers the **first 50 rows**, with a note when more may exist.
- Automatic log inspection covers workflow-level **`workflow.Rout` and `rabbitmq.out`** only, not individual run logs. Error extraction searches only the returned tails.
- Each text download is capped at **1 MiB**. Larger logs return a size notice, not a tail. Missing evidence stays in `notes`, and empty `error_lines` does not prove the full logs contain no errors.

The config summary selects model, site, PFT, ensemble, date, host, and `nc_varfile_mode` settings without returning database credentials. Comparison returns `workflow_a`, `workflow_b`, `config_diffs`, `stage_diffs`, `file_diffs`, and partial-error `notes`. A blank-stage ERROR stays an error, not a guessed stage name. Different timestamps alone aren't a stage-state difference.

`config_diffs` covers only those selected summary fields. `file_diffs` compares filename sets, not file contents, checksums or NetCDF values. It is not a full configuration or output-data diff.

NetCDF inspection takes either `run_id` plus `filename`, or `file_path`, never both. Local paths refer to the MCP server's filesystem. The default file cap is **10 MiB**, separate from the text-file limits. The report includes per-variable NaN and infinity counts, finite-value statistics, zero fractions and constant detection. It reads files without changing them or submitting anything.

Masked fill values count as missing/NaN. Statistics and zero fractions use finite, unmasked values only. Scalar and coordinate constants don't trigger model flatline flags.

Inspection also caps decoded numeric data at **128 MiB** and bounds metadata values. HDF5 soft or external links, external storage and virtual datasets are rejected rather than reading other files behind your back.

#### Preflight & Guarded Write

| Tool | Mode | What it does |
| --- | --- | --- |
| `pecan_build_workflow_config` | Read-only | Resolve model, site, PFT and meteorology references, generate JSON or XML, and run live preflight checks. Never submits. |
| `pecan_validate_workflow_config` | Read-only | Reference preflight for a JSON object, raw XML, or server-local `.xml` file against live model, site, PFT, and meteorology records. |
| `pecan_submit_workflow` | Write-guarded | Run reference preflight and submit a JSON object only when `PECAN_ALLOW_WRITES=true`. |

`pecan_validate_workflow_config` checks that model, site and PFT references exist and that the meteorology input appears among inputs compatible with the model and site. `valid: true` means those reference checks passed, not that PEcAn has validated the whole configuration.

It does **not** validate the full PEcAn schema, dates or their order, ensemble settings, PFT/model-type compatibility, host installation or executable availability, or meteorology time coverage. The config builder adds date, ensemble-size and model-type-aware PFT checks, but arbitrary configs sent directly to preflight or submission do not receive those builder checks.

Preflight warns about missing XML declarations and the `nc_varfile_mode` issue in affected PEcAn deployments. **Warnings do not block submission**, including the `nc_varfile_mode` warning. XML paths refer to the MCP server's filesystem, which may not be your workstation. Submission accepts JSON objects only, not XML strings or paths.

Config generation accepts a model ID or exact name, a site ID or exact name, PFT names, and dates in `YYYY-MM-DD` or `YYYY/MM/DD` format. Installed models on `host_name` can disambiguate revisions. PFT names are matched within the resolved model type, so a same-named MAAT PFT won't get picked for SIPNET. Meteorology is selected only when unambiguous, with a unique matching host preferred. Otherwise you get candidates in `ambiguities`, not a random pick.

Review `ready`, `resolved`, `validation` and `notes` before using the returned `config`. XML output also includes `formatted_xml` with a UTF-8 declaration. Generated configs deliberately omit `nc_varfile_mode`.

### MCP Resources & Templates

| URI | Kind | Content |
| --- | --- | --- |
| `pecan://status` | Resource | Live ping and host/version status as JSON. |
| `pecan://workflows/{workflow_id}/status` | Template | Parsed workflow status as JSON. |
| `pecan://workflows/{workflow_id}/file/{filename}` | Template | Safe 80-line workflow-file tail or a binary/size notice. |

### MCP Prompts

Prompts provide a plan for the client to follow. Rendering one doesn't call the API or submit a workflow.

| Prompt | What it guides |
| --- | --- |
| `diagnose_workflow(workflow_id)` | Read-only investigation using `pecan_diagnose_workflow`. |
| `compare_workflows(workflow_id_a, workflow_id_b)` | Start with `pecan_compare_workflows`, then explain the differences. |
| `preflight_config(config_input)` | Parse JSON text into an object or pass XML input to `pecan_validate_workflow_config`, then explain errors and warnings. |
| `design_workflow(goal)` | Turn a research goal into a config with `pecan_build_workflow_config`, resolve ambiguities, and review validation before any separately authorized submission. |

### Environment Variables

Set these in the server process's environment, usually through your client's `env` object. No `.env` file is loaded automatically. GUI apps may not inherit your terminal environment, and variable expansion differs between clients.

| Variable | Default | Purpose |
| --- | --- | --- |
| `PECAN_API_URL` | `http://localhost:8001` | PEcAn API base URL without a trailing `/api`. |
| `PECAN_API_USER` | Unset | Optional upstream Basic Auth username. |
| `PECAN_API_PASSWORD` | Unset | Optional upstream Basic Auth password. Set it together with the username. |
| `PECAN_ALLOW_WRITES` | `false` | Only the exact lowercase string `true` enables submission. |
| `PECAN_CACHE_TTL_SECONDS` | `60` | Nonnegative catalog-list cache lifetime in seconds. `0` disables caching. |
| `PECAN_TIMEOUT_SECONDS` | `30` | Finite positive upstream request timeout in seconds. |
| `PECAN_MCP_TRANSPORT` | `stdio` | `stdio` or `streamable-http`, overridden by `--transport`. |
| `PECAN_MCP_HOST` | `127.0.0.1` | HTTP bind address, overridden by `--host`. |
| `PECAN_MCP_PORT` | `8765` | HTTP port from 1 to 65535, overridden by `--port`. |

Keep credentials out of URLs, shared config files, and version control. Use private client settings or a secret-managed launch environment.

### A Few API Quirks, Handled

- Empty-list 404s become an empty named list with `count: 0`. Detail and file 404s still report errors.
- An early STATUS 404 means `PENDING` with no stages only after confirming the workflow exists. A missing workflow still reports an error.
- STATUS may arrive as a single string or a list of lines. Both normalize to the same stage structure. Blank-stage ERROR rows stay errors, and ERROR takes precedence over FINISHED.
- API page sizes must be **10, 20, 50, 100, or 500**. Invalid limits fail clearly. Sites, PFTs, and formats also offer client-side result caps.
- Only model, site, PFT, format, and available-model catalog lists are cached. Other reads remain fresh. GET retries apply only to `ConnectError`, `TimeoutException`, and HTTP 502/503/504, never 4xx responses.
- Text-oriented downloads are capped at **1 MiB**, and text tails at **65,536 characters**. Binary, non-UTF-8, and oversized files return notices. Run-file text caps can be lowered, not raised beyond 1 MiB. NetCDF inspection has its own configurable byte cap.
- If a posterior has multiple files, the download tool returns a hint to search the posterior metadata and pass `filename` explicitly. It doesn't hide unrelated HTTP 400 errors.
- Malformed XML produces structured errors. DTDs and entity declarations are rejected. Missing or unreadable diagnostic files become notes so the rest of the evidence is still useful.

## Development & Verification

From a local checkout:

```sh
uv sync --group dev
uv run pytest -v
```

Tests use mocked HTTP and synthetic NetCDF files, so they don't need a running PEcAn instance. The dev group includes the optional scientific dependencies to exercise real parsing. CI covers **Ubuntu, macOS, and Windows** with **Python 3.11, 3.12, and 3.13**, using the committed lockfile.

For a quick entrypoint check, run `uv run pecan-mcp --help`. A live smoke check should leave writes disabled, generate a config, inspect a known output, and diagnose or compare workflows. No need to submit a job just to check the connection.

### Publishing to PyPI

Publishing a GitHub release runs the full test suite, builds the wheel and source distribution, then publishes those same artifacts to PyPI. The package version comes from `pyproject.toml`, not the release tag.

Before the first release, create the GitHub environment `pypi` and configure a PyPI Trusted Publisher for owner `ankushkhakale`, repository `pecan-mcp`, workflow `publish.yml`, and environment `pypi`. Use PyPI's pending publisher setup if the project doesn't exist yet. No PyPI API token is needed.

The publish job uses GitHub's short-lived OIDC identity and only runs after the build job passes. Configure required reviewers on the `pypi` environment if releases need manual approval.

## License

[MIT](LICENSE). Copyright (c) 2026 Ankush Khakale.
