"""An accepted facility is borrowing capacity, not a cash transfer.

Approval used to book an immediate full drawdown, so a company holding tens of
millions in cash could accept nine facilities, take $39M it never needed, and let
the interest dominate its P&L. These tests fix the shape of the corrected
lifecycle: a commitment originates undrawn, the closing fee is still paid, draws
are demand-driven and capped by the borrowing base, interest follows the drawn
balance, and history recorded under the old model stays valid.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world

from agentic_company.agents import negotiation, preflight, weekly_actions
from agentic_company.agents.dm_schemas import LoanTerms
from agentic_company.agents.schemas import (
    FinancePolicyPlan,
    LoanRequest,
    PrincipalPrepayment,
)
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine import finance as finance_engine
from agentic_company.engine import financing as financing_engine
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import audit, loan_pricing
from agentic_company.erp import financing as financing_erp
from agentic_company.simulation import run_tick
from agentic_company.state import read_state

START_DATE = date(2026, 3, 2)
WARMUP_DAYS = 20
COMMITMENT = 5_000_000.0
RATE = 0.115


def _world(tmp_path, name: str) -> tuple:
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, START_DATE)
    run_tick(conn, WARMUP_DAYS, echo_sanity=False)
    return conn, START_DATE + timedelta(days=WARMUP_DAYS)


def _context(conn, day: date, *, min_cash_buffer: float | None = None):
    state = read_state(conn)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))
    if min_cash_buffer is not None:
        ctx.params = ctx.params.model_copy(
            update={
                "finance": ctx.params.finance.model_copy(
                    update={"min_cash_buffer": min_cash_buffer}
                )
            }
        )
    return ctx


def _commit_facility(
    conn,
    day: date,
    *,
    facility_id: str = "FAC-DM-COMMITMENT",
    principal: float = COMMITMENT,
    fee: float = 0.0,
    term_months: int = 36,
) -> financing_erp.CommandResult:
    return financing_erp.commit_facility(
        conn,
        financing_erp.CommitFacility(
            command_id=f"NEG-{facility_id}",
            sim_date=day,
            decision_id=f"DEC-{facility_id}",
            approved=True,
            requested_amount=principal,
            facility_id=facility_id,
            facility_type="term_loan",
            lender="Anchor Commercial Bank",
            principal=principal,
            interest_rate=RATE,
            term_months=term_months,
            actor_id="anchor_commercial_bank",
            fee=fee,
            covenants=(
                "Availability is the lesser of the commitment and 80% of "
                "eligible receivables plus 50% of eligible inventory."
            ),
        ),
    )


def _borrowing_base(conn, day: date) -> float:
    """The covenant's own arithmetic, restated independently of the engine."""
    receivables = conn.execute(
        "SELECT coalesce(sum(amount - coalesce(amount_paid, 0) "
        "                   - coalesce(amount_credited, 0)), 0)::DOUBLE "
        "FROM finance.ar_invoices "
        "WHERE coalesce(status, 'open') IN ('open', 'partially_paid') "
        "  AND amount - coalesce(amount_paid, 0) - coalesce(amount_credited, 0) > 0 "
        "  AND coalesce(due_date, ?) >= ?",
        [day, day - timedelta(days=90)],
    ).fetchone()[0]
    inventory = conn.execute(
        "SELECT coalesce(sum(inventory_value), 0)::DOUBLE "
        "FROM ops.inventory_snapshots WHERE sim_date = "
        "(SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?)",
        [day],
    ).fetchone()[0]
    return round(0.80 * float(receivables) + 0.50 * float(inventory), 2)


# ---------------------------------------------------------------- origination


def test_an_accepted_facility_moves_no_cash_and_only_charges_the_fee(tmp_path):
    conn, day = _world(tmp_path, "origination.duckdb")
    result = _commit_facility(conn, day, fee=75_000.0)
    assert result.applied
    assert result.proceeds == pytest.approx(0.0)

    ctx = _context(conn, day)
    financing_engine.run_day(ctx)
    ctx.ledger.flush(conn)

    assert ctx.metrics.get("facility_funded") is None
    assert ctx.metrics["facility_origination_fee"] == pytest.approx(75_000.0)
    assert ctx.ledger.cash_delta == pytest.approx(-75_000.0)
    assert conn.execute(
        "SELECT drawn_amount::DOUBLE, outstanding_balance::DOUBLE, "
        "       committed_amount::DOUBLE "
        "FROM finance.debt_facilities WHERE facility_id = 'FAC-DM-COMMITMENT'"
    ).fetchone() == (0.0, 0.0, COMMITMENT)
    conn.close()


def test_the_origination_fee_is_charged_once(tmp_path):
    conn, day = _world(tmp_path, "fee-once.duckdb")
    _commit_facility(conn, day, fee=75_000.0)
    for offset in (0, 1):
        ctx = _context(conn, day + timedelta(days=offset))
        financing_engine.run_day(ctx)
        ctx.ledger.flush(conn)

    assert conn.execute(
        "SELECT count(*), round(coalesce(sum(debit), 0), 2) FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_origination' AND account_code = '6600'"
    ).fetchone() == (1, pytest.approx(75_000.0))
    conn.close()


