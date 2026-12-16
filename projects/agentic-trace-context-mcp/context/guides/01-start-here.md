---
title: Start here - what each span is, JSON key paths, spend, ordering, timing
description: READ FIRST. Which spans are agent messages, customer messages and tool results; JSON keys inside input/output/attributes; definition of support-agent spend; ordering and timing semantics; task_id/trial meaning; which other guide to open.
topic: overview
---
# tau2_traces.main.spans

Simulated customer ("user") talks to an AI support agent ("assistant").

| span | identify by | JSON keys |
|---|---|---|
| root | name `<domain>-support-conversation` | `attributes.agent_cost_usd`; `input.content` = first customer message; `output.content` = last agent text. Always OK. |
| agent message | `span_type = 'LLM'` | `output.content` (text/null), `output.tool_calls` ([{id, name, arguments}]/null). One LLM call. |
| customer message | `name = 'user-message'` (DEFAULT, like root) | `input.content` (text/null), `input.tool_calls` (telecom) |
| tool result | `span_type = 'TOOL'`, name = tool | `input` = arguments; `output.content` (string), `output.is_error`; `attributes.requestor` (assistant/user: who called) |

- Root-only attributes: `task_id`, `trial`, `agent_cost_usd`. Child-only: `message_index`, `role`. All spans: `domain` (airline/retail/telecom).
- **Order** = `message_index` (0-based, contiguous, numeric). `start_time` ties: a tool result shares its caller's timestamp.
- **Support-agent spend** = sum of `cost_usd` over a trace's LLM spans. Root `agent_cost_usd` is the same total; use one. Customer and tools are uncosted. The canned greeting (`message_index` 0) has NULL cost and tokens.
- `input_tokens` = that call's full prompt (re-counts context).
- One agent model per trace.
- `task_id` = scenario, unique within a domain only; run across several `trial`s (repeats) and models. No customer id outside tool arguments/results.
- **No success/outcome field.** Infer from tool calls, result text, ending markers.
- **Timing**: child spans are points (`end_time = start_time`). Duration = root span. Agent latency = gap from the previous span to an LLM span; gap before a customer message = customer reply time; tool execution time is unrecorded.

Guides (`trace-query/`): `tools` (call-result linking, errors, retries), `conversations` (ending markers, human transfer, agent-only traces), `domains/airline`, `domains/retail`, `domains/telecom` (tools, argument/result fields, business events).
