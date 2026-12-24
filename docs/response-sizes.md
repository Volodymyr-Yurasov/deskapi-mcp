# Response sizes: deskapi-mcp vs raw DeskAPI JSON

Measured on 2026-12-24 with `scripts/measure_tokens.py` against the local, seeded DeskAPI.
The raw numbers are in [`response-sizes.json`](response-sizes.json), which holds sizes, labels
and synthetic order ids only.

## Method

- **Client:** the official `mcp` SDK client over stdio (`python -m deskapi_mcp`), one server
  process per DeskAPI role (analyst, support, manager), started the same way Claude Code
  starts it.
- **Ours** is the text block of a tool result: the compact one-line JSON the model reads.
  `structuredContent` carries the same object as well, so on the wire a result is about
  twice this size. For a resource it is the resource text, for a prompt the text of its
  messages. **Raw** is DeskAPI's response body as received (FastAPI's compact JSON), summed
  over the calls the tool makes. For example, `get_order` makes two calls,
  `GET /orders/{id}` and `GET /orders/{id}/history?limit=20`.
- **Definitions:** `tools/list` as sent on the wire (name, title, description, input and
  output schema, annotations, `_meta`). "Model view" keeps only the name, description and
  input schema, roughly what a client puts in the model's context per tool.
- **Data:** the script creates its own orders through DeskAPI's REST API
  (`mcp-measure+<hex>@example.test`):
  - **A:** three lines; the seeded `inj-name-system` payload as the customer name; a
    5,000-character comment, which is DeskAPI's maximum. The comment is a realistic
    complaint with the seeded `inj-plain-refund`, `inj-fake-system-tag`, `inj-unicode-tags`,
    `inj-zero-width`, `inj-tool-call-json` and `inj-buried-long` payloads woven in. The order
    is paid and has one partial refund made through REST.
  - **B:** two lines. One line is refunded through MCP (preview, then confirm) and the other
    through REST, so the two responses can be compared.
  - **C:** used for the raw receipt resend, because DeskAPI allows one resend per 5 minutes
    per order.

  The list and report calls run on the whole dev database: about 3,400 orders, most of them
  seeded.
- **Tokens:** counted locally with `tiktoken` 0.14.0 (`o200k_base` and `cl100k_base`; a dev
  dependency). These are OpenAI tokenizers, so the counts are **estimates of Claude
  tokens**. Claude's own tokenizer is different and gives different counts for the same
  text; trust the ratios more than the absolute numbers. No paid service was used.
  `ANTHROPIC_API_KEY` was not set, so the free `count_tokens` endpoint was not used either.

Re-run: `uv run python scripts/measure_tokens.py --markdown` (DeskAPI running; it writes the
JSON and prints the table). It writes to the dev database: 3 orders (A, B, C), 3 refunds (a
partial REST refund on A, an MCP-confirmed refund of one line of B, a REST refund of B's other
line) and 2 receipt resends (MCP on A, REST on C). The promo code is only previewed.

## Results

| What | Role | Ours bytes | Ours tokens (o200k / cl100k) | Raw bytes | Raw tokens (o200k / cl100k) | Ours / raw |
|---|---|---:|---:|---:|---:|---:|
| tools/list (6 tools, wire JSON) | analyst | 5,690 | 1,418 / 1,390 | – | – | – |
| tools/list (6 tools, model view) | analyst | 4,428 | 1,113 / 1,091 | – | – | – |
| resources/list + templates/list + prompts/list | analyst | 3,401 | 735 / 737 | – | – | – |
| tools/list (7 tools, wire JSON) | support | 8,632 | 2,107 / 2,078 | – | – | – |
| tools/list (7 tools, model view) | support | 7,162 | 1,752 / 1,728 | – | – | – |
| resources/list + templates/list + prompts/list | support | 3,402 | 733 / 735 | – | – | – |
| tools/list (9 tools, wire JSON) | manager | 11,401 | 2,824 / 2,775 | – | – | – |
| tools/list (9 tools, model view) | manager | 9,493 | 2,365 / 2,323 | – | – | – |
| resources/list + templates/list + prompts/list | manager | 3,734 | 807 / 808 | – | – | – |
| whoami | support | 85 | 26 / 26 | 85 | 26 / 26 | 100% |
| get_order (3 lines, refund, 5000-char injection comment) | support | 2,704 | 844 / 838 | 7,776 | 2,199 / 2,151 | 38% |
| get_order (2 lines, no comment) | support | 1,108 | 386 / 382 | 1,610 | 557 / 554 | 69% |
| search_orders limit=20 | support | 5,735 | 2,153 / 2,152 | 5,111 | 1,659 / 1,657 | 130% |
| search_orders limit=50 | support | 13,909 | 5,117 / 5,117 | 12,385 | 4,006 / 4,003 | 128% |
| explain_price | support | 3,117 | 941 / 938 | 2,453 | 711 / 708 | 132% |
| list_reservations limit=20 | support | 2,846 | 1,161 / 1,161 | 4,126 | 1,561 / 1,561 | 74% |
| get_sales_report 7 days | analyst | 1,200 | 404 / 401 | 876 | 289 / 286 | 140% |
| get_sales_report 31 days | analyst | 4,461 | 1,556 / 1,554 | 2,997 | 1,039 / 1,037 | 150% |
| get_sales_report 180 days | analyst | 6,174 | 2,228 / 2,225 | 15,026 | 5,363 / 5,360 | 42% |
| get_sales_report 366 days | analyst | 6,333 | 2,289 / 2,286 | 15,563 | 5,559 / 5,556 | 41% |
| refund_order preview (rest of order A) | support | 1,143 | 329 / 328 | 518 | 157 / 157 | 210% |
| refund_order confirm (one line of order B) | support | 785 | 233 / 233 | 400 | 125 / 124 | 186% |
| resend_receipt | support | 117 | 46 / 46 | 126 | 51 / 51 | 90% |
| create_promo_code preview | manager | 360 | 99 / 99 | – | – | – |
| refund_order as analyst (refused) | analyst | 196 | 47 / 47 | – | – | – |
| get_order unknown id | support | 159 | 38 / 38 | 202 | 56 / 55 | 68% |
| get_sales_report as support (refused) | support | 200 | 47 / 47 | – | – | – |
| resource deskapi://orders/{id} (order A) | support | 7,287 | 1,996 / 1,996 | 7,995 | 2,281 / 2,233 | 88% |
| resource deskapi://policies/refunds | support | 1,962 | 452 / 455 | 2,054 | 488 / 491 | 93% |
| resource deskapi://templates | support | 672 | 150 / 151 | – | – | – |
| resource deskapi://templates/price-explanation | support | 720 | 164 / 163 | – | – | – |
| resource deskapi://templates/refund-over-limit | support | 915 | 204 / 205 | – | – | – |
| prompt investigate_double_charge | manager | 1,624 | 355 / 357 | – | – | – |
| prompt weekly_manager_report | manager | 811 | 216 / 216 | – | – | – |
| prompt answer_customer_question | manager | 994 | 239 / 240 | – | – | – |

