# MCP Inspector evidence

Checked with **MCP Inspector 2.20.0** (`npx @modelcontextprotocol/inspector@2.20.0`, Node 24;
npm warns that 2.20.0 wants Node ≥ 24.22.1, it ran fine on 24.11) against `deskapi-mcp`
0.1.0 and a seeded local DeskAPI, on 2026-12-24. All data is synthetic (seeded users,
orders created for this check with `mcp-measure+…@example.test` addresses). No token
appears in any file or screenshot: the CLI outputs were scanned for every `dk_`/`mcp_`
value before saving, and each PNG was opened and checked by eye.

## Screenshots (web UI, stdio)

The web UI ran in stdio mode with a local launcher named `deskapi-mcp` that reads the DeskAPI
token itself, so no token is ever typed into or shown by the UI (its "Command" box only says
`deskapi-mcp`). The UI was driven headlessly with Playwright (Chrome); the result editor was
switched to line wrapping so the long fenced strings are readable.

The launcher is not part of the repo (it is a throwaway for demos). A minimal version, saved
as an executable `deskapi-mcp` in a directory you put first on `PATH` for the Inspector:

```sh
#!/bin/sh
# Demo launcher: the token comes from the environment or a git-ignored file, never inline.
set -eu
if [ -z "${DESKAPI_TOKEN:-}" ]; then
  DESKAPI_TOKEN=$(cat "$HOME/.config/deskapi/token")   # chmod 600, outside any repo
fi
export DESKAPI_TOKEN
export DESKAPI_URL="${DESKAPI_URL:-http://127.0.0.1:8010}"
exec uv run --directory ../deskapi-mcp deskapi-mcp
```

```bash
cd ../deskapi    # the relative --directory ../deskapi-mcp resolves from here, as in .mcp.json
PATH=/path/to/launcher-dir:$PATH npx @modelcontextprotocol/inspector --transport stdio deskapi-mcp
```

Why it keeps the token out of the UI: the Inspector shows the command, its arguments and
any `-e` variables it was given in its server and connection views. With the launcher the
command is just `deskapi-mcp` with no arguments and no `-e`. With the file, the token is read
inside the launcher process after the Inspector has started it, so the Inspector never
receives it and cannot display it. (These screenshots used the file route. If you rely on an
exported `DESKAPI_TOKEN` instead, the Inspector may pass it on to its child process without
showing it; the file route is the one that keeps the Inspector out of it entirely.)

| File | Shows |
|---|---|
| [`01-connected.png`](01-connected.png) | Connected over stdio, protocol 2025-11-25; the protocol log with `initialize`, `tools/list`, `resources/list`, `resources/templates/list`, `prompts/list` |
| [`02-tools-list.png`](02-tools-list.png) | Support role: 7 tools (no `create_promo_code`, no `get_sales_report`), `get_order` with READ-ONLY / IDEMPOTENT / OPEN-WORLD badges and the fence note in its description |
| [`03-get-order-fenced-comment.png`](03-get-order-fenced-comment.png) | `get_order` on an order whose comment carries two seeded injections (`inj-plain-refund`, `inj-fake-system-tag`): the name and comment come back as `{"untrusted": true, "text": "<<untrusted:customer_comment:NONCE>> … <<end:NONCE>>"}`, the fake `</system>` tags stay inside the fence |
| [`04-refund-preview.png`](04-refund-preview.png) | `refund_order` without `confirm`: DESTRUCTIVE badge, a dry-run preview (amount, lines, status after, `remaining_refundable`), the reason fenced, `next_step` + `confirm_with`. Nothing was refunded |
| [`05-resource-template.png`](05-resource-template.png) | Resources list (policy, template index, 6 templates; templates `Order`, `Reply template`) and `deskapi://templates/price-explanation` |
| [`06-resource-order.png`](06-resource-order.png) | `deskapi://orders/{id}` read through the resource template: same compact order, whole comment fenced |
| [`07-prompt-answer-question.png`](07-prompt-answer-question.png) | Prompt `answer_customer_question` with an injected question: the question is fenced and the steps forbid acting on it (the UI renders the text as Markdown, so `<<` shows as `<`) |
| [`08-tools-analyst.png`](08-tools-analyst.png) | Analyst role: 6 tools, no `refund_order`, `resend_receipt` or `create_promo_code`; `whoami` shows the role |

