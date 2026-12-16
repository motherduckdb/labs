"""Cash events the agent layer negotiates but cannot post itself.

The LLM phases run at the top of a sim-day, before the day's `DayContext` and
its `Ledger` exist. A negotiated loan, a rescue package, tooling capex committed
against a supplier quote, and a DM cash windfall all have to land in the general
ledger *inside* the day so `cash_daily.net_change` still reconciles against GL
cash movement. So the agent layer writes the *commitment* — a facility row, a
capex row, a `dm_events` row — and this module turns commitments dated today
into journals.

Idempotency is by GL lookup rather than a status flag: a commitment is funded
only if no journal already references it. Eligible commitments remain payable
after their effective date, so a surviving document whose original funding
journal was interrupted heals on the next tick. Prefix and event-type filters
keep genesis history and the fixture opening balance sheet out of this path.
"""

from __future__ import annotations

import json
from datetime import timedelta

from agentic_company.engine import finance
from agentic_company.engine.context import DayContext
from agentic_company.engine.simtime import is_month_start
from agentic_company.erp import purchasing_defaults
from agentic_company.erp import financing as financing_erp

# Only commitments the agent layer created are funded here. Genesis and the test
# fixture write their own opening balance sheet and must never be touched.
DM_FACILITY_PREFIXES = ("FAC-DM-", "FAC-RESCUE-")
PLATFORM_CAPEX_PREFIX = "CPX-PLT-"

# How far ahead a draw looks. Long enough to fund the obligations already dated
# against the company, short enough that borrowing still tracks a real need.
DRAW_NEED_HORIZON_DAYS = 14

# The borrowing base every asset-based facility in this world is written
# against: the covenant prose on the facility rows says "the lesser of the
# commitment and 80% of eligible receivables plus 50% of eligible inventory".
BORROWING_BASE_RECEIVABLE_RATE = 0.80
BORROWING_BASE_INVENTORY_RATE = 0.50
# A receivable this far past due is not collateral a lender will advance against.
RECEIVABLE_ELIGIBILITY_DAYS_PAST_DUE = 90
# Below this a draw is noise: the interest and the journal cost more than the
# cash is worth.
MINIMUM_DRAW = 1_000.0


# Where the credit side of a funding lands, by facility type.
_CREDIT_ACCOUNT = {
    "equity": "3000",       # Common Stock — an equity rescue is not borrowing
    "revolver": "2510",
}
_DEFAULT_CREDIT_ACCOUNT = "2500"  # Long-Term Debt

# A windfall is operating relief — a settlement, rebate, or grant — not money
# the company borrowed or raised, so it gets its own inflow line instead of
# polluting `cash_in_financing`.
_DEFAULT_WINDFALL_BUCKET = "cash_in_windfall"

# Where a windfall's credit lands, by kind. Splitting these out is what lets a
# reader attribute a month's below-the-line income instead of seeing one lump.
#
# `cost_rebate` is deliberately not other income: a freight or demurrage rebate
# reverses an expense the company already booked, so it credits the contra-opex
# account and stays *inside* EBITDA. Booking it below the line made EBITDA look
# worse than the business was while net income jumped for no visible reason.
_WINDFALL_ACCOUNT = {
    "cost_rebate": "6321",
    "grant": "8100",
    "settlement": "8200",
}
_DEFAULT_WINDFALL_ACCOUNT = "8000"


def run_day(ctx: DayContext) -> None:
    _fund_facilities(ctx)
    # Debt service comes out before the draw test runs. Scheduled principal is a
    # dated obligation like any bill, so the shortfall that decides whether to
    # borrow has to be measured against cash that has already paid it.
    _amortize_facilities(ctx)
    _pay_authorized_prepayments(ctx)
    _draw_committed_facilities(ctx)
    _fund_platform_capex(ctx)
    _book_windfalls(ctx)


# ---------------------------------------------------------------- debt & equity