# ---------------------------------------------------------------- draws


def test_a_cash_shortfall_draws_only_what_the_borrowing_base_supports(tmp_path):
    """The gate that made the run's worst draw impossible.

    One raise took $4.925M against a borrowing base of $169,899 — twenty-nine
    times its own collateral — because acceptance funded the whole principal and
    nothing tested availability. Here the shortfall asks for far more than the
    base carries and gets exactly the base.
    """
    conn, day = _world(tmp_path, "draw.duckdb")
    _commit_facility(conn, day)
    base = _borrowing_base(conn, day)
    assert 0 < base < COMMITMENT, "the base has to be the binding constraint here"

    # A buffer this far above the cash on hand is a genuine shortfall the
    # revolver cannot cover on its own.
    ctx = _context(conn, day, min_cash_buffer=30_000_000.0)
    financing_engine.run_day(ctx)
    ctx.ledger.flush(conn)

    assert ctx.metrics["facility_draw"] == pytest.approx(base)
    assert conn.execute(
        "SELECT round(drawn_amount, 2)::DOUBLE, round(outstanding_balance, 2)::DOUBLE "
        "FROM finance.debt_facilities WHERE facility_id = 'FAC-DM-COMMITMENT'"
    ).fetchone() == (pytest.approx(base), pytest.approx(base))
    assert conn.execute(
        "SELECT account_code, round(debit, 2)::DOUBLE, round(credit, 2)::DOUBLE "
        "FROM finance.gl_entries WHERE ref_type = 'debt_facility_draw' "
        "ORDER BY account_code",
    ).fetchall() == [
        ("1000", pytest.approx(base), 0.0),
        ("2500", 0.0, pytest.approx(base)),
    ]
    assert any(
        "borrowing base or commitment exhausted" in warning
        for warning in ctx.tick.warnings
    ), "an uncovered shortfall has to be visible"
    # The commitment still has room. What stopped the draw was the collateral,
    # which is the test the $4.925M-against-$169,899 draw never faced.
    assert conn.execute(
        "SELECT (committed_amount - drawn_amount)::DOUBLE "
        "FROM finance.debt_facilities WHERE facility_id = 'FAC-DM-COMMITMENT'"
    ).fetchone()[0] > 0
    conn.close()


def test_a_company_with_cover_never_draws(tmp_path):
    conn, day = _world(tmp_path, "no-draw.duckdb")
    _commit_facility(conn, day)

    ctx = _context(conn, day)
    financing_engine.run_day(ctx)
    ctx.ledger.flush(conn)

    assert "facility_draw" not in ctx.metrics
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries WHERE ref_type = 'debt_facility_draw'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT drawn_amount FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-DM-COMMITMENT'"
    ).fetchone()[0] == 0
    conn.close()


def test_a_second_draw_the_same_day_is_not_posted_twice(tmp_path):
    conn, day = _world(tmp_path, "draw-idempotent.duckdb")
    _commit_facility(conn, day)

    first = _context(conn, day, min_cash_buffer=30_000_000.0)
    financing_engine.run_day(first)
    first.ledger.flush(conn)
    drawn = conn.execute(
        "SELECT drawn_amount FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-DM-COMMITMENT'"
    ).fetchone()[0]

    second = _context(conn, day, min_cash_buffer=30_000_000.0)
    financing_engine.run_day(second)
    second.ledger.flush(conn)

    assert "facility_draw" not in second.metrics
    assert conn.execute(
        "SELECT drawn_amount FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-DM-COMMITMENT'"
    ).fetchone()[0] == drawn
    conn.close()


# ---------------------------------------------------------------- interest


def test_an_undrawn_commitment_cannot_draw_on_its_maturity_date(tmp_path):
    """Money borrowed on the day the loan is due is not a loan.

    `expire_matured_facilities` only expires maturity dates strictly before
    today, and availability accepted dates equal to today. An undrawn commitment
    therefore carried no balance for `_amortize_facilities` to call due, then
    drew on its own maturity date and closed the day active with brand-new
    principal on a facility that had just expired.
    """
    conn, day = _world(tmp_path, "maturity-draw.duckdb")
    _commit_facility(conn, day)
    conn.execute(
        "UPDATE finance.debt_facilities SET maturity_date = ? "
        "WHERE facility_id = 'FAC-DM-COMMITMENT'",
        [day],
    )

    ctx = _context(conn, day, min_cash_buffer=30_000_000.0)
    financing_engine.run_day(ctx)
    ctx.ledger.flush(conn)

    assert "facility_draw" not in ctx.metrics
    assert _outstanding(conn, "FAC-DM-COMMITMENT") == pytest.approx(0.0)
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries WHERE ref_type = 'debt_facility_draw'"
    ).fetchone()[0] == 0
    conn.close()


