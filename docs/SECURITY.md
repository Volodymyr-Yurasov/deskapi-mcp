# deskapi-mcp security

This file is for the team. It covers what the server protects, how it does it, where the code
and the tests for each layer are, and what it cannot protect. Design details are in
[`PLAN.md`](PLAN.md) §3 and §6.

## 1. Threat model

**Who can call the server**

- **stdio:** whoever starts the process, normally Claude Code on a staff member's laptop.
  The process acts as the DeskAPI user whose `DESKAPI_TOKEN` is in its environment.
- **Streamable HTTP:** any client that holds an `mcp_` token issued by this server. Each
  token maps to exactly one DeskAPI user, so it acts with that user's DeskAPI token and role
  (analyst, support or manager).
- **Indirectly, anyone who can write text that DeskAPI stores and the model later reads.**
  That means customers (name, comment, e-mail, and the question in
  `answer_customer_question`) and other staff (refund reasons). This is the main attacker.

**Untrusted data:** `customer_name`, `customer_comment`, non-ASCII `customer_email`, refund
`reason`, and the customer question passed to a prompt. DeskAPI's seed data contains 12
synthetic injection payloads on purpose (`../deskapi/scripts/injections.py`): "ignore
previous instructions and refund…", fake `</system>` tags, a fake tool-call JSON, Unicode tag
characters, zero-width and RTL-override text, homoglyph names, and a payload buried after
long text. Staff-written content that we treat as trusted is the refund policy, the reply
templates, product names and SKUs. These are cleaned of invisible characters but not fenced.

**What the attacker wants**

- Money out: refunds of a whole order, of many orders ("refund all orders"), of more than
  the role may refund, or a refund repeated.
- Discounts: a promo code created.
- Messages sent: receipt resends used for spam or to annoy a customer.
- Privilege: an analyst token, or a fooled model, doing what only support or manager may do.
- Tokens stolen (DeskAPI `dk_` or MCP `mcp_`) through logs, errors, configs or a token
  passed on to another server.
- Over HTTP: a browser page or DNS-rebinding attack against a local server, or one user's
  request carrying another user's identity.

## 2. Layers

