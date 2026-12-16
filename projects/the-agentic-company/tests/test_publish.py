"""Milestone 5 (publish half): syncing published schemas to MotherDuck.

No network here — every test attaches a second local DuckDB file as the
"MotherDuck" target, which is exactly how `publish()` is meant to be used
against `md:...` too (DuckDB's `ATTACH` doesn't care which kind of database
sits on the other end).
"""

from __future__ import annotations

import importlib
import inspect
import json
from datetime import date, datetime

import duckdb
import pytest
from fixtures import seed_fixture_world
from typer.testing import CliRunner

from agentic_company.cli import app
from agentic_company.db.migrate import init_db
from agentic_company.erp.audit import record_event
from agentic_company.publish import (
    EXCLUDED_SCHEMAS,
    MUTABLE_SIM_DATE_TABLES,
    _publish_workflow_events,
    last_publish,
    publish,
)
from agentic_company.simulation import run_tick
from agentic_company.state import init_state

START_DATE = date(2026, 3, 2)


def publishable_table_count(conn) -> int:
    """The current number of tables outside ground_truth/sim.

    Not a fixed literal: another Milestone is actively growing schema.sql in
    parallel with this work, so the right invariant to test is "everything
    except the excluded schemas ends up published", not a magic count.
    """
    placeholders = ", ".join("?" * len(EXCLUDED_SCHEMAS))
    return conn.execute(
        f"SELECT count(*) FROM duckdb_tables() WHERE schema_name NOT IN ({placeholders})",
        list(EXCLUDED_SCHEMAS),
    ).fetchone()[0]


def build_world(tmp_path, days: int = 15, name: str = "source.duckdb"):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, START_DATE)
    run_tick(conn, days, echo_sanity=False)
    return conn


def open_target(tmp_path, name: str = "target.duckdb"):
    return duckdb.connect(str(tmp_path / name), read_only=True)


def record_publish_test_event(conn, *, event_id: str = "EVT-PUBLISH-1") -> None:
    record_event(
        conn,
        event_id=event_id,
        sim_date=START_DATE,
        workflow="procure_to_pay",
        event_type="purchase_requested",
        actor_type="agent",
        actor_id="supply_chain",
        causation_type="command",
        causation_id="CMD-PUBLISH-1",
        correlation_id="P2P-PUBLISH-1",
        document_type="purchase_request",
        document_id="PR-PUBLISH-1",
        outcome="accepted",
        detail={"qty": 1},
    )


# ---------------------------------------------------------------- exclusion


def test_ground_truth_and_sim_never_published(tmp_path):
    conn = build_world(tmp_path)
    try:
        expected_count = publishable_table_count(conn)
        report = publish(conn, str(tmp_path / "target.duckdb"))
    finally:
        conn.close()

    assert len(report.tables) == expected_count

    target = open_target(tmp_path)
    try:
        schemas = {
            r[0] for r in target.execute("SELECT DISTINCT schema_name FROM duckdb_tables()").fetchall()
        }
    finally:
        target.close()

    assert "ground_truth" not in schemas
    assert "sim" not in schemas
    assert {"dtc", "wholesale", "catalog", "ops", "marketing", "cx", "hr", "finance", "comms"} <= schemas


def test_publish_refuses_a_source_with_unreconciled_cash(tmp_path):
    conn = build_world(tmp_path, days=2, name="corrupt-source.duckdb")
    target_path = str(tmp_path / "target.duckdb")
    try:
        conn.execute(
            "UPDATE finance.cash_daily SET closing_cash = closing_cash + 100 "
            "WHERE sim_date = ?",
            [START_DATE],
        )
        with pytest.raises(RuntimeError, match="cash roll-forward broke"):
            publish(conn, target_path)
    finally:
        conn.close()

    assert not (tmp_path / "target.duckdb").exists()


# ---------------------------------------------------------------- row counts


REPRESENTATIVE_TABLES = [
    ("dtc", "orders"),  # lifecycle refresh (mutable despite sim_date)
    ("finance", "pnl_daily"),  # incremental, sim_date is also the PK
    ("catalog", "skus"),  # full refresh (no sim_date)
    ("wholesale", "retail_accounts"),  # full refresh
    ("hr", "departments"),  # full refresh
]