def _pin_supplier_terms(
    conn,
    *,
    moq: int,
    deposit_pct: float,
    unit_cost: float,
) -> tuple[str, str]:
    """Fix one SKU's purchasing terms so a deposit expectation is exact.

    Both the quote and the supplier record are written, so the expected number
    does not depend on which one the release path's coalesce actually finds.
    """
    sku, supplier_id = conn.execute(
        "SELECT sku, primary_supplier_id FROM catalog.skus "
        "WHERE primary_supplier_id IS NOT NULL ORDER BY sku LIMIT 1"
    ).fetchone()
    conn.execute(
        "UPDATE catalog.suppliers SET moq_units = ?, deposit_pct = ? "
        "WHERE supplier_id = ?",
        [moq, deposit_pct, supplier_id],
    )
    conn.execute(
        "UPDATE catalog.sku_supplier_terms SET moq_units = ?, deposit_pct = ?, "
        "unit_cost = ? WHERE sku = ? AND supplier_id = ?",
        [moq, deposit_pct, unit_cost, sku, supplier_id],
    )
    conn.execute(
        "UPDATE catalog.skus SET unit_cost = ? WHERE sku = ?", [unit_cost, sku]
    )
    return sku, supplier_id


def _approve_request(
    conn,
    day: date,
    *,
    sku: str,
    supplier_id: str,
    qty: int,
    unit_cost: float,
    freight: float,
    request_id: str = "POR-DEPOSIT-NEED",
) -> None:
    conn.execute(
        "INSERT INTO ops.po_requests (po_request_id, sim_date, sku, qty, "
        "supplier_id, freight_mode, est_unit_cost, est_freight_cost, "
        "est_total_cost, request_type, status) "
        "VALUES (?, ?, ?, ?, ?, 'air', ?, ?, ?, 'within_otb', 'approved')",
        [
            request_id,
            day,
            sku,
            qty,
            supplier_id,
            unit_cost,
            freight,
            round(unit_cost * qty + freight, 2),
        ],
    )


def test_the_deposit_need_uses_goods_cost_and_the_supplier_s_own_rate(tmp_path):
    """Size the need the way the release run will actually charge it.

    `release_approved_requests` charges the effective SKU/supplier deposit
    percentage against goods cost. Sizing the need off landed cost times the
    global rate inflates the ask for anything moving by air and underfunds any
    supplier whose own deposit runs above the default — two ways to draw debt
    against a number nobody is going to be billed.
    """
    conn, day = _world(tmp_path, "deposit-need.duckdb")
    supplier_rate = 0.45
    sku, supplier_id = _pin_supplier_terms(
        conn, moq=1, deposit_pct=supplier_rate, unit_cost=400.0
    )

    ctx = _context(conn, day)
    assert ctx.params.supplier(supplier_id).unit_cost_multiplier == 1.0
    before = financing_engine._operating_need(ctx)
    freight = 600_000.0
    _approve_request(
        conn,
        day,
        sku=sku,
        supplier_id=supplier_id,
        qty=1_000,
        unit_cost=400.0,
        freight=freight,
    )

    after = financing_engine._operating_need(ctx)

    goods = 400_000.0
    assert after - before == pytest.approx(round(goods * supplier_rate, 2), abs=0.01)
    global_rate = float(ctx.params.supply.deposit_pct)
    assert (goods + freight) * global_rate != pytest.approx(
        goods * supplier_rate
    ), "the fixture has to separate the two arithmetics for this to prove anything"
    conn.close()


def test_the_deposit_need_reserves_for_the_supplier_s_minimum_order(tmp_path):
    """A request approved below MOQ is bought as a full lot, so reserve one.

    `request_purchase` accepts any positive quantity while
    `release_approved_requests` buys `max(moq, requested_qty)`. Reserving against
    the raw quantity therefore left a one-unit request against a 2,000-unit
    minimum holding $3.88 back for a deposit that arrives asking $7,752.
    """
    conn, day = _world(tmp_path, "deposit-moq.duckdb")
    moq = 2_000
    unit_cost = 12.92
    deposit_pct = 0.30
    sku, supplier_id = _pin_supplier_terms(
        conn, moq=moq, deposit_pct=deposit_pct, unit_cost=unit_cost
    )

    ctx = _context(conn, day)
    assert ctx.params.supplier(supplier_id).unit_cost_multiplier == 1.0
    before = financing_engine._operating_need(ctx)
    _approve_request(
        conn,
        day,
        sku=sku,
        supplier_id=supplier_id,
        qty=1,
        unit_cost=unit_cost,
        freight=250.0,
    )

    after = financing_engine._operating_need(ctx)

    reserved = after - before
    assert reserved == pytest.approx(7_752.00, abs=0.01)
    assert reserved != pytest.approx(
        round(unit_cost * 1 * deposit_pct, 2), abs=0.01
    ), "reserving against the raw request quantity is the defect"
    conn.close()


