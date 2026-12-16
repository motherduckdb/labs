"""Auditable repair of pre-fix checkpoints without mutating their source file.

The repair is intentionally narrow. It canonicalizes the legacy revolver
account, makes revolver utilization current rather than lifetime-cumulative,
and closes any contra-operating-expense balance missed by an already-recorded
month close. It refuses to restate a timeline after a gain-producing inventory
liquidation because agents may already have acted on the fictitious cash; that
case must be replayed from a checkpoint before the first bad disposal.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from pathlib import Path

import duckdb

from agentic_company.db.bulk import insert_rows
from agentic_company.db.migrate import init_db
from agentic_company.engine.ledger import ACCOUNTS, cents
from agentic_company.state import append_run_log, init_state, new_run_id, read_state


class AccountingRepairError(RuntimeError):
    """The source cannot be repaired without invalidating business causality."""


@dataclass
class AccountingRepairReport:
    source: str
    output: str
    repair_date: str
    run_id: str = ""
    parent_run_id: str = ""
    branch_name: str = ""
    legacy_revolver_entries_reclassified: int = 0
    legacy_revolver_balance_reclassified: float = 0.0
    revolvers_synchronized: list[dict] = field(default_factory=list)
    contra_opex_closes: list[dict] = field(default_factory=list)
    cash_rows_backfilled: int = 0


def _reject_causally_invalid_restatement(conn: duckdb.DuckDBPyConnection) -> None:
    row = conn.execute(
        """
        SELECT min(sim_date), count(DISTINCT ref_id), coalesce(sum(credit), 0)
        FROM finance.gl_entries
        WHERE ref_type = 'inventory_disposition' AND account_code = '8000'
          AND credit > 0
        """
    ).fetchone()
    if row and int(row[1] or 0):
        raise AccountingRepairError(
            f"{row[1]} gain-producing inventory disposition(s) begin on {row[0]} "
            f"and booked ${float(row[2]):,.2f} of gains. Restore a checkpoint before "
            "that date and replay; an in-place restatement would preserve agent "
            "decisions made using fictitious cash."
        )


def _post_contra_close(
    conn: duckdb.DuckDBPyConnection,
    month: date,
    rows: list[tuple[str, float]],
) -> None:
    journal_id = f"J-ACCOUNTING-REPAIR-{month:%Y%m}"
    lines = [(code, cents(-net_debit)) for code, net_debit in rows]
    lines.append(("3100", cents(sum(net_debit for _, net_debit in rows))))
    if cents(sum(amount for _, amount in lines)) != 0:
        raise AccountingRepairError(f"repair journal {journal_id} is not balanced")

    insert_rows(
        conn,
        "finance.gl_entries",
        [
            "entry_id",
            "sim_date",
            "journal_id",
            "account_code",
            "account_name",
            "account_type",
            "debit",
            "credit",
            "memo",
            "ref_type",
            "ref_id",
            "causation_type",
            "causation_id",
            "correlation_id",
        ],
        [
            (
                f"{journal_id}-{ordinal:02d}",
                month,
                journal_id,
                code,
                ACCOUNTS[code][0],
                ACCOUNTS[code][1],
                amount if amount > 0 else 0.0,
                -amount if amount < 0 else 0.0,
                f"repair omitted contra-opex close for {month:%Y-%m}",
                "month_close",
                f"ACCOUNTING-REPAIR-MONTH-CLOSE-{month:%Y%m}",
                "accounting_repair",
                journal_id,
                journal_id,
            )
            for ordinal, (code, amount) in enumerate(lines)
        ],
    )


def repair_connection(
    conn: duckdb.DuckDBPyConnection,
    *,
    source: Path,
    output: Path,
) -> AccountingRepairReport:
    state = read_state(conn)
    if state is None:
        raise AccountingRepairError("sim.state is empty")
    _reject_causally_invalid_restatement(conn)

    report = AccountingRepairReport(
        source=str(source),
        output=str(output),
        repair_date=state.sim_date.isoformat(),
    )

    legacy_count, legacy_balance = conn.execute(
        "SELECT count(*), coalesce(sum(credit - debit), 0) "
        "FROM finance.gl_entries WHERE account_code = '2400'"
    ).fetchone()
    if legacy_count:
        conn.execute(
            "UPDATE finance.gl_entries SET account_code = '2510', "
            "account_name = 'Revolving Credit Line', account_type = 'liability' "
            "WHERE account_code = '2400'"
        )
        report.legacy_revolver_entries_reclassified = int(legacy_count)
        report.legacy_revolver_balance_reclassified = round(float(legacy_balance), 2)

    facilities = conn.execute(
        "SELECT facility_id, drawn_amount, outstanding_balance "
        "FROM finance.debt_facilities WHERE facility_type = 'revolver' "
        "AND abs(coalesce(drawn_amount, 0) - coalesce(outstanding_balance, 0)) > 0.005"
    ).fetchall()
    for facility_id, old_drawn, outstanding in facilities:
        conn.execute(
            "UPDATE finance.debt_facilities SET drawn_amount = ? WHERE facility_id = ?",
            [outstanding, facility_id],
        )
        report.revolvers_synchronized.append(
            {
                "facility_id": str(facility_id),
                "old_drawn_amount": round(float(old_drawn or 0), 2),
                "outstanding_balance": round(float(outstanding or 0), 2),
            }
        )

    closed_months = conn.execute(
        """
        WITH closed AS (
            SELECT DISTINCT date_trunc('month', sim_date)::DATE AS month_start
            FROM finance.gl_entries WHERE ref_type = 'month_close'
        )
        SELECT c.month_start, e.account_code,
               sum(e.debit) - sum(e.credit) AS net_debit
        FROM closed c
        JOIN finance.gl_entries e
          ON date_trunc('month', e.sim_date)::DATE = c.month_start
        WHERE e.account_type = 'contra_opex'
        GROUP BY c.month_start, e.account_code
        HAVING abs(sum(e.debit) - sum(e.credit)) > 0.004
        ORDER BY c.month_start, e.account_code
        """
    ).fetchall()
    by_month: dict[date, list[tuple[str, float]]] = {}
    for month, code, net_debit in closed_months:
        by_month.setdefault(month, []).append((str(code), float(net_debit)))
    for month, rows in by_month.items():
        _post_contra_close(conn, month, rows)
        report.contra_opex_closes.append(
            {
                "month": month.isoformat(),
                "accounts": [
                    {"account_code": code, "net_debit": round(net, 2)}
                    for code, net in rows
                ],
            }
        )

    report.cash_rows_backfilled = int(
        conn.execute(
            "SELECT count(*) FROM finance.cash_daily "
            "WHERE cash_in_inventory_liquidation IS NULL"
        ).fetchone()[0]
    )
    conn.execute(
        """
        WITH legacy_cash AS (
            SELECT c.sim_date,
                   coalesce(sum(g.debit - g.credit), 0) AS liquidation_cash
            FROM finance.cash_daily c
            LEFT JOIN finance.gl_entries g
              ON g.sim_date = c.sim_date
             AND g.ref_type = 'inventory_disposition'
             AND g.account_code = '1000'
            WHERE c.cash_in_inventory_liquidation IS NULL
            GROUP BY c.sim_date
        )
        UPDATE finance.cash_daily AS c
        SET cash_in_inventory_liquidation = l.liquidation_cash,
            cash_in_dtc = coalesce(c.cash_in_dtc, 0) - l.liquidation_cash
        FROM legacy_cash l
        WHERE c.sim_date = l.sim_date
          AND c.cash_in_inventory_liquidation IS NULL
        """
    )

    parent_run_id = state.run_id or "unknown-run"
    diverged_at = state.sim_date + timedelta(days=1)
    branch_name = f"accounting-repair-{diverged_at:%Y%m%d}"
    run_id = new_run_id(
        sim_date=state.sim_date,
        seed=state.seed,
        namespace=f"{branch_name}:{parent_run_id}:{diverged_at.isoformat()}",
    )
    init_state(
        conn,
        state.sim_date,
        state.seed,
        phase=state.phase,
        company_profile=state.company_profile,
        run_id=run_id,
        branch_name=branch_name,
        parent_run_id=parent_run_id,
        diverged_at=diverged_at,
    )
    report.run_id = run_id
    report.parent_run_id = parent_run_id
    report.branch_name = branch_name

    append_run_log(
        conn,
        state.sim_date,
        "INFO",
        "accounting.repair",
        "canonicalized legacy accounting before deterministic replay",
        asdict(report),
    )
    return report


def repair_checkpoint(source: Path, output: Path) -> tuple[AccountingRepairReport, Path]:
    source = source.resolve()
    output = output.resolve()
    report_path = output.with_suffix(".accounting-repair.json")
    if source == output:
        raise AccountingRepairError("source and output must be different files")
    if not source.exists():
        raise AccountingRepairError(f"source checkpoint does not exist: {source}")
    if output.exists():
        raise AccountingRepairError(f"output already exists: {output}")
    if report_path.exists():
        raise AccountingRepairError(f"repair report already exists: {report_path}")

    output.parent.mkdir(parents=True, exist_ok=True)
    report_created = False
    try:
        shutil.copy2(source, output)
        conn = init_db(output)
        try:
            report = repair_connection(conn, source=source, output=output)
        finally:
            conn.close()
        try:
            with report_path.open("x", encoding="utf-8") as report_file:
                report_created = True
                report_file.write(
                    json.dumps(asdict(report), indent=2, sort_keys=True) + "\n"
                )
        except FileExistsError as exc:
            raise AccountingRepairError(
                f"repair report already exists: {report_path}"
            ) from exc
    except Exception:
        output.unlink(missing_ok=True)
        if report_created:
            report_path.unlink(missing_ok=True)
        raise

    return report, report_path


__all__ = [
    "AccountingRepairError",
    "AccountingRepairReport",
    "repair_checkpoint",
    "repair_connection",
]
