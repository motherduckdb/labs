# Guides v1 notes

v1 of the trace-query guides, written from the data only (fixture + seed script).
Not a guide; not published.

## No-peeking statement

Written without opening `data/fixture-4000/cohort.json`, anything under
`vendor/mcp-trace-query/` (the two allowed fixture builders were not needed and
not read either), the sf-bench `results/` or `README.md`, the scratchpad
`mcp-trace-query/` checkout, or any web page about the benchmark. Inputs used:
`data/fixture-4000/fixture.jsonl`, `fixture-info.json`, and
`sf-bench/repo/src/snowflake_seed.py`. No subagents were used.

## Files (characters, including frontmatter)

| file | topic | chars |
|---|---|---|
| `guides/01-start-here.md` | `overview` | 5,852 |
| `guides/02-tools.md` | `tools` | 5,982 |
| `guides/03-conversations.md` | `conversations` | 5,232 |
| `guides/04-spend.md` | `spend` | 4,188 |
| `guides/05-timing.md` | `timing` | 3,809 |
| `guides/06-domain-airline.md` | `domains/airline` | 4,955 |
| `guides/07-domain-retail.md` | `domains/retail` | 5,328 |
| `guides/08-domain-telecom.md` | `domains/telecom` | 5,837 |
| total | | 41,183 |

About 2.9K of the total is frontmatter; guide bodies are about 38K. This is
slightly over the ~40K target for the whole set; the overview is under 6K.

## How it was verified

- Local DuckDB copy (CLI v1.5.6) built with the same column derivation as
  `snowflake_seed.py`: 133,062 rows, 4,000 traces, sum(cost_usd) 437.0679.
  Scratch: `/private/tmp/claude-502/s/570222442317/scratchpad/guides-work/`
  (`build.py`, `tau2.duckdb`, `runsql.py`).
- All 24 SQL blocks in the guides run verbatim against a database attached as
  `tau2_traces` (so `tau2_traces.main.spans` resolves), with input/output/attributes
  typed JSON, and again with those three columns typed VARCHAR. All pass in both.
- Every number quoted in a guide was produced by a query on that copy.

## Data semantics established

- Row kinds: root (`parent_span_id IS NULL`, span_type DEFAULT), agent message
  (LLM, name `assistant-message`), customer message (DEFAULT, name `user-message`),
  tool result (TOOL, name = tool name).
- Call to result linking: TOOL rows carry no call id. The k-th entry of
  `tool_calls` on the message at message_index i is the TOOL row at i+k. Checked
  for all 40,633 call entries: 40,631 match on position, name, arguments and
  requestor; the other 2 are the final row of two telecom traces cut at
  message_index 201.
- `tool_calls` sits in `output` for agent messages and in `input` for customer
  messages (telecom customers run phone tools; `requestor = 'user'`).
- Errors: `status = 'ERROR'` on exactly 859 rows, all TOOL rows requested by the
  agent, in 601 traces. Identical to `output.is_error = true`, and
  `status_message = output.content`. Four OK rows start with `Error.`
  (`grant_app_permission`), so text matching overcounts.
- Spend: only LLM rows have cost/tokens/model. Per-trace `sum(cost_usd)` equals
  root `attributes.agent_cost_usd` for all 4,000 traces. The greeting row
  (message_index 0, 3,359 traces) is an LLM row with NULL cost.
- Ordering: `message_index` is contiguous from 0 in every trace; ordering by
  `(start_time, message_index)` equals ordering by `message_index`. 31,191
  (trace, start_time) pairs are shared by more than one row, so start_time
  alone is not a total order.
- Timing: all non-root rows have end_time = start_time. Root end_time is within
  about 0.1 s of the last child's timestamp.
- 641 telecom traces have no customer messages (agent-only mode; models gpt-4.1
  and o4-mini only), root input is `{}` and root output is `###STOP###`.
- Endings by last customer message: `###STOP###` 2,635, `###TRANSFER###` 717,
  `###OUT-OF-SCOPE###` 5, no customer 641, cut off 2.
- `transfer_to_human_agents`: 871 calls in 852 traces, never errors.
- One model per trace. (domain, task_id, trial, model) is NOT unique (3,456
  distinct for 4,000 traces) because telecom has both customer and agent-only
  runs of the same task.

## Open uncertainties

- Column types: the harness agent confirmed (from `atm load --local`) that the
  loader produces JSON for input/output/attributes, naive UTC TIMESTAMP for
  start_time/end_time, BIGINT tokens and DOUBLE cost_usd, matching what the
  snippets assume. The MotherDuck table itself was not loaded when v1 was
  written, so no snippet has been run against MotherDuck.
- `(col->>'key')` precedence: on CLI v1.5.6 an unparenthesized `->>` after
  `AND` inside a FILTER failed to parse as intended. The guides tell the agent
  to always parenthesize; MotherDuck's version may be more forgiving.
- "Retry", "escalation/transfer", "customer turn" and "conversation duration"
  each have more than one defensible definition. The guides give a default and
  the alternatives; the benchmark's intended definitions are unknown to v1:
  - retry: next TOOL row has the same name (341 of 859 errors) vs any later
    same-name call (491) vs later same-name success (423);
  - transfer: tool call (852 traces) vs customer `###TRANSFER###` marker (717);
  - duration: root end - start (used) vs last child - first child;
  - spend: `sum(cost_usd)` vs root `agent_cost_usd` (equal as doubles, but both
    have float tails; any rounding expectation is unknown).
- No reward/success field exists. "Outcome" questions can only be answered
  from tool calls, result text and ending markers; if the benchmark defines
  success differently, the guides do not cover it.
- The transcript example in `conversations` uses trace id
  `000977fea92a44f3a5361d72ff19df37` and the timing guide mentions that all
  traces fall in one roughly 8.5 hour window; both assume the MotherDuck table
  was loaded from this same fixture and anchor.
- Tool result field lists in the domain guides come from sampled results, not
  from tool schemas; rare fields may be missing.
- Telecom: in traces with a customer, the agent occasionally calls a phone tool
  itself and gets `Error: Tool '<name>' not found.` (23 rows). Not called out
  in the guide.

## Superseded by the tight rewrite

`guides/` was rewritten after review (v1 is preserved in `guides-v1/`). The
rewrite removes snapshot counts, example ids, time windows and all SQL
snippets, keeps only dataset-specific semantics, and merges `04-spend.md` and
`05-timing.md` into `01-start-here.md`. The size table and "24 SQL blocks"
statements above describe v1 only. The rewrite contains no SQL blocks; its
factual claims were checked against the same local copy.