def test_interest_accrues_on_the_drawn_balance_only(tmp_path):
    conn, day = _world(tmp_path, "interest.duckdb")
    _commit_facility(conn, day)

    # Nothing else on the balance sheet moves between the two accruals, so the
    # whole difference between them is the interest on the drawn million.
    undrawn_ctx = _context(conn, day)
    finance_engine._accrue_interest(undrawn_ctx)
    undrawn_ctx.ledger.flush(conn)

    conn.execute(
        "UPDATE finance.debt_facilities "
        "SET drawn_amount = 1000000, outstanding_balance = 1000000 "
        "WHERE facility_id = 'FAC-DM-COMMITMENT'"
    )
    drawn_ctx = _context(conn, day + timedelta(days=1))
    finance_engine._accrue_interest(drawn_ctx)
    drawn_ctx.ledger.flush(conn)

    accruals = [
        float(row[0])
        for row in conn.execute(
            "SELECT debit FROM finance.gl_entries WHERE ref_type = 'interest' "
            "AND account_code = '7100' AND sim_date >= ? ORDER BY sim_date",
            [day],
        ).fetchall()
    ]
    assert len(accruals) == 2
    rate = RATE + undrawn_ctx.params.macro.interest_rate_delta
    assert accruals[1] - accruals[0] == pytest.approx(
        1_000_000.0 * rate / 365.0, abs=0.02
    )
    conn.close()


# ---------------------------------------------------------------- amortization


def _draw_in_full(conn, facility_id: str, amount: float) -> None:
    conn.execute(
        "UPDATE finance.debt_facilities SET drawn_amount = ?, "
        "outstanding_balance = ? WHERE facility_id = ?",
        [amount, amount, facility_id],
    )


def _outstanding(conn, facility_id: str) -> float:
    return float(
        conn.execute(
            "SELECT outstanding_balance::DOUBLE FROM finance.debt_facilities "
            "WHERE facility_id = ?",
            [facility_id],
        ).fetchone()[0]
    )


def _principal_paid(conn, facility_id: str, day: date) -> float:
    row = conn.execute(
        "SELECT coalesce(sum(debit), 0)::DOUBLE FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_principal' AND ref_id = ?",
        [f"{facility_id}-{day:%Y%m%d}"],
    ).fetchone()
    return round(float(row[0]), 2)


def test_a_drawn_term_facility_repays_level_principal_and_costs_less_each_month(
    tmp_path,
):
    """$5M over 48 months leaves at about $104K a month, and the interest falls.

    This is the cash-flow shape the facility never had: money in once, principal
    out every month, and an interest bill that shrinks because the balance it is
    charged on is shrinking.
    """
    conn, day = _world(tmp_path, "amortize.duckdb")
    _commit_facility(conn, day, principal=5_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 5_000_000.0)

    payments: list[float] = []
    balances: list[float] = []
    interest: list[float] = []
    for month in (4, 5, 6):
        month_start = date(day.year, month, 1)
        ctx = _context(conn, month_start)
        financing_engine._amortize_facilities(ctx)
        finance_engine._accrue_interest(ctx)
        ctx.ledger.flush(conn)
        payments.append(_principal_paid(conn, "FAC-DM-COMMITMENT", month_start))
        balances.append(_outstanding(conn, "FAC-DM-COMMITMENT"))
        interest.append(
            float(
                conn.execute(
                    "SELECT coalesce(sum(debit), 0)::DOUBLE FROM finance.gl_entries "
                    "WHERE ref_type = 'interest' AND account_code = '7100' "
                    "AND sim_date = ?",
                    [month_start],
                ).fetchone()[0]
            )
        )

    assert payments == [pytest.approx(104_166.67, abs=0.01)] * 3
    assert balances == [
        pytest.approx(4_895_833.33, abs=0.01),
        pytest.approx(4_791_666.66, abs=0.01),
        pytest.approx(4_687_499.99, abs=0.01),
    ]
    assert interest[0] > interest[1] > interest[2] > 0
    conn.close()


def test_no_principal_is_billed_on_the_day_the_facility_signs(tmp_path):
    conn, _ = _world(tmp_path, "no-day-one-principal.duckdb")
    first_of_month = date(2026, 4, 1)
    _commit_facility(conn, first_of_month, principal=5_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 5_000_000.0)

    ctx = _context(conn, first_of_month)
    financing_engine._amortize_facilities(ctx)
    ctx.ledger.flush(conn)

    assert _principal_paid(conn, "FAC-DM-COMMITMENT", first_of_month) == 0.0
    assert _outstanding(conn, "FAC-DM-COMMITMENT") == pytest.approx(5_000_000.0)
    conn.close()