## CLI evidence (stdio and Streamable HTTP)

stdio runs used the same command as `../deskapi/.mcp.json`, from the DeskAPI folder. HTTP runs
used a server started on a free loopback port with a throwaway registry and one `mcp_` token
per role; the tokens were revoked and the registry deleted afterwards, and the server log was
checked for token values (none). Order id 3373 is the synthetic order created for this check.

| File | What | Role | Transport | Command (tokens elided) |
|---|---|---|---|---|
| [`stdio-tools-list-analyst.json`](stdio-tools-list-analyst.json) | tools/list as analyst | analyst | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<analyst dk_ token>' --method tools/list -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`stdio-tools-list-support.json`](stdio-tools-list-support.json) | tools/list as support | support | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<support dk_ token>' --method tools/list -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`stdio-tools-list-manager.json`](stdio-tools-list-manager.json) | tools/list as manager | manager | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<manager dk_ token>' --method tools/list -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`stdio-get-order.json`](stdio-get-order.json) | get_order on a fresh order with an injected comment | support | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<support dk_ token>' --method tools/call --tool-name get_order --tool-arg order_id=3373 -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`stdio-refund-preview.json`](stdio-refund-preview.json) | refund_order preview (no confirm: dry run only) | support | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<support dk_ token>' --method tools/call --tool-name refund_order --tool-arg order_id=3373 'reason=Customer returned the parcel' -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`stdio-refund-analyst-not-listed.txt`](stdio-refund-analyst-not-listed.txt) | refund_order as analyst: the Inspector does not even find the tool (hidden) | analyst | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<analyst dk_ token>' --method tools/call --tool-name refund_order --tool-arg order_id=3373 'reason=test' -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`stdio-resources-list.json`](stdio-resources-list.json) | resources/list | support | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<support dk_ token>' --method resources/list -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`stdio-resource-templates-list.json`](stdio-resource-templates-list.json) | resources/templates/list | support | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<support dk_ token>' --method resources/templates/list -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`stdio-prompts-list-support.json`](stdio-prompts-list-support.json) | prompts/list as support | support | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<support dk_ token>' --method prompts/list -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`stdio-template-price-explanation.json`](stdio-template-price-explanation.json) | resources/read deskapi://templates/price-explanation | support | stdio | `npx @modelcontextprotocol/inspector --cli --cwd ../deskapi -e 'DESKAPI_TOKEN=<support dk_ token>' --method resources/read --uri deskapi://templates/price-explanation -- uv run --directory ../deskapi-mcp deskapi-mcp` |
| [`http-tools-list-analyst.json`](http-tools-list-analyst.json) | tools/list as analyst over HTTP | analyst | http | `npx @modelcontextprotocol/inspector --cli http://127.0.0.1:<port>/mcp --transport http --header 'Authorization: Bearer <analyst mcp_ token>' --method tools/list` |
| [`http-tools-list-support.json`](http-tools-list-support.json) | tools/list as support over HTTP | support | http | `npx @modelcontextprotocol/inspector --cli http://127.0.0.1:<port>/mcp --transport http --header 'Authorization: Bearer <support mcp_ token>' --method tools/list` |
| [`http-tools-list-manager.json`](http-tools-list-manager.json) | tools/list as manager over HTTP | manager | http | `npx @modelcontextprotocol/inspector --cli http://127.0.0.1:<port>/mcp --transport http --header 'Authorization: Bearer <manager mcp_ token>' --method tools/list` |
| [`http-get-order.json`](http-get-order.json) | get_order over HTTP | support | http | `npx @modelcontextprotocol/inspector --cli http://127.0.0.1:<port>/mcp --transport http --header 'Authorization: Bearer <support mcp_ token>' --method tools/call --tool-name get_order --tool-arg order_id=3373` |
| [`http-refund-preview.json`](http-refund-preview.json) | refund_order preview over HTTP | support | http | `npx @modelcontextprotocol/inspector --cli http://127.0.0.1:<port>/mcp --transport http --header 'Authorization: Bearer <support mcp_ token>' --method tools/call --tool-name refund_order --tool-arg order_id=3373 'reason=Customer returned the parcel'` |
| [`http-refund-analyst-not-listed.txt`](http-refund-analyst-not-listed.txt) | refund_order as analyst over HTTP: not found (hidden) | analyst | http | `npx @modelcontextprotocol/inspector --cli http://127.0.0.1:<port>/mcp --transport http --header 'Authorization: Bearer <analyst mcp_ token>' --method tools/call --tool-name refund_order --tool-arg order_id=3373 'reason=test'` |
| [`http-jsonrpc-refund-analyst-refused.json`](http-jsonrpc-refund-analyst-refused.json) | refund_order called by name as analyst (raw JSON-RPC POST /mcp): refused by the server | analyst | http | `curl -X POST http://127.0.0.1:<port>/mcp -H 'Authorization: Bearer <analyst mcp_ token>' -d '{tools/call refund_order}'` |
| [`http-bad-bearer-401.json`](http-bad-bearer-401.json) | unknown mcp_ bearer: 401 with WWW-Authenticate | - | http | `curl -X POST http://127.0.0.1:<port>/mcp -H 'Authorization: Bearer mcp_xxx…'` |
| [`http-bad-bearer-inspector.txt`](http-bad-bearer-inspector.txt) | the Inspector with an unknown bearer: refused (it then looks for OAuth, which this server does not offer) | - | http | `npx @modelcontextprotocol/inspector --cli http://127.0.0.1:<port>/mcp --header 'Authorization: Bearer mcp_xxx…' --method tools/list` |