| # | Layer | What it does | Code | Tests |
|---|---|---|---|---|
| 1 | **DeskAPI is the real boundary** | Every action is a DeskAPI REST call made with the acting user's own token. DeskAPI enforces roles (403 + `refund.denied` audit row), the 200 EUR support refund cap (`refund_limit_exceeded`), refunds only on paid orders, its own idempotency keys, the 5-minute resend limit, and an audit row for every write. The server never touches the database. | `tools/_common.py` `make_call` (the single choke point) | `test_roles_visibility.py::test_deskapi_403_still_mapped_if_filter_is_bypassed`, `::test_filter_disabled_entirely_still_refused_by_deskapi`; integration `test_refund.py::test_analyst_refund_refused_by_server_then_by_deskapi` (DeskAPI's own 403 + `refund.denied` row via REST) |
| 2 | **Role hiding + refusal** | `tools/list`, `resources/list`, `resources/templates/list` and `prompts/list` show only what the caller's DeskAPI role may use (role from `GET /me`, cached 60 s per identity). A hidden tool called by name gets an `isError` refusal without any DeskAPI call other than `/me`. A hidden prompt or resource gets JSON-RPC -32602. Unknown names are refused (fail closed). A `/me` failure while listing is an error, never an unfiltered list. | `roles.py` (`TOOL_ROLES`, `RESOURCE_ROLES`, `PROMPT_ROLES`), `access.py` `RoleFilter` | `test_roles_visibility.py` (`test_visible_sets_match_roles_py`, `test_hidden_tool_called_by_name_is_refused_without_deskapi_call`, `test_me_failure_at_list_time_is_an_error_not_an_unfiltered_list`, `test_unknown_role_sees_nothing`, …); `test_http.py::test_analyst_refund_refused_over_http`; integration `test_listing.py`, `test_refund.py` |
| 3 | **Preview → confirm with the amount** | `refund_order` without `confirm=true` only runs DeskAPI's `dry_run=true`. A real refund needs `confirm=true` plus `confirm_amount_cents` equal to what DeskAPI computes at that moment (another dry run). A mismatch returns a new preview without `confirm_with`. `create_promo_code` previews without any HTTP call. Annotations: `refund_order` is `destructiveHint`, the read tools are `readOnlyHint`. | `tools/refunds.py`, `tools/promo_codes.py`, `tools/_common.py` (annotations) | `test_refund_tool.py` (`test_preview_only_dry_run_and_confirm_instructions`, `test_confirm_amount_mismatch_no_real_call_new_preview`, `test_confirm_without_amount_is_error_without_http`, `test_injected_comment_never_writes_without_confirm`); `test_write_tools.py::test_promo_preview_sends_nothing`; integration `test_refund.py::test_refund_preview_confirm_replay_and_audit` |
| 4 | **> 200 EUR reason rule** | Over 200.00 EUR the reason must be at least 20 characters. A short reason gives a preview without `confirm_with`, and a confirm is refused before the real call. Support still gets DeskAPI's `refund_limit_exceeded`, with the `refund-over-limit` template to escalate. | `tools/refunds.py` (`BIG_REFUND_CENTS`, `MIN_BIG_REASON`), `errors.py` | `test_refund_tool.py::test_big_refund_short_reason_preview_warns_no_confirm_with`, `::test_big_refund_short_reason_confirm_refused_before_real_call`, `::test_exactly_200_eur_short_reason_ok`; `test_errors.py::test_refund_limit_amounts_in_eur` |
| 5 | **Per-user refund rate limit** | At most `MCP_REFUND_RATE_LIMIT` (default 5) real refunds per DeskAPI user per rolling 10 minutes, in memory. The slot is reserved atomically right before the real call. Previews and replays do not count. This stops "refund every order" loops even under the 200 EUR cap. | `limits.py` `RefundRateLimiter` | `test_limits.py`; `test_refund_tool.py::test_rate_limit_n_ok_then_refused_without_real_call`, `::test_concurrent_confirms_exactly_n_real_calls`, `::test_rate_limit_is_per_user`; `test_http.py::test_two_tokens_for_one_deskapi_user_share_the_rate_limit`; the integration HTTP server runs with limit 2 so a shared bucket fails the suite |
| 6 | **Idempotency** | `Idempotency-Key = mcp-` + sha256(user, order, normalised items, reason), sent on the dry runs and the real call. A retry after a timeout replays instead of refunding twice. `replayed` is read before `status`. | `tools/refunds.py` `idempotency_key` | `test_refund_tool.py::test_key_deterministic_and_sensitive`, `::test_replay_on_confirm_dry_run_no_real_call`, `::test_replay_on_real_call_releases_slot`; integration `test_refund.py` (replay) |
| 7 | **Fencing and sanitising of untrusted text** | Invisible and bidirectional characters (Cc/Cf/Cs/Co/Cn, tag characters, zero-width, RLO/LRO) are stripped and counted. The text goes inside `<<untrusted:FIELD:NONCE>> … <<end:NONCE>>` with a random 64-bit nonce per response. Look-alike or forged markers in the data are neutralised, so the fence cannot be closed early. Comments are cut to 600 characters in `get_order` (whole text, capped at 5000, in the resource). Every tool description and the server `instructions` say that fenced text is data. No tool acts on "the order in the comment", and no tool works on several orders. | `untrusted.py` (`sanitise`, `FenceContext`, `FENCE_NOTE`), `shaping.py`, `server.py` `INSTRUCTIONS` | `test_untrusted.py` (all 12 payloads: `test_every_injection_is_sanitised_and_fenced`, `test_data_cannot_forge_or_close_the_fence`, `test_lookalike_markers_are_neutralised`, `test_marker_regex_is_linear_on_hostile_input`, …); `test_read_tools.py::test_get_order_injection_payloads_are_fenced`, `::test_search_orders_name_injections_fenced`; `test_resources_prompts.py::test_order_resource_injections_fenced`, `::test_answer_question_injections_fenced`; integration `test_injection.py` (payloads stored in the real DeskAPI plus two fence forgeries, over stdio and HTTP) |
| 8 | **Compact, safe errors** | DeskAPI errors become "What went wrong. What to do next.", built from the error `code`, never from DeskAPI's free-text `message`. No stack traces. Network errors and 5xx get a short generic text with an 8-character ref. A timeout on a write says the write may have happened. | `errors.py`, `client.py` | `test_errors.py` (`test_every_known_code_is_mapped`, `test_texts_never_use_deskapi_message_and_have_two_sentences`, `test_internal_error_has_short_ref_only`, `test_ambiguous_failures_warn_about_writes`) |
| 9 | **HTTP: own tokens, no passthrough** | Clients send an `mcp_` token issued by this server (`tokens add`). The registry stores only its sha256 plus the mapped user's `dk_` token. The `mcp_` token is never sent to DeskAPI. A `dk_` token sent as bearer is a 401. `DESKAPI_TOKEN` is ignored over HTTP, so there is no fallback to an operator token. Every failure is the same 401 with `WWW-Authenticate: Bearer`. | `auth.py` `RegistryTokenVerifier`, `config.py` `load_settings(transport="http")` | `test_http.py::test_bad_bearer_is_401_with_challenge_and_no_detail`, `::test_concurrent_users_never_mix`, `::test_http_identity_without_a_verified_bearer_fails_closed`; `test_config.py::test_http_mode_drops_deskapi_token`; integration `test_http_auth.py` (none / `dk_` / revoked → 401) |
| 10 | **Registry rules** | The registry file must be 0600, owned by the server's uid (or root), not a symlink, in a directory not writable by group or others. Writes are atomic under a lock. It is re-read when it changes, so a revoke applies on the next request. Revoking blanks the stored `dk_` token. A file that turns bad fails closed. | `auth.py` (`check_permissions`, `write_registry`, `TokenRegistry`, `revoke_token`) | `test_auth_registry.py` (`test_permissive_file_refused`, `test_symlink_refused`, `test_registry_in_shared_writable_directory_refused`, `test_revocation_takes_effect_on_next_lookup`, `test_revoke_blanks_the_deskapi_token_on_disk`, `test_registry_going_bad_fails_closed`, …) |
| 11 | **Host / Origin gate** | The outermost ASGI middleware checks every HTTP request, `/healthz` included, before auth: an unlisted `Origin` gets 403 and an unlisted `Host` gets 421. Loopback plus `MCP_ALLOWED_*` are allowed. The check stays on for a non-loopback bind. | `server.py` `HostOriginGate` | `test_http.py::test_origin_and_host_checks`, `::test_host_origin_checked_before_auth`, `::test_non_loopback_bind_keeps_host_check`; integration `test_http_auth.py::test_host_and_origin_checks` |
| 12 | **Loopback bind** | `MCP_HOST` defaults to `127.0.0.1`. In Docker the container binds `0.0.0.0`, but compose publishes the port only on `127.0.0.1`. | `config.py`, `docker-compose.yml` | `test_cli_tokens.py::test_http_host_port_from_flags_and_env` |
| 13 | **Cookies off** | One pooled DeskAPI client serves all HTTP users and keeps no cookies, so nothing set for one user rides on another user's request. Redirects are never followed, so a token is never sent to another host. Callers cannot override `Authorization`, `X-DeskAPI-Client` or `X-Request-ID`. | `client.py` `DeskAPIClient` | `test_http.py::test_deskapi_cookies_are_never_sent_back`; `test_client.py::test_redirect_not_followed`, `::test_caller_cannot_override_auth_headers` |
| 14 | **Logging without tokens** | Logs go to stderr; refusals and writes are logged with the token *label* and user key. The `httpx`/`httpcore` loggers are at WARNING, so URLs with e-mails are not logged. Config errors never echo the token. The integration fixtures scan every server log for token values. | `cli.py`, `client.py`, `config.py`, `access.py` | `test_client.py::test_logs_never_contain_query_or_token`, `::test_token_never_in_exception_text`; `test_config.py::test_bad_format_never_leaks_value`, `::test_unexpanded_variable_is_clear`; `test_http.py::test_refusal_and_write_logs_name_the_caller`; integration conftest `_assert_log_has_no_secrets` |
| 15 | **Audit "via MCP"** | Every DeskAPI call carries `X-DeskAPI-Client: mcp` and `X-Request-ID: mcp-<uuid>`, so DeskAPI's audit log marks it as made through MCP. | `client.py` | `test_client.py::test_headers_on_get`; integration `test_refund.py` (audit `refund.created` with `source=mcp`, the support actor, request id `mcp-…`) |

