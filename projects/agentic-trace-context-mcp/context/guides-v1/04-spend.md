---
title: Spend, cost and token attribution
description: Where cost and tokens live (LLM rows only), the definition of a conversation's support-agent spend, totals/averages by trace, model, domain or outcome without double counting, per-LLM-call cost, cost before/after an event, cost of traces having some tool call or error. Open for any dollar or token question.
topic: spend
---
# Spend and tokens

## Facts
- `cost_usd`, `input_tokens`, `output_tokens`, `model` exist only on agent-message rows (`span_type = 'LLM'`), one row per LLM call. TOOL, customer-message and root rows have NULL for all four.
- **Support-agent spend of a conversation = `sum(cost_usd)` over its rows.** The root row's `(attributes->>'agent_cost_usd')::DOUBLE` holds the same per-trace total (verified equal for all 4,000 traces). Use either; never sum both. Total for the dataset: 437.0679 USD.
- Only the agent's LLM calls are costed; the customer and tools have no cost.
- The greeting row (`message_index` 0, text `Hi! How can I help you today?`) is an LLM row with NULL cost and tokens. "Billed LLM calls" = `span_type = 'LLM' AND cost_usd IS NOT NULL` (51,902), not all LLM rows (55,261).
- `input_tokens` is the full prompt of that call (it grows through the conversation); summing gives total tokens processed.
- Cost is not a fixed price times tokens (cache discounts vary). Never recompute cost from tokens; use `cost_usd`.
- Each trace uses exactly one model; cost per trace differs widely by model, so compare within a model or report by model.
- Values are floats with long tails (e.g. `0.016829999999999998`). Keep full precision in intermediate steps; apply `round(x, n)` only in the final SELECT if the question asks for it.

## Patterns
```sql
-- spend per conversation, top N
SELECT trace_id, any_value(attributes->>'domain') AS domain, max(model) AS model,
       sum(cost_usd) AS cost_usd, sum(input_tokens) AS input_tokens,
       sum(output_tokens) AS output_tokens, count(cost_usd) AS billed_llm_calls
FROM tau2_traces.main.spans GROUP BY trace_id
ORDER BY cost_usd DESC LIMIT 10;
```
```sql
-- by model and domain: total, and average PER CONVERSATION
SELECT attributes->>'domain' AS domain, model,
       count(DISTINCT trace_id) AS traces, sum(cost_usd) AS total_cost,
       sum(cost_usd) / count(DISTINCT trace_id) AS avg_cost_per_trace,
       avg(cost_usd) AS avg_cost_per_llm_call
FROM tau2_traces.main.spans WHERE span_type = 'LLM'
GROUP BY ALL ORDER BY domain, model;
```
Trap: `avg(cost_usd)` is the average per LLM call. Average per conversation is total / `count(DISTINCT trace_id)` (or aggregate per trace first, then `avg`/`median`).
```sql
-- spend of conversations that have some event (here: at least one failed tool call)
WITH per_trace AS (
  SELECT trace_id, sum(cost_usd) AS cost_usd,
         count(*) FILTER (WHERE status = 'ERROR') AS tool_errors
  FROM tau2_traces.main.spans GROUP BY trace_id)
SELECT tool_errors > 0 AS has_error, count(*) AS traces,
       sum(cost_usd) AS total_cost, avg(cost_usd) AS avg_cost, median(cost_usd) AS median_cost
FROM per_trace GROUP BY ALL;
```
Trap: do NOT join LLM rows to TOOL rows on trace_id and then sum cost; the join repeats each cost once per tool row. Aggregate per trace first (as above) or use `WHERE trace_id IN (SELECT trace_id ... )`.
```sql
-- cost before vs after an event inside each trace (here: the first tool error)
WITH s AS (
  SELECT trace_id, cost_usd, (attributes->>'message_index')::INT AS idx,
         min((attributes->>'message_index')::INT) FILTER (WHERE status = 'ERROR')
           OVER (PARTITION BY trace_id) AS first_err_idx
  FROM tau2_traces.main.spans)
SELECT trace_id,
       sum(cost_usd) FILTER (WHERE idx < first_err_idx) AS cost_before,
       sum(cost_usd) FILTER (WHERE idx > first_err_idx) AS cost_after
FROM s WHERE first_err_idx IS NOT NULL GROUP BY trace_id;
```
- Cost of the LLM call that issued a given tool call: the nearest earlier LLM row (see `tools`, call-to-result linking). A message with several parallel tool calls has one cost for all of them.
- Running/cumulative cost: `sum(cost_usd) OVER (PARTITION BY trace_id ORDER BY (attributes->>'message_index')::INT)`.
