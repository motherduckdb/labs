"""Canonical financial comparisons for leadership and board reviews.

Every leadership surface uses the same adjacent 90-day windows, operating-cash
definition, change arithmetic, and direction policy.  Keeping that contract in
one module prevents identically labelled figures from silently diverging.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

import duckdb

from agentic_company.agents.dashboard_support import one, scalar
from agentic_company.engine.finance_kpis import operating_cash_flow


def percent_change(current: Any, previous: Any) -> float | None:
    """Return signed change over the absolute prior value."""
    try:
        current_value = float(current)
        previous_value = float(previous)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(current_value) or not math.isfinite(previous_value):
        return None
    if math.isclose(previous_value, 0.0, abs_tol=1e-12):
        return None
    return (current_value - previous_value) / abs(previous_value)


def performance_direction(
    current: Any, previous: Any, *, higher_is_better: bool
) -> str:
    """Classify a comparable measure as Improving, Worsening, or Flat."""
    try:
        current_value = float(current)
        previous_value = float(previous)
    except (TypeError, ValueError):
        return "Flat"
    if not math.isfinite(current_value) or not math.isfinite(previous_value):
        return "Flat"
    if math.isclose(current_value, previous_value, rel_tol=1e-9, abs_tol=1e-9):
        return "Flat"
    improved = current_value > previous_value
    if not higher_is_better:
        improved = not improved
    return "Improving" if improved else "Worsening"


def pnl_window(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> dict[str, Any]:
    """Aggregate a half-open P&L window used by every quarterly review."""
    return one(
        conn,
        "SELECT coalesce(sum(dtc_revenue), 0)::DOUBLE AS dtc_revenue, "
        "       coalesce(sum(wholesale_revenue), 0)::DOUBLE AS wholesale_revenue, "
        "       coalesce(sum(net_revenue), 0)::DOUBLE AS net_revenue, "
        "       coalesce(sum(gross_profit), 0)::DOUBLE AS gross_profit, "
        "       coalesce(sum(marketing_spend), 0)::DOUBLE AS marketing_spend, "
        "       coalesce(sum(payroll), 0)::DOUBLE AS payroll, "
        "       coalesce(sum(warehouse_cost), 0)::DOUBLE AS warehouse_cost, "
        "       coalesce(sum(freight_cost), 0)::DOUBLE AS freight_cost, "
        "       coalesce(sum(chargebacks), 0)::DOUBLE AS chargebacks, "
        "       coalesce(sum(ebitda), 0)::DOUBLE AS ebitda, "
        "       coalesce(sum(net_income), 0)::DOUBLE AS net_income "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [start, end],
    )


def cash_flow_window(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> dict[str, Any]:
    """Aggregate cash flows using the canonical operating-cash definition.

    Operating cash flow removes financing, inventory-liquidation proceeds, and
    revolver principal. Capex and interest remain because they are real uses of
    operating liquidity under the company's runway policy.
    """
    flows = one(
        conn,
        "SELECT coalesce(sum(cash_in_dtc), 0)::DOUBLE AS cash_in_dtc, "
        "       coalesce(sum(cash_in_inventory_liquidation), 0)::DOUBLE "
        "           AS cash_in_inventory_liquidation, "
        "       coalesce(sum(cash_in_wholesale_ar), 0)::DOUBLE "
        "           AS cash_in_wholesale_ar, "
        "       coalesce(sum(cash_in_financing), 0)::DOUBLE AS cash_in_financing, "
        "       coalesce(sum(cash_in_windfall), 0)::DOUBLE AS cash_in_windfall, "
        "       coalesce(sum(cash_out_ap), 0)::DOUBLE AS cash_out_ap, "
        "       coalesce(sum(cash_out_opex), 0)::DOUBLE AS cash_out_opex, "
        "       coalesce(sum(cash_out_tax), 0)::DOUBLE AS cash_out_tax, "
        "       coalesce(sum(cash_out_deposits), 0)::DOUBLE AS cash_out_deposits, "
        "       coalesce(sum(cash_out_payroll), 0)::DOUBLE AS cash_out_payroll, "
        "       coalesce(sum(cash_out_marketing), 0)::DOUBLE AS cash_out_marketing, "
        "       coalesce(sum(cash_out_debt_service), 0)::DOUBLE "
        "           AS cash_out_debt_service, "
        "       coalesce(sum(net_change), 0)::DOUBLE AS net_change "
        "FROM finance.cash_daily WHERE sim_date >= ? AND sim_date < ?",
        [start, end],
    )
    flows["operating_cash_flow"] = operating_cash_flow(conn, start, end)
    return flows


def pnl_comparison(
    current: dict[str, Any], previous: dict[str, Any]
) -> list[dict[str, Any]]:
    """Build the canonical 90-day P&L scorecard."""
    current_revenue = float(current.get("net_revenue") or 0)
    previous_revenue = float(previous.get("net_revenue") or 0)
    result: list[dict[str, Any]] = []
    for label, key, higher_is_better, expense in (
        ("Net revenue", "net_revenue", True, False),
        ("Gross profit", "gross_profit", True, False),
        ("Marketing", "marketing_spend", False, True),
        ("Payroll", "payroll", False, True),
        ("Warehouse", "warehouse_cost", False, True),
        ("Freight", "freight_cost", False, True),
        ("Chargebacks", "chargebacks", False, True),
        ("EBITDA", "ebitda", True, False),
        ("Net income", "net_income", True, False),
        ("Operating cash flow", "operating_cash_flow", True, False),
    ):
        current_value = float(current.get(key) or 0)
        previous_value = float(previous.get(key) or 0)
        current_ratio = (
            abs(current_value) / current_revenue
            if expense and current_revenue > 0
            else None
        )
        previous_ratio = (
            abs(previous_value) / previous_revenue
            if expense and previous_revenue > 0
            else None
        )
        comparison_current = (
            current_ratio
            if current_ratio is not None
            else abs(current_value) if expense else current_value
        )
        comparison_previous = (
            previous_ratio
            if previous_ratio is not None
            else abs(previous_value) if expense else previous_value
        )
        direction = (
            "—"
            if expense and (current_ratio is None or previous_ratio is None)
            else performance_direction(
                comparison_current,
                comparison_previous,
                higher_is_better=higher_is_better,
            )
        )
        result.append(
            {
                "label": label,
                "kind": "amount",
                "current": current_value,
                "previous": previous_value,
                "current_ratio": current_ratio,
                "previous_ratio": previous_ratio,
                "change": percent_change(current_value, previous_value),
                "direction": direction,
            }
        )

    current_margin = (
        float(current.get("gross_profit") or 0) / current_revenue
        if current_revenue
        else None
    )
    previous_margin = (
        float(previous.get("gross_profit") or 0) / previous_revenue
        if previous_revenue
        else None
    )
    result.insert(
        2,
        {
            "label": "Gross margin",
            "kind": "margin",
            "current": current_margin,
            "previous": previous_margin,
            "current_ratio": None,
            "previous_ratio": None,
            "change": (
                current_margin - previous_margin
                if current_margin is not None and previous_margin is not None
                else None
            ),
            "direction": performance_direction(
                current_margin, previous_margin, higher_is_better=True
            ),
        },
    )
    return result


def cash_flow_comparison(
    current: dict[str, Any], previous: dict[str, Any]
) -> list[dict[str, Any]]:
    """Compare the detailed cash-flow lines across adjacent 90-day windows."""
    result: list[dict[str, Any]] = []
    for label, key, higher_is_better, magnitude in (
        ("Net cash change", "net_change", True, False),
        ("DTC collections", "cash_in_dtc", True, False),
        ("Wholesale AR collections", "cash_in_wholesale_ar", True, False),
        ("Inventory liquidation proceeds", "cash_in_inventory_liquidation", False, False),
        ("Financing in", "cash_in_financing", False, False),
        ("Windfalls in", "cash_in_windfall", False, False),
        ("Supplier / AP out", "cash_out_ap", False, True),
        ("Direct opex out", "cash_out_opex", False, True),
        ("Sales tax remitted", "cash_out_tax", False, True),
        ("PO deposits out", "cash_out_deposits", False, True),
        ("Payroll out", "cash_out_payroll", False, True),
        ("Marketing out", "cash_out_marketing", False, True),
        ("Debt service out", "cash_out_debt_service", False, True),
    ):
        current_value = float(current.get(key) or 0)
        previous_value = float(previous.get(key) or 0)
        comparable_current = abs(current_value) if magnitude else current_value
        comparable_previous = abs(previous_value) if magnitude else previous_value
        result.append(
            {
                "label": label,
                "current": current_value,
                "previous": previous_value,
                "change": percent_change(comparable_current, comparable_previous),
                "direction": performance_direction(
                    comparable_current,
                    comparable_previous,
                    higher_is_better=higher_is_better,
                ),
            }
        )
    return result


def _inventory_snapshot(
    conn: duckdb.DuckDBPyConnection, boundary: date, *, inclusive: bool
) -> dict[str, Any]:
    comparator = "<=" if inclusive else "<"
    return one(
        conn,
        "SELECT sim_date, coalesce(sum(inventory_value), 0)::DOUBLE "
        "       AS inventory_value, "
        "       coalesce(sum(inventory_value) FILTER (WHERE is_dead_stock), 0)"
        "           ::DOUBLE AS dead_stock_value "
        "FROM ops.inventory_snapshots WHERE sim_date = ("
        "  SELECT max(sim_date) FROM ops.inventory_snapshots "
        f"  WHERE sim_date {comparator} ?"
        ") GROUP BY sim_date",
        [boundary],
    )


def _kpi_snapshot(
    conn: duckdb.DuckDBPyConnection, boundary: date, *, inclusive: bool
) -> dict[str, Any]:
    comparator = "<=" if inclusive else "<"
    return one(
        conn,
        "SELECT sim_date, dio::DOUBLE AS dio, "
        "headcount_total::BIGINT AS headcount "
        "FROM finance.kpi_daily "
        f"WHERE sim_date {comparator} ? ORDER BY sim_date DESC LIMIT 1",
        [boundary],
    )


def balance_sheet_comparison(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> list[dict[str, Any]]:
    """Compare point-in-time balances without summing intermediate snapshots."""
    cutoff = sim_date - timedelta(days=90)
    current_cash = scalar(
        conn,
        "SELECT closing_cash FROM finance.cash_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    previous_cash = scalar(
        conn,
        "SELECT closing_cash FROM finance.cash_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [cutoff],
    )
    current_inventory = _inventory_snapshot(conn, sim_date, inclusive=False)
    previous_inventory = _inventory_snapshot(conn, cutoff, inclusive=False)
    current_kpi = _kpi_snapshot(conn, sim_date, inclusive=False)
    previous_kpi = _kpi_snapshot(conn, cutoff, inclusive=False)
    current_inventory_value = current_inventory.get("inventory_value")
    previous_inventory_value = previous_inventory.get("inventory_value")
    current_dead_stock = current_inventory.get("dead_stock_value")
    previous_dead_stock = previous_inventory.get("dead_stock_value")
    positions = (
        ("Cash", current_cash, previous_cash, current_cash, previous_cash, True),
        (
            "Inventory",
            current_inventory_value,
            previous_inventory_value,
            current_kpi.get("dio"),
            previous_kpi.get("dio"),
            False,
        ),
        (
            "Dead stock",
            current_dead_stock,
            previous_dead_stock,
            (
                float(current_dead_stock) / float(current_inventory_value)
                if current_dead_stock is not None and current_inventory_value
                else None
            ),
            (
                float(previous_dead_stock) / float(previous_inventory_value)
                if previous_dead_stock is not None and previous_inventory_value
                else None
            ),
            False,
        ),
    )
    result = []
    for label, now, prior, comparable_now, comparable_prior, higher_is_better in positions:
        comparable = comparable_now is not None and comparable_prior is not None
        result.append(
            {
                "label": label,
                "current": None if now is None else float(now),
                "previous": None if prior is None else float(prior),
                "change": percent_change(now, prior),
                "direction": (
                    performance_direction(
                        comparable_now,
                        comparable_prior,
                        higher_is_better=higher_is_better,
                    )
                    if comparable
                    else "—"
                ),
            }
        )
    return result


def _snapshot(
    conn: duckdb.DuckDBPyConnection,
    sql: str,
    boundary: date,
    *,
    inclusive: bool,
) -> dict[str, Any]:
    comparator = "<=" if inclusive else "<"
    return one(conn, sql.format(comparator=comparator), [boundary])


def quarterly_board_telemetry(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> dict[str, Any]:
    """Build the board scorecard from the same contract as CEO and Finance."""
    current_start = sim_date - timedelta(days=90)
    prior_start = sim_date - timedelta(days=180)
    current = pnl_window(conn, current_start, sim_date)
    previous = pnl_window(conn, prior_start, current_start)
    current["operating_cash_flow"] = cash_flow_window(
        conn, current_start, sim_date
    )["operating_cash_flow"]
    previous["operating_cash_flow"] = cash_flow_window(
        conn, prior_start, current_start
    )["operating_cash_flow"]
    flows = [
        {
            **row,
            "prior": row["previous"],
            "format": "margin" if row["kind"] == "margin" else "money",
        }
        for row in pnl_comparison(current, previous)
    ]

    cash_sql = (
        "SELECT sim_date, closing_cash::DOUBLE AS cash, "
        "credit_line_drawn::DOUBLE AS revolver_drawn, "
        "credit_line_limit::DOUBLE AS revolver_limit FROM finance.cash_daily "
        "WHERE sim_date {comparator} ? ORDER BY sim_date DESC LIMIT 1"
    )
    debt_sql = (
        "SELECT max(sim_date) AS sim_date, "
        "(sum(credit) - sum(debit))::DOUBLE AS debt, count(*)::BIGINT AS entries "
        "FROM finance.gl_entries WHERE account_code IN ('2500', '2510') "
        "AND sim_date {comparator} ?"
    )
    latest_cash = _snapshot(conn, cash_sql, sim_date, inclusive=False)
    prior_cash = _snapshot(conn, cash_sql, current_start, inclusive=False)
    latest_inventory = _inventory_snapshot(conn, sim_date, inclusive=False)
    prior_inventory = _inventory_snapshot(conn, current_start, inclusive=False)
    latest_kpi = _kpi_snapshot(conn, sim_date, inclusive=False)
    prior_kpi = _kpi_snapshot(conn, current_start, inclusive=False)
    latest_debt = _snapshot(conn, debt_sql, sim_date, inclusive=False)
    prior_debt = _snapshot(conn, debt_sql, current_start, inclusive=False)
    if not latest_debt.get("entries"):
        latest_debt = {}
    if not prior_debt.get("entries"):
        prior_debt = {}

    current_revenue = float(current.get("net_revenue") or 0)
    previous_revenue = float(previous.get("net_revenue") or 0)
    stocks: list[dict[str, Any]] = []

    def add_stock(
        label: str,
        latest: dict[str, Any],
        prior: dict[str, Any],
        key: str,
        *,
        higher_is_better: bool,
        format_: str = "money",
        comparable: tuple[float | None, float | None] | None = None,
    ) -> None:
        now = latest.get(key)
        before = prior.get(key)
        comparable_now, comparable_prior = comparable or (
            None if now is None else float(now),
            None if before is None else float(before),
        )
        stocks.append(
            {
                "label": label,
                "current": now,
                "prior": before,
                "change": percent_change(now, before),
                "direction": (
                    performance_direction(
                        comparable_now,
                        comparable_prior,
                        higher_is_better=higher_is_better,
                    )
                    if comparable_now is not None and comparable_prior is not None
                    else "—"
                ),
                "format": format_,
                "current_date": latest.get("sim_date"),
                "prior_date": prior.get("sim_date"),
            }
        )

    add_stock("Cash", latest_cash, prior_cash, "cash", higher_is_better=True)
    add_stock(
        "Revolver drawn", latest_cash, prior_cash, "revolver_drawn", higher_is_better=False
    )
    add_stock(
        "Revolver limit", latest_cash, prior_cash, "revolver_limit", higher_is_better=True
    )
    add_stock("Debt", latest_debt, prior_debt, "debt", higher_is_better=False)
    inventory_now = latest_inventory.get("inventory_value")
    inventory_prior = prior_inventory.get("inventory_value")
    dead_now = latest_inventory.get("dead_stock_value")
    dead_prior = prior_inventory.get("dead_stock_value")
    headcount_now = latest_kpi.get("headcount")
    headcount_prior = prior_kpi.get("headcount")
    add_stock(
        "Inventory",
        latest_inventory,
        prior_inventory,
        "inventory_value",
        higher_is_better=False,
        comparable=(
            latest_kpi.get("dio"),
            prior_kpi.get("dio"),
        ),
    )
    add_stock(
        "Dead stock",
        latest_inventory,
        prior_inventory,
        "dead_stock_value",
        higher_is_better=False,
        comparable=(
            float(dead_now) / float(inventory_now)
            if dead_now is not None and inventory_now
            else None,
            float(dead_prior) / float(inventory_prior)
            if dead_prior is not None and inventory_prior
            else None,
        ),
    )
    add_stock(
        "Headcount",
        latest_kpi,
        prior_kpi,
        "headcount",
        higher_is_better=True,
        format_="integer",
        comparable=(
            current_revenue / float(headcount_now) if headcount_now else None,
            previous_revenue / float(headcount_prior) if headcount_prior else None,
        ),
    )
    return {
        "current_start": current_start,
        "current_end": sim_date,
        "prior_start": prior_start,
        "prior_end": current_start,
        "flows": flows,
        "stocks": stocks,
    }


def _money(value: float | None) -> str:
    return "—" if value is None else f"${value:,.0f}"


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:+.1f}%"


def render_quarterly_board_briefing(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> str:
    """Render the shared board quarterly scorecard."""
    telemetry = quarterly_board_telemetry(conn, sim_date)
    lines = [
        "## Quarterly financial trend — trailing 90 days vs previous 90 days",
        f"Trailing days 1–90 are {telemetry['current_start']} through "
        f"{telemetry['current_end'] - timedelta(days=1)}; previous days 91–180 are "
        f"{telemetry['prior_start']} through {telemetry['prior_end'] - timedelta(days=1)}.",
        "Expense direction uses cost as a share of revenue. Percentage change "
        "uses the absolute prior value as the denominator when that value is "
        "negative, and is shown as N/M when the prior value is zero. Operating "
        "cash flow removes financing, liquidation proceeds, and revolver "
        "principal; interest and capex remain uses of operating liquidity.",
        "",
        "| Flow | Trailing days 1–90 | Previous days 91–180 | Change | Direction |",
        "|---|---:|---:|---:|:---|",
    ]
    for row in telemetry["flows"]:
        if row["format"] == "margin":
            now = "—" if row["current"] is None else f"{row['current'] * 100:.1f}%"
            prior = "—" if row["prior"] is None else f"{row['prior'] * 100:.1f}%"
            change = "—" if row["change"] is None else f"{row['change'] * 100:+.1f}pp"
        else:
            now = _money(row["current"])
            prior = _money(row["prior"])
            change = "N/M" if row["prior"] == 0 else _percent(row["change"])
        lines.append(
            f"| {row['label']} | {now} | {prior} | {change} | {row['direction']} |"
        )

    lines += [
        "",
        "## Balance-sheet snapshots — latest vs approximately 90 days earlier",
        "Stocks are point-in-time values and are never summed. Inventory direction "
        "uses days of inventory, dead stock uses its inventory share, and headcount "
        "uses revenue/head. Dates are shown because the closest prior snapshot may "
        "precede the anchor.",
        "",
        "| Stock | Latest snapshot | Prior meeting snapshot (~90d earlier) | Change | Direction |",
        "|---|---:|---:|---:|:---|",
    ]
    for row in telemetry["stocks"]:
        formatter = (
            (lambda value: "—" if value is None else f"{int(value):,}")
            if row["format"] == "integer"
            else _money
        )
        now = formatter(row["current"])
        prior = formatter(row["prior"])
        if row["current_date"] is not None:
            now += f" ({row['current_date']})"
        if row["prior_date"] is not None:
            prior += f" ({row['prior_date']})"
        change = (
            "—"
            if row["current"] is None or row["prior"] is None
            else "N/M" if row["prior"] == 0 else _percent(row["change"])
        )
        lines.append(
            f"| {row['label']} | {now} | {prior} | {change} | {row['direction']} |"
        )
    return "\n".join(lines) + "\n"