def _fund_facilities(ctx: DayContext) -> None:
    """Settle the commitments the DM-bank agreed to this morning.

    Two shapes land here. A facility that settles at signing — an equity
    subscription, a rescue bridge — moves its cash today: `outstanding_balance`
    is what the company owes, `drawn_amount` is the cash it receives, and the
    gap between them is the origination fee, expensed on the day rather than
    amortised so the fee shows up in G&A on the funding date.

    A *commitment* facility (`committed_amount` set, nothing drawn) moves no cash
    at all. All that happens at signing is the closing fee, which is owed whether
    or not the company ever borrows; the borrowing itself is
    :func:`_draw_committed_facilities`, driven by need.
    """
    placeholders = " OR ".join(["facility_id LIKE ?"] * len(DM_FACILITY_PREFIXES))
    rows = ctx.conn.execute(
        f"""
        SELECT facility_id, facility_type, coalesce(principal, 0),
               coalesce(drawn_amount, 0), lender, committed_amount,
               coalesce(origination_fee, 0)
        FROM finance.debt_facilities
        WHERE origination_date <= ?
          AND (coalesce(drawn_amount, 0) > 0 OR committed_amount IS NOT NULL)
          AND ({placeholders})
          AND NOT EXISTS (
              SELECT 1 FROM finance.gl_entries g
              WHERE g.ref_type IN (
                        'debt_facility_funding', 'debt_facility_origination'
                    )
                AND g.ref_id = finance.debt_facilities.facility_id
          )
        ORDER BY facility_id
        """,
        [ctx.sim_date, *[f"{p}%" for p in DM_FACILITY_PREFIXES]],
    ).fetchall()

    for (
        facility_id,
        facility_type,
        principal,
        proceeds,
        lender,
        committed,
        origination_fee,
    ) in rows:
        principal = float(principal or 0.0)
        if committed is not None:
            _book_origination_fee(
                ctx,
                facility_id=facility_id,
                facility_type=facility_type,
                lender=lender,
                committed=float(committed or 0.0),
                fee=round(float(origination_fee or 0.0), 2),
            )
            continue
        if _already_posted(ctx, "debt_facility_funding", facility_id):
            continue
        proceeds = round(float(proceeds or 0.0), 2)
        fee = round(max(0.0, principal - proceeds), 2)
        credit_account = _CREDIT_ACCOUNT.get(facility_type or "", _DEFAULT_CREDIT_ACCOUNT)

        lines = [("1000", proceeds), (credit_account, -round(principal, 2))]
        if fee > 0:
            lines.append(("6600", fee))
        ctx.ledger.post(
            "facility_funding",
            lines,
            memo=f"{facility_type or 'facility'} drawdown from {lender or 'the bank'}",
            ref_type="debt_facility_funding",
            ref_id=facility_id,
            cash_bucket="cash_in_financing",
            causation_type="schedule",
            causation_id=facility_id,
            correlation_id=facility_id,
        )
        ctx.metrics["facility_funded"] = ctx.metrics.get("facility_funded", 0.0) + proceeds


def _book_origination_fee(
    ctx: DayContext,
    *,
    facility_id: str,
    facility_type: str | None,
    lender: str | None,
    committed: float,
    fee: float,
) -> None:
    """Pay the closing cost on a facility the company has not drawn.

    The fee is the price of the commitment, so it is due at signing even though
    no money has moved the other way. A zero-fee commitment posts nothing.
    """
    if fee <= 0 or _already_posted(ctx, "debt_facility_origination", facility_id):
        return
    ctx.ledger.post(
        "facility_origination",
        [("6600", fee), ("1000", -fee)],
        memo=(
            f"origination fee on {committed:,.0f} {facility_type or 'facility'} "
            f"commitment from {lender or 'the bank'}"
        ),
        ref_type="debt_facility_origination",
        ref_id=facility_id,
        cash_bucket="cash_out_debt_service",
        causation_type="schedule",
        causation_id=facility_id,
        correlation_id=facility_id,
    )
    ctx.metrics["facility_origination_fee"] = (
        ctx.metrics.get("facility_origination_fee", 0.0) + fee
    )


# ---------------------------------------------------------------- debt service


