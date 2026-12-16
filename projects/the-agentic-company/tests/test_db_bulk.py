"""Correctness contract for the engine's two bulk-insert paths."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import duckdb
import pytest

from agentic_company.db import bulk


@pytest.fixture
def conn():
    connection = duckdb.connect(":memory:")
    connection.execute(
        """
        CREATE TABLE target (
            row_id INTEGER PRIMARY KEY,
            happened_on DATE,
            amount DECIMAL(18, 2),
            note VARCHAR,
            payload VARCHAR
        )
        """
    )
    yield connection
    connection.close()


def _rows(count: int) -> list[tuple[object, ...]]:
    return [
        (
            index,
            date(2026, 7, 28) if index % 2 == 0 else None,
            Decimal("12.34") if index % 3 else None,
            f"row {index}",
            '{"kind":"test","ok":true}',
        )
        for index in range(count)
    ]


def test_empty_rows_are_a_noop(conn) -> None:
    assert bulk.insert_rows(conn, "target", ["row_id"], []) == 0
    assert conn.execute("SELECT count(*) FROM target").fetchone()[0] == 0


def test_small_values_batch_preserves_types_and_named_column_order(conn) -> None:
    rows = [
        ('{"nested":[1,2]}', "alpha", Decimal("7.25"), date(2026, 7, 28), 1),
        ('{"nested":null}', None, None, None, 2),
    ]
    inserted = bulk.insert_rows(
        conn,
        "target",
        ["payload", "note", "amount", "happened_on", "row_id"],
        rows,
    )

    assert inserted == 2
    assert conn.execute(
        "SELECT row_id, happened_on, amount, note, payload "
        "FROM target ORDER BY row_id"
    ).fetchall() == [
        (1, date(2026, 7, 28), Decimal("7.25"), "alpha", '{"nested":[1,2]}'),
        (2, None, None, None, '{"nested":null}'),
    ]


def test_columnar_threshold_and_chunk_boundary_preserve_values(
    conn, monkeypatch
) -> None:
    calls: list[int] = []
    original = bulk._insert_columnar_chunks

    def observed(connection, table, columns, rows, *, chunk_rows):
        calls.append(chunk_rows)
        return original(
            connection,
            table,
            columns,
            rows,
            chunk_rows=chunk_rows,
        )

    monkeypatch.setattr(bulk, "_insert_columnar_chunks", observed)
    threshold_rows = bulk.COLUMNAR_MIN_CELLS // 5
    rows = _rows(threshold_rows)

    inserted = bulk.insert_rows(
        conn,
        "target",
        ["row_id", "happened_on", "amount", "note", "payload"],
        rows,
        chunk_rows=37,
    )

    assert inserted == threshold_rows
    assert calls == [37]
    assert conn.execute(
        "SELECT count(*), min(row_id), max(row_id), "
        "count(*) FILTER (WHERE happened_on IS NULL), "
        "count(*) FILTER (WHERE amount IS NULL) FROM target"
    ).fetchone() == (
        threshold_rows,
        0,
        threshold_rows - 1,
        threshold_rows // 2,
        (threshold_rows + 2) // 3,
    )


def test_batch_below_columnar_threshold_keeps_values_path(
    conn, monkeypatch
) -> None:
    def unexpected(*_args, **_kwargs):
        raise AssertionError("replacement scan should not run")

    monkeypatch.setattr(bulk, "_insert_columnar_chunks", unexpected)
    width = 5
    count = bulk.COLUMNAR_MIN_CELLS // width - 1
    assert bulk.insert_rows(
        conn,
        "target",
        ["row_id", "happened_on", "amount", "note", "payload"],
        _rows(count),
    ) == count


def test_wrong_width_fails_before_any_chunk_is_inserted(conn) -> None:
    rows = _rows(600)
    rows.append((9999, "too short"))

    with pytest.raises(ValueError, match="row has 2 values but 5 columns"):
        bulk.insert_rows(
            conn,
            "target",
            ["row_id", "happened_on", "amount", "note", "payload"],
            rows,
            chunk_rows=100,
        )

    assert conn.execute("SELECT count(*) FROM target").fetchone()[0] == 0


def test_or_replace_uses_existing_conflict_semantics(conn, monkeypatch) -> None:
    conn.execute(
        "INSERT INTO target VALUES "
        "(1, DATE '2026-01-01', 1.00, 'before', '{}')"
    )

    def unexpected(*_args, **_kwargs):
        raise AssertionError("OR REPLACE must keep the VALUES path")

    monkeypatch.setattr(bulk, "_insert_columnar_chunks", unexpected)
    rows = [
        (index, date(2026, 7, 28), Decimal("9.99"), "after", '{"v":2}')
        for index in range(1, 1_001)
    ]
    bulk.insert_rows(
        conn,
        "target",
        ["row_id", "happened_on", "amount", "note", "payload"],
        rows,
        or_replace=True,
    )

    assert conn.execute(
        "SELECT happened_on, amount, note, payload FROM target WHERE row_id = 1"
    ).fetchone() == (
        date(2026, 7, 28),
        Decimal("9.99"),
        "after",
        '{"v":2}',
    )


def test_columnar_insert_failure_is_statement_atomic(conn) -> None:
    rows = _rows(bulk.COLUMNAR_MIN_CELLS // 5)
    conn.execute("INSERT INTO target VALUES (1, NULL, NULL, NULL, NULL)")

    with pytest.raises(duckdb.ConstraintException):
        bulk.insert_rows(
            conn,
            "target",
            ["row_id", "happened_on", "amount", "note", "payload"],
            rows,
        )

    assert conn.execute("SELECT count(*) FROM target").fetchone()[0] == 1


def test_columnar_update_threshold_preserves_types_and_column_order(
    conn, monkeypatch
) -> None:
    rows = _rows(200)
    bulk.insert_rows(
        conn,
        "target",
        ["row_id", "happened_on", "amount", "note", "payload"],
        rows,
    )
    calls: list[int] = []
    original = bulk._update_columnar_chunks

    def observed(
        connection,
        table,
        set_columns,
        key_column,
        updates,
        *,
        chunk_rows,
    ):
        calls.append(chunk_rows)
        return original(
            connection,
            table,
            set_columns,
            key_column,
            updates,
            chunk_rows=chunk_rows,
        )

    monkeypatch.setattr(bulk, "_update_columnar_chunks", observed)
    updates = [
        (
            '{"updated":true}',
            None if index % 2 else Decimal("44.10"),
            date(2026, 8, 1),
            index,
        )
        for index in range(200)
    ]
    assert bulk.update_rows(
        conn,
        "target",
        ["payload", "amount", "happened_on"],
        "row_id",
        updates,
        chunk_rows=43,
    ) == 200

    assert calls == [43]
    assert conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE amount IS NULL), "
        "min(happened_on), min(payload) FROM target"
    ).fetchone() == (
        200,
        100,
        date(2026, 8, 1),
        '{"updated":true}',
    )


def test_small_update_keeps_values_path(conn, monkeypatch) -> None:
    bulk.insert_rows(
        conn,
        "target",
        ["row_id", "note"],
        [(1, "before"), (2, "before")],
    )

    def unexpected(*_args, **_kwargs):
        raise AssertionError("replacement scan should not run")

    monkeypatch.setattr(bulk, "_update_columnar_chunks", unexpected)
    bulk.update_rows(
        conn,
        "target",
        ["note"],
        "row_id",
        [("after", 1), ("after", 2)],
    )
    assert conn.execute(
        "SELECT row_id, note FROM target ORDER BY row_id"
    ).fetchall() == [(1, "after"), (2, "after")]


def test_wrong_width_update_fails_before_any_chunk_is_applied(conn) -> None:
    bulk.insert_rows(
        conn,
        "target",
        ["row_id", "note"],
        [(index, "before") for index in range(300)],
    )
    updates = [("after", index) for index in range(300)]
    updates.append(("too", "many", "values"))

    with pytest.raises(
        ValueError, match="update row has 3 values but 2 were expected"
    ):
        bulk.update_rows(
            conn,
            "target",
            ["note"],
            "row_id",
            updates,
            chunk_rows=50,
        )

    assert conn.execute(
        "SELECT count(*) FROM target WHERE note = 'before'"
    ).fetchone()[0] == 300


def test_columnar_update_failure_is_statement_atomic(conn) -> None:
    bulk.insert_rows(
        conn,
        "target",
        ["row_id", "note"],
        [(index, "before") for index in range(300)],
    )
    updates = [(index, index) for index in range(300)]

    with pytest.raises(duckdb.ConversionException):
        bulk.update_rows(
            conn,
            "target",
            ["happened_on"],
            "row_id",
            updates,
        )

    assert conn.execute(
        "SELECT count(*) FROM target WHERE happened_on IS NULL"
    ).fetchone()[0] == 300