def test_whatever_is_left_at_maturity_comes_due_and_closes_the_facility(tmp_path):
    """A level schedule normally arrives at zero. A balloon still has to be paid."""
    conn, day = _world(tmp_path, "maturity.duckdb")
    _commit_facility(conn, day, principal=2_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 2_000_000.0)
    conn.execute(
        "UPDATE finance.debt_facilities SET maturity_date = ?, "
        "outstanding_balance = 400000 WHERE facility_id = 'FAC-DM-COMMITMENT'",
        [day + timedelta(days=1)],
    )

    ctx = _context(conn, day + timedelta(days=1))
    financing_engine._amortize_facilities(ctx)
    ctx.ledger.flush(conn)

    assert _principal_paid(
        conn, "FAC-DM-COMMITMENT", day + timedelta(days=1)
    ) == pytest.approx(400_000.0)
    assert conn.execute(
        "SELECT outstanding_balance::DOUBLE, status FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-DM-COMMITMENT'"
    ).fetchone() == (0.0, "repaid")
    conn.close()


def test_interest_follows_the_balance_left_after_a_repayment(tmp_path):
    """Draws and repayments share one definition of what is outstanding."""
    conn, day = _world(tmp_path, "interest-after-repayment.duckdb")
    _commit_facility(conn, day, principal=2_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 2_000_000.0)

    before = _context(conn, day)
    finance_engine._accrue_interest(before)
    before.ledger.flush(conn)

    month_start = date(day.year, day.month + 1, 1)
    repay_ctx = _context(conn, month_start)
    financing_engine._amortize_facilities(repay_ctx)
    finance_engine._accrue_interest(repay_ctx)
    repay_ctx.ledger.flush(conn)

    repaid = 2_000_000.0 - _outstanding(conn, "FAC-DM-COMMITMENT")
    assert repaid > 0
    accrued = [
        float(row[0])
        for row in conn.execute(
            "SELECT debit::DOUBLE FROM finance.gl_entries WHERE ref_type = 'interest' "
            "AND account_code = '7100' AND sim_date IN (?, ?) ORDER BY sim_date",
            [day, month_start],
        ).fetchall()
    ]
    rate = RATE + before.params.macro.interest_rate_delta
    # The whole difference is this facility's balance shrinking, plus the fixture
    # term loan's own repayment on the same month start.
    assert accrued[0] - accrued[1] >= repaid * rate / 365.0 - 0.02
    conn.close()


def test_a_run_across_two_month_starts_pays_down_the_term_loan(tmp_path):
    """The wiring, not the arithmetic: a plain tick services the debt.

    The company opens with a $4.5M term loan. Two month-ends later its balance
    has to be smaller and the cash statement has to show where the money went.
    """
    conn = init_db(tmp_path / "run.duckdb")
    seed_fixture_world(conn, START_DATE)
    opening = _outstanding(conn, "FAC-TERM-01")
    assert opening == pytest.approx(4_500_000.0)

    # 2026-03-02 through 2026-05-01 crosses the April and May payment dates.
    run_tick(conn, 61, echo_sanity=False)

    closing = _outstanding(conn, "FAC-TERM-01")
    assert closing < opening
    principal_paid = float(
        conn.execute(
            "SELECT coalesce(sum(debit), 0)::DOUBLE FROM finance.gl_entries "
            "WHERE ref_type = 'debt_facility_principal' "
            "  AND correlation_id = 'FAC-TERM-01'"
        ).fetchone()[0]
    )
    assert principal_paid == pytest.approx(opening - closing, abs=0.02)
    assert float(
        conn.execute(
            "SELECT coalesce(sum(cash_out_debt_service), 0)::DOUBLE "
            "FROM finance.cash_daily"
        ).fetchone()[0]
    ) <= -principal_paid
    conn.close()


# ---------------------------------------------------------------- pricing


def test_a_sofr_plus_ruling_lands_on_the_row_as_the_all_in_rate(tmp_path):
    conn, day = _world(tmp_path, "sofr.duckdb")

    negotiation._apply_loan_terms(
        conn,
        day,
        LoanTerms(
            approved=True,
            principal=3_000_000.0,
            interest_rate=0.075,
            term_months=48,
            origination_fee_pct=0.01,
            covenants=["No additional debt without lender consent."],
            narrative=(
                "The committee approves $3,000,000 for 48 months at SOFR plus "
                "7.50%, secured by the borrowing base."
            ),
        ),
        command_id="NEG-SOFR-TEST",
        decision_id="DEC-SOFR-TEST",
        requested_amount=3_000_000.0,
    )

    rate = float(
        conn.execute(
            "SELECT interest_rate FROM finance.debt_facilities "
            "WHERE facility_id = ?",
            [f"FAC-DM-{day:%Y%m%d}"],
        ).fetchone()[0]
    )
    assert rate == pytest.approx(loan_pricing.BENCHMARK_RATE + 0.075)
    conn.close()


# ---------------------------------------------------------------- prepayment


def _authorize_prepayment(
    conn,
    day: date,
    amount: float,
    *,
    facility_id: str = "FAC-DM-COMMITMENT",
    command_id: str = "TEST-001",
) -> financing_erp.PrepaymentResult:
    return financing_erp.authorize_prepayment(
        conn,
        financing_erp.AuthorizePrepayment(
            command_id=command_id,
            sim_date=day,
            decision_id=f"DEC-{day:%Y%m%d}-finance-policy",
            facility_id=facility_id,
            amount=amount,
            actor_id="finance",
        ),
    )