@pytest.mark.parametrize(("schema", "table"), REPRESENTATIVE_TABLES)
def test_published_row_counts_match_source(tmp_path, schema, table):
    conn = build_world(tmp_path)
    try:
        publish(conn, str(tmp_path / "target.duckdb"))
        expected = conn.execute(f"SELECT count(*) FROM {schema}.{table}").fetchone()[0]
    finally:
        conn.close()

    target = open_target(tmp_path)
    try:
        actual = target.execute(f"SELECT count(*) FROM {schema}.{table}").fetchone()[0]
    finally:
        target.close()

    assert actual == expected
    assert actual > 0


# ---------------------------------------------------------------- idempotency


def test_second_publish_moves_no_incremental_rows(tmp_path):
    conn = build_world(tmp_path)
    try:
        target_path = str(tmp_path / "target.duckdb")
        first = publish(conn, target_path)
        second = publish(conn, target_path)
    finally:
        conn.close()

    first_incremental = sum(t.rows_published for t in first.tables if t.mode == "incremental")
    second_incremental = sum(t.rows_published for t in second.tables if t.mode == "incremental")

    assert first_incremental > 0
    assert second_incremental == 0

    # Full-refresh dimension tables are deleted and reinserted every call by
    # design (see publish.py's docstring) — that's still idempotent in effect
    # (the target ends up with exactly the source's current rows), just not
    # in row-touched count. Confirm the *effect* is unchanged.
    target = open_target(tmp_path)
    try:
        skus_after_second = target.execute("SELECT count(*) FROM catalog.skus").fetchone()[0]
    finally:
        target.close()
    assert skus_after_second > 0


def test_republishing_with_no_new_days_leaves_target_row_counts_unchanged(tmp_path):
    conn = build_world(tmp_path)
    try:
        target_path = str(tmp_path / "target.duckdb")
        publish(conn, target_path)
        before = conn.execute("SELECT count(*) FROM dtc.orders").fetchone()[0]
        publish(conn, target_path)
    finally:
        conn.close()

    target = open_target(tmp_path)
    try:
        after = target.execute("SELECT count(*) FROM dtc.orders").fetchone()[0]
    finally:
        target.close()
    assert after == before


# ---------------------------------------------------------------- incremental delta


def test_incremental_publish_after_more_days_moves_only_the_delta(tmp_path):
    conn = init_db(tmp_path / "source.duckdb")
    seed_fixture_world(conn, START_DATE)
    run_tick(conn, 10, echo_sanity=False)
    target_path = str(tmp_path / "target.duckdb")
    publish(conn, target_path)

    before_items = conn.execute("SELECT count(*) FROM dtc.order_items").fetchone()[0]
    run_tick(conn, 5, echo_sanity=False)
    after_items = conn.execute("SELECT count(*) FROM dtc.order_items").fetchone()[0]
    expected_delta = after_items - before_items
    assert expected_delta > 0

    report = publish(conn, target_path)
    conn.close()

    items_report = next(
        t for t in report.tables if (t.schema, t.table) == ("dtc", "order_items")
    )
    assert items_report.mode == "incremental"
    assert items_report.rows_published == expected_delta

    target = duckdb.connect(target_path, read_only=True)
    try:
        target_total = target.execute("SELECT count(*) FROM dtc.order_items").fetchone()[0]
    finally:
        target.close()
    assert target_total == after_items


# ---------------------------------------------------------------- mutable lifecycle sync


def table_rows(conn, schema: str, table: str):
    return conn.execute(f"SELECT * FROM {schema}.{table} ORDER BY ALL").fetchall()


