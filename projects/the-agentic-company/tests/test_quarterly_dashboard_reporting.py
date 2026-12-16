"""Focused contracts for the CEO and Finance 90-day scorecards."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world

from agentic_company.agents.dashboard_ceo import render_ceo
from agentic_company.agents.dashboard_finance import render_finance
from agentic_company.agents.financial_review import (
    cash_flow_comparison,
    cash_flow_window,
    percent_change,
    pnl_comparison,
)
from agentic_company.db.migrate import init_db


def test_pnl_comparison_uses_margin_and_cost_efficiency_direction() -> None:
    previous = {
        "net_revenue": 90_000,
        "gross_profit": 27_000,
        "marketing_spend": 9_000,
        "payroll": 45_000,
        "warehouse_cost": 18_000,
        "freight_cost": 4_500,
        "chargebacks": 0,
        "ebitda": -18_000,
        "net_income": -27_000,
        "operating_cash_flow": -9_000,
    }
    current = {
        "net_revenue": 180_000,
        "gross_profit": 72_000,
        "marketing_spend": 18_000,
        "payroll": 63_000,
        "warehouse_cost": 18_000,
        "freight_cost": 18_000,
        "chargebacks": 1_800,
        "ebitda": 36_000,
        "net_income": -9_000,
        "operating_cash_flow": 4_500,
    }

    comparison = {row["label"]: row for row in pnl_comparison(current, previous)}

    assert comparison["Gross margin"]["change"] == pytest.approx(0.10)
    assert comparison["Marketing"]["direction"] == "Flat"
    assert comparison["Payroll"]["direction"] == "Improving"
    assert comparison["Warehouse"]["direction"] == "Improving"
    assert comparison["Freight"]["direction"] == "Worsening"
    assert comparison["Chargebacks"]["change"] is None
    assert comparison["Chargebacks"]["direction"] == "Worsening"
    assert comparison["EBITDA"]["change"] == pytest.approx(3.0)
    assert comparison["Net income"]["change"] == pytest.approx(2 / 3)
    assert comparison["Net income"]["direction"] == "Improving"
    assert comparison["Operating cash flow"]["change"] == pytest.approx(1.5)


def test_cash_flow_comparison_uses_outflow_magnitude() -> None:
    comparison = {
        row["label"]: row
        for row in cash_flow_comparison(
            {"net_change": 50, "cash_out_ap": -80},
            {"net_change": -100, "cash_out_ap": -100},
        )
    }

    assert comparison["Net cash change"]["change"] == pytest.approx(1.5)
    assert comparison["Net cash change"]["direction"] == "Improving"
    assert comparison["Supplier / AP out"]["change"] == pytest.approx(-0.2)
    assert comparison["Supplier / AP out"]["direction"] == "Improving"
    assert percent_change(1, 0) is None


def test_operating_cash_contract_excludes_non_operating_movements_but_keeps_capex(
    tmp_path,
) -> None:
    conn = init_db(tmp_path / "operating-cash-contract.duckdb")
    day = date(2026, 3, 2)
    conn.execute(
        "INSERT INTO finance.cash_daily (sim_date, net_change, "
        "cash_in_financing, cash_in_inventory_liquidation, "
        "cash_out_debt_service, cash_out_capex) VALUES (?, 50, 100, 20, -30, -40)",
        [day],
    )
    conn.execute(
        "INSERT INTO finance.gl_entries (entry_id, sim_date, account_code, "
        "debit, credit, ref_type) VALUES ('GL-INTEREST', ?, '1000', 0, 10, 'interest')",
        [day],
    )

    window = cash_flow_window(conn, day, day + timedelta(days=1))

    # Financing and liquidation inflows and revolver principal are excluded.
    # Capex and the interest inside debt service remain operating cash uses.
    assert window["operating_cash_flow"] == pytest.approx(-50)
    conn.close()


def test_expense_direction_is_unavailable_when_either_revenue_basis_is_missing() -> None:
    rows = {
        row["label"]: row
        for row in pnl_comparison(
            {"net_revenue": 100, "marketing_spend": 30},
            {"net_revenue": 0, "marketing_spend": 1},
        )
    }

    assert rows["Marketing"]["change"] == pytest.approx(29.0)
    assert rows["Marketing"]["direction"] == "—"


def test_ceo_and_finance_render_explicit_quarter_windows_and_snapshots(
    tmp_path,
) -> None:
    conn = init_db(tmp_path / "quarterly-dashboards.duckdb")
    opening = date(2026, 3, 2)
    seed_fixture_world(conn, opening)
    review_day = opening + timedelta(days=1)

    for briefing in (
        render_ceo(conn, review_day),
        render_finance(conn, review_day),
    ):
        normalized = briefing.replace("–", "-")
        assert "days 1-90" in normalized
        assert "days 91-180" in normalized
        assert "| Line | Trailing 90d | Prior 90d | Change | Direction |" in briefing
        assert "| Operating cash flow |" in briefing
        assert "| Cash |" in briefing
        assert "| Inventory |" in briefing
        assert "| Dead stock |" in briefing

    conn.close()
