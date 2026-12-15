---
title: Tool calls - linking to results, error marking, retries
description: How a tool call is represented (TOOL span vs tool_calls array), how a tool_calls entry links to its result span, what requestor means, shape of output.content, what counts as a tool error, how to define a retry. Open for any question about tool usage or failures.
topic: tools
---
# Tool calls

- One executed call = one TOOL span (arguments in `input`, result in `output.content`).
- The same calls also appear as `tool_calls` [{id, name, arguments}] on the caller: `output` of an LLM span, `input` of a `user-message` span. Count one.
- `attributes.requestor`: `assistant` = agent called it; `user` = customer ran it on their phone (telecom).
- **Linking**: TOOL spans lack the call `id`. Entry k (1-based) of `tool_calls` at `message_index` i is the TOOL span at i + k. Parallel calls give consecutive TOOL spans. A TOOL span's caller is the nearest earlier non-TOOL span.
- `output.content` is a string: JSON as text, a bare value, or a sentence, per tool (see `domains/*`).

## Errors
- **`status = 'ERROR'` is the authoritative error flag** (= `output.is_error`); `output.content` = `Error: <reason>`.
- Only agent-requested TOOL spans error. No conversation-level error flag.
- Status OK, not errors: empty search results, failed device checks, no-ops, text starting `Error.`.
- A state-changing tool took effect only if OK.

## Retries
Unmarked. *Immediate* = next TOOL span has the errored span's `name`; *eventual* = any later one does; *recovered* = that one is OK. State which.

## Cross-domain tools
- `transfer_to_human_agents` (`input.summary` = reason): escalation, see `conversations`.
- `calculate` (`input.expression`; result = number as text): airline, retail.
