---
title: Start here - spans table model, core per-conversation query, top traps
description: READ FIRST for any question. The one table tau2_traces.main.spans (row kinds, columns, JSON fields), the rules that prevent wrong counts/costs/ordering, a per-conversation summary query, and which other guide to open.
topic: overview
---
# tau2_traces.main.spans - start here

4,000 simulated customer-support conversations between a customer ("user") and an AI support agent ("assistant"). One conversation = one **trace** (`trace_id`, 32-char lowercase hex). One table, 133,062 rows: 1 **root** row per trace + 1 row per message or tool result.

## Row kinds
| kind | filter | holds |
|---|---|---|
| root (4,000) | `parent_span_id IS NULL` | whole conversation. `name` = `airline-`/`retail-`/`telecom-support-conversation`. `attributes`: `domain`, `task_id`, `trial` (0-3), `agent_cost_usd`. `input.content` = first customer message, `output.content` = last agent text. `start_time`..`end_time` = conversation window. |
| agent message (55,261) | `span_type = 'LLM'` | one LLM call by the support agent. `output.content` (text or null), `output.tool_calls` (array or null). Only rows with `model`, `input_tokens`, `output_tokens`, `cost_usd`. |
| customer message (33,170) | `name = 'user-message'` | `input.content` = customer text (null when the customer is only running device tools, telecom). |
| tool result (40,631) | `span_type = 'TOOL'` | one executed tool call. `name` = tool name, `input` = arguments object, `output.content` = result text, `output.is_error`, `status`, `status_message`, `attributes.requestor` (`assistant` or `user`). |

Every non-root row has `attributes`: `domain`, `message_index` (0-based position in the conversation), `role` (`assistant`/`user`/`tool`). Columns: trace_id, span_id, parent_span_id, name, span_type (LLM/TOOL/DEFAULT), start_time, end_time, status (OK/ERROR), status_message, input, output, attributes (JSON), model, input_tokens, output_tokens, cost_usd.

Domains: retail 1,824 traces, telecom 1,376, airline 800. Agent models (one per trace): `claude-3-7-sonnet-20250219`, `gpt-4.1-2025-04-14`, `gpt-4.1-mini-2025-04-14`, `o4-mini-2025-04-16`.

## Rules (most wrong answers break one of these)
1. **Count conversations with `count(DISTINCT trace_id)`**, never `count(*)` (that counts spans).
2. `span_type = 'DEFAULT'` mixes root rows and customer messages. Use the filters in the table above.
3. **Order by `(attributes->>'message_index')::INT`**. Cast it: as text `'10' < '2'`. Do not order by `start_time` alone (a tool result has the same timestamp as its call).
4. **Spend = `sum(cost_usd)`**, which only LLM rows carry (root `cost_usd` is NULL). Root `attributes.agent_cost_usd` is that same per-trace total: use one or the other, never add them.
5. **One tool call = one TOOL row.** The `tool_calls` array on the message just before lists the same calls; do not count both.
6. **Failed tool call = `status = 'ERROR'`** (only TOOL rows have it; `status_message` = `output.content` = `'Error: ...'`). Root rows are always OK: there is no success/failure flag per conversation, infer outcomes from tool calls and messages.
7. `->>` returns text. Parenthesize and cast: `(attributes->>'trial')::INT`, `(input->>'content') ILIKE '%refund%'`. Without parentheses, `x = 1 AND input->>'k' IS NULL` can fail.
8. `model` is NULL except on LLM rows; get a trace's model with `max(model)`. `domain` is on every row.
9. Telecom only: the customer also runs tools (`requestor = 'user'`), and 641 telecom traces have no customer messages at all. "Agent tool calls" means `(attributes->>'requestor') = 'assistant'`.
10. Tool results are text, often a JSON string: `(output->>'content')::JSON->>'status'`. Use `TRY_CAST(... AS JSON)` when the tool can also return plain text or an error.
11. Text search: use `ILIKE`. Customer text mostly uses the curly apostrophe `’`, so match `'%don_t%'` or avoid apostrophes.
12. Write `AS` for every alias (`AS role`, `AS idx`). Return `trace_id` in full. Do not round until the final SELECT, and only as the question asks.

## Per-conversation summary (start from this; one query, one row per trace)
```sql
SELECT trace_id,
       any_value(attributes->>'domain') AS domain,
       max(model) AS model,
       max(attributes->>'task_id') AS task_id,
       max((attributes->>'trial')::INT) AS trial,
       sum(cost_usd) AS cost_usd,
       sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,
       count(*) FILTER (WHERE span_type = 'LLM') AS agent_messages,
       count(*) FILTER (WHERE name = 'user-message' AND (input->>'content') IS NOT NULL) AS customer_messages,
       count(*) FILTER (WHERE span_type = 'TOOL') AS tool_calls,
       count(*) FILTER (WHERE status = 'ERROR') AS tool_errors,
       count(*) FILTER (WHERE name = 'transfer_to_human_agents') > 0 AS transferred_to_human,
       epoch_ms(max(end_time) FILTER (WHERE parent_span_id IS NULL)
              - min(start_time) FILTER (WHERE parent_span_id IS NULL)) / 1000.0 AS duration_s
FROM tau2_traces.main.spans
GROUP BY trace_id;
```
Wrap it as a CTE and filter/aggregate/rank on top (e.g. `ORDER BY cost_usd DESC LIMIT 1`). To restrict to traces having some event, add `HAVING count(*) FILTER (WHERE <event>) > 0`.

## Other guides (list_guides topic prefix `trace-query/`)
- `tools`: tool calls and results, arguments, errors, retries, first/next-after logic.
- `conversations`: message text, turns, how conversations end, human transfer, text search.
- `spend`: cost and tokens by trace/model/domain, cost before/after an event.
- `timing`: durations, latency, time to an event, time buckets.
- `domains/airline`, `domains/retail`, `domains/telecom`: each domain's tools, argument and result fields, business events (cancellations, refunds, exchanges, payments, device fixes).