def _amortize_facilities(ctx: DayContext) -> None:
    """Repay scheduled principal, and whatever is left standing at maturity.

    Term debt used to be interest-only forever: a facility drew its money, the
    balance sat there for the life of the run, and maturity only withdrew the
    right to borrow more. So the cash statement showed a company that could take
    on debt and never feel it repaid. Now principal leaves monthly, on the same
    month-start cadence as `finance._pay_accrued_interest`, and the balance the
    interest accrues on shrinks with it.

    Two payments can fall due. The scheduled one, level principal over the
    payments that remain, and the balloon: on the maturity date the whole
    remaining balance is due whether or not the schedule got there, which for a
    level schedule is normally nothing left to pay.
    """
    rows = ctx.conn.execute(
        f"""
        SELECT facility_id, facility_type, coalesce(outstanding_balance, 0)::DOUBLE,
               maturity_date, committed_amount, coalesce(drawn_amount, 0)::DOUBLE,
               origination_date
        FROM finance.debt_facilities
        WHERE facility_type IN ({_amortizing_placeholders()})
          AND coalesce(status, 'active') NOT IN ('repaid', 'closed', 'cancelled')
          AND coalesce(outstanding_balance, 0) > 0
        ORDER BY facility_id
        """,
        sorted(financing_erp.AMORTIZING_FACILITY_TYPES),
    ).fetchall()

    for facility_id, kind, outstanding, maturity, committed, drawn, opened in rows:
        matured = maturity is not None and maturity <= ctx.sim_date
        # No loan bills principal on the day it funds, and this runs after
        # `_fund_facilities`, so a facility signed on the first of the month
        # would otherwise be amortised before its money had finished arriving.
        signed_today = opened is not None and opened >= ctx.sim_date
        if matured:
            payment = round(float(outstanding), 2)
            memo = f"balloon repayment of {facility_id} at maturity"
        elif is_month_start(ctx.sim_date) and not signed_today:
            payment = financing_erp.scheduled_principal_payment(
                float(outstanding), ctx.sim_date, maturity
            )
            memo = f"scheduled principal repayment on {facility_id}"
        else:
            continue
        if payment < 0.01:
            continue
        _post_principal_repayment(
            ctx,
            facility_id=facility_id,
            facility_type=kind,
            outstanding=float(outstanding),
            committed=committed,
            drawn=float(drawn),
            matured=matured,
            payment=payment,
            journal="facility_amortization",
            ref_type="debt_facility_principal",
            ref_id=f"{facility_id}-{ctx.sim_date:%Y%m%d}",
            memo=memo,
            metric="facility_principal_repaid",
        )


def _pay_authorized_prepayments(ctx: DayContext) -> None:
    """Execute the early paydowns Finance authorized today.

    The ERP already refused an ask it could not afford against this morning's
    cash. What it could not know is what the rest of the day did to that cash, so
    the payment is trimmed to what is still above the buffer here and the
    shortfall is reported rather than quietly overdrawn.

    The facility is read again for each authorization rather than joined into the
    queue. `principal_prepayments` is a list and nothing stops two lines naming
    one facility, so each was capped against the balance as it stood before any
    of them paid: two $100,000 asks against $100,000 of debt each calculated a
    full payment and the ledger retired twice what was owed.
    """
    queue = ctx.conn.execute(
        """
        SELECT prepayment_id, facility_id, coalesce(amount, 0)::DOUBLE
        FROM finance.debt_prepayments
        WHERE sim_date = ?
        ORDER BY prepayment_id
        """,
        [ctx.sim_date],
    ).fetchall()

    for prepayment_id, facility_id, authorized in queue:
        if _already_posted(ctx, "debt_prepayment", prepayment_id):
            continue
        facility = ctx.conn.execute(
            """
            SELECT facility_type, coalesce(outstanding_balance, 0)::DOUBLE,
                   maturity_date, committed_amount,
                   coalesce(drawn_amount, 0)::DOUBLE, coalesce(status, 'active')
            FROM finance.debt_facilities WHERE facility_id = ?
            """,
            [facility_id],
        ).fetchone()
        if facility is None:
            continue
        kind, outstanding, maturity, committed, drawn, status = facility
        if status in finance.SETTLED_FACILITY_STATUSES:
            continue
        if float(outstanding) <= 0:
            ctx.tick.warnings.append(
                f"{ctx.sim_date}: prepayment {prepayment_id} of "
                f"{float(authorized):,.0f} on {facility_id} was not made — "
                "nothing remains outstanding"
            )
            continue
        cash_now = ctx.opening_cash + ctx.ledger.cash_delta
        affordable = max(0.0, cash_now - ctx.params.finance.min_cash_buffer)
        payment = round(min(float(authorized), float(outstanding), affordable), 2)
        if payment < 0.01:
            ctx.tick.warnings.append(
                f"{ctx.sim_date}: prepayment {prepayment_id} of "
                f"{float(authorized):,.0f} on {facility_id} was not made — cash "
                f"{cash_now:,.0f} leaves nothing above the buffer"
            )
            continue
        if payment < round(float(authorized), 2) - 0.01:
            ctx.tick.warnings.append(
                f"{ctx.sim_date}: prepayment {prepayment_id} on {facility_id} was "
                f"trimmed from {float(authorized):,.0f} to {payment:,.0f} by cash "
                "on hand above the buffer"
            )
        _post_principal_repayment(
            ctx,
            facility_id=facility_id,
            facility_type=kind,
            outstanding=float(outstanding),
            committed=committed,
            drawn=float(drawn),
            matured=maturity is not None and maturity <= ctx.sim_date,
            payment=payment,
            journal="facility_prepayment",
            ref_type="debt_prepayment",
            ref_id=prepayment_id,
            memo=f"voluntary prepayment of principal on {facility_id}",
            metric="facility_prepaid",
        )