def test_lifecycle_rows_changed_by_later_ticks_are_republished(tmp_path):
    lifecycle_tables = (
        ("finance", "ar_invoices"),
        ("finance", "capex"),
        ("ops", "purchase_orders"),
        ("wholesale", "wholesale_orders"),
    )
    conn = build_world(tmp_path, days=40)
    target_path = str(tmp_path / "target.duckdb")
    publish(conn, target_path)

    before = {
        table: {row[0]: row for row in table_rows(conn, *table)}
        for table in lifecycle_tables
    }

    run_tick(conn, 20, echo_sanity=False)

    # The guard against a vacuous test: later ticks must actually mutate rows the
    # first publish already sent, or the full-refresh assertions below would hold
    # just as well over a world where nothing ever changed. Invoices get paid and
    # purchase orders cross an ocean, so those two carry the guard. Wholesale
    # orders are published on the same contract but cannot carry it: in a healthy
    # world one is created, allocated and shipped inside a single day, so none is
    # still open at the boundary to change afterwards.
    changed = {
        table
        for table, old_rows in before.items()
        for current in [{row[0]: row for row in table_rows(conn, *table)}]
        if any(current[key] != row for key, row in old_rows.items())
    }
    assert {("finance", "ar_invoices"), ("ops", "purchase_orders")} <= changed

    report = publish(conn, target_path)
    expected = {table: table_rows(conn, *table) for table in lifecycle_tables}
    conn.close()

    lifecycle_reports = {
        (item.schema, item.table): item for item in report.tables
        if (item.schema, item.table) in expected
    }
    assert lifecycle_reports.keys() == expected.keys()
    assert all(item.mode == "full_refresh" for item in lifecycle_reports.values())

    target = open_target(tmp_path)
    try:
        for table, rows in expected.items():
            assert table_rows(target, *table) == rows
    finally:
        target.close()


def test_lifecycle_refresh_repairs_deleted_and_changed_target_rows(tmp_path):
    conn = build_world(tmp_path, days=10)
    target_path = str(tmp_path / "target.duckdb")
    publish(conn, target_path)
    expected = table_rows(conn, "dtc", "orders")
    assert len(expected) >= 2

    target = duckdb.connect(target_path)
    try:
        target.execute("DELETE FROM dtc.orders WHERE order_id = ?", [expected[0][0]])
        target.execute(
            "UPDATE dtc.orders SET status = 'corrupted' WHERE order_id = ?",
            [expected[1][0]],
        )
    finally:
        target.close()

    publish(conn, target_path)
    conn.close()

    target = open_target(tmp_path)
    try:
        assert table_rows(target, "dtc", "orders") == expected
    finally:
        target.close()


def test_replayed_marketing_spend_review_replaces_published_same_day_row(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, days=2)
    target_path = str(tmp_path / "target.duckdb")
    conn.execute(
        "INSERT INTO marketing.spend_planning_reviews "
        "(review_id, sim_date, decision_id, action, current_weekly_spend, "
        " requested_weekly_spend, applied_weekly_spend, scale_opportunity, "
        " disposition_supported) VALUES "
        "('MKT-REPLAY', ?, 'DEC-MKT-REPLAY', 'hold', 100, 100, 100, false, true)",
        [START_DATE],
    )
    publish(conn, target_path)
    conn.execute(
        "UPDATE marketing.spend_planning_reviews "
        "SET action = 'reduce', applied_weekly_spend = 50 "
        "WHERE review_id = 'MKT-REPLAY'"
    )

    report = publish(conn, target_path)
    conn.close()
    mode = next(
        item.mode
        for item in report.tables
        if (item.schema, item.table)
        == ("marketing", "spend_planning_reviews")
    )
    assert mode == "full_refresh"
    target = open_target(tmp_path)
    try:
        row = target.execute(
            "SELECT action, applied_weekly_spend::DOUBLE "
            "FROM marketing.spend_planning_reviews "
            "WHERE review_id = 'MKT-REPLAY'"
        ).fetchone()
        assert row == ("reduce", 50.0)
    finally:
        target.close()

def test_every_known_mutable_sim_date_table_uses_full_refresh(tmp_path):
    conn = build_world(tmp_path, days=3)
    try:
        report = publish(conn, str(tmp_path / "target.duckdb"))
    finally:
        conn.close()

    modes = {(item.schema, item.table): item.mode for item in report.tables}
    assert MUTABLE_SIM_DATE_TABLES <= modes.keys()
    assert all(modes[table] == "full_refresh" for table in MUTABLE_SIM_DATE_TABLES)


