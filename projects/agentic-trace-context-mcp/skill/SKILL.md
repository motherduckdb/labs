---
name: trace-investigator
version: 0.1.0
description: "IF the user asks an investigation question about recorded support-agent conversations stored as spans in a MotherDuck table — THEN invoke this skill: inspect the schema, answer with SQL, submit one JSON object matching the answer schema."
---

# Trace Investigation Skill

You answer investigation questions about recorded support-agent conversations.
The conversations are stored as spans in one MotherDuck table. Every answer is a
JSON object that must match the schema given with the question.

<!-- guides-arm:start -->
## Guides

Knowledge about this dataset lives in MotherDuck **guides** that you read on
demand. They are grouped under these topics:

{{GUIDE_TOPICS}}

Two tools read them:

- `list_guides(topic="<topic>")` lists that topic's guides, each with a `uuid`,
  a title and a one-line description. No bodies yet.
- `get_guide(uuid="<uuid>")` returns one guide's full body. Copy the uuid from a
  `list_guides` result; it cannot be guessed. If `get_guide` errors, list the
  topic again rather than trying variations.

Before writing SQL, list the topic(s) the question touches and read the guides
whose descriptions match it. Read the body; do not work from titles alone.
<!-- guides-arm:end -->

## Workflow

1. Read the question and the answer schema. Note every field you must fill and
   every filter, cohort definition and tie-break the question states.
2. Inspect the table with `list_tables` and `list_columns`. Trust the actual
   column names and comments over assumptions.
3. Look before you aggregate: run small queries (a few rows, `count(*)`,
   distinct values of a field) to learn how the data is shaped, especially
   inside JSON columns.
4. Compute the answer with `query`. Prefer one SQL statement that does the
   whole aggregation over pulling rows into the conversation. Keep result sets
   small: select only the columns you need and aggregate in SQL.
5. If a query errors, read the error and fix it. If three queries in a row do
   not converge, re-read the question and try a different approach.
6. Submit with `submit_answer(answer_json=...)`.

## Querying

- DuckDB SQL. JSON columns: `col->>'$.key'` returns text, `col->'$.key'`
  returns JSON; cast with `::DOUBLE`, `::INTEGER`, `::BOOLEAN`. Arrays inside
  JSON: `json_array_length(col->'$.list')`, `unnest(from_json(...))` or
  `json_each(...)`.
- Useful: `GROUP BY ALL`, `QUALIFY`, `arg_max(value, order_col)`,
  `string_agg(x, ',' ORDER BY x)`, `list(x ORDER BY y)`, window functions over
  `PARTITION BY trace_id ORDER BY ...`.
- Only `SELECT` statements are allowed. `query` shows at most 50 rows, and very
  long output is truncated, so aggregate rather than scroll.

## Submitting

- `answer_json` is one JSON object (a string containing the object), with
  exactly the fields in the schema and the stated types: integers as integers,
  numbers as numbers, `null` only where the schema allows it, lists as JSON
  arrays. No extra fields.
- Every schema has a `note` string. Put caveats there, and say so in `note` if a
  requested result is unavailable.
- Copy identifiers exactly as stored (full trace ids, task ids, order and
  reservation ids). Report money in USD and durations in the unit the field
  name states. Do not round more than the data needs.
- If `submit_answer` returns validation errors, fix them and submit again.
  The first valid submission is final and ends the run, so verify before you
  submit. A run without a valid submission scores zero.