def _post_principal_repayment(
    ctx: DayContext,
    *,
    facility_id: str,
    facility_type: str | None,
    outstanding: float,
    committed: object,
    drawn: float,
    matured: bool,
    payment: float,
    journal: str,
    ref_type: str,
    ref_id: str,
    memo: str,
    metric: str,
) -> None:
    """One principal payment: cash out, liability down, facility closed if done."""
    if _already_posted(ctx, ref_type, ref_id):
        return
    debit_account = _CREDIT_ACCOUNT.get(
        facility_type or "", _DEFAULT_CREDIT_ACCOUNT
    )
    ctx.ledger.post(
        journal,
        [(debit_account, payment), ("1000", -payment)],
        memo=memo,
        ref_type=ref_type,
        ref_id=ref_id,
        cash_bucket="cash_out_debt_service",
        causation_type="schedule",
        causation_id=ref_id,
        correlation_id=facility_id,
    )
    remaining = round(outstanding - payment, 2)
    # A facility with commitment left to draw stays open even at a zero balance:
    # the company borrowed, repaid, and still holds the right to borrow again up
    # to what it has not yet drawn. One that is fully drawn, or past maturity, is
    # finished once the balance is gone.
    fully_drawn = committed is None or float(committed) - drawn <= 0.01
    if remaining <= 0.01 and (fully_drawn or matured):
        ctx.conn.execute(
            "UPDATE finance.debt_facilities SET outstanding_balance = 0, "
            "status = 'repaid' WHERE facility_id = ?",
            [facility_id],
        )
    else:
        ctx.conn.execute(
            "UPDATE finance.debt_facilities SET outstanding_balance = ? "
            "WHERE facility_id = ?",
            [max(0.0, remaining), facility_id],
        )
    ctx.metrics[metric] = ctx.metrics.get(metric, 0.0) + payment


def _amortizing_placeholders() -> str:
    return ", ".join("?" * len(financing_erp.AMORTIZING_FACILITY_TYPES))


# ---------------------------------------------------------------- draws


