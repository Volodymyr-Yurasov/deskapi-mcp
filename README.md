# deskapi-mcp

MCP server (official Python `mcp` SDK, 2.4.x) that lets support staff and agents work with
DeskAPI through its REST API only. Work in progress: see `docs/PLAN.md`.

## Run (stdio)

```bash
export DESKAPI_TOKEN=dk_...            # a DeskAPI API token (never commit it)
export DESKAPI_URL=http://127.0.0.1:8010   # optional, this is the default
uv run deskapi-mcp                     # same as: --transport stdio
```

| Variable | Default | Meaning |
|---|---|---|
| `DESKAPI_URL` | `http://127.0.0.1:8010` | DeskAPI base URL |
| `DESKAPI_TOKEN` | (required) | `dk_` + 43 characters; a value starting with `${` is rejected |
| `DESKAPI_CONNECT_TIMEOUT` | `3` | seconds |
| `DESKAPI_REQUEST_TIMEOUT` | `15` | seconds |

Logs go to stderr; stdout carries the protocol. Tool so far: `whoami`.

## Develop

```bash
make test   # pytest
make lint   # ruff check + format --check
make fmt
```
