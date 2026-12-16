"""Bulk row insertion and update.

The engine writes on the order of a quarter of a million rows in a 90-day run,
so how those rows reach DuckDB dominates the runtime.

`conn.executemany` prepares once but executes per row, and DuckDB's Python
binding probes for pandas on every parameter value it converts. Folding a batch
into a single multi-row `INSERT ... VALUES (?,?),(?,?),…` collapses that to one
execution per chunk and is roughly 30x faster on the same data.

For wide batches, parsing and binding thousands of VALUES parameters becomes
the bottleneck. Those batches bind one list per column and unnest them in
DuckDB, reducing thousands of scalar parameters to a handful of typed vectors.
Small batches keep the VALUES path because constructing column vectors costs
more than it saves. `INSERT OR REPLACE` also stays on the VALUES path so its
conflict semantics remain unchanged.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import duckdb

DEFAULT_CHUNK_ROWS = 500
COLUMNAR_MIN_CELLS = 500


def _validate_width(
    table: str,
    width: int,
    rows: Sequence[Sequence[Any]],
) -> None:
    for row in rows:
        if len(row) != width:
            raise ValueError(
                f"{table}: row has {len(row)} values but {width} columns were named"
            )


def _column_values(
    rows: Sequence[Sequence[Any]],
    width: int,
) -> list[list[Any]]:
    return [
        [row[column_index] for row in rows]
        for column_index in range(width)
    ]


def _insert_columnar_chunks(
    conn: duckdb.DuckDBPyConnection,
    table: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    chunk_rows: int,
) -> None:
    """Insert a wide batch by binding one vector per target column."""
    projection = ", ".join("unnest(?)" for _ in columns)
    for start in range(0, len(rows), chunk_rows):
        chunk = rows[start : start + chunk_rows]
        conn.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) SELECT {projection}",
            _column_values(chunk, len(columns)),
        )


def _update_columnar_chunks(
    conn: duckdb.DuckDBPyConnection,
    table: str,
    set_columns: Sequence[str],
    key_column: str,
    rows: Sequence[Sequence[Any]],
    *,
    chunk_rows: int,
) -> None:
    """Apply a wide update by binding one vector per value/key column."""
    aliases = [f"c{index}" for index in range(len(set_columns))]
    assignments = ", ".join(
        f"{column} = v.{alias}"
        for column, alias in zip(set_columns, aliases, strict=True)
    )
    projections = ", ".join(
        f"unnest(?) AS {alias}" for alias in [*aliases, "k"]
    )
    for start in range(0, len(rows), chunk_rows):
        chunk = rows[start : start + chunk_rows]
        conn.execute(
            f"UPDATE {table} SET {assignments} "
            f"FROM (SELECT {projections}) v "
            f"WHERE {table}.{key_column} = v.k",
            _column_values(chunk, len(set_columns) + 1),
        )


def insert_rows(
    conn: duckdb.DuckDBPyConnection,
    table: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    or_replace: bool = False,
    chunk_rows: int = DEFAULT_CHUNK_ROWS,
) -> int:
    """Insert `rows` into `table`. Returns the number of rows written.

    `table` and `columns` are interpolated into the SQL, so they must be
    engine-controlled identifiers — never user or model input.
    """
    if not rows:
        return 0

    width = len(columns)
    _validate_width(table, width, rows)
    if (
        not or_replace
        and len(rows) * width >= COLUMNAR_MIN_CELLS
    ):
        _insert_columnar_chunks(
            conn,
            table,
            columns,
            rows,
            chunk_rows=chunk_rows,
        )
        return len(rows)

    verb = "INSERT OR REPLACE INTO" if or_replace else "INSERT INTO"
    prefix = f"{verb} {table} ({', '.join(columns)}) VALUES "
    placeholder = f"({', '.join(['?'] * width)})"

    for start in range(0, len(rows), chunk_rows):
        chunk = rows[start : start + chunk_rows]
        flat: list[Any] = []
        for row in chunk:
            flat.extend(row)
        conn.execute(prefix + ", ".join([placeholder] * len(chunk)), flat)
    return len(rows)


def update_rows(
    conn: duckdb.DuckDBPyConnection,
    table: str,
    set_columns: Sequence[str],
    key_column: str,
    rows: Sequence[Sequence[Any]],
    *,
    chunk_rows: int = DEFAULT_CHUNK_ROWS,
) -> int:
    """Apply per-key updates in bulk via `UPDATE ... FROM (VALUES ...)`.

    Each row is `(*set_values, key_value)`, matching the column order of
    `set_columns` followed by `key_column`.
    """
    if not rows:
        return 0

    width = len(set_columns) + 1
    for row in rows:
        if len(row) != width:
            raise ValueError(
                f"{table}: update row has {len(row)} values but {width} were expected"
            )
    if len(rows) * width >= COLUMNAR_MIN_CELLS:
        _update_columnar_chunks(
            conn,
            table,
            set_columns,
            key_column,
            rows,
            chunk_rows=chunk_rows,
        )
        return len(rows)

    aliases = [f"c{i}" for i in range(len(set_columns))]
    assignments = ", ".join(
        f"{col} = v.{alias}" for col, alias in zip(set_columns, aliases, strict=True)
    )
    placeholder = f"({', '.join(['?'] * width)})"
    column_list = ", ".join([*aliases, "k"])

    for start in range(0, len(rows), chunk_rows):
        chunk = rows[start : start + chunk_rows]
        flat: list[Any] = []
        for row in chunk:
            flat.extend(row)
        sql = (
            f"UPDATE {table} SET {assignments} "
            f"FROM (VALUES {', '.join([placeholder] * len(chunk))}) AS v({column_list}) "
            f"WHERE {table}.{key_column} = v.k"
        )
        conn.execute(sql, flat)
    return len(rows)
