"""Build the `spans` table from the upstream fixture.

One flat table, one row per span, the same shape and derivation as the
Snowflake port (Snowflake-Labs/mcp-cost-bench `src/snowflake_seed.py`):

  * a root span per trace: span_id = first 16 chars of trace_id, no parent,
    span_type DEFAULT, start = trace `created`, end = start + durationMs
    (800 ms when absent), input/output = the trace's, attributes = the trace
    metadata, no model/tokens/cost;
  * one child span per message: parent = the root span, span_type from the
    child type (llm -> LLM, tool -> TOOL, task -> DEFAULT), start = created +
    offsetMs, end = start + durationMs, status ERROR when the child carries an
    error (status_message = the error), attributes = metadata without `model`,
    model = metadata.model, tokens/cost from `usage`.

Timestamps are naive TIMESTAMPs holding UTC. The rows are written to a local
NDJSON file, converted to Parquet with explicit types by an in-memory DuckDB,
and the target table is created from that Parquet in one statement (MotherDuck
via `md:`, or a local DuckDB file for tests/dev). Column and table comments are
the baseline arm's only schema description.

Fixture fields relied on (`fixture.jsonl`, one trace per line, written by
upstream `tau2_fixture.ts`): traceId, name, created (ISO-8601 UTC), durationMs,
error, input, output, metadata, children[] with spanId, name, type, offsetMs,
durationMs, error, input, output, metadata, usage{input, output, cost}.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb

from src.upstream import DEFAULT_FIXTURE_DIR, EXPECTED_SPANS, EXPECTED_TRACES

DEFAULT_DATABASE = "tau2_traces"
TABLE = "spans"

_DB_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SPAN_TYPE = {"llm": "LLM", "tool": "TOOL", "task": "DEFAULT"}
_EPOCH = datetime.fromtimestamp(0, UTC)

COLUMNS: dict[str, str] = {
    "trace_id": "VARCHAR",
    "span_id": "VARCHAR",
    "parent_span_id": "VARCHAR",
    "name": "VARCHAR",
    "span_type": "VARCHAR",
    "start_time": "TIMESTAMP",
    "end_time": "TIMESTAMP",
    "status": "VARCHAR",
    "status_message": "VARCHAR",
    "input": "JSON",
    "output": "JSON",
    "attributes": "JSON",
    "model": "VARCHAR",
    "input_tokens": "BIGINT",
    "output_tokens": "BIGINT",
    "cost_usd": "DOUBLE",
}

TABLE_COMMENT = (
    "Recorded support-agent conversations as trace spans, one row per span. Each trace is one "
    "conversation: a root span (parent_span_id NULL) plus one child span per message in the "
    "conversation. DuckDB SQL; JSON columns are read with col->>'$.key' (text) or col->'$.key' (JSON)."
)

COLUMN_COMMENTS: dict[str, str] = {
    "trace_id": "Trace identifier; one trace per conversation.",
    "span_id": "Span identifier.",
    "parent_span_id": "Parent span identifier; NULL on the root span of a trace.",
    "name": "Span name: the conversation name on root spans, the message or tool name on child spans.",
    "span_type": "Span type: DEFAULT, LLM or TOOL.",
    "start_time": "Span start time, UTC.",
    "end_time": "Span end time, UTC.",
    "status": "OK or ERROR.",
    "status_message": "Error message when status is ERROR.",
    "input": "Span input, JSON.",
    "output": "Span output, JSON.",
    "attributes": (
        "Span metadata, JSON (for example domain, task_id, trial, message_index, role)."
    ),
    "model": "Model name, on LLM spans.",
    "input_tokens": "Input token count, on LLM spans.",
    "output_tokens": "Output token count, on LLM spans.",
    "cost_usd": "Recorded cost of the span in USD.",
}


def _ts(base_ms: float, add_ms: float) -> str:
    return (_EPOCH + timedelta(milliseconds=base_ms + add_ms)).strftime("%Y-%m-%d %H:%M:%S.%f")


def _created_ms(created: str) -> float:
    return datetime.fromisoformat(created).timestamp() * 1000


def trace_rows(trace: dict) -> Iterator[dict]:
    """The root span row and one row per child for one fixture trace."""
    created = _created_ms(trace["created"])
    root = trace["traceId"][:16]
    yield {
        "trace_id": trace["traceId"],
        "span_id": root,
        "parent_span_id": None,
        "name": trace.get("name") or "support-conversation",
        "span_type": "DEFAULT",
        "start_time": _ts(created, 0),
        "end_time": _ts(created, trace.get("durationMs") or 800),
        "status": "ERROR" if trace.get("error") else "OK",
        "status_message": trace.get("error"),
        "input": trace["input"],
        "output": trace["output"],
        "attributes": trace["metadata"],
        "model": None,
        "input_tokens": None,
        "output_tokens": None,
        "cost_usd": None,
    }
    for child in trace.get("children") or []:
        metadata = dict(child["metadata"])
        model = metadata.pop("model", None)
        usage = child.get("usage") or {}
        yield {
            "trace_id": trace["traceId"],
            "span_id": child["spanId"],
            "parent_span_id": root,
            "name": child["name"],
            "span_type": _SPAN_TYPE[child["type"]],
            "start_time": _ts(created, child["offsetMs"]),
            "end_time": _ts(created, child["offsetMs"] + child["durationMs"]),
            "status": "ERROR" if child.get("error") else "OK",
            "status_message": child.get("error"),
            "input": child["input"],
            "output": child["output"],
            "attributes": metadata,
            "model": model,
            "input_tokens": usage.get("input"),
            "output_tokens": usage.get("output"),
            "cost_usd": usage.get("cost"),
        }


def write_parquet(fixture_dir: Path, parquet_path: Path) -> int:
    """fixture.jsonl -> NDJSON span rows -> typed Parquet. Returns rows written."""
    fixture = Path(fixture_dir) / "fixture.jsonl"
    if not fixture.is_file():
        raise FileNotFoundError(f"{fixture} not found. Run `atm setup` to build the fixture.")
    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with tempfile.TemporaryDirectory() as tmp:
        ndjson = Path(tmp) / "spans.ndjson"
        with fixture.open() as src, ndjson.open("w") as out:
            for line in src:
                if not line.strip():
                    continue
                for row in trace_rows(json.loads(line)):
                    out.write(json.dumps(row) + "\n")
                    n += 1
        columns = "{" + ", ".join(f"'{k}': '{v}'" for k, v in COLUMNS.items()) + "}"
        con = duckdb.connect()
        try:
            con.execute(
                f"COPY (SELECT * FROM read_json('{ndjson}', format='newline_delimited', "
                f"columns={columns}, timestampformat='%Y-%m-%d %H:%M:%S.%f')) "
                f"TO '{parquet_path}' (FORMAT parquet, COMPRESSION zstd)"
            )
        finally:
            con.close()
    return n


def _connect(local: Path | None, token: str | None) -> duckdb.DuckDBPyConnection:
    if local is not None:
        return duckdb.connect(str(local))
    token = token or os.environ.get("MOTHERDUCK_TOKEN")
    if not token:
        raise RuntimeError("MOTHERDUCK_TOKEN is not set. Add it to your environment or .env file.")
    return duckdb.connect("md:", config={"motherduck_token": token})


def _sql_string(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def build_table(
    con: duckdb.DuckDBPyConnection, qualified: str, parquet_path: Path
) -> None:
    cols = ", ".join(f"{name}::{typ} AS {name}" for name, typ in COLUMNS.items())
    con.execute(
        f"CREATE OR REPLACE TABLE {qualified} AS SELECT {cols} FROM read_parquet('{parquet_path}')"
    )
    con.execute(f"COMMENT ON TABLE {qualified} IS {_sql_string(TABLE_COMMENT)}")
    for name, comment in COLUMN_COMMENTS.items():
        con.execute(f"COMMENT ON COLUMN {qualified}.{name} IS {_sql_string(comment)}")


def table_totals(con: duckdb.DuckDBPyConnection, qualified: str) -> dict:
    row = con.execute(
        f"""SELECT count(*), count(DISTINCT trace_id),
                   count(*) FILTER (WHERE parent_span_id IS NULL),
                   count(*) FILTER (WHERE span_type = 'LLM'),
                   count(*) FILTER (WHERE span_type = 'TOOL'),
                   count(*) FILTER (WHERE status = 'ERROR'),
                   sum(input_tokens), sum(output_tokens), sum(cost_usd),
                   min(start_time), max(end_time)
            FROM {qualified}"""
    ).fetchone()
    keys = (
        "rows", "traces", "root_spans", "llm_spans", "tool_spans", "error_spans",
        "input_tokens", "output_tokens", "cost_usd", "min_start_time", "max_end_time",
    )
    return dict(zip(keys, row))


def load(
    *,
    fixture_dir: Path = DEFAULT_FIXTURE_DIR,
    database: str = DEFAULT_DATABASE,
    local: Path | None = None,
    parquet_path: Path | None = None,
    token: str | None = None,
    expect: tuple[int, int] | None = (EXPECTED_SPANS, EXPECTED_TRACES),
) -> dict:
    """Build `<database>.main.spans` (MotherDuck) or `main.spans` in a local file.

    Returns the table totals. Raises if the row/trace counts differ from `expect`.
    """
    if not _DB_IDENTIFIER.match(database):
        raise ValueError(f"Invalid database identifier {database!r}")
    parquet_path = parquet_path or Path(fixture_dir).parent / "spans.parquet"
    written = write_parquet(Path(fixture_dir), parquet_path)
    con = _connect(local, token)
    try:
        if local is None:
            con.execute(f"CREATE DATABASE IF NOT EXISTS {database}")
            qualified = f"{database}.main.{TABLE}"
        else:
            qualified = f"main.{TABLE}"
        build_table(con, qualified, parquet_path)
        totals = table_totals(con, qualified)
    finally:
        con.close()
    totals["rows_written"] = written
    totals["table"] = qualified if local is None else f"{local}:{qualified}"
    if expect is not None and (totals["rows"], totals["traces"]) != expect:
        raise RuntimeError(
            f"{qualified} has {totals['rows']:,} rows / {totals['traces']:,} traces; "
            f"expected {expect[0]:,} / {expect[1]:,}."
        )
    return totals
