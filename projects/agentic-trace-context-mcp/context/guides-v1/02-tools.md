---
title: Tool calls, results, errors and retries
description: How a tool call appears (TOOL row = call + arguments + result), linking a tool_calls entry to its result row, filtering on arguments/result fields, what counts as an error, error messages, retry and "what happened next" patterns, parallel calls. Open for any question about tools, failures or retries.
topic: tools
---
# Tool calls, results, errors, retries

## Model
- Each executed tool call is ONE row with `span_type = 'TOOL'`: `name` = tool, `input` = arguments (JSON object), `output.content` = result text, `output.is_error`, `attributes.requestor` = who called it (`assistant` = support agent; `user` = customer on their phone, telecom only).
- Counting/filtering tool calls needs no join: `WHERE span_type = 'TOOL' AND name = '...'`.
- The request also appears on the calling message: agent `output.tool_calls` (LLM row) or customer `input.tool_calls` (user-message row), an array of `{id, name, arguments}`. These are the same calls as the TOOL rows: count one side only.
- TOOL rows have no duration, cost, tokens or model.

## Linking a call to its result
TOOL rows do NOT store the call `id`. Link by position: the k-th entry (1-based) of `tool_calls` on the message at `message_index = i` is the TOOL row at `message_index = i + k` (same name, same arguments). A message can request several tools at once (parallel calls); their TOOL rows follow consecutively.
```sql
WITH s AS (
  SELECT *, (attributes->>'message_index')::INT AS idx
  FROM tau2_traces.main.spans WHERE parent_span_id IS NOT NULL),
calls AS (
  SELECT s.trace_id, s.idx AS msg_idx, u.pos, u.c->>'id' AS call_id,
         u.c->>'name' AS tool, u.c->'arguments' AS args
  FROM s, unnest(from_json(CASE WHEN s.span_type = 'LLM' THEN s.output->'tool_calls'
                                ELSE s.input->'tool_calls' END, '["json"]'))
          WITH ORDINALITY AS u(c, pos)
  WHERE s.span_type <> 'TOOL')
SELECT c.trace_id, c.call_id, c.tool, r.status, r.output->>'content' AS result
FROM calls c
JOIN s r ON r.trace_id = c.trace_id AND r.idx = c.msg_idx + c.pos AND r.span_type = 'TOOL'
LIMIT 5;
```
The message that issued a TOOL row (for its cost or text) is the nearest earlier non-TOOL row in the trace.

## Arguments and results
```sql
-- filter on an argument; list arguments are JSON arrays
SELECT trace_id, input->>'order_id' AS order_id, json_array_length(input->'item_ids') AS n_items
FROM tau2_traces.main.spans
WHERE span_type = 'TOOL' AND name = 'return_delivered_order_items' AND status = 'OK';
```
`output.content` is always a string: a JSON object/array encoded as text (written `"status": "pending"`, with a space after the colon), a bare value (`292.0`, a user id), or a sentence. Parse JSON results with `(output->>'content')::JSON`, e.g. `((output->>'content')::JSON->>'status')`. If rows may be errors or plain text, filter `status = 'OK'` first or use `TRY_CAST((output->>'content') AS JSON)` (NULL when not JSON). Per-tool fields are in the `domains/*` guides.

## Errors
- **Error = `status = 'ERROR'`**: 859 rows, all TOOL rows requested by the agent, in 601 traces. Exactly equivalent to `(output->>'is_error') = 'true'`. `status_message` = `output.content` = text starting `Error: `.
- Do not detect errors by text search. Results like `Speed test failed`, `Error. App 'Messages' not found...` (4 rows) or an empty list `[]` have status OK and are NOT errors.
- No LLM, customer-message or root row is ever ERROR.
```sql
-- error counts by tool and message (strip ids to group similar messages if needed)
SELECT name, status_message, count(*) AS n, count(DISTINCT trace_id) AS traces
FROM tau2_traces.main.spans WHERE status = 'ERROR'
GROUP BY ALL ORDER BY n DESC;
```
Tool error rate = `count(*) FILTER (WHERE status = 'ERROR') / count(*)` over its TOOL rows. Share of conversations with an error = traces with an ERROR row / all traces (per-trace summary in `overview`).

## First / next / retry logic (always order by message_index)
```sql
WITH t AS (
  SELECT trace_id, name, status, status_message, input,
         (attributes->>'message_index')::INT AS idx,
         row_number() OVER w AS tool_seq,                 -- 1 = first tool call of the trace
         lead(name)   OVER w AS next_tool,
         lead(status) OVER w AS next_status,
         lead(input)  OVER w AS next_input
  FROM tau2_traces.main.spans
  WHERE span_type = 'TOOL'            -- add AND (attributes->>'requestor') = 'assistant' for agent-only
  WINDOW w AS (PARTITION BY trace_id ORDER BY (attributes->>'message_index')::INT))
SELECT count(*) AS errors,
       count(*) FILTER (WHERE next_tool = name) AS immediately_retried_same_tool,
       count(*) FILTER (WHERE next_tool = name AND next_status = 'OK') AS retry_succeeded,
       count(*) FILTER (WHERE next_tool = name AND next_input::VARCHAR = input::VARCHAR) AS retried_identical_args,
       count(*) FILTER (WHERE next_tool IS NULL) AS no_tool_call_after
FROM t WHERE status = 'ERROR';
```
Definitions to choose from (say which one you used):
- *immediate retry*: the next TOOL row in the trace has the same `name` (above).
- *eventual retry / recovery*: any later TOOL row in the trace with the same `name` (and `status = 'OK'` for recovery):
```sql
SELECT count(*) AS errors,
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM tau2_traces.main.spans n
             WHERE n.trace_id = e.trace_id AND n.name = e.name AND n.status = 'OK'
               AND (n.attributes->>'message_index')::INT > (e.attributes->>'message_index')::INT)) AS later_succeeded
FROM tau2_traces.main.spans e WHERE e.status = 'ERROR';
```
- First error of each trace: `arg_min(name, (attributes->>'message_index')::INT) FILTER (WHERE status = 'ERROR')` grouped by trace_id; last: `arg_max`.
- Repeated identical call: same trace_id, name and `input::VARCHAR` occurring more than once.
- "Did X happen before Y": compare `min(idx) FILTER (WHERE <X>)` with `min(idx) FILTER (WHERE <Y>)` per trace.