def _draw_committed_facilities(ctx: DayContext) -> None:
    """Borrow against an open commitment, but only for money the company needs.

    An approved facility used to book as an immediate full drawdown, which meant
    a company holding tens of millions in cash could pile on term debt it never
    used and pay interest on all of it. A real facility does not work that way:
    the commitment sits there, and each draw is a request tested against
    availability — the lesser of what is left of the commitment and what the
    borrowing base supports.

    So the draw is demand-driven, in the same spirit as the revolver top-up in
    `finance._manage_revolver`: fund the shortfall between cash on hand and the
    obligations already dated against the company, and only after the cheaper
    revolver headroom is accounted for. A company with cover draws nothing.
    """
    facilities = ctx.conn.execute(
        """
        SELECT facility_id, facility_type,
               coalesce(committed_amount, 0), coalesce(drawn_amount, 0),
               coalesce(outstanding_balance, 0)
        FROM finance.debt_facilities
        WHERE committed_amount IS NOT NULL
          AND coalesce(status, 'active') = 'active'
          -- Strictly before maturity. `finance.expire_matured_facilities` only
          -- withdraws availability the day *after* maturity, and an undrawn
          -- commitment carries no balance for `_amortize_facilities` to call
          -- due, so a date-equal predicate let a facility borrow on the very
          -- day its principal came due and close the day owing the draw.
          AND (maturity_date IS NULL OR maturity_date > ?)
          AND coalesce(committed_amount, 0) - coalesce(drawn_amount, 0) > 0
        ORDER BY facility_id
        """,
        [ctx.sim_date],
    ).fetchall()
    if not facilities:
        return

    need = _operating_need(ctx)
    cash_now = ctx.opening_cash + ctx.ledger.cash_delta
    limit, revolver_drawn = finance.revolver_capacity(ctx)
    revolver_headroom = max(0.0, limit - revolver_drawn)
    shortfall = round(need - cash_now - revolver_headroom, 2)
    if shortfall < MINIMUM_DRAW:
        return

    base_room = max(0.0, _borrowing_base(ctx) - _borrowed_against_base(ctx))
    for facility_id, facility_type, committed, drawn, outstanding in facilities:
        if shortfall < MINIMUM_DRAW:
            break
        draw_id = f"{facility_id}-{ctx.sim_date:%Y%m%d}"
        if _already_posted(ctx, "debt_facility_draw", draw_id):
            continue
        available = min(
            float(committed) - float(drawn),
            base_room,
        )
        draw = round(min(available, shortfall), 2)
        if draw < MINIMUM_DRAW:
            continue
        credit_account = _CREDIT_ACCOUNT.get(
            facility_type or "", _DEFAULT_CREDIT_ACCOUNT
        )
        ctx.ledger.post(
            "facility_draw",
            [("1000", draw), (credit_account, -draw)],
            memo=f"draw on {facility_id} to fund committed obligations",
            ref_type="debt_facility_draw",
            ref_id=draw_id,
            cash_bucket="cash_in_financing",
            causation_type="liquidity_policy",
            causation_id=f"FACILITY-DRAW-POLICY-{ctx.sim_date:%Y%m%d}",
            correlation_id=facility_id,
        )
        ctx.conn.execute(
            "UPDATE finance.debt_facilities SET drawn_amount = ?, "
            "outstanding_balance = ? WHERE facility_id = ?",
            [
                round(float(drawn) + draw, 2),
                round(float(outstanding) + draw, 2),
                facility_id,
            ],
        )
        shortfall = round(shortfall - draw, 2)
        base_room = round(base_room - draw, 2)
        ctx.metrics["facility_draw"] = ctx.metrics.get("facility_draw", 0.0) + draw

    if shortfall >= MINIMUM_DRAW:
        ctx.tick.warnings.append(
            f"{ctx.sim_date}: committed facilities could not cover a "
            f"{shortfall:,.0f} shortfall — borrowing base or commitment exhausted"
        )


