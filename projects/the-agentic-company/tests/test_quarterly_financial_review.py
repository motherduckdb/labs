"""Contract tests for the financial context used at a quarterly review.

These tests fabricate two adjacent 90-day accounting windows.  They are
intentionally black-box at the rendered prompt/briefing boundary: the CEO and
board should make the same comparison regardless of which internal helper
produces it.  The fixture also inserts large intermediate inventory snapshots;
if a stock balance is accidentally summed like a flow, the rendered number is
obviously wrong.

The production implementation landed independently of this test branch.  Until
that branch is merged, these assertions are expected to fail against the old
28/30-day reporting surfaces.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world

from agentic_company import board_meeting, endstates
from agentic_company.agents.dashboard_ceo import render_ceo
from agentic_company.agents.dashboard_finance import render_finance
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db


REVIEW_DAY = date(2026, 9, 1)
FLOW_LINES = (
    "Net revenue",
    "Gross profit",
    "Gross margin",
    "Marketing",
    "Payroll",
    "Warehouse",
    "Freight",
    "Chargebacks",
    "EBITDA",
    "Net income",
    "Operating cash flow",
)


def _seed_quarterly_financial_history(conn) -> None:
    """Write values whose correct 90-day comparisons are easy to audit."""
    previous_start = REVIEW_DAY - timedelta(days=180)
    trailing_start = REVIEW_DAY - timedelta(days=90)

    pnl_rows = []
    cash_rows = []
    day = previous_start
    while day < REVIEW_DAY:
        trailing = day >= trailing_start
        if trailing:
            # Revenue doubles and margin rises from 30% to 40%.
            values = {
                "dtc_revenue": 1_200.0,
                "wholesale_revenue": 800.0,
                "net_revenue": 2_000.0,
                "gross_profit": 800.0,
                "marketing_spend": 200.0,  # still 10% of revenue: Flat
                "payroll": 700.0,  # 35% of revenue, down from 50%: Improving
                "warehouse_cost": 200.0,  # flat dollars, lower share: Improving
                "freight_cost": 200.0,  # 10% of revenue, up from 5%: Worsening
                "chargebacks": 20.0,  # zero prior: undefined %, but Worsening
                "ebitda": 400.0,
                "net_income": -100.0,
            }
            operating_cash_flow = 50.0
            closing_cash = 1_000_000.0 if day == trailing_start else 2_000_000.0
        else:
            values = {
                "dtc_revenue": 600.0,
                "wholesale_revenue": 400.0,
                "net_revenue": 1_000.0,
                "gross_profit": 300.0,
                "marketing_spend": 100.0,
                "payroll": 500.0,
                "warehouse_cost": 200.0,
                "freight_cost": 50.0,
                "chargebacks": 0.0,
                "ebitda": -200.0,
                "net_income": -300.0,
            }
            operating_cash_flow = -100.0
            closing_cash = 1_000_000.0

        pnl_rows.append(
            (
                day,
                values["dtc_revenue"],
                values["wholesale_revenue"],
                values["net_revenue"],
                values["gross_profit"],
                values["marketing_spend"],
                values["payroll"],
                values["warehouse_cost"],
                values["freight_cost"],
                values["chargebacks"],
                values["ebitda"],
                values["net_income"],
            )
        )
        cash_rows.append(
            (
                day,
                operating_cash_flow,
                max(operating_cash_flow, 0.0),
                min(operating_cash_flow, 0.0),
                closing_cash,
                4_000_000.0,
                500_000.0,
                closing_cash + 3_500_000.0,
            )
        )
        day += timedelta(days=1)

    conn.executemany(
        """
        INSERT INTO finance.pnl_daily (
            sim_date, dtc_revenue, wholesale_revenue, net_revenue,
            gross_profit, marketing_spend, payroll, warehouse_cost,
            freight_cost, chargebacks, ebitda, net_income
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        pnl_rows,
    )
    conn.executemany(
        """
        INSERT INTO finance.cash_daily (
            sim_date, net_change, cash_in_dtc, cash_out_ap,
            closing_cash, credit_line_limit,
            credit_line_drawn, available_liquidity
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        cash_rows,
    )

    # A balance-sheet comparison must select the meeting-date snapshots.  The
    # $8m/$9m intermediate snapshots are traps for SUM(inventory_value).
    conn.execute("DELETE FROM ops.inventory_snapshots")
    snapshots = [
        (REVIEW_DAY - timedelta(days=135), "SKU-0101", 8_000_000.0, False),
        (REVIEW_DAY - timedelta(days=91), "SKU-0101", 9_000.0, False),
        (REVIEW_DAY - timedelta(days=91), "SKU-0102", 1_000.0, True),
        (REVIEW_DAY - timedelta(days=45), "SKU-0101", 9_000_000.0, False),
        (REVIEW_DAY - timedelta(days=1), "SKU-0101", 10_000.0, False),
        (REVIEW_DAY - timedelta(days=1), "SKU-0102", 5_000.0, True),
    ]
    conn.executemany(
        """
        INSERT INTO ops.inventory_snapshots (
            sim_date, sku, on_hand_units, on_order_units, allocated_units,
            available_units, pallets_occupied, unit_cost, inventory_value,
            days_of_supply, is_stocked_out, is_dead_stock
        ) VALUES (?, ?, 100, 0, 0, 100, 1, 1, ?, 30, false, ?)
        """,
        snapshots,
    )
    conn.executemany(
        "INSERT OR REPLACE INTO finance.kpi_daily "
        "(sim_date, dio, headcount_total) VALUES (?, ?, ?)",
        [
            (REVIEW_DAY - timedelta(days=91), 60.0, 10),
            (REVIEW_DAY - timedelta(days=90), 999.0, 999),
            (REVIEW_DAY - timedelta(days=1), 50.0, 12),
        ],
    )


@pytest.fixture()
def quarterly_world(tmp_path):
    conn = init_db(tmp_path / "quarterly-financial-review.duckdb")
    seed_fixture_world(conn)
    _seed_quarterly_financial_history(conn)
    yield conn
    conn.close()


def _markdown_row(text: str, label: str) -> str:
    match = re.search(
        rf"^\|\s*{re.escape(label)}\s*\|.*$", text, re.MULTILINE | re.IGNORECASE
    )
    assert match, f"{label!r} is absent from the comparison table"
    return match.group(0)


def _assert_window_contract(text: str) -> None:
    normalized = text.replace("–", "-").replace("—", "-").lower()
    assert "1-90" in normalized, "the trailing window is not identified as days 1-90"
    assert "91-180" in normalized, "the comparison window is not days 91-180"
    assert "change" in normalized
    assert "direction" in normalized or "commentary" in normalized
    for label in FLOW_LINES:
        _markdown_row(text, label)


def _assert_known_flow_results(text: str) -> None:
    revenue = _markdown_row(text, "Net revenue")
    assert "$180,000" in revenue and "$90,000" in revenue
    assert re.search(r"\+?100\.0%", revenue) and "Improving" in revenue

    margin = _markdown_row(text, "Gross margin")
    assert "40.0%" in margin and "30.0%" in margin
    assert re.search(r"\+10\.0\s*(?:pp|percentage points?)", margin, re.I)
    assert "Improving" in margin
    # A margin delta is a percentage-point movement, never a relative +33.3%.
    assert not re.search(r"\+?33\.3%", margin)

    assert "Flat" in _markdown_row(text, "Marketing")
    assert "Improving" in _markdown_row(text, "Payroll")
    assert "Improving" in _markdown_row(text, "Warehouse")
    assert "Worsening" in _markdown_row(text, "Freight")

    chargebacks = _markdown_row(text, "Chargebacks")
    assert "$1,800" in chargebacks and "$0" in chargebacks
    assert "Worsening" in chargebacks
    assert "inf" not in chargebacks.lower()
    assert re.search(
        r"(?:N/?[AM]|not (?:meaningful|measurable)|undefined|[-—])",
        chargebacks,
        re.I,
    )

    # Signed priors use abs(prior) as the denominator.  Crossing EBITDA from
    # -$18k to +$36k is +300%, and becoming less loss-making is improvement.
    ebitda = _markdown_row(text, "EBITDA")
    assert "$36,000" in ebitda
    assert re.search(r"(?:-\$|\$-|\()18,000", ebitda)
    assert re.search(r"\+?300\.0%", ebitda) and "Improving" in ebitda
    net_income = _markdown_row(text, "Net income")
    assert re.search(r"(?:-\$|\$-|\()9,000", net_income)
    assert re.search(r"(?:-\$|\$-|\()27,000", net_income)
    assert re.search(r"\+?66\.7%", net_income) and "Improving" in net_income

    operating_cash = _markdown_row(text, "Operating cash flow")
    assert "$4,500" in operating_cash
    assert re.search(r"(?:-\$|\$-|\()9,000", operating_cash)
    assert re.search(r"\+?150\.0%", operating_cash)
    assert "Improving" in operating_cash


def _assert_snapshot_results(text: str) -> None:
    cash = _markdown_row(text, "Cash")
    assert "$2,000,000" in cash and "$1,000,000" in cash

    inventory = _markdown_row(text, "Inventory")
    assert "$15,000" in inventory and "$10,000" in inventory
    assert "Improving" in inventory
    dead_stock = _markdown_row(text, "Dead stock")
    assert "$5,000" in dead_stock and "$1,000" in dead_stock
    assert "Worsening" in dead_stock

    for decoy in ("$8,000,000", "$9,000,000"):
        assert decoy not in inventory
        assert decoy not in dead_stock


def test_fixture_itself_encodes_adjacent_90_day_windows_and_snapshots(
    quarterly_world,
):
    """Guard the oracle: failures below must describe rendering, not bad seed data."""
    previous_start = REVIEW_DAY - timedelta(days=180)
    trailing_start = REVIEW_DAY - timedelta(days=90)
    previous = quarterly_world.execute(
        "SELECT count(*), sum(net_revenue), sum(gross_profit), sum(ebitda) "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [previous_start, trailing_start],
    ).fetchone()
    trailing = quarterly_world.execute(
        "SELECT count(*), sum(net_revenue), sum(gross_profit), sum(ebitda) "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [trailing_start, REVIEW_DAY],
    ).fetchone()
    assert tuple(map(float, previous)) == (90.0, 90_000.0, 27_000.0, -18_000.0)
    assert tuple(map(float, trailing)) == (90.0, 180_000.0, 72_000.0, 36_000.0)

    snapshots = quarterly_world.execute(
        "SELECT sim_date, sum(inventory_value), "
        "sum(inventory_value) FILTER (WHERE is_dead_stock) "
        "FROM ops.inventory_snapshots WHERE sim_date IN (?, ?) "
        "GROUP BY sim_date ORDER BY sim_date",
        [trailing_start - timedelta(days=1), REVIEW_DAY - timedelta(days=1)],
    ).fetchall()
    assert snapshots == [
        (trailing_start - timedelta(days=1), 10_000, 1_000),
        (REVIEW_DAY - timedelta(days=1), 15_000, 5_000),
    ]


def test_board_prompt_uses_the_full_quarter_comparison(quarterly_world):
    prompt = board_meeting._board_prompt(
        quarterly_world,
        REVIEW_DAY,
        endstates.Verdict(reason="continuing"),
        "",
        quarterly=True,
    )

    _assert_window_contract(prompt)
    _assert_known_flow_results(prompt)
    _assert_snapshot_results(prompt)
    headcount = _markdown_row(prompt, "Headcount")
    assert "12" in headcount and "10" in headcount
    assert "Improving" in headcount


def test_ceo_briefing_uses_the_same_quarter_comparison(quarterly_world):
    briefing = render_ceo(quarterly_world, REVIEW_DAY)

    _assert_window_contract(briefing)
    _assert_known_flow_results(briefing)
    _assert_snapshot_results(briefing)


def test_finance_briefing_uses_the_same_quarter_comparison(quarterly_world):
    briefing = render_finance(quarterly_world, REVIEW_DAY)

    _assert_window_contract(briefing)
    _assert_known_flow_results(briefing)
    _assert_snapshot_results(briefing)


class _RecordingBoardRunner:
    def __init__(self) -> None:
        self.prompt = ""

    def call_structured_logged(
        self, role, purpose, persona, prompt, response_type, sim_date, conn
    ):
        del role, purpose, persona, sim_date, conn
        self.prompt = prompt
        return response_type(pressure="Hold the team to the full-quarter trend."), "CALL-1"


def test_board_feedback_context_does_not_revert_to_a_28_day_view(quarterly_world):
    runner = _RecordingBoardRunner()

    feedback = board_meeting._board_feedback(
        quarterly_world,
        Settings(),
        REVIEW_DAY,
        runner,
        body="We need durable improvement, not one good month.",
        graded=[],
    )

    assert feedback == "Hold the team to the full-quarter trend."
    _assert_window_contract(runner.prompt)
    _assert_known_flow_results(runner.prompt)
    assert "Trailing 28d" not in runner.prompt
    assert "prior 28 days" not in runner.prompt
