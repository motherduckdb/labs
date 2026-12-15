---
title: Conversation messages, text, turns, endings and human transfer
description: Where customer and agent text lives, counting messages/turns, first/last message, how a conversation ended (###STOP### / ###TRANSFER### markers, transfer_to_human_agents), no-customer telecom traces, task_id/trial metadata, text search tips. Open for questions about what was said, outcomes, escalations or conversation shape.
topic: conversations
---
# Conversations: messages, text, endings

## Where text lives
| who | filter | text |
|---|---|---|
| customer | `name = 'user-message'` | `input->>'content'` |
| support agent | `span_type = 'LLM'` | `output->>'content'` (NULL when the message is only tool calls) |
| first customer message / last agent text of a trace | root row (`parent_span_id IS NULL`) | `input->>'content'` / `output->>'content'` |

- Every trace starts at `message_index` 0 with an agent message. In 3,359 traces it is the canned greeting `Hi! How can I help you today?` (no cost/tokens on that row), then the customer speaks at index 1.
- 641 telecom traces have **no customer messages** (the agent works alone, calling every tool itself; root `input.content` is NULL and root `output.content` is `###STOP###`). Detect: `count(*) FILTER (WHERE name = 'user-message') = 0` per trace. Exclude them for "customer said..." questions.
- Customer messages with NULL content (7,432, telecom) are the customer running phone tools, not speech. Count customer turns with `name = 'user-message' AND (input->>'content') IS NOT NULL`.

```sql
-- transcript of one conversation, in order
SELECT (attributes->>'message_index')::INT AS idx, attributes->>'role' AS role, name,
       coalesce(input->>'content', output->>'content') AS text, status
FROM tau2_traces.main.spans
WHERE trace_id = '000977fea92a44f3a5361d72ff19df37' AND parent_span_id IS NOT NULL
ORDER BY idx;
```
First/last by order: `arg_min(input->>'content', (attributes->>'message_index')::INT) FILTER (WHERE name = 'user-message')` (first customer message), `arg_max(...)` for last.

## How a conversation ended
The customer's final message carries a marker (search with `LIKE '%###STOP###%'`; it may follow normal text):
| ending | traces | meaning |
|---|---|---|
| `###STOP###` in last customer message | 2,635 | customer finished normally |
| `###TRANSFER###` | 717 | customer acknowledges being handed to a human |
| `###OUT-OF-SCOPE###` | 5 | customer simulator gave up |
| no customer messages | 641 | agent-only telecom trace (agent's last text is `###STOP###`) |
| none | 2 | cut off at the length limit (last row is an agent tool call with no result) |

```sql
WITH e AS (
  SELECT trace_id, any_value(attributes->>'domain') AS domain,
         arg_max(input->>'content', (attributes->>'message_index')::INT)
           FILTER (WHERE name = 'user-message') AS last_customer_msg
  FROM tau2_traces.main.spans GROUP BY trace_id)
SELECT domain,
       CASE WHEN last_customer_msg IS NULL THEN 'no customer'
            WHEN last_customer_msg LIKE '%###TRANSFER###%' THEN 'transfer'
            WHEN last_customer_msg LIKE '%###STOP###%' THEN 'stop'
            WHEN last_customer_msg LIKE '%###OUT-OF-SCOPE###%' THEN 'out of scope'
            ELSE 'other' END AS ending,
       count(*) AS traces
FROM e GROUP BY ALL ORDER BY domain, traces DESC;
```

## Human transfer / escalation
- **The agent escalates by calling the tool `transfer_to_human_agents`** (`input.summary` = its reason). 871 calls in 852 traces (airline 206, retail 104, telecom 542). This is the reliable definition of "transferred/escalated to a human":
```sql
SELECT attributes->>'domain' AS domain, count(DISTINCT trace_id) AS transferred_traces
FROM tau2_traces.main.spans WHERE name = 'transfer_to_human_agents' GROUP BY ALL;
```
- After it the agent usually says `YOU ARE BEING TRANSFERRED TO A HUMAN AGENT. PLEASE HOLD ON.` and the customer replies `###TRANSFER###`. The signals differ: 91 traces have the customer marker without the tool call, and agent-only telecom traces have the tool call with no customer. Default to the tool call and say so.
- A customer *asking* for a human is a different thing: text search on customer messages (`ILIKE '%human%'`, `'%supervisor%'`).

## Metadata
- Root row only: `task_id` (the scenario; airline/retail: a number as text like `'81'`; telecom: a long string, see `domains/telecom`), `trial` (0-3, repeat run), `agent_cost_usd`. `domain` is on every row.
- The same task is run in several trials and by several models, so one `task_id` covers many traces (16 in airline and retail = 4 trials x 4 models; 5-20 in telecom). The same number is a different task in airline and retail, so always pair `task_id` with `domain`. The unit of analysis is the `trace_id`.
- No customer id column: customer identity appears only in tool arguments/results (`user_id`, `customer_id`).

## Text search tips
- `ILIKE`; search customer text (`input`) and agent text (`output`) separately; count `DISTINCT trace_id`.
- Customer apostrophes are mostly curly (`’`): `ILIKE '%can_t%'` matches both forms.
- Order ids (`#W1234567`) and reservation ids (6 uppercase chars) also appear in text, but prefer tool arguments (`input->>'order_id'`) over regex on text.