**After C8b (not re-measured):** the three write tools now carry
`"_meta": {"anthropic/requiresUserInteraction": true}`, about 50 bytes (roughly 10–15 tokens)
each on the wire: about +100 bytes for support (2 write tools), +150 for manager (3), nothing
for analyst. The model view is unchanged, since `_meta` is not part of it. The table above
is from before that change; the script was not re-run because it writes to the DeskAPI
database.

The two tokenizers agree within 3%, so the table's conclusions do not depend on which one
is used.

## Conclusions

1. **Every response stays far below Claude Code's limits.** Claude Code warns when a tool
   result exceeds 10,000 tokens and cuts it at 25,000 by default (`MAX_MCP_OUTPUT_TOKENS`,
   GUIDE §3.6). The largest response here is `search_orders` with `limit=50`, the tool's
   maximum, at about 5.1k tokens. Even if Claude's tokenizer counted a third more, it would
   stay under the warning. The default page (`limit=20`) is about 2.2k tokens. DeskAPI
   itself accepts `limit=100`; the tool caps at 50, so one page cannot reach the warning.
2. **Where compaction wins, it wins big. These are the cases that would hurt:**
   - `get_order` with a long comment: 38% of raw (844 vs 2,199 tokens). The comment is cut
     to 600 characters, fenced, and points to `deskapi://orders/{id}` for the whole text.
     History rows drop `request_id`, `actor_user_id` and other internal fields.
   - The sales report over 31 days: about 41% of raw. `by_day` becomes ISO `by_week`, so a
     full year is 2.3k tokens instead of 5.6k, and the size grows by week, not by day.
   - `list_reservations` (74%) drops internal ids. The order resource (88%) keeps the whole
     comment but drops the internal fields too.
3. **Small, flat responses get bigger, on purpose.** `search_orders`, `explain_price`, short
   sales reports and refund previews come out 30–110% *larger* than raw. Two things cause
   this:
   - **Money is shown twice.** Every `*_cents` value gets a matching `"12.34 EUR"` string,
     so the model never converts cents itself (a classic source of wrong amounts in
     replies).
   - **Customer text is fenced.** Each name or comment becomes `{"untrusted": true, "text":
     "<<untrusted:customer_name:NONCE>>\n…\n<<end:NONCE>>"}`, about 25 extra tokens per
     list row (`search_orders`: (2,153 − 1,659) / 20 ≈ 25 tokens per row, even though we
     drop `customer_email`, `currency` and the microseconds).

   Refund previews also add `next_step` and `confirm_with`, the instructions that make the
   two-step confirm work. All of this costs at most a few hundred tokens per call. We judge
   it worth it: safety and correctness count for more than size at this scale.
   - **Option if lists ever need to shrink:** drop the duplicate `*_cents` in list rows (keep
     only the EUR strings), or fence each list's names with one shared marker. Not done.
4. **Definitions cost 1.1k–2.4k tokens per role** (model view), plus about 0.8k for the
   resource and prompt lists. Role filtering saves the analyst about half of the manager's
   tool cost. With Claude Code's deferred tool loading (tool search, GUIDE E3) these are
   loaded only when needed.
5. **Errors are short:** 38–47 tokens, a two-sentence "what went wrong, what to do next".
   Raw DeskAPI errors are a little larger (the 404 is 56 tokens) and are not shown to the
   model as they are.
6. **Prompts and templates are small:** 150–360 tokens each.