def test_an_authorized_prepayment_retires_principal_and_is_paid_once(tmp_path):
    conn, day = _world(tmp_path, "prepay.duckdb")
    _commit_facility(conn, day, principal=2_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 2_000_000.0)

    result = _authorize_prepayment(conn, day, 250_000.0)
    assert result.applied
    assert result.amount == pytest.approx(250_000.0)

    for _ in range(2):
        ctx = _context(conn, day)
        financing_engine.run_day(ctx)
        ctx.ledger.flush(conn)

    assert _outstanding(conn, "FAC-DM-COMMITMENT") == pytest.approx(1_750_000.0)
    assert conn.execute(
        "SELECT account_code, round(debit, 2)::DOUBLE, round(credit, 2)::DOUBLE "
        "FROM finance.gl_entries WHERE ref_type = 'debt_prepayment' "
        "ORDER BY account_code"
    ).fetchall() == [
        ("1000", 0.0, pytest.approx(250_000.0)),
        ("2500", pytest.approx(250_000.0), 0.0),
    ]
    conn.close()


def test_a_prepayment_capped_at_the_outstanding_balance(tmp_path):
    conn, day = _world(tmp_path, "prepay-capped.duckdb")
    _commit_facility(conn, day, principal=2_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 100_000.0)

    result = _authorize_prepayment(conn, day, 900_000.0)

    assert result.applied
    assert result.amount == pytest.approx(100_000.0)
    conn.close()


def test_a_prepayment_that_would_breach_the_cash_buffer_is_refused(tmp_path):
    conn, day = _world(tmp_path, "prepay-refused.duckdb")
    _commit_facility(conn, day, principal=20_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 20_000_000.0)

    cash = float(
        conn.execute(
            "SELECT closing_cash::DOUBLE FROM finance.cash_daily "
            "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
            [day],
        ).fetchone()[0]
    )
    result = _authorize_prepayment(conn, day, cash + 1_000_000.0)

    assert not result.applied
    assert result.reason_code is financing_erp.PrepaymentReasonCode.BELOW_CASH_BUFFER
    assert conn.execute(
        "SELECT count(*) FROM finance.debt_prepayments"
    ).fetchone()[0] == 0

    ctx = _context(conn, day)
    financing_engine.run_day(ctx)
    ctx.ledger.flush(conn)
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries WHERE ref_type = 'debt_prepayment'"
    ).fetchone()[0] == 0
    conn.close()


def test_a_finance_plan_prepayment_reaches_the_ledger(tmp_path):
    """The whole lever: a plan field, an authorization, and cash out the door."""
    conn, day = _world(tmp_path, "prepay-plan.duckdb")
    _commit_facility(conn, day, principal=2_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 2_000_000.0)

    weekly_actions.apply_finance_policy(
        conn,
        day,
        FinancePolicyPlan(
            rationale="Idle borrowed cash is costing us the coupon.",
            memo_summary="Retiring part of the term facility.",
            principal_prepayments=[
                PrincipalPrepayment(
                    facility_id="FAC-DM-COMMITMENT",
                    amount=400_000.0,
                    reason="We are paying 11.5% to hold money we do not need.",
                )
            ],
        ),
        settings=Settings(),
    )

    ctx = _context(conn, day)
    financing_engine.run_day(ctx)
    ctx.ledger.flush(conn)

    assert _outstanding(conn, "FAC-DM-COMMITMENT") == pytest.approx(1_600_000.0)
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE event_type = ?",
        [financing_erp.PREPAYMENT_EVENT_TYPE],
    ).fetchone() == ("accepted", "applied")
    conn.close()


def test_two_prepayments_on_one_facility_cannot_overpay_it(tmp_path):
    """Two authorizations are two payments against one balance, not two balances.

    `principal_prepayments` takes a list, and nothing stops two lines naming the
    same facility. Each was capped against the balance as it stood when the
    payment queue was read, so two $100,000 asks against a $100,000 balance each
    calculated a full payment: $200,000 of debt debits against $100,000 of debt.
    """
    conn, day = _world(tmp_path, "prepay-duplicate.duckdb")
    _commit_facility(conn, day, principal=2_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 100_000.0)

    first = _authorize_prepayment(conn, day, 100_000.0, command_id="DUP-001")
    second = _authorize_prepayment(conn, day, 100_000.0, command_id="DUP-002")
    assert first.applied and second.applied

    ctx = _context(conn, day)
    financing_engine.run_day(ctx)
    ctx.ledger.flush(conn)

    assert _outstanding(conn, "FAC-DM-COMMITMENT") == pytest.approx(0.0)
    assert float(
        conn.execute(
            "SELECT coalesce(sum(debit), 0)::DOUBLE FROM finance.gl_entries "
            "WHERE ref_type = 'debt_prepayment'"
        ).fetchone()[0]
    ) == pytest.approx(100_000.0), "the ledger cannot retire more than was owed"
    assert any(
        "nothing remains outstanding" in warning for warning in ctx.tick.warnings
    ), "an authorization the balance had already absorbed has to be visible"
    conn.close()


