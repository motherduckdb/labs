"""Publishing to MotherDuck.

`ground_truth` and `sim` never leave the local file — every other schema
(`dtc`, `wholesale`, `catalog`, `ops`, `marketing`, `cx`, `hr`, `finance`,
`comms`) is fair game for the auditor, whatever tables it currently holds.
The target is refreshed in one transaction, so an interrupted or rejected
publish cannot expose a replica assembled from different source versions.

Two sync strategies are chosen explicitly from each table's lifecycle:

* **Incremental** is reserved for append-only tables with a `sim_date`.
  `INSERT ... WHERE sim_date > watermark`, where the watermark is read back
  from the *target*, sends only newly-created rows.
* **Full refresh** is used for dimensions without `sim_date` and for the
  explicit set of mutable lifecycle tables below. A lifecycle row's
  `sim_date` is its creation date, not its last-update date, so a watermark
  cannot carry later status, payment, fulfilment, or depreciation changes.
  Refreshing these tables also repairs changed/deleted target rows and mirrors
  source deletions.

Target schemas/tables are created on demand by replaying `db/schema.sql`
filtered down to the publishable schemas — so the DDL has exactly one source
of truth and publish.py never hand-maintains a second copy of it.

`sim.publish_log` is an additive table (not in `db/schema.sql`) that this
module creates in the *source* database on first use, purely so `sim status`
has something to read for "last publish". It plays no role in the incremental
logic itself — that always trusts the target's own watermark.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from importlib import resources
from pathlib import Path
from typing import Literal

import duckdb

from agentic_company.erp.audit import sanitize_event_detail_for_publish
from agentic_company.integrity import assert_world_consistent

EXCLUDED_SCHEMAS = {"ground_truth", "sim"}
TARGET_ALIAS = "_publish_target"

# These tables are updated after insertion by the simulation. Keep this list
# explicit: the presence of sim_date alone does not imply append-only data.
MUTABLE_SIM_DATE_TABLES = frozenset(
    {
        # A KPI row is written at one board meeting and graded at the next.
        ("comms", "department_kpis"),
        ("comms", "handoffs"),
        ("cx", "support_tickets"),
        ("dtc", "orders"),
        ("dtc", "returns"),
        ("finance", "ap_bills"),
        ("finance", "ar_invoices"),
        ("finance", "capex"),
        ("finance", "customer_credits"),
        ("finance", "customer_receipts"),
        ("finance", "payables_terms_agreements"),
        ("hr", "requisitions"),
        ("marketing", "spend_planning_reviews"),
        ("ops", "order_allocations"),
        ("ops", "outbound_shipments"),
        ("ops", "po_requests"),
        ("ops", "purchase_orders"),
        ("wholesale", "chargebacks"),
        ("wholesale", "wholesale_orders"),
    }
)

PublishMode = Literal["incremental", "full_refresh"]

@dataclass
class TablePublishReport:
    schema: str
    table: str
    mode: PublishMode
    rows_published: int
    watermark_before: date | None
    watermark_after: date | None


@dataclass
class PublishReport:
    target: str
    started_at: datetime
    finished_at: datetime
    run_mode: str = "incremental"
    tables: list[TablePublishReport] = field(default_factory=list)

    @property
    def duration_seconds(self) -> float:
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def total_rows_published(self) -> int:
        return sum(t.rows_published for t in self.tables)

    @property
    def watermark(self) -> date | None:
        """The latest sim_date now present in the target, across all tables."""
        dates = [t.watermark_after for t in self.tables if t.watermark_after is not None]
        return max(dates) if dates else None


def publish(
    conn_or_path: duckdb.DuckDBPyConnection | str | Path,
    target: str,
    since: date | None = None,
    *,
    full: bool = False,
) -> PublishReport:
    """Sync every publishable table to `target`, excluding ground_truth/sim.

    `target` is a DuckDB ATTACH string — `md:<database>` against MotherDuck,
    or a plain local file path (how the test suite exercises this without
    network access). `since` overrides the per-table watermark for tables
    that carry `sim_date`, forcing a resync of everything after that date
    even if the target already has some of it (rows in that range are deleted
    first, so re-running is still safe). `full` goes further: every table,
    incremental or not, is deleted and fully reinserted.
    """
    conn, owns_conn = _resolve_conn(conn_or_path)
    started_at = datetime.now()
    run_mode = "full" if full else ("since_override" if since is not None else "incremental")
    try:
        assert_world_consistent(conn)
        _ensure_publish_log(conn)
        source_db = conn.execute("SELECT current_database()").fetchone()[0]

        conn.execute(f"ATTACH '{target}' AS {TARGET_ALIAS}")
        sanitizer_udf = f"_sanitize_workflow_event_{uuid.uuid4().hex}"
        conn.create_function(
            sanitizer_udf,
            sanitize_event_detail_for_publish,
            [str, str],
            str,
            null_handling="special",
        )
        try:
            conn.execute("BEGIN TRANSACTION")
            try:
                _create_target_schema(conn, source_db)
                tables = _publishable_tables(conn, source_db)
                reports = [
                    _publish_table(
                        conn,
                        source_db,
                        schema,
                        table,
                        has_sim_date,
                        since=since,
                        full=full,
                        sanitizer_udf=sanitizer_udf,
                    )
                    for schema, table, has_sim_date in tables
                ]
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            try:
                conn.remove_function(sanitizer_udf)
            finally:
                conn.execute(f"DETACH {TARGET_ALIAS}")

        finished_at = datetime.now()
        report = PublishReport(
            target=target,
            started_at=started_at,
            finished_at=finished_at,
            run_mode=run_mode,
            tables=reports,
        )
        _record_publish_log(conn, report)
        return report
    finally:
        if owns_conn:
            conn.close()


def _resolve_conn(
    conn_or_path: duckdb.DuckDBPyConnection | str | Path,
) -> tuple[duckdb.DuckDBPyConnection, bool]:
    if isinstance(conn_or_path, duckdb.DuckDBPyConnection):
        return conn_or_path, False
    return duckdb.connect(str(conn_or_path)), True


# ---------------------------------------------------------------- target DDL


def _schema_sql() -> str:
    return resources.files("agentic_company.db").joinpath("schema.sql").read_text()


def _strip_line_comments(sql_text: str) -> str:
    """Drop `-- ...` comments before splitting on `;` — a comment can itself
    contain a semicolon (schema.sql's header does), which would otherwise
    fool a naive split into treating trailing comment text as its own
    statement."""
    return "\n".join(line.split("--", 1)[0] for line in sql_text.splitlines())


def _publishable_ddl_statements(sql_text: str) -> list[str]:
    """`db/schema.sql`'s DDL statements, minus anything under an excluded schema.

    Only `CREATE SCHEMA`/`CREATE TABLE`/`ALTER TABLE` are kept. Bare DML (the
    one-time backfill `UPDATE`s that live alongside migration `ALTER TABLE`s)
    is dropped: replaying it here re-touches a table this same transaction
    already writes via the full refresh below, and MotherDuck's commit-time
    conflict check treats that second touch as a concurrent transaction on
    the table, failing the whole publish.
    """
    kept: list[str] = []
    for stmt in _strip_line_comments(sql_text).split(";"):
        stmt = stmt.strip()
        if not stmt:
            continue
        match = re.search(
            r"\b(?:CREATE SCHEMA IF NOT EXISTS|CREATE TABLE IF NOT EXISTS|ALTER TABLE)\s+"
            r"([a-zA-Z_][a-zA-Z0-9_]*)",
            stmt,
            re.IGNORECASE,
        )
        if not match:
            continue
        if match.group(1).split(".")[0] in EXCLUDED_SCHEMAS:
            continue
        kept.append(stmt)
    return kept


def _quote(identifier: str) -> str:
    """Quote a database name for interpolation into SQL.

    DuckDB names a database after its filename stem, so publishing
    `data/branch-held-the-line.duckdb` puts a hyphenated name into `USE` — where
    unquoted it parses as arithmetic, the switch back to the source database
    fails, and the target is left as the default so even DETACH refuses. Any run
    whose filename is not a bare identifier hits this; branches are simply the
    first thing that produces one.
    """
    return '"' + identifier.replace('"', '""') + '"'


def _create_target_schema(conn: duckdb.DuckDBPyConnection, source_db: str) -> None:
    """Replay the filtered DDL against the attached target, then switch back."""
    conn.execute(f"USE {TARGET_ALIAS}")
    try:
        for stmt in _publishable_ddl_statements(_schema_sql()):
            conn.execute(stmt)
    finally:
        conn.execute(f"USE {_quote(source_db)}")


# ---------------------------------------------------------------- table sync


def _publishable_tables(
    conn: duckdb.DuckDBPyConnection, source_db: str
) -> list[tuple[str, str, bool]]:
    """(schema, table, has_sim_date) for every table outside the excluded schemas."""
    rows = conn.execute(
        "SELECT schema_name, table_name FROM duckdb_tables() "
        "WHERE database_name = ? AND schema_name NOT IN ('ground_truth', 'sim') "
        "ORDER BY schema_name, table_name",
        [source_db],
    ).fetchall()
    sim_date_tables = {
        (r[0], r[1])
        for r in conn.execute(
            "SELECT schema_name, table_name FROM duckdb_columns() "
            "WHERE database_name = ? AND column_name = 'sim_date'",
            [source_db],
        ).fetchall()
    }
    return [(schema, table, (schema, table) in sim_date_tables) for schema, table in rows]


def _publish_table(
    conn: duckdb.DuckDBPyConnection,
    source_db: str,
    schema: str,
    table: str,
    has_sim_date: bool,
    *,
    since: date | None,
    full: bool,
    sanitizer_udf: str,
) -> TablePublishReport:
    src = f"{_quote(source_db)}.{schema}.{table}"
    tgt = f"{TARGET_ALIAS}.{schema}.{table}"

    if (schema, table) == ("workflow", "events"):
        return _publish_workflow_events(
            conn,
            src,
            tgt,
            since=since,
            full=full,
            sanitizer_udf=sanitizer_udf,
        )

    if full or not has_sim_date or (schema, table) in MUTABLE_SIM_DATE_TABLES:
        watermark_before = (
            conn.execute(f"SELECT max(sim_date) FROM {tgt}").fetchone()[0]
            if has_sim_date
            else None
        )
        rows = _full_refresh_table(conn, src, tgt)
        watermark_after = (
            conn.execute(f"SELECT max(sim_date) FROM {tgt}").fetchone()[0]
            if has_sim_date
            else None
        )
        return TablePublishReport(
            schema, table, "full_refresh", rows, watermark_before, watermark_after
        )

    watermark_before = conn.execute(f"SELECT max(sim_date) FROM {tgt}").fetchone()[0]

    if since is not None:
        cutoff = since
    else:
        cutoff = watermark_before

    if since is not None:
        # A forced resync can overlap rows already in the target; delete the
        # range first so the reinsert doesn't collide with existing primary keys.
        conn.execute(f"DELETE FROM {tgt} WHERE sim_date > ?", [cutoff])

    if cutoff is None:
        rows = _insert_count(conn.execute(f"INSERT INTO {tgt} BY NAME SELECT * FROM {src}"))
    else:
        rows = _insert_count(
            conn.execute(
                f"INSERT INTO {tgt} BY NAME SELECT * FROM {src} WHERE sim_date > ?",
                [cutoff],
            )
        )

    watermark_after = conn.execute(f"SELECT max(sim_date) FROM {tgt}").fetchone()[0]
    return TablePublishReport(schema, table, "incremental", rows, watermark_before, watermark_after)


def _publish_workflow_events(
    conn: duckdb.DuckDBPyConnection,
    src: str,
    tgt: str,
    *,
    since: date | None,
    full: bool,
    sanitizer_udf: str,
) -> TablePublishReport:
    """Publish the causal spine with a set-based, schema-driven projection.

    ``* REPLACE`` lets the database schema remain the sole column inventory:
    publication only overrides the two boundary-owned representations. Detail
    is revalidated against the public allowlist and created_at is the
    deterministic business timestamp rather than a wall-clock insertion time.
    """
    watermark_before = conn.execute(f"SELECT max(sim_date) FROM {tgt}").fetchone()[0]
    cutoff = None if full else (since if since is not None else watermark_before)
    where = "" if cutoff is None else " WHERE sim_date > ?"
    params = [] if cutoff is None else [cutoff]

    # Keep validation errors as the boundary's useful ValueError instead of
    # letting DuckDB wrap a Python UDF exception in InvalidInputException.
    # This is a narrow two-column scan; the actual 18-column copy remains one
    # set-based INSERT below.
    for workflow, detail in conn.execute(
        f"SELECT workflow, detail FROM {src}{where}",
        params,
    ).fetchall():
        sanitize_event_detail_for_publish(workflow, detail)

    if full:
        conn.execute(f"DELETE FROM {tgt}")
    elif since is not None:
        conn.execute(f"DELETE FROM {tgt} WHERE sim_date > ?", [cutoff])

    rows = _insert_count(
        conn.execute(
            f"INSERT INTO {tgt} BY NAME "
            f"SELECT * REPLACE ("
            f"{sanitizer_udf}(workflow, detail) AS detail, "
            f"CAST(sim_date AS TIMESTAMP) AS created_at"
            f") FROM {src}{where}",
            params,
        )
    )

    watermark_after = conn.execute(f"SELECT max(sim_date) FROM {tgt}").fetchone()[0]
    return TablePublishReport(
        "workflow",
        "events",
        "full_refresh" if full else "incremental",
        rows,
        watermark_before,
        watermark_after,
    )


def _full_refresh_table(
    conn: duckdb.DuckDBPyConnection, src: str, tgt: str
) -> int:
    """Make one target table an authoritative copy in the publish transaction."""
    conn.execute(f"DELETE FROM {tgt}")
    return _insert_count(conn.execute(f"INSERT INTO {tgt} BY NAME SELECT * FROM {src}"))


def _insert_count(result: duckdb.DuckDBPyConnection) -> int:
    row = result.fetchone()
    return int(row[0]) if row else 0


# ---------------------------------------------------------------- publish log


def _ensure_publish_log(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("CREATE SCHEMA IF NOT EXISTS sim")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sim.publish_log ("
        "    publish_id          VARCHAR PRIMARY KEY,"
        "    target               VARCHAR,"
        "    started_at           TIMESTAMP,"
        "    finished_at          TIMESTAMP,"
        "    tables_published     INTEGER,"
        "    rows_published       BIGINT,"
        "    watermark_sim_date   DATE,"
        "    mode                 VARCHAR"
        ")"
    )


def _record_publish_log(conn: duckdb.DuckDBPyConnection, report: PublishReport) -> None:
    conn.execute(
        "INSERT INTO sim.publish_log "
        "(publish_id, target, started_at, finished_at, tables_published, rows_published, "
        " watermark_sim_date, mode) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            f"PUB-{uuid.uuid4().hex[:12]}",
            report.target,
            report.started_at,
            report.finished_at,
            len(report.tables),
            report.total_rows_published,
            report.watermark,
            report.run_mode,
        ],
    )


def last_publish(conn: duckdb.DuckDBPyConnection) -> dict | None:
    """The most recent `sim.publish_log` row, for `sim status`. None if never published."""
    exists = conn.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE schema_name = 'sim' AND table_name = 'publish_log'"
    ).fetchone()[0]
    if not exists:
        return None
    row = conn.execute(
        "SELECT target, started_at, finished_at, tables_published, rows_published, "
        "watermark_sim_date FROM sim.publish_log ORDER BY finished_at DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return {
        "target": row[0],
        "started_at": row[1],
        "finished_at": row[2],
        "tables_published": row[3],
        "rows_published": row[4],
        "watermark_sim_date": row[5],
    }