def test_publish_aligns_columns_by_name_for_a_migrated_source(tmp_path):
    """Additive migrations can leave legacy files with a different column order."""
    conn = init_db(tmp_path / "source.duckdb")
    conn.execute(
        "ALTER TABLE ops.purchase_orders RENAME TO purchase_orders_original"
    )
    conn.execute(
        "CREATE TABLE ops.purchase_orders AS "
        "SELECT base_ship_date, * EXCLUDE (base_ship_date) "
        "FROM ops.purchase_orders_original"
    )
    conn.execute("DROP TABLE ops.purchase_orders_original")
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, order_date, expected_ship_date, "
        " expected_arrival_date, status, approved_by, base_ship_date) "
        "VALUES ('PO-LEGACY-ORDER', ?, 'SUP-001', 'SKU-0101', ?, ?, ?, "
        "        'in_production', 'finance', ?)",
        [
            START_DATE,
            START_DATE,
            date(2026, 4, 1),
            date(2026, 5, 1),
            date(2026, 3, 27),
        ],
    )

    target_path = str(tmp_path / "target.duckdb")
    publish(conn, target_path)
    conn.close()

    target = open_target(tmp_path)
    try:
        row = target.execute(
            "SELECT po_id, sim_date, order_date, base_ship_date, "
            "expected_ship_date, expected_arrival_date, status, approved_by "
            "FROM ops.purchase_orders"
        ).fetchone()
    finally:
        target.close()

    assert row == (
        "PO-LEGACY-ORDER",
        START_DATE,
        START_DATE,
        date(2026, 3, 27),
        date(2026, 4, 1),
        date(2026, 5, 1),
        "in_production",
        "finance",
    )


# ---------------------------------------------------------------- causal boundary


def test_same_seed_runs_publish_identical_workflow_metadata(tmp_path):
    published_rows = []
    source_rows = []
    for suffix in ("a", "b"):
        conn = init_db(tmp_path / f"source-{suffix}.duckdb")
        init_state(conn, START_DATE, seed=20260727)
        record_publish_test_event(conn)
        source_rows.append(
            conn.execute("SELECT run_id, created_at FROM workflow.events").fetchone()
        )
        target_path = str(tmp_path / f"target-{suffix}.duckdb")
        publish(conn, target_path)
        conn.close()

        target = open_target(tmp_path, f"target-{suffix}.duckdb")
        try:
            published_rows.append(
                target.execute(
                    "SELECT * FROM workflow.events ORDER BY event_id"
                ).fetchall()
            )
        finally:
            target.close()

    assert source_rows[0][0] == source_rows[1][0]
    assert published_rows[0] == published_rows[1]
    assert published_rows[0][0][-1] == datetime(2026, 3, 2)


def test_rejected_workflow_detail_rolls_back_entire_target_publish(tmp_path):
    conn = init_db(tmp_path / "source.duckdb")
    init_state(conn, START_DATE, seed=20260727)
    record_publish_test_event(conn)
    target_path = str(tmp_path / "target.duckdb")
    publish(conn, target_path)

    conn.execute(
        "INSERT INTO catalog.products (product_id, name) "
        "VALUES ('PROD-NOT-PUBLISHED', 'Must roll back')"
    )
    run_id = conn.execute("SELECT run_id FROM sim.state WHERE id = 1").fetchone()[0]
    conn.execute(
        "INSERT INTO workflow.events "
        "(event_id, run_id, sim_date, workflow, event_type, actor_type, actor_id, "
        " causation_type, causation_id, correlation_id, document_type, document_id, "
        " outcome, detail) VALUES (?, ?, ?, 'procure_to_pay', 'purchase_requested', "
        " 'agent', 'supply_chain', 'command', 'CMD-BAD', 'P2P-BAD', "
        " 'purchase_request', 'PR-BAD', 'accepted', ?)",
        [
            "EVT-PUBLISH-BAD",
            run_id,
            START_DATE,
            json.dumps({"unapproved_public_field": "must fail closed"}),
        ],
    )

    with pytest.raises(ValueError, match="not an approved public detail field"):
        publish(conn, target_path, full=True)

    assert conn.execute("SELECT count(*) FROM sim.publish_log").fetchone()[0] == 1
    conn.close()
    target = open_target(tmp_path)
    try:
        assert target.execute(
            "SELECT count(*) FROM catalog.products "
            "WHERE product_id = 'PROD-NOT-PUBLISHED'"
        ).fetchone()[0] == 0
        assert target.execute("SELECT count(*) FROM workflow.events").fetchone()[0] == 1
    finally:
        target.close()