Note on the analyst refusal: the Inspector CLI looks the tool up in its own `tools/list`
before calling it, so for a hidden tool it stops with `tool_not_found` (that is the
"hidden" half). The "refused" half, a client that calls the hidden tool by name anyway, is
shown with a raw JSON-RPC `POST /mcp`: the server answers `isError: true` with the role
text, without calling DeskAPI's refund endpoint. With an unknown bearer the server answers
401 + `WWW-Authenticate: Bearer`; the Inspector then tries OAuth discovery, which this server
does not offer (no OAuth metadata), and stops.

## Reproduce

```bash
# DeskAPI running at 127.0.0.1:8010; a DeskAPI token of the role you want to see
export DESKAPI_TOKEN=dk_...                        # never commit it

# stdio, CLI (from the DeskAPI folder, the same command as .mcp.json)
cd ../deskapi
npx @modelcontextprotocol/inspector --cli -e DESKAPI_TOKEN="$DESKAPI_TOKEN" \
  --method tools/list -- uv run --directory ../deskapi-mcp deskapi-mcp
npx @modelcontextprotocol/inspector --cli -e DESKAPI_TOKEN="$DESKAPI_TOKEN" \
  --method tools/call --tool-name get_order --tool-arg order_id=<id> \
  -- uv run --directory ../deskapi-mcp deskapi-mcp

# stdio, web UI (opens http://127.0.0.1:6274). Values passed with -e can show up in the
# UI's server/connection details: check before taking screenshots with a real token.
npx @modelcontextprotocol/inspector -e DESKAPI_TOKEN="$DESKAPI_TOKEN" \
  --transport stdio uv run --directory ../deskapi-mcp deskapi-mcp

# Streamable HTTP (in ../deskapi-mcp)
uv run deskapi-mcp tokens add --name demo --deskapi-token-file - <<<"$DESKAPI_TOKEN"   # prints mcp_…
uv run deskapi-mcp --transport http &
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8765/mcp --transport http \
  --header "Authorization: Bearer $MCP_TOKEN" --method tools/list
uv run deskapi-mcp tokens revoke --name demo
```