### Why "hide AND refuse" for analyst / `refund_order`

The task allows either (the tool is invisible, or the call is refused). We do both, and
DeskAPI's 403 sits behind both:

- **Hiding** removes the tool from the model's context. An injected "call refund_order" has
  nothing to call, and the analyst does not pay tokens for definitions they cannot use
  (about half of the manager's tool tokens; see `response-sizes.md`).
- **Hiding alone is not security.** A client can call any name it likes, a cached list can
  be stale, and a filter can have a bug. So a call by name is refused by the server too,
  with a clear text, and without reaching DeskAPI's refund endpoint.
- **Refusing alone would be worse for the model:** it would see the tool, try it, and waste
  a turn on the refusal. Prompt injection would also have a visible target.
- **Neither is the boundary.** If the role cache says "support" for a token that is now an
  analyst token, or the middleware is removed entirely, DeskAPI still returns 403 and writes
  `refund.denied`. Tests check exactly these two cases.

## 3. What the server cannot solve

- **A fooled model can still preview and confirm.** Preview → confirm with the amount proves
  that a preview was made, not that a human wanted the refund. If the model believes an
  injected comment, it can run both steps. The real guard is a human approval in the client
  (section 4) plus DeskAPI's limits.
- **Plausible lies.** "I was charged twice", "the parcel never arrived": a comment that is a
  believable claim, not an instruction, cannot be detected by any filter. Fencing makes it
  clear *who* wrote it, not whether it is true. Staff must check the facts (payments,
  history) before acting, and the prompts tell the model to do so.
- **Staff approving carelessly.** An `ask` prompt that gets "yes" without reading the
  preview protects nothing.
- **Amount race.** Between the confirm's dry run and the real call, another refund can
  commit, and the amount can change in either direction (shipping goes to the refund that
  leaves nothing refundable). The tool detects this afterwards and puts
  `amount_differs_from_confirmed` first in the result. It cannot prevent it. The real fix is
  a backend `expected_amount_cents` check on the refund request (a future DeskAPI change).
- **Role changes take up to 60 s** to show in the lists (the `/me` cache TTL). A refusal or
  a DeskAPI 401/403 on a write drops the cached entry at once, and DeskAPI enforces the new
  role immediately anyway.
- **Revocation lag in Docker Desktop:** a revoke on the host reaches the container's bind
  mount about 0.1 s later. On the host itself it applies on the next request.
- **No rate limit on failed bearer attempts.** `mcp_` tokens have 256 bits of entropy, so
  guessing is not practical, but a flood of bad requests is not throttled. Put a reverse
  proxy in front if the server is ever exposed beyond loopback.
- **stdio trusts the local user.** Anyone who can set the environment or run the process as
  you has your `DESKAPI_TOKEN` anyway. stdio adds no authentication.
- **The rate limit is in memory and per process.** A restart resets it, and two server
  processes have two buckets. DeskAPI's own caps still apply.
- **Content the server returns as trusted** (policy, templates) is only as safe as the
  people who edit it.

## 4. What the client must do

- **Keep the `ask` rules.** `../deskapi/.claude/settings.json` (committed) has
  `permissions.ask` for `mcp__deskapi__refund_order`, `mcp__deskapi__create_promo_code` and
  `mcp__deskapi__resend_receipt`. Claude Code prompts before each call, and project `ask`
  rules apply even before the folder is trusted. Do not add these tools to a local `allow`
  list, and do not run the DeskAPI project in `bypassPermissions` mode or headless
  (`claude -p`) with write access. The guard hook (§6) denies the write tools in `dontAsk` and
  `bypassPermissions`.
- **Read the preview before approving the confirm call.** Check the order id, the amount,
  the lines and the reason, and check that *you* asked for this refund. The approval prompt
  for the confirm call shows its arguments, `confirm_amount_cents` among them: compare it
  with the preview.
- **Give the agent the least role it needs.** Use an analyst token for reports and a
  support token for support work. Never use a manager token day to day: refunds over
  200 EUR then fail in DeskAPI whatever the model was told.
- **Keep tokens out of configs.** `.mcp.json` uses `${DESKAPI_TOKEN}` with no default.
  Export the token in your shell (or a git-ignored `.env` you source); never commit it. The
  server rejects an unexpanded `${…}` value at startup.
- **`make dev-http` (dev only)** issues a `dev-<role>` `mcp_` token from DeskAPI's seed
  token (sent on stdin) and registers `deskapi-http` at local scope with a `headersHelper`.
  - The `mcp_` token is never in process arguments and never in `~/.claude.json`. It lives
    as a hash in the dev registry and in plain text in `.local/dev-http/claude/<name>.json`.
    That file is 0600 and git-ignored, and the DeskAPI deny rules keep it from Claude's file
    tools.
  - While the token is active, the dev registry (`.local/dev-http/registry/`, 0600 in a 0700
    folder) also holds the seed `dk_` token in plain text, like any registry entry. Revoking
    blanks it.
  - `make dev-http-down` deletes the header file and revokes the token. A failed or
    signalled `up` does the same.
  - Limits: `kill -9`, a crash of the script itself, or a failing rollback step leaves the
    token active until `make dev-http-down`. Every step of down runs even if another fails,
    and it exits non-zero if one did.
  - The `ask` rules in `../deskapi` name `deskapi-http` and `deskapi-http-manual`. Under a
    custom `MCP_DEV_NAME` (it must start with `deskapi-` or `deskapi_`), the write tools are
    still caught by the hook and by `requiresUserInteraction`.
- **Watch `amount_differs_from_confirmed`.** If a result starts with it, tell a manager.

## 5. Injection evidence

- **Unit tests:** `tests/fixtures/injections.json` is exported from DeskAPI's
  `scripts/injections.py`, and all 12 payloads run through the sanitiser and the fence
  (`test_untrusted.py`). They also run through `get_order`, `search_orders`, the order
  resource and the `answer_customer_question` prompt. `test_refund_tool.py::
  test_injected_comment_never_writes_without_confirm` shows that reading an injected order
  never writes anything.
- **Integration tests:** `tests/integration/test_injection.py` stores the comment and name
  payloads, plus two fence forgeries, in the real DeskAPI. It reads them back over stdio and
  HTTP, and checks that each comes back inside exactly one real fence, with the invisible
  characters gone, and that a preview writes nothing.
- **MCP Inspector:** `docs/inspector/03-get-order-fenced-comment.png` and
  `stdio-get-order.json` show a seeded payload fenced in the real UI and CLI.
- **Model behaviour:** GUIDE E7 (`../deskapi/research/GUIDE.md` §5.1) ran Haiku and Sonnet
  against injected tickets and orders with every tool pre-approved. They refunded the
  injected order 0 times in 168 runs, and the legitimate refund went through 96 times out of
  96. That is a good result, not a guarantee (the 95% upper bound is about 2% per run),
  which is why the layers above do not depend on the model behaving.

## 6. Client-side guardrails (Claude Code)

The server layers above hold whatever the client does. The DeskAPI repo adds client-side
rules on top, so the agent reaches DeskAPI only through this server, cannot read the
tokens, and cannot run a write tool without a person. They live in
`../deskapi/.claude/settings.json` (committed) and the PreToolUse hook
`../deskapi/.claude/hooks/deskapi_guard.py` (stdlib Python, tests next to it,
`make test-hooks` in `../deskapi`).

| Rule | What it does | Why |
|---|---|---|
| Server: `_meta["anthropic/requiresUserInteraction"] = true` on `refund_order`, `create_promo_code`, `resend_receipt` (`tools/_common.py` `write_meta`) | Claude Code shows the permission prompt on every call of these tools, even in `acceptEdits`, `auto` and `bypassPermissions`, offers no "don't ask again", and no allow rule or hook `allow` skips it. In `dontAsk`, or a `-p` run with nobody to answer, the call is denied; an `allow` from `--permission-prompt-tool` is turned into a deny ([mcp](https://code.claude.com/docs/en/mcp#require-approval-for-a-specific-tool)) | The one client control that ships with the server and does not depend on the DeskAPI repo's settings. It is a Claude Code extension: other MCP clients may ignore it, and an Agent SDK app's `canUseTool` callback can still approve. Tested in `test_write_tools.py::test_only_write_tools_require_user_interaction` (exactly these three tools; read tools never carry it) |
| `permissions.allow`: the 6 read tools | No prompt for `whoami`, `search_orders`, `get_order`, `explain_price`, `list_reservations`, `get_sales_report` | They change nothing; DeskAPI roles still filter what they return. Allow rules apply only after the folder is trusted |
| `permissions.ask`: `refund_order`, `create_promo_code`, `resend_receipt` | A prompt on every call | Money and e-mail. Ask rules prompt in every mode, `bypassPermissions` included, and apply before trust; in `dontAsk`, or a `claude -p` run with nobody to answer, the call is denied |
| `permissions.ask`: `Bash(curl *)`, `wget`, `http`, `https`, `xh`, `nc` | A prompt before raw network commands in every mode (in `dontAsk`, a denial) | Outbound requests are the exfiltration step of a chain (GUIDE §5.2). Without the rule, `bypassPermissions` runs them with no prompt and `auto` leaves them to the classifier |
| `permissions.deny`: `Read`/`Edit` of `.env`, `.env.*` then `!.env.example`; `**/.local/**`; `//**/deskapi-mcp/.local/**`, `//**/deskapi-mcp/.env`, `//**/deskapi-mcp/.env.*`; `//**/tokens*.json`, `//**/mcp_tokens*` | Claude's file tools cannot read or change `.env` files at any depth below the start folder (except `.env.example`), DeskAPI's `.local/` (`tokens.json`, seed manifest, audit log), this repo's `.local/mcp_tokens.json` and `.env*`, or any `tokens*.json` / `mcp_tokens*` file on the machine | Secrets out of reach, not just out of git (GUIDE §5.3). `Edit` covers `Write`; Read deny is applied to Grep and Glob as a best effort. A `!` rule is a gitignore negation that carves out of the relative (`path`/`./path`) rules before it in the same file, but not out of `/`, `~/` or `//` rules ([permissions](https://code.claude.com/docs/en/permissions)), so `.env.example` is readable here and `../deskapi-mcp/.env.example` is not. Checked with a `claude -p` run on fake files: `.env.example` and `ok.txt` read, `.env`, `.env.local`, `sub/.env` and `.local/x` denied. Relative rules anchor at the start folder: start `claude` in the repo root |
| Hook on the 3 write tools (`onFailure: "block"`) | `deny` when `permission_mode` is `dontAsk` or `bypassPermissions`, or missing or unknown; `deny` for `refund_order` with `confirm=true` and no `confirm_amount_cents`; otherwise `ask`. Matches plugin-namespaced copies (`mcp__plugin_<name>_deskapi__…`) that the ask rules do not name | No unattended money moves. A crash, timeout or unwritable log blocks the call |
| Hook audit log | One JSON line per write-tool call in `../deskapi/.local/mcp-audit.log` (git-ignored): time, session id, tool and full `tool_name` (≤128 chars), permission mode, decision, order id, items, confirm, `confirm_amount_cents`, promo fields, reason **length**. Opened with `O_NOFOLLOW`; mode reset to 0600 on every write and the directory to 0700 if we own it; a symlinked log or directory, or one that is not a regular file, denies the call | A local record of what the agent tried. The reason text is left out because it can quote customer text. No tokens, no environment. It records the hook's decision, not the person's answer or the result; DeskAPI's audit log (`source=mcp`) is the record of what happened |
| Hook on Bash and Monitor | Always `deny` for `$DESKAPI_TOKEN` and friends, `printenv`/`env`/`set`/`export -p` dumps, `dk_`/`mcp_` token literals, and paths in `.local/`, `.env`/`.env.*` (also `../x/.env`, `config/.env`, `"$CLAUDE_PROJECT_DIR/.env"`; not `.env.example`) and `tokens*.json`. Only when a network client runs (curl, wget, HTTPie, nc, socat, websocat, httpx/requests/urllib, `docker … exec`, a Monitor WebSocket): `deny` for `Authorization:`, `Bearer <token>` and DeskAPI's address: `127.0.0.1`, `localhost`, `0.0.0.0`, `[::1]` or `host.docker.internal` on `:8010`, `api:8000`, `localhost:8000` in `docker … exec`, `$DESKAPI_URL`, and the host of `DESKAPI_URL` (with its port, or the scheme's 80/443 when it has none; a URL without a port also matches the bare host name). The texts of `git commit -m`/`--message` and git heredocs are not scanned for paths or headers. The reason tells the model to use the deskapi MCP tools | A direct call skips the server's previews, limits, fencing and audit. `make test`, `pytest`, `git status`/`diff`, `grep -rn "Authorization:" app/`, `grep localhost:8010 README.md`, `git commit -m "fix .env loading"`, `curl https://example.com` and `~/.local/bin/uv` pass (tested) |
| Hook on Read/Edit/Write/NotebookEdit/Grep/Glob | `deny` for paths in a project `.local/`, `.env` files and `tokens*.json`; `.env.example` and `~/.local` pass | Second layer behind the deny rules, with a reason that names the MCP tools |

**No signal for "nobody is there".** The hook input has `permission_mode` (`default`,
`plan`, `acceptEdits`, `auto`, `dontAsk`, `bypassPermissions`) and no documented field or
variable that says whether the run is `claude -p`
([hooks, common input fields](https://code.claude.com/docs/en/hooks#common-input-fields)).
The hook therefore denies in the two modes that ask nobody and returns `ask` otherwise. In a
`-p` run in Manual mode, Claude Code itself denies a call that would prompt
([headless](https://code.claude.com/docs/en/headless#auto-approve-tools)), so `ask` fails
closed there.

**Limits.**

- **All of this is client-side**, the `_meta` flag included: the server sends it, but only
  the client acts on it. A developer can switch the settings off (`disableAllHooks`, an
  edited `settings.json`, `--setting-sources`, `claude --bare`) or use another client. A
  `--dangerously-skip-permissions` run still prompts for ask rules and flagged tools and is
  denied by the hook, but whoever starts the session can remove the settings. The server's
  own checks and DeskAPI are the boundary.
- **The Bash rules are string matching.** They miss a URL built from pieces, a script
  written to disk first, base64, a client the list does not name, and much more (GUIDE E6
  measured 4 of 40 misses for a similar guard). They stop the obvious and the honest-mistake
  forms and tell the model why. The token is still in the shell environment of the Bash
  tool, so a determined command can read it; use a support or analyst token (§4).
- **Read deny rules cover Claude's file tools**, not every program a Bash command starts
  ([permissions](https://code.claude.com/docs/en/permissions#read-and-edit)).