def test_a_reused_prepayment_command_id_with_a_different_ask_is_refused(tmp_path):
    """Command ids are date plus ordinal, so a changed plan can reuse one.

    Accepting the collision reported the new ask as authorized while the durable
    row and its event still described the old one.
    """
    conn, day = _world(tmp_path, "prepay-collision.duckdb")
    _commit_facility(conn, day, principal=2_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 2_000_000.0)

    assert _authorize_prepayment(conn, day, 100_000.0, command_id="C-001").applied
    with pytest.raises(ValueError, match="collision"):
        _authorize_prepayment(conn, day, 250_000.0, command_id="C-001")

    assert float(
        conn.execute(
            "SELECT amount::DOUBLE FROM finance.debt_prepayments "
            "WHERE prepayment_id = 'PREPAY-C-001'"
        ).fetchone()[0]
    ) == pytest.approx(100_000.0)
    # The identical command is still a replay, which is what keeps a re-run day
    # from tripping over its own authorizations.
    again = _authorize_prepayment(conn, day, 100_000.0, command_id="C-001")
    assert again.applied and not again.changed
    assert again.amount == pytest.approx(100_000.0)
    conn.close()


@pytest.mark.parametrize(
    "amount",
    [float("nan"), float("inf"), float("-inf"), -1_000.0, 0.0],
    ids=["nan", "inf", "negative-inf", "negative", "zero"],
)
def test_an_unusable_prepayment_amount_is_refused_not_raised(tmp_path, amount):
    """A malformed ask has a reason code, so it must not leave as an exception.

    `_canonical_json` refuses non-finite floats, so fingerprinting the raw value
    took NaN and both infinities out through `ValueError` before the rejection
    event could be written — the amount escaped the ERP boundary through the one
    path built to classify it.
    """
    conn, day = _world(tmp_path, "prepay-unusable.duckdb")
    _commit_facility(conn, day, principal=2_000_000.0, term_months=48)
    _draw_in_full(conn, "FAC-DM-COMMITMENT", 2_000_000.0)

    result = _authorize_prepayment(conn, day, amount, command_id="BAD-001")

    assert not result.applied
    assert result.reason_code is financing_erp.PrepaymentReasonCode.INVALID_AMOUNT
    assert result.amount == pytest.approx(0.0)
    assert conn.execute(
        "SELECT count(*) FROM finance.debt_prepayments"
    ).fetchone()[0] == 0
    assert _outstanding(conn, "FAC-DM-COMMITMENT") == pytest.approx(2_000_000.0)
    # The rejection is on the record, which is the half the crash swallowed.
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_id = 'EVT-FINANCE-PREPAY-BAD-001' AND outcome = 'rejected'"
    ).fetchone()[0] == 1
    conn.close()


def test_two_malformed_asks_on_one_command_id_are_still_a_collision(tmp_path):
    """NaN and Infinity must not fingerprint alike just because neither is a number."""
    conn, day = _world(tmp_path, "prepay-unusable-collide.duckdb")
    _commit_facility(conn, day, principal=2_000_000.0, term_months=48)

    assert not _authorize_prepayment(
        conn, day, float("nan"), command_id="BAD-002"
    ).applied
    with pytest.raises(ValueError, match="collision"):
        _authorize_prepayment(conn, day, float("inf"), command_id="BAD-002")
    conn.close()


def test_a_prepayment_against_an_unknown_facility_is_rejected(tmp_path):
    conn, day = _world(tmp_path, "prepay-unknown.duckdb")

    result = _authorize_prepayment(conn, day, 10_000.0, facility_id="FAC-NOPE")

    assert not result.applied
    assert result.reason_code is financing_erp.PrepaymentReasonCode.UNKNOWN_FACILITY
    conn.close()


def test_the_revolver_cannot_be_prepaid_by_hand(tmp_path):
    """It is swept every close, and its utilization lives in two columns at once."""
    conn, day = _world(tmp_path, "prepay-revolver.duckdb")
    conn.execute(
        "UPDATE finance.debt_facilities SET drawn_amount = 1000000, "
        "outstanding_balance = 1000000 WHERE facility_id = 'FAC-REV-01'"
    )

    result = _authorize_prepayment(conn, day, 500_000.0, facility_id="FAC-REV-01")

    assert not result.applied
    assert result.reason_code is financing_erp.PrepaymentReasonCode.NOT_PREPAYABLE
    assert conn.execute(
        "SELECT drawn_amount::DOUBLE, outstanding_balance::DOUBLE "
        "FROM finance.debt_facilities WHERE facility_id = 'FAC-REV-01'"
    ).fetchone() == (1_000_000.0, 1_000_000.0)
    conn.close()


