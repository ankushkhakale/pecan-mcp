# pecan-mcp v0.3.0

An independent community MCP server for the [PEcAn](https://pecanproject.github.io/)
REST API. It is not an official PEcAn component. Connect an MCP client to inspect
models, sites, PFTs, inputs, posteriors, workflows, status, and logs through 19 tools,
read-only resources, and guided prompts. Read-only by default.
PEcAn runs separately; this package does not install or modify it.

## Install and run

Supports Linux, macOS, and Windows with Python 3.11 or newer. Install
[uv](https://docs.astral.sh/uv/getting-started/installation/) for the uv/uvx options;
Git is required to install from this repository. uv can provision Python when needed.

### Zero-clone with uvx

```sh
uvx --from git+https://github.com/ankushkhakale/pecan-mcp.git pecan-mcp
```

### Local clone with uv

Run these commands in a terminal, including PowerShell on Windows:

```sh
git clone https://github.com/ankushkhakale/pecan-mcp.git
cd pecan-mcp
uv sync
uv run pecan-mcp
```

From another directory:

```sh
uv --directory "<path-to-pecan-mcp>" run pecan-mcp
```

Replace `<path-to-pecan-mcp>` with the absolute checkout path. In JSON, Windows
paths need doubled backslashes (`C:\\path\\to\\pecan-mcp`) or forward slashes
(`C:/path/to/pecan-mcp`). Do not expect `~` or shell variables to expand in JSON.

### pip

Use a Python 3.11+ virtual environment:

```sh
pip install git+https://github.com/ankushkhakale/pecan-mcp.git
pecan-mcp
```

All three options expose the same `pecan-mcp` console entrypoint. By default it
speaks MCP over stdio and waits for a client, not interactive terminal commands.
Use `pecan-mcp --help` (or the equivalent uv/uvx command) to check installation.
Stdout is reserved for MCP messages; logs go to stderr.

Git installs follow the repository's default branch. For a reviewed, reproducible
installation, append `@<commit-sha>` to the Git URL. Local development and CI use
`uv.lock`. The SDK dependency is `mcp>=1.2.0,<2` because SDK 2.x removed `FastMCP`;
Streamable HTTP requires SDK 1.8.0 or newer, which the CLI checks at startup.

## Tools

| Tool | Mode | Purpose |
| --- | --- | --- |
| `pecan_health` | Read-only | Check ping, PEcAn version, host, and authentication status. |
| `pecan_list_available_models` | Read-only | List model executables installed on a machine. |
| `pecan_search_models` | Read-only | Search database models or retrieve one by ID. |
| `pecan_search_sites` | Read-only | Search sites with a client-side result cap or retrieve one by ID. |
| `pecan_search_pfts` | Read-only | Search plant functional types or retrieve one by ID. |
| `pecan_search_inputs` | Read-only | Search input metadata by model, site, or format with pagination. |
| `pecan_search_formats` | Read-only | Search file formats or retrieve one by ID. |
| `pecan_search_posteriors` | Read-only | Search posterior records with pagination. |
| `pecan_get_posterior` | Read-only | Download a posterior file as bounded safe text or a binary/size notice, not metadata. |
| `pecan_list_workflows` | Read-only | List workflows filtered by model or site with pagination. |
| `pecan_get_workflow` | Read-only | Combine workflow details with structured status stages. |
| `pecan_diagnose_workflow` | Read-only | Return metadata, STATUS, XML config summary, API/manifest runs, files, and error excerpts in one call. |
| `pecan_compare_workflows` | Read-only | Diagnose two workflows concurrently and return compact config, stage, and file differences. |
| `pecan_read_workflow_file` | Read-only | Read a bounded UTF-8 file tail or return a binary/size notice. |
| `pecan_list_runs` | Read-only | List runs, optionally belonging to one workflow. |
| `pecan_get_run` | Read-only | Retrieve one run and its file metadata. |
| `pecan_read_run_file` | Read-only | Read a bounded input/output run file tail or return a binary/size notice. |
| `pecan_validate_workflow_config` | Read-only | Preflight a JSON dict, XML string, or server-local XML file against the API. |
| `pecan_submit_workflow` | Write-guarded | Validate and submit JSON only when writes are explicitly enabled. |

### Single-call diagnosis and comparison

Call `pecan_diagnose_workflow(workflow_id, tail_lines=80)` before fetching
individual files. It returns workflow metadata in `workflow`, parsed `stages`,
`overall_state`, `failed_stage`, API `runs` and `run_count`, file names, bounded
log excerpts, extracted error lines, and partial-error `notes`.

When the API returns zero runs and the file list includes `runs_manifest.csv`,
diagnosis reads the bounded CSV automatically. `manifest_runs` preserves its
string-valued records, including nonnumeric run IDs; `manifest_run_count` reports
their count without changing the API's `run_count`. A note explains discrepancies.
An unread manifest has a null count; empty or malformed CSV has count zero with a
note. No CSV content is executed.

When listed, `pecan.xml` is read and parsed into `config_summary`: `model_id`,
`model_type`, `site_id`, `site_name`, `pfts`, `ensemble_size`, `ensemble_variable`,
`start_date`, `end_date`, `host_name`, and `nc_varfile_mode`. Scalar values retain
their XML text; missing scalars are null and PFT names are a list. The summary
omits database credentials and unrelated settings. A present `nc_varfile_mode`
adds a note about the known `workflow.R` variable reference bug. Missing, binary,
oversized, or malformed files produce notes rather than discarding other evidence.

Call `pecan_compare_workflows(workflow_id_a, workflow_id_b, tail_lines=40)` for a
single comparison response. It contains compact `workflow_a` and `workflow_b`
summaries, `config_diffs` with differing fields and their `a`/`b` values,
`stage_diffs` for changed or missing stage states, and `file_diffs` with
`files_only_in_a` and `files_only_in_b`. Repeated stages are matched by name and
occurrence; different timestamps alone are not a stage-state difference.
Notes retain each workflow's partial errors. Missing evidence is not proof of a
configuration change or of zero runs.

## Resources

Resources are read-only views. Template parameters use the same ID and safe
filename validation as the corresponding tools.

| URI | Kind | Purpose |
| --- | --- | --- |
| `pecan://status` | Static resource | Check API health and authentication status. |
| `pecan://workflows/{workflow_id}/status` | Resource template | Inspect structured status for a workflow. |
| `pecan://workflows/{workflow_id}/file/{filename}` | Resource template | Read a bounded workflow file tail or a binary/size notice. |

## Prompts

Prompts return structured guidance as text for the client to follow. They do not
automatically make live API calls or submit workflows.

| Signature | Purpose |
| --- | --- |
| `diagnose_workflow(workflow_id: str)` | Guide read-only diagnosis using status, runs, files, and relevant logs. |
| `compare_workflows(workflow_id_a: str, workflow_id_b: str)` | Call `pecan_compare_workflows` first, then explain its configuration, stage, run, and file evidence. |
| `preflight_config(config_input: str)` | Guide JSON-object or XML preflight with `pecan_validate_workflow_config`, explaining errors and warnings without submitting. |

## Configuration

Set these variables in the MCP server process environment, usually the client's
`env` object. No `.env` file is loaded automatically. CLI flags override the
corresponding transport, host, and port environment variables.

| Variable | Default | Meaning |
| --- | --- | --- |
| `PECAN_API_URL` | `http://localhost:8001` | PEcAn REST API base URL, without a trailing `/api`. |
| `PECAN_API_USER` | Unset | Optional upstream HTTP Basic Auth username. |
| `PECAN_API_PASSWORD` | Unset | Optional upstream HTTP Basic Auth password; provide both credentials together. |
| `PECAN_TIMEOUT_SECONDS` | `30` | Finite positive timeout for upstream requests, in seconds. |
| `PECAN_CACHE_TTL_SECONDS` | `60` | Finite nonnegative catalog-list GET cache lifetime in seconds; `0` disables caching. Workflow, run, status, and file requests are not cached. |
| `PECAN_ALLOW_WRITES` | `false` | Only the exact, case-sensitive string `true` enables submission. |
| `PECAN_MCP_TRANSPORT` | `stdio` | `stdio` or `streamable-http`; overridden by `--transport`. |
| `PECAN_MCP_HOST` | `127.0.0.1` | HTTP bind address; overridden by `--host`. |
| `PECAN_MCP_PORT` | `8765` | HTTP port from 1 to 65535; overridden by `--port`. |

Keep credentials in private client configuration or a secret-managed launch
environment, never in URLs, command arguments, or committed files. GUI clients
may not inherit your terminal environment. Gemini CLI sanitizes inherited password
variables; use its explicit `env` forwarding when authentication is required.
Variable interpolation rules differ by client.

## MCP client setup

Choose one configuration per server name and merge it into the existing file.
Restart or reload the client after editing. Ensure the client can find `uvx` and
`uv` on PATH; if not, use the executable's absolute path, including `.exe` on Windows.

### Claude Desktop, Cursor, Gemini CLI, and Antigravity: stdio

This complete zero-clone configuration works with each client's `mcpServers`
format. Save it to the appropriate location:

| Client | Configuration location |
| --- | --- |
| Claude Desktop | Settings > Developer > Edit Config; macOS `~/Library/Application Support/Claude/claude_desktop_config.json`, Windows `%APPDATA%\Claude\claude_desktop_config.json`. |
| Cursor | Project `.cursor/mcp.json` or user `~/.cursor/mcp.json`. |
| Gemini CLI | Project `.gemini/settings.json` or user `~/.gemini/settings.json`. |
| Antigravity | MCP Servers > Manage MCP Servers > View raw config; edit the active `mcp_config.json`. |
| OMP | Project `.omp/mcp.json` or user `~/.omp/agent/mcp.json`; run `/mcp reload`. |

```json
{
  "mcpServers": {
    "pecan": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ankushkhakale/pecan-mcp.git", "pecan-mcp"],
      "env": {
        "PECAN_API_URL": "http://localhost:8001",
        "PECAN_ALLOW_WRITES": "false"
      }
    }
  }
}
```

For a local checkout, use this complete alternative in the same configuration file:

```json
{
  "mcpServers": {
    "pecan": {
      "command": "uv",
      "args": ["--directory", "<path-to-pecan-mcp>", "run", "pecan-mcp"],
      "env": {
        "PECAN_API_URL": "http://localhost:8001",
        "PECAN_ALLOW_WRITES": "false"
      }
    }
  }
}
```

### Claude Code

Register a zero-clone stdio server:

```sh
claude mcp add --transport stdio pecan -- uvx --from git+https://github.com/ankushkhakale/pecan-mcp.git pecan-mcp
```

Or register a local checkout instead:

```sh
claude mcp add --transport stdio pecan -- uv --directory "<path-to-pecan-mcp>" run pecan-mcp
```

These use local scope. For a shared project configuration, add `--scope project`
before `pecan`. The two `mcpServers` JSON examples above also work in project
`.mcp.json`. Set upstream variables in that entry's `env` object. Do not register
both alternatives under the same name.

### VS Code

Use `.vscode/mcp.json`. Its root key is `servers`, not `mcpServers`:

```json
{
  "servers": {
    "pecan": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ankushkhakale/pecan-mcp.git", "pecan-mcp"],
      "env": {
        "PECAN_API_URL": "http://localhost:8001",
        "PECAN_ALLOW_WRITES": "false"
      }
    }
  }
}
```

For a local checkout, replace only the launcher fields:

```json
"command": "uv",
"args": ["--directory", "<path-to-pecan-mcp>", "run", "pecan-mcp"]
```

If using Copilot's separate native configuration instead of `.vscode/mcp.json`,
use its `mcpServers` root format. Do not copy an editor-managed `servers` root
into that file.

### Codex CLI

Use `~/.codex/config.toml` or trusted project `.codex/config.toml`:

```toml
[mcp_servers.pecan]
command = "uvx"
args = ["--from", "git+https://github.com/ankushkhakale/pecan-mcp.git", "pecan-mcp"]

[mcp_servers.pecan.env]
PECAN_API_URL = "http://localhost:8001"
PECAN_ALLOW_WRITES = "false"
```

For a local checkout, replace the `command` and `args` lines, keeping the env table:

```toml
command = "uv"
args = ["--directory", "<path-to-pecan-mcp>", "run", "pecan-mcp"]
```

## Remote connections and Streamable HTTP

There are two distinct SSH patterns. In both, run the tunnel in the same network
environment as the connecting client, and replace `user@pecan-host` with your SSH
login. The OpenSSH commands work in Linux/macOS terminals and Windows OpenSSH.

### Local MCP process, remote PEcAn API

Forward the remote API to a free local port:

```sh
ssh -N -L 127.0.0.1:18001:127.0.0.1:8001 user@pecan-host
```

Keep that terminal open. Use any stdio config above with
`"PECAN_API_URL": "http://127.0.0.1:18001"`. This pattern requires only PEcAn on
the remote host, not a remote MCP process. Authenticate to PEcAn through the
local MCP process's Basic Auth variables when required.

### Remote MCP process, tunneled Streamable HTTP

On the remote host, configure the upstream API and credentials in the process
environment, then run:

```sh
uvx --from git+https://github.com/ankushkhakale/pecan-mcp.git pecan-mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

For a local checkout on that host, the equivalent is:

```sh
uv --directory "<path-to-pecan-mcp>" run pecan-mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

On the workstation, keep this tunnel running:

```sh
ssh -N -L 127.0.0.1:8765:127.0.0.1:8765 user@pecan-host
```

The MCP endpoint is `http://127.0.0.1:8765/mcp`, not `/sse`. Upstream credentials
and the write gate now belong to the remote MCP process. Upstream Basic Auth is
not MCP authentication: this server has no public-facing MCP authentication.
Keep it on loopback behind SSH. Do not expose it using a public bind, port
mapping, or unauthenticated reverse proxy. Do not add SSH's `-g` flag.

Native HTTP client configurations, used instead of stdio entries:

**Claude Code**

```sh
claude mcp add --transport http pecan http://127.0.0.1:8765/mcp
```

**Cursor**

```json
{"mcpServers": {"pecan": {"url": "http://127.0.0.1:8765/mcp"}}}
```

**VS Code** (`.vscode/mcp.json`)

```json
{"servers": {"pecan": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}
```

**Gemini CLI** uses `httpUrl`; its `url` option selects legacy SSE:

```json
{"mcpServers": {"pecan": {"httpUrl": "http://127.0.0.1:8765/mcp"}}}
```

**Codex CLI**: replace the entire stdio entry, including its env table:

```toml
[mcp_servers.pecan]
url = "http://127.0.0.1:8765/mcp"
```

**Antigravity** uses `serverUrl`:

```json
{"mcpServers": {"pecan": {"serverUrl": "http://127.0.0.1:8765/mcp"}}}
```

**OMP** uses `type: "http"`:

```json
{"mcpServers": {"pecan": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}
```

**Claude Desktop**: its local-server config uses a stdio bridge rather than a
native URL entry. Install Node.js 18+ and ensure the GUI can find `npx`. This
launches the third-party [mcp-remote](https://github.com/geelen/mcp-remote) bridge:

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

Generic clients should select Streamable HTTP and the same `/mcp` URL. A remote
IDE, container, or sandbox has its own loopback interface; place the SSH tunnel
there if that is where the MCP client connects from.

## API behavior and safety

- Allowed API page sizes are 10, 20, 50, 100, and 500. Invalid limits fail clearly.
- A 404 on a list/search route becomes an empty named list with `count: 0`.
  Detail and file 404s remain errors. Local caps report returned and total counts.
- Only catalog-list GET endpoints `/api/models`, `/api/sites`, `/api/pfts`,
  `/api/formats`, and `/api/availableModels` are cached (with or without a trailing
  slash), using `PECAN_CACHE_TTL_SECONDS` (default 60 seconds, `0` disables caching).
  Detail lookups, other lists, workflows, runs, health/status, and file downloads
  always make fresh requests.
- GET requests retry at most twice after short backoffs for `ConnectError`,
  `TimeoutException`, or HTTP 502, 503, and 504. POST requests and HTTP 4xx
  responses are never retried.
- Workflow status exposes parsed stages and `overall_state`: `FINISHED`, `ERROR`,
  `RUNNING`, or `UNKNOWN`. Any `ERROR`, including a blank-stage row, overrides success.
  `pecan_diagnose_workflow` gathers metadata, status, configuration, runs, files,
  and log evidence in one call; `pecan_compare_workflows` reuses two diagnoses
  concurrently. Partial upstream failures are recorded in `notes`; a blank-stage
  error does not imply a named failed stage.
- File names must be safe single path components. Traversal, separators, encoded
  paths, and control characters are rejected. Downloads are bounded to 1 MiB;
  binary, non-UTF-8, or oversized files return a notice, not raw bytes.
- `pecan_read_run_file` accepts `scope="input"` or `scope="output"` (default
  `"output"`), `max_bytes=262144` (at most 1 MiB), and `tail_lines=200`.
  Workflow file tails default to 80 lines. Text tails, including diagnostic log
  excerpts, are capped at 65,536 characters. Zero lines returns empty text;
  negative counts fail.
- `pecan_get_posterior` reads the actual `/api/posteriors/{id}` file download,
  returning bounded safe text or a binary/size notice, not posterior metadata.
  The upstream API can return HTTP 400 when it finds multiple files for one
  posterior; this is an API limitation.
- `pecan_validate_workflow_config(config=...)` accepts a JSON dict, an XML string,
  or a server-local `.xml` file path. XML files are limited to 1 MiB; DTDs and
  entities are rejected. Malformed input returns structured validation errors
  rather than a raw parser exception. A missing XML declaration produces a warning.
  Paths are resolved in the MCP server process's filesystem: with a remote MCP
  process, the path is on that server, not on the connecting workstation.
- Preflight checks `model.id`, `run.site.id`, `pfts`, and `run.inputs.met.id` against
  the API. It warns if `nc_varfile_mode` is present because of the known upstream
  `workflow.R` bug. It does not guarantee an entire workflow will execute successfully.
- Submission still accepts a JSON dict only, not an XML string or file path.
  It requires the exact `PECAN_ALLOW_WRITES=true` value and successful preflight.
  Writes are never retried. Keep the gate disabled unless intentional.
- HTTP errors and logs do not disclose upstream bodies or credential-bearing URLs.

## Development

```sh
uv sync --locked --group dev
uv run pytest -v
uv run pecan-mcp --help
uv build
```

Tests use mocked HTTP and require no running PEcAn service. CI runs Python 3.11,
3.12, and 3.13 on Linux, macOS, and Windows. It does not submit live workflows.
For a live smoke check, connect an MCP client with writes disabled, discover all
19 tools, diagnose a known failed workflow in one call, and compare it with a
successful workflow in one call. Check manifest counts, config differences, and
stage/file evidence through both stdio and Streamable HTTP. Do not call the
submission tool as part of verification.
The v0.3.0 acceptance run verified these single-call results with the official SDK
clients over both transports, without submitting a workflow.

## References

- [Claude Desktop](https://modelcontextprotocol.io/docs/develop/connect-local-servers)
- [Claude Code](https://code.claude.com/docs/en/mcp)
- [Cursor](https://cursor.com/docs/mcp)
- [VS Code](https://code.visualstudio.com/docs/agents/reference/mcp-configuration)
- [Gemini CLI](https://geminicli.com/docs/tools/mcp-server/)
- [Codex CLI](https://developers.openai.com/codex/mcp)
- [Antigravity](https://antigravity.google/docs/mcp)
- [OMP](https://github.com/can1357/oh-my-pi/blob/main/docs/mcp-config.md)

## License

[MIT](LICENSE). Copyright (c) 2026 Ankush Khakale.
