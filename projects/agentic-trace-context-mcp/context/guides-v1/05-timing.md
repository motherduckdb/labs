---
title: Timing - conversation duration, latency, time to an event, time buckets
description: Which timestamps are meaningful (root row = conversation window; message/tool rows are zero-duration points), conversation duration, agent response latency from gaps between rows, time from start to an event (first tool call, first error, transfer), hourly buckets. Open for any duration, latency, speed or time-of-day question.
topic: timing
---
# Timing

## Facts
- `start_time` / `end_time` are TIMESTAMP (UTC, millisecond precision).
- **Root row** (`parent_span_id IS NULL`): `start_time` = conversation start, `end_time` = conversation end. **Conversation duration = root `end_time - start_time`** (min 7.7 s, median 66.8 s, max 1,343 s).
- **Every message and tool row is a point in time: `end_time = start_time`, duration 0.** So `end_time - start_time` on LLM/TOOL rows is always 0; there is no per-call or per-tool duration column.
- Latency must come from gaps between consecutive rows (ordered by `message_index`):
  - gap before an agent message (LLM row) = agent response/thinking time for that LLM call (median about 3.7 s);
  - gap before a customer message = customer reply time (median about 1.6 s);
  - gap before a TOOL row is 0 (same timestamp as the message that called it, within a few ms): tool execution time is not measurable.
- The first message can start later than the root row (up to about 60 s); measure offsets from the root `start_time`.
- All traces fall in one window of roughly 8.5 hours on a single day; check `min(start_time)`, `max(end_time)` instead of assuming dates.

## Patterns
```sql
-- duration per conversation (seconds), with domain; slowest first
SELECT trace_id, attributes->>'domain' AS domain, start_time, end_time,
       epoch_ms(end_time - start_time) / 1000.0 AS duration_s
FROM tau2_traces.main.spans
WHERE parent_span_id IS NULL
ORDER BY duration_s DESC LIMIT 10;
```
Use `epoch_ms(a - b)` (milliseconds, BIGINT) or `date_diff('millisecond', b, a)`; `a - b` alone is an INTERVAL.
```sql
-- agent response latency per LLM call, summarized by model
WITH g AS (
  SELECT trace_id, span_type, model,
         epoch_ms(start_time - lag(start_time) OVER (
           PARTITION BY trace_id ORDER BY (attributes->>'message_index')::INT)) AS gap_ms
  FROM tau2_traces.main.spans WHERE parent_span_id IS NOT NULL)
SELECT model, count(*) AS llm_calls, avg(gap_ms) AS avg_ms, median(gap_ms) AS median_ms,
       quantile_cont(gap_ms, 0.95) AS p95_ms
FROM g WHERE span_type = 'LLM' AND gap_ms IS NOT NULL
GROUP BY model ORDER BY model;
```
(Compute `lag` over ALL non-root rows, then filter to LLM rows; filtering first would measure LLM-to-LLM gaps. Each trace's first row has a NULL gap.)
```sql
-- seconds from conversation start to an event (here: first failed tool call; swap the FILTER)
SELECT trace_id,
       epoch_ms(min(start_time) FILTER (WHERE status = 'ERROR')
              - min(start_time) FILTER (WHERE parent_span_id IS NULL)) / 1000.0 AS s_to_first_error,
       epoch_ms(max(end_time) FILTER (WHERE parent_span_id IS NULL)
              - min(start_time) FILTER (WHERE status = 'ERROR')) / 1000.0 AS s_from_first_error_to_end
FROM tau2_traces.main.spans
GROUP BY trace_id
HAVING count(*) FILTER (WHERE status = 'ERROR') > 0;
```
Other event filters: `name = 'transfer_to_human_agents'`, `span_type = 'TOOL'` (first tool call), `name = 'cancel_pending_order'`.
- Per-hour buckets: aggregate per trace first (root `start_time`, `sum(cost_usd)`), then `GROUP BY date_trunc('hour', started)`.
- Time between two events in a trace: `epoch_ms(min(start_time) FILTER (WHERE <B>) - min(start_time) FILTER (WHERE <A>))`.
- Longest/shortest conversation by number of messages is a different measure: `max((attributes->>'message_index')::INT) + 1` per trace.