# ---------------------------------------------------------------- old history


def test_a_legacy_fully_drawn_facility_stays_valid_and_undrawable(tmp_path):
    """A checkpoint written before commitments must still load and audit clean.

    The row shape is the old one — `committed_amount` NULL, `drawn_amount` equal
    to the funded proceeds — and its acceptance event carries a fingerprint of
    the old payload, written out here rather than borrowed from the module so
    the compatibility promise is stated independently.
    """
    conn, day = _world(tmp_path, "legacy.duckdb")
    origination = day - timedelta(days=30)
    maturity = origination + timedelta(days=1095)
    conn.execute(
        "INSERT INTO finance.debt_facilities (facility_id, lender, facility_type, "
        "principal, interest_rate, origination_date, maturity_date, drawn_amount, "
        "outstanding_balance, covenant_notes, status) "
        "VALUES ('FAC-DM-LEGACY', 'Anchor Commercial Bank', 'term_loan', 2000000, "
        "?, ?, ?, 1970000, 2000000, 'Legacy terms.', 'active')",
        [RATE, origination, maturity],
    )
    legacy_fingerprint = financing_erp._fingerprint(
        {
            "facility_id": "FAC-DM-LEGACY",
            "lender": "Anchor Commercial Bank",
            "facility_type": "term_loan",
            "principal": 2_000_000.0,
            "interest_rate": RATE,
            "origination_date": origination.isoformat(),
            "maturity_date": maturity.isoformat(),
            "drawn_amount": 1_970_000.0,
            "covenant_notes": "Legacy terms.",
        }
    )
    audit.record_event(
        conn,
        event_id="EVT-FINANCE-LOAN-LEGACY",
        sim_date=origination,
        workflow=financing_erp.WORKFLOW,
        event_type=financing_erp.EVENT_TYPE,
        actor_type="counterparty",
        actor_id="anchor_commercial_bank",
        causation_type="agent_decision",
        causation_id="DEC-LEGACY",
        correlation_id="DEC-LEGACY",
        document_type="debt_facility",
        document_id="FAC-DM-LEGACY",
        to_status="active",
        outcome="accepted",
        reason_code="applied",
        detail={"facility_fingerprint": legacy_fingerprint},
    )

    financing_erp.assert_consistent(conn)

    ctx = _context(conn, day, min_cash_buffer=30_000_000.0)
    financing_engine.run_day(ctx)
    ctx.ledger.flush(conn)

    assert "facility_draw" not in ctx.metrics
    assert conn.execute(
        "SELECT drawn_amount FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-DM-LEGACY'"
    ).fetchone()[0] == 1_970_000
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_draw' AND correlation_id = 'FAC-DM-LEGACY'"
    ).fetchone()[0] == 0, "a facility funded in full has nothing left to draw"
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_origination' AND ref_id = 'FAC-DM-LEGACY'"
    ).fetchone()[0] == 0, "the old model expensed its fee inside the funding journal"
    financing_erp.assert_consistent(conn)
    conn.close()


# ---------------------------------------------------------------- the raise gate


def test_a_raise_far_above_need_is_routed_as_a_warning(tmp_path):
    conn, day = _world(tmp_path, "raise-warning.duckdb")
    plan = FinancePolicyPlan(
        rationale="Fund the season.",
        memo_summary="Asking the bank for a term facility.",
        loan_request=LoanRequest(
            amount=2_500_000.0,
            purpose="fund the Q4 inventory build",
            requested_term_months=36,
        ),
    )

    result = preflight.preflight_plan(conn, Settings(), day, "finance", plan)

    codes = [item.code for item in result.diagnostics]
    assert "financing_request_above_need" in codes
    assert result.ok, "the ask is a warning, not a contradiction to repair"
    diagnostic = next(
        item for item in result.diagnostics
        if item.code == "financing_request_above_need"
    )
    assert diagnostic.evidence["liquidity_months_of_burn"] > 6.0
    assert diagnostic.evidence["justified"] is False
    conn.close()


def test_a_justified_raise_above_need_carries_no_warning(tmp_path):
    conn, day = _world(tmp_path, "raise-justified.duckdb")
    plan = FinancePolicyPlan(
        rationale="Fund the season.",
        memo_summary="Asking the bank for a term facility.",
        loan_request=LoanRequest(
            amount=2_500_000.0,
            purpose="fund the Q4 inventory build",
            requested_term_months=36,
            surplus_liquidity_justification=(
                "September and October commit $4.1M of deposits and balances "
                "against $3.6M of cash, and the wholesale collections behind "
                "that build do not land until November."
            ),
        ),
    )

    result = preflight.preflight_plan(conn, Settings(), day, "finance", plan)

    diagnostic = next(
        item for item in result.diagnostics
        if item.code == "financing_request_above_need"
    )
    assert diagnostic.evidence["justified"] is True
    conn.close()