def _operating_need(ctx: DayContext) -> float:
    """Cash the company has to have: the buffer plus what is already committed.

    Three things count. Bills already dated inside the horizon. The deposits on
    purchase requests somebody has already approved, which is authority to spend
    and the reason a facility gets arranged before the deposit run. And the
    horizon's operating burn, because payroll arrives whether or not anyone
    decides anything. Inventory nobody has approved does not count: a facility
    funds obligations, not ambitions.

    Each deposit is sized the way `procure_to_pay.release_approved_requests` will
    actually charge it, which means mirroring three of its choices. Its rate is
    the SKU quote's deposit percentage, or the supplier's, before the global
    default. Its basis is the goods subtotal — `est_total_cost` is landed, so
    billing against it drew debt for freight nobody takes a deposit on. And it
    buys `max(moq, requested_qty)`: a request approved below its supplier's
    minimum gets lifted to one full lot at release, so reserving against the raw
    request quantity left a one-unit ask reserving a few dollars against a
    thousands-of-dollars deposit.
    """
    horizon_end = ctx.sim_date + timedelta(days=DRAW_NEED_HORIZON_DAYS)
    due = ctx.conn.execute(
        """
        SELECT coalesce(sum(amount - coalesce(amount_paid, 0)), 0)::DOUBLE
        FROM finance.ap_bills
        WHERE coalesce(status, 'open') IN ('open', 'partially_paid')
          AND amount - coalesce(amount_paid, 0) > 0
          AND coalesce(due_date, ?) <= ?
        """,
        [ctx.sim_date, horizon_end],
    ).fetchone()
    pending = ctx.conn.execute(
        """
        SELECT r.supplier_id, coalesce(r.qty, 0),
               coalesce(t.moq_units, s.moq_units, ?),
               coalesce(t.unit_cost, k.unit_cost, r.est_unit_cost, 0)::DOUBLE,
               coalesce(t.deposit_pct, s.deposit_pct, ?)::DOUBLE
        FROM ops.po_requests r
        LEFT JOIN catalog.suppliers s ON s.supplier_id = r.supplier_id
        LEFT JOIN catalog.skus k ON k.sku = r.sku
        LEFT JOIN catalog.sku_supplier_terms t
          ON t.sku = r.sku AND t.supplier_id = r.supplier_id
         AND t.status = 'active' AND t.effective_date <= ?
        WHERE r.status = 'approved' AND r.po_id IS NULL
        """,
        [
            purchasing_defaults.DEFAULT_MOQ_UNITS,
            float(ctx.params.supply.deposit_pct),
            ctx.sim_date,
        ],
    ).fetchall()
    deposits = 0.0
    for supplier_id, requested_qty, moq, quoted_cost, deposit_pct in pending:
        units = max(int(moq or 0), int(requested_qty or 0))
        overlay = ctx.params.supplier(supplier_id or "")
        unit_cost = round(float(quoted_cost) * overlay.unit_cost_multiplier, 2)
        deposits += round(round(unit_cost * units, 2) * float(deposit_pct), 2)
    burn = ctx.conn.execute(
        """
        SELECT coalesce(operating_burn_weekly, 0)::DOUBLE
        FROM finance.kpi_daily WHERE sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [ctx.sim_date],
    ).fetchone()
    horizon_burn = (
        float(burn[0] or 0.0) * DRAW_NEED_HORIZON_DAYS / 7.0 if burn else 0.0
    )
    return round(
        ctx.params.finance.min_cash_buffer
        + float(due[0] or 0.0)
        + deposits
        + horizon_burn,
        2,
    )


def _borrowing_base(ctx: DayContext) -> float:
    """What the collateral supports: 80% of eligible AR, 50% of inventory cost."""
    receivables = ctx.conn.execute(
        """
        SELECT coalesce(sum(
                   amount - coalesce(amount_paid, 0) - coalesce(amount_credited, 0)
               ), 0)::DOUBLE
        FROM finance.ar_invoices
        WHERE coalesce(status, 'open') IN ('open', 'partially_paid')
          AND amount - coalesce(amount_paid, 0) - coalesce(amount_credited, 0) > 0
          AND coalesce(due_date, ?) >= ?
        """,
        [
            ctx.sim_date,
            ctx.sim_date - timedelta(days=RECEIVABLE_ELIGIBILITY_DAYS_PAST_DUE),
        ],
    ).fetchone()
    inventory = ctx.conn.execute(
        """
        SELECT coalesce(sum(inventory_value), 0)::DOUBLE
        FROM ops.inventory_snapshots
        WHERE sim_date = (
            SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?
        )
        """,
        [ctx.sim_date],
    ).fetchone()
    return round(
        BORROWING_BASE_RECEIVABLE_RATE * float(receivables[0] or 0.0)
        + BORROWING_BASE_INVENTORY_RATE * float(inventory[0] or 0.0),
        2,
    )


def _borrowed_against_base(ctx: DayContext) -> float:
    """Borrowings the base is already carrying, so it is not lent twice.

    The balance still owed, not the lifetime draws: collateral secures what is
    outstanding, so principal the company has repaid releases base room again
    even though it can never be re-borrowed against the same commitment.
    """
    row = ctx.conn.execute(
        "SELECT coalesce(sum(outstanding_balance), 0)::DOUBLE "
        "FROM finance.debt_facilities "
        "WHERE committed_amount IS NOT NULL "
        "  AND coalesce(status, 'active') NOT IN ('repaid', 'closed', 'cancelled')"
    ).fetchone()
    return round(float(row[0] or 0.0), 2)


# ---------------------------------------------------------------- tooling capex


def _fund_platform_capex(ctx: DayContext) -> None:
    """Pay for tooling committed against a negotiated supplier quote."""
    rows = ctx.conn.execute(
        "SELECT capex_id, coalesce(amount, 0), description FROM finance.capex "
        "WHERE capitalized_date <= ? AND capex_id LIKE ? "
        "AND NOT EXISTS (SELECT 1 FROM finance.gl_entries g "
        "                WHERE g.ref_type = 'capex' "
        "                  AND g.ref_id = finance.capex.capex_id) "
        "ORDER BY capex_id",
        [ctx.sim_date, f"{PLATFORM_CAPEX_PREFIX}%"],
    ).fetchall()

    for capex_id, amount, description in rows:
        amount = round(float(amount or 0.0), 2)
        if amount <= 0 or _already_posted(ctx, "capex", capex_id):
            continue
        ctx.ledger.post(
            "tooling_capex",
            [("1500", amount), ("1000", -amount)],
            memo=description or "new platform tooling",
            ref_type="capex",
            ref_id=capex_id,
            cash_bucket="cash_out_capex",
            causation_type="schedule",
            causation_id=capex_id,
            correlation_id=capex_id,
        )
        ctx.metrics["tooling_capex"] = ctx.metrics.get("tooling_capex", 0.0) + amount


# ---------------------------------------------------------------- DM windfalls


def _book_windfalls(ctx: DayContext) -> None:
    """A cash-shaped DM gift such as a settlement or grant."""
    rows = ctx.conn.execute(
        "SELECT event_id, payload FROM ground_truth.dm_events "
        "WHERE event_type = 'windfall' AND start_date <= ? "
        "AND json_extract_string(payload, '$.kind') "
        "    IS DISTINCT FROM 'one_time_order' "
        "AND NOT EXISTS (SELECT 1 FROM finance.gl_entries g "
        "                WHERE g.ref_type = 'dm_windfall' "
        "                  AND g.ref_id = ground_truth.dm_events.event_id) "
        "ORDER BY event_id",
        [ctx.sim_date],
    ).fetchall()

    for event_id, payload_json in rows:
        payload = json.loads(payload_json) if payload_json else {}
        amount = round(float(payload.get("amount_usd") or 0.0), 2)
        if amount <= 0 or _already_posted(ctx, "dm_windfall", event_id):
            continue
        kind = str(payload.get("kind") or "")
        credit_account = _WINDFALL_ACCOUNT.get(kind, _DEFAULT_WINDFALL_ACCOUNT)
        ctx.ledger.post(
            f"dm_windfall_{kind or 'other'}",
            [("1000", amount), (credit_account, -amount)],
            memo=payload.get("narrative") or f"windfall ({kind or 'unspecified'})",
            ref_type="dm_windfall",
            ref_id=event_id,
            cash_bucket=_DEFAULT_WINDFALL_BUCKET,
            causation_type="dm_event",
            causation_id=event_id,
            correlation_id=event_id,
        )
        ctx.metrics["windfall"] = ctx.metrics.get("windfall", 0.0) + amount


# ---------------------------------------------------------------- shared


def _already_posted(ctx: DayContext, ref_type: str, ref_id: str) -> bool:
    row = ctx.conn.execute(
        "SELECT 1 FROM finance.gl_entries WHERE ref_type = ? AND ref_id = ? LIMIT 1",
        [ref_type, ref_id],
    ).fetchone()
    return row is not None


__all__ = ["run_day"]