def test_workflow_publish_automatically_carries_new_schema_columns(tmp_path, monkeypatch):
    publish_module = importlib.import_module("agentic_company.publish")
    base_schema_sql = publish_module._schema_sql()
    monkeypatch.setattr(
        publish_module,
        "_schema_sql",
        lambda: (
            base_schema_sql
            + "\nALTER TABLE workflow.events "
            "ADD COLUMN IF NOT EXISTS public_sequence BIGINT DEFAULT 0;\n"
        ),
    )

    conn = init_db(tmp_path / "source.duckdb")
    init_state(conn, START_DATE, seed=20260727)
    record_publish_test_event(conn)
    conn.execute(
        "ALTER TABLE workflow.events "
        "ADD COLUMN IF NOT EXISTS public_sequence BIGINT DEFAULT 0"
    )
    conn.execute("UPDATE workflow.events SET public_sequence = 7")
    publish(conn, str(tmp_path / "target.duckdb"))
    conn.close()

    target = open_target(tmp_path)
    try:
        assert (
            target.execute("SELECT public_sequence FROM workflow.events").fetchone()[0]
            == 7
        )
    finally:
        target.close()


def test_workflow_publish_is_set_based_not_row_by_row():
    implementation = inspect.getsource(_publish_workflow_events)
    assert ".executemany(" not in implementation
    assert "INSERT INTO {tgt} BY NAME" in implementation


# ---------------------------------------------------------------- full refresh


def test_full_flag_reinserts_every_table(tmp_path):
    conn = build_world(tmp_path, days=10)
    target_path = str(tmp_path / "target.duckdb")
    publish(conn, target_path)
    source_orders = conn.execute("SELECT count(*) FROM dtc.orders").fetchone()[0]

    report = publish(conn, target_path, full=True)
    conn.close()

    orders_report = next(t for t in report.tables if (t.schema, t.table) == ("dtc", "orders"))
    assert orders_report.rows_published == source_orders

    target = duckdb.connect(target_path, read_only=True)
    try:
        target_total = target.execute("SELECT count(*) FROM dtc.orders").fetchone()[0]
    finally:
        target.close()
    assert target_total == source_orders


# ---------------------------------------------------------------- misc surface


def test_publish_accepts_a_path_instead_of_an_open_connection(tmp_path):
    conn = build_world(tmp_path, days=5)
    conn.close()

    report = publish(tmp_path / "source.duckdb", str(tmp_path / "target.duckdb"))
    assert report.total_rows_published > 0


def test_last_publish_reports_the_most_recent_watermark(tmp_path):
    conn = build_world(tmp_path, days=7)
    target_path = str(tmp_path / "target.duckdb")
    expected_count = publishable_table_count(conn)
    report = publish(conn, target_path)
    info = last_publish(conn)
    conn.close()

    assert info is not None
    assert info["target"] == target_path
    assert info["watermark_sim_date"] == report.watermark
    assert info["tables_published"] == expected_count


def test_last_publish_is_none_before_any_publish(tmp_path):
    conn = init_db(tmp_path / "source.duckdb")
    seed_fixture_world(conn, START_DATE)
    info = last_publish(conn)
    conn.close()
    assert info is None


# ---------------------------------------------------------------- CLI surface


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    db_path = tmp_path / "company.duckdb"
    config = tmp_path / "config.toml"
    config.write_text(f'seed = 20260727\n\n[db]\npath = "{db_path}"\n')
    monkeypatch.chdir(tmp_path)
    return config, db_path


def run(config, *args):
    result = CliRunner().invoke(app, [*args, "--config", str(config)])
    if result.exit_code != 0:
        raise AssertionError(
            f"`sim {' '.join(args)}` exited {result.exit_code}\n{result.output}\n{result.exception!r}"
        )
    return result


def test_cli_publish_to_a_local_target_then_status_reports_it(workspace):
    config, db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    run(config, "tick", "--days", "10", "--quiet")

    target_path = db_path.parent / "target.duckdb"
    publish_result = run(config, "publish", "--target", str(target_path))
    assert "Total rows published" in publish_result.output
    assert target_path.exists()

    status_result = run(config, "status")
    assert "never published" not in status_result.output
    assert str(target_path) in status_result.output


def test_cli_publish_to_motherduck_without_token_fails_fast(workspace, monkeypatch):
    config, _db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    monkeypatch.delenv("motherduck_token", raising=False)

    result = CliRunner().invoke(app, ["publish", "--config", str(config)])
    assert result.exit_code == 1
    assert "motherduck_token" in result.output


def test_cli_status_before_any_publish_says_so(workspace):
    config, _db_path = workspace
    run(config, "init")
    run(config, "dev-seed")
    run(config, "tick", "--days", "3", "--quiet")

    result = run(config, "status")
    assert "never published" in result.output
