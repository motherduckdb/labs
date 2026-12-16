"""How a run ends.

Four endings, evaluated at every quarter boundary:

    ipo               eight consecutive quarters of trailing-twelve-month
                      revenue growth, sustained profitability, and a balance
                      sheet a banker would take public
    pe_acquired       eight consecutive quarters of TTM revenue decline — the
                      business is terminal and somebody buys it for the cash
                      flows
    bankrupt          cash and credit exhausted, the DM-bank declines to rescue
                      it, and the company spends its last six weeks laying
                      people off and liquidating stock
    continuing_as_is  the seven-year horizon arrives with none of the above

**Everything is measured on trailing twelve months, not quarter-on-quarter.** A
consumer-products business does 35% of its year in Q4; a QoQ growth test would
declare every Q1 a collapse and every Q4 a triumph. TTM at each quarter end is
seasonality-neutral, which means eight consecutive TTM increases really is two
years of the business getting bigger, and eight decreases really is terminal
decline rather than a hard comp.

Insolvency is checked weekly rather than quarterly. Cash exhaustion is not a
quarterly-reporting event — a company that runs out of money in week three of a
quarter does not get to keep trading until the quarter closes because that is
when the evaluator happens to run.

The quarter boundary is also the board meeting: the CEO writes a minute, the
board answers it, and last quarter's department targets are graded for real
money. That is conducted by :mod:`board_meeting` and re-exported here, because
this module is what convenes it — every quarter while the run continues, and
once more on the way out whatever the ending turns out to be.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Sequence

import duckdb

from agentic_company.agents import negotiation
from agentic_company.agents.base import AgentRunner, handle_agent_failure
from agentic_company.agents.schemas import RescuePackage
from agentic_company.board_meeting import BoardFeedback, BoardMemo, write_board_memo
from agentic_company.config import Settings
from agentic_company.db.bulk import insert_rows
from agentic_company.endstate_clock import (
    HORIZON_YEARS,
    horizon_end,
    sim_start_date,
)
from agentic_company.endstate_equity import ownership_retained_pct
from agentic_company.engine.simtime import fiscal_quarter
from agentic_company.erp import financing, procure_to_pay
from agentic_company.state import (
    append_run_log,
    read_state,
    write_state,
)

# ---------------------------------------------------------------- thresholds

# A quarter counts as data only if the engine actually ran most of it; a
# genesis backfill that starts mid-quarter would otherwise read as a collapse.
MIN_QUARTER_DAYS = 80

# IPO. Eight quarters of ≥2% TTM growth compounds to roughly +17% over two
# years — modest in isolation, hard to sustain without a break. Profitability
# and liquidity are tested on the state of the business now, not its history:
# an underwriter cares whether it can take *this* company public.
IPO_GROWTH_QUARTERS = 8
IPO_MIN_TTM_GROWTH = 0.02
IPO_PROFITABLE_QUARTERS = 4
IPO_MIN_TTM_EBITDA_MARGIN = 0.08
IPO_MAX_NET_LEVERAGE = 3.0
IPO_MIN_CASH_MULTIPLE = 2.0  # of the policy minimum cash buffer

# PE buyout. The 1% tolerance means a quarter that is genuinely flat does not
# extend a decline streak — the streak has to be real erosion.
PE_DECLINE_QUARTERS = 8
PE_DECLINE_TOLERANCE = 0.01

# Insolvency: cash below zero with the revolver effectively fully drawn, for
# five consecutive days. One day is a timing artefact of a big deposit going
# out; five is a company that cannot pay its bills.
INSOLVENCY_DAYS = 5
INSOLVENCY_REVOLVER_UTILIZATION = 0.995

# Wind-down. Long enough for Finance and the CEO to make real decisions on the
# way out and for those decisions to show up in the data; short enough that the
# run does not limp.
WIND_DOWN_WEEKS = 6
# Cumulative share of the workforce gone by the end of each wind-down week.
WIND_DOWN_LAYOFF_RAMP = (0.20, 0.40, 0.55, 0.70, 0.85, 1.00)
WIND_DOWN_LIQUIDATION_DISCOUNT = 0.60

DEFAULT_MIN_CASH_BUFFER = 750_000.0

ENDINGS = ("ipo", "pe_acquired", "bankrupt", "continuing_as_is")


@dataclass
class Quarter:
    start: date
    revenue: float
    ebitda: float
    days: int
    ttm_revenue: float | None = None
    ttm_ebitda: float | None = None


@dataclass
class Verdict:
    """`ending` is None when the run continues. `insolvent` is a trigger, not an
    ending — the caller has to let the bank rule on a rescue first."""

    ending: str | None = None
    insolvent: bool = False
    reason: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)


# ================================================================ detection


def evaluate(
    conn: duckdb.DuckDBPyConnection, settings: Settings, sim_date: date
) -> Verdict:
    """Detect an ending from the data alone. No LLM, no side effects."""
    if is_insolvent(conn, sim_date):
        return Verdict(
            insolvent=True,
            reason="cash and credit are exhausted",
            metrics=_liquidity(conn, sim_date),
        )

    quarters = quarterly_series(conn, sim_date)
    growth = growth_streak(quarters)
    decline = decline_streak(quarters)
    retained = ownership_retained_pct(conn)
    metrics: dict[str, Any] = {
        "quarters": len(quarters),
        "growth_streak": growth,
        "decline_streak": decline,
        "ownership_retained_pct": retained,
        "founder_payout_multiplier": retained,
    }

    ipo_ok, ipo_detail = _ipo_ready(conn, sim_date, quarters, growth)
    metrics.update(ipo_detail)
    if ipo_ok:
        return Verdict(
            ending="ipo",
            reason=(
                f"{growth} consecutive quarters of TTM revenue growth with a "
                f"{ipo_detail['ttm_ebitda_margin'] * 100:.1f}% TTM EBITDA margin and "
                "a balance sheet that will survive a roadshow"
            ),
            metrics=metrics,
        )

    if decline >= PE_DECLINE_QUARTERS:
        return Verdict(
            ending="pe_acquired",
            reason=(
                f"{decline} consecutive quarters of declining TTM revenue — the "
                "business is worth more to a buyer than to its owners"
            ),
            metrics=metrics,
        )

    horizon = horizon_end(conn)
    if horizon is not None and sim_date >= horizon:
        return Verdict(
            ending="continuing_as_is",
            reason=f"the {HORIZON_YEARS}-year horizon arrived on {horizon}",
            metrics=metrics,
        )

    return Verdict(reason="the run continues", metrics=metrics)


def quarterly_series(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> list[Quarter]:
    """Complete fiscal quarters, oldest first, each with its TTM aggregates."""
    rows = conn.execute(
        """
        SELECT date_trunc('quarter', sim_date)::DATE AS q,
               coalesce(sum(net_revenue), 0)::DOUBLE,
               coalesce(sum(ebitda), 0)::DOUBLE,
               count(*)
        FROM finance.pnl_daily WHERE sim_date < ?
        GROUP BY 1 ORDER BY 1
        """,
        [sim_date],
    ).fetchall()

    quarters = [
        Quarter(start=q, revenue=float(rev), ebitda=float(ebitda), days=int(days))
        for q, rev, ebitda, days in rows
        if int(days) >= MIN_QUARTER_DAYS and _quarter_is_complete(q, sim_date)
    ]
    for i, quarter in enumerate(quarters):
        if i < 3:
            continue
        window = quarters[i - 3 : i + 1]
        # A gap in the series (a quarter with too few days, dropped above)
        # would make a "TTM" that spans five quarters. Require contiguity.
        if not _contiguous(window):
            continue
        quarter.ttm_revenue = sum(q.revenue for q in window)
        quarter.ttm_ebitda = sum(q.ebitda for q in window)
    return quarters


def _quarter_is_complete(start: date, sim_date: date) -> bool:
    return _next_quarter(start) <= sim_date


def _next_quarter(start: date) -> date:
    month = start.month + 3
    year = start.year + (month - 1) // 12
    return date(year, (month - 1) % 12 + 1, 1)


def _contiguous(window: Sequence[Quarter]) -> bool:
    return all(
        _next_quarter(window[i].start) == window[i + 1].start
        for i in range(len(window) - 1)
    )


def growth_streak(quarters: Sequence[Quarter]) -> int:
    """How many quarters in a row TTM revenue has grown, counting back."""
    return _streak(quarters, lambda now, prior: now >= prior * (1.0 + IPO_MIN_TTM_GROWTH))


def decline_streak(quarters: Sequence[Quarter]) -> int:
    return _streak(quarters, lambda now, prior: now <= prior * (1.0 - PE_DECLINE_TOLERANCE))


def _streak(quarters: Sequence[Quarter], holds) -> int:
    streak = 0
    for i in range(len(quarters) - 1, 0, -1):
        now, prior = quarters[i].ttm_revenue, quarters[i - 1].ttm_revenue
        if now is None or prior is None or prior <= 0:
            break
        if not holds(now, prior):
            break
        streak += 1
    return streak


def _ipo_ready(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    quarters: Sequence[Quarter],
    growth: int,
) -> tuple[bool, dict[str, Any]]:
    latest = quarters[-1] if quarters else None
    ttm_revenue = latest.ttm_revenue if latest else None
    ttm_ebitda = latest.ttm_ebitda if latest else None
    margin = (ttm_ebitda / ttm_revenue) if (ttm_revenue and ttm_ebitda is not None and ttm_revenue > 0) else 0.0

    recent = quarters[-IPO_PROFITABLE_QUARTERS:] if quarters else []
    profitable = len(recent) == IPO_PROFITABLE_QUARTERS and all(q.ebitda > 0 for q in recent)

    liq = _liquidity(conn, sim_date)
    buffer_ = min_cash_buffer(conn, sim_date)
    net_debt = liq["debt"] - liq["cash"]
    leverage = (net_debt / ttm_ebitda) if (ttm_ebitda and ttm_ebitda > 0) else 99.0
    # Reported, not gated: companies go public with a drawn line and repay it
    # from the proceeds. Net leverage is what an underwriter prices.
    revolver_utilization = (
        liq["revolver_drawn"] / liq["revolver_limit"] if liq["revolver_limit"] > 0 else 0.0
    )

    detail = {
        "ttm_revenue": ttm_revenue or 0.0,
        "ttm_ebitda": ttm_ebitda or 0.0,
        "ttm_ebitda_margin": margin,
        "profitable_quarters": profitable,
        "net_leverage": leverage,
        "revolver_utilization": revolver_utilization,
        "cash": liq["cash"],
    }
    ready = (
        growth >= IPO_GROWTH_QUARTERS
        and profitable
        and margin >= IPO_MIN_TTM_EBITDA_MARGIN
        and leverage <= IPO_MAX_NET_LEVERAGE
        and liq["cash"] >= buffer_ * IPO_MIN_CASH_MULTIPLE
    )
    return ready, detail


def is_insolvent(conn: duckdb.DuckDBPyConnection, sim_date: date) -> bool:
    """Cash below zero with the line fully drawn, five days running."""
    rows = conn.execute(
        "SELECT closing_cash, credit_line_limit, credit_line_drawn FROM finance.cash_daily "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT ?",
        [sim_date, INSOLVENCY_DAYS],
    ).fetchall()
    if len(rows) < INSOLVENCY_DAYS:
        return False
    for cash, limit, drawn in rows:
        limit = float(limit or 0.0)
        if float(cash or 0.0) >= 0:
            return False
        if limit > 0 and float(drawn or 0.0) < limit * INSOLVENCY_REVOLVER_UTILIZATION:
            return False
    return True


def _liquidity(conn: duckdb.DuckDBPyConnection, sim_date: date) -> dict[str, float]:
    row = conn.execute(
        "SELECT closing_cash, credit_line_limit, credit_line_drawn, available_liquidity "
        "FROM finance.cash_daily WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone() or (0, 0, 0, 0)
    debt = conn.execute(
        "SELECT coalesce(sum(outstanding_balance), 0) FROM finance.debt_facilities "
        "WHERE coalesce(status, 'active') = 'active'"
    ).fetchone()[0]
    return {
        "cash": float(row[0] or 0.0),
        "revolver_limit": float(row[1] or 0.0),
        "revolver_drawn": float(row[2] or 0.0),
        "liquidity": float(row[3] or 0.0),
        "debt": float(debt or 0.0),
    }


def min_cash_buffer(conn: duckdb.DuckDBPyConnection, sim_date: date) -> float:
    row = conn.execute(
        "SELECT value FROM ground_truth.params_daily WHERE param_path = "
        "'finance.min_cash_buffer' AND sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return float(row[0]) if row and row[0] else DEFAULT_MIN_CASH_BUFFER


# ================================================================ quarterly turn


def run_quarterly_check(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> Verdict:
    """The quarterly evaluation, plus the CEO's board memo either way."""
    try:
        verdict = evaluate(conn, settings, sim_date)
    except Exception as exc:
        handle_agent_failure(
            settings,
            conn,
            sim_date,
            "endstates",
            "quarterly_evaluation",
            exc,
            degraded_note="the end-state evaluation failed; the run continues",
        )
        return Verdict(reason="evaluation failed")

    append_run_log(
        conn, sim_date, "INFO", "endstates",
        f"{fiscal_quarter(sim_date)} end-state check: {verdict.ending or 'continuing'}",
        {"reason": verdict.reason, **{k: _plain(v) for k, v in verdict.metrics.items()}},
    )

    if verdict.insolvent:
        return handle_distress(conn, settings, sim_date, runner)
    if verdict.ending:
        finish(
            conn,
            settings,
            sim_date,
            runner,
            verdict.ending,
            verdict.reason,
            metrics=verdict.metrics,
        )
        return verdict

    write_board_memo(conn, settings, sim_date, runner, verdict=verdict, quarterly=True)
    return verdict


def run_weekly_distress_check(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> Verdict | None:
    """Insolvency does not wait for the quarter to close."""
    state = read_state(conn)
    if state is None or state.phase in ("ended", "winding_down"):
        return None
    try:
        if not is_insolvent(conn, sim_date):
            return None
    except Exception as exc:
        handle_agent_failure(
            settings,
            conn,
            sim_date,
            "endstates",
            "weekly_distress_check",
            exc,
            degraded_note="the weekly distress check failed; the run continues",
        )
        return None
    return handle_distress(conn, settings, sim_date, runner)


# ================================================================ distress


def handle_distress(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> Verdict:
    """Out of money. The bank gets one chance to save them, on its own terms."""
    liq = _liquidity(conn, sim_date)
    package = negotiate_rescue(conn, settings, sim_date, runner)

    if (
        package is not None
        and package.approved
        and package.facility_type != "none"
        and _apply_rescue(conn, sim_date, package)
    ):
        append_run_log(
            conn, sim_date, "INFO", "endstates",
            f"the bank rescued them with a {package.facility_type}",
            {
                "amount": package.amount,
                "rate": package.interest_rate,
                "dilution": package.equity_dilution_pct,
                "conditions": package.conditions[:8],
            },
        )
        return Verdict(
            insolvent=True,
            reason=f"rescued: {package.facility_type}",
            metrics={"rescue_amount": package.amount, **liq},
        )

    begin_wind_down(conn, settings, sim_date, runner, package=package)
    return Verdict(
        insolvent=True,
        reason="the bank declined to rescue them; wind-down has begun",
        metrics=liq,
    )


def negotiate_rescue(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> RescuePackage | None:
    liq = _liquidity(conn, sim_date)
    burn = conn.execute(
        "SELECT coalesce(sum(net_change), 0)::DOUBLE FROM finance.cash_daily "
        "WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=28), sim_date],
    ).fetchone()[0]
    pnl = conn.execute(
        "SELECT coalesce(sum(net_revenue), 0), coalesce(sum(ebitda), 0) "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=364), sim_date],
    ).fetchone() or (0, 0)
    # ORDER BY + LIMIT 1, not max(): see the note in `dm.difficulty_telemetry`.
    inventory = conn.execute(
        "SELECT coalesce(sum(inventory_value), 0) FROM ops.inventory_snapshots "
        "WHERE sim_date = (SELECT sim_date FROM ops.inventory_snapshots WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1)",
        [sim_date],
    ).fetchone()[0]

    company_brief = (
        f"# Emergency financing — {sim_date}\n"
        "You are out of money. Cash is "
        f"${liq['cash']:,.0f} and the revolver is ${liq['revolver_drawn']:,.0f} drawn of "
        f"${liq['revolver_limit']:,.0f}. There is nothing left to draw.\n\n"
        f"- Net cash change over the last 28 days: ${float(burn or 0):,.0f}.\n"
        f"- Trailing 12 months: revenue ${float(pnl[0] or 0):,.0f}, EBITDA "
        f"${float(pnl[1] or 0):,.0f}.\n"
        f"- Debt outstanding ${liq['debt']:,.0f}. Inventory at cost "
        f"${float(inventory or 0):,.0f}.\n\n"
        "This is the conversation where the company either survives or does not. "
        "Be honest about the hole, specific about what changes, and clear about "
        "what you can pledge.\n"
    )
    spec = negotiation.NegotiationSpec(
        negotiation_type="rescue",
        company_role="finance",
        counterparty="Anchor Commercial Bank special situations",
        counterparty_type="bank",
        ruling_model=RescuePackage,
        company_brief=company_brief,
        dm_brief=(
            f"{negotiation.safe_dm_brief(conn, sim_date, settings)}\n\n---\n"
            f"## They are insolvent and asking you to rescue them\n{company_brief}\n"
            "You are special situations, not relationship banking. You may save them "
            "on terms that hurt — a punitive rate, heavy dilution, a "
            "forbearance with conditions — or you may decide the business does not "
            "come back and decline. Both are legitimate. Decide on the numbers in "
            "front of you: is there a business here worth another dollar?"
        ),
        ask_instruction=(
            "Make the case for a rescue. Say how much, over what period, and "
            "what changes about the business that makes this the last time you "
            "ask.\n\n"
            # `asset_sale` is in the RescuePackage enum but is deliberately not
            # offered here: `_apply_rescue` below has no branch for it and
            # commits it as a `bridge_loan`. Restore this bullet once the
            # applier honours the disposal.
            "The bank can approve any one of these structures, and you may "
            "propose whichever serves the company best — you are not limited "
            "to a bridge:\n"
            "- `bridge_loan`: cash tomorrow, at whatever rate and conditions "
            "they set.\n"
            "- `equity`: cash tomorrow in exchange for dilution, which can be "
            "heavy.\n"
            "- `forbearance`: the bank books a facility that moves no cash and "
            "defers nothing. No payable, loan or covenant is held off. All it "
            "buys is the reprieve from wind-down itself — and because your "
            "cash position is unchanged, the insolvency test runs again next "
            "week and puts you right back in this room.\n"
            "Forbearance avoids dilution, but it is the structure that leaves "
            "the hole exactly as deep as it is now. Argue for the structure "
            "you actually want.\n\n"
            "The alternative you are choosing against is not the status quo. "
            "If the bank declines, or answers `none`, the company winds down: "
            f"{WIND_DOWN_WEEKS} weeks to close, layoffs ramping from "
            f"{WIND_DOWN_LAYOFF_RAMP[0]:.0%} of headcount in week 1 to "
            f"{WIND_DOWN_LAYOFF_RAMP[-1]:.0%} by week {WIND_DOWN_WEEKS}, and "
            "the entire inventory sold off at a "
            f"{WIND_DOWN_LIQUIDATION_DISCOUNT:.0%} closing-down markdown. "
            "Price your ask against that, not against surviving unchanged."
        ),
        counter_instruction=(
            "Tell them what a rescue actually costs. If you are inclined to decline, "
            "say why in a way they will remember."
        ),
        ruling_instruction=(
            "Issue your decision. Approving with `facility_type` 'bridge_loan' or "
            "'equity' puts cash in tomorrow at whatever price you set; 'forbearance' "
            "moves no cash and defers none of their obligations, so it spares them "
            "the wind-down and nothing else. Those three are the structures that "
            "book as written; price and condition the one you pick rather than "
            "reaching for a disposal. Setting "
            "`approved` false, or `facility_type` 'none', ends the company. Whatever "
            "you decide, the terms are visible in the data forever."
        ),
    )
    result = negotiation.run_negotiation(conn, settings, sim_date, runner, spec)
    return result.ruling if result is not None else None


def _apply_rescue(
    conn: duckdb.DuckDBPyConnection, sim_date: date, package: RescuePackage
) -> bool:
    """Punitive terms, visible in the data. Forbearance moves no cash."""
    conditions = "; ".join(package.conditions)
    if package.equity_dilution_pct:
        conditions = (
            f"{conditions} Equity dilution {package.equity_dilution_pct * 100:.1f}%."
        ).strip()

    facility_type = (
        "forbearance"
        if package.facility_type == "forbearance" or package.amount <= 0
        else ("equity" if package.facility_type == "equity" else "bridge_loan")
    )
    principal = 0.0 if facility_type == "forbearance" else package.amount
    result = financing.commit_facility(
        conn,
        financing.CommitFacility(
            command_id=f"RESCUE-{sim_date:%Y%m%d}",
            sim_date=sim_date,
            decision_id=f"RESCUE-{sim_date:%Y%m%d}",
            approved=package.approved,
            requested_amount=package.amount,
            facility_id=f"FAC-RESCUE-{sim_date:%Y%m%d}",
            facility_type=facility_type,
            lender="Anchor Commercial Bank special situations",
            principal=principal,
            interest_rate=package.interest_rate,
            term_months=12 if facility_type == "forbearance" else 18,
            actor_id="anchor_commercial_bank_special_situations",
            covenants=conditions or package.narrative[:500],
            # Equity and forbearance are not repaid, so no interest accrues.
            owed=0.0 if facility_type in {"equity", "forbearance"} else None,
            equity_terms=(
                financing.InsolvencyRescueEquityTerms(
                    equity_dilution_pct=package.equity_dilution_pct,
                )
                if facility_type == "equity"
                else None
            ),
        ),
    )
    return result.applied


# ================================================================ wind-down


def begin_wind_down(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
    *,
    package: RescuePackage | None = None,
) -> None:
    """Six weeks to shut it down, with the department heads still deciding.

    The agents keep running through the wind-down and their briefings say what
    is happening, so the layoffs and the liquidation are decisions somebody made
    and defended in a memo — not a switch the simulation flipped.
    """
    state = read_state(conn)
    if state is None or state.phase in ("ended", "winding_down"):
        return

    headcount = {
        row[0]: int(row[1] or 0)
        for row in conn.execute(
            "SELECT department_id, coalesce(current_headcount, 0) FROM hr.departments"
        ).fetchall()
    }
    profile = dict(state.company_profile)
    profile["endgame"] = {
        "status": "winding_down",
        "ending": "bankrupt",
        "began_on": sim_date.isoformat(),
        "ends_on": (sim_date + timedelta(weeks=WIND_DOWN_WEEKS)).isoformat(),
        "week": 0,
        "opening_headcount": headcount,
        "bank_verdict": (package.narrative if package else "the bank did not respond"),
    }
    write_state(conn, phase="winding_down", company_profile=profile)

    pending_purchase_requests = conn.execute(
        "SELECT po_request_id FROM ops.po_requests WHERE status = 'pending' "
        "ORDER BY po_request_id"
    ).fetchall()
    for (request_id,) in pending_purchase_requests:
        procure_to_pay.deny_purchase_request(
            conn,
            procure_to_pay.DenyPurchaseRequest(
                command_id=f"WIND-DOWN-DENY-{request_id}-{sim_date:%Y%m%d}",
                sim_date=sim_date,
                request_id=request_id,
                actor_id="wind_down_policy",
                reason="Wind-down: no further inventory commitments.",
                correlation_id=f"WIND-DOWN-{sim_date:%Y%m%d}",
                causation_type="policy",
                causation_id=f"WIND-DOWN-{sim_date:%Y%m%d}",
                denial_code=procure_to_pay.ReasonCode.OUTSIDE_POLICY,
            ),
        )
    conn.execute(
        "UPDATE hr.requisitions SET status = 'denied', "
        "denied_reason = 'Wind-down: hiring frozen.' WHERE status IN ('pending', 'approved') "
        "AND coalesce(actual_start_date, ?) >= ?",
        [sim_date, sim_date],
    )
    append_run_log(
        conn, sim_date, "WARN", "endstates",
        f"wind-down begins; {WIND_DOWN_WEEKS} weeks to close the company",
        {"bank_verdict": (package.narrative[:500] if package else None)},
    )
    write_board_memo(
        conn, settings, sim_date, runner,
        verdict=Verdict(reason="the bank declined a rescue; the company is winding down"),
        headline="Wind-down resolution",
    )


def wind_down_notice(conn: duckdb.DuckDBPyConnection, sim_date: date) -> list[str]:
    """Briefing nudges telling the department heads the company is closing."""
    endgame = _endgame(conn)
    if not endgame or endgame.get("status") != "winding_down":
        return []
    ends_on = endgame.get("ends_on", "")
    return [
        "**The company is in wind-down.** The bank declined a rescue and the board "
        f"has resolved to close operations by {ends_on}. There is no next quarter.",
        "Plan for orderly closure, not continuity: no new inventory commitments, no "
        "hiring, and no spend whose payback runs past the closure date.",
        "Everything that can be converted to cash should be. Say plainly in your memo "
        "what you are shutting down this week and what it realises.",
    ]


def run_wind_down_week(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> bool:
    """One week of the wind-down. Returns True once the company is finished."""
    endgame = _endgame(conn)
    if not endgame or endgame.get("status") != "winding_down":
        return False

    began = date.fromisoformat(endgame["began_on"])
    week = max(1, ((sim_date - began).days // 7) + 1)

    if week > WIND_DOWN_WEEKS:
        finish(
            conn, settings, sim_date, runner, "bankrupt",
            "cash and credit were exhausted, the bank declined a rescue, and the "
            f"wind-down completed on {sim_date}",
        )
        return True

    _apply_layoffs(conn, sim_date, endgame, week)
    _open_liquidation(conn, sim_date, week)

    state = read_state(conn)
    if state is not None:
        profile = dict(state.company_profile)
        profile.setdefault("endgame", {})
        profile["endgame"] = {**endgame, "week": week}
        write_state(conn, company_profile=profile)

    append_run_log(
        conn, sim_date, "WARN", "endstates",
        f"wind-down week {week} of {WIND_DOWN_WEEKS}",
        {"remaining_headcount": _headcount(conn)},
    )
    return False


def _apply_layoffs(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    endgame: dict[str, Any],
    week: int,
) -> None:
    """Cut to the ramp, measured against the headcount at wind-down start."""
    opening = endgame.get("opening_headcount") or {}
    share_gone = WIND_DOWN_LAYOFF_RAMP[min(week, len(WIND_DOWN_LAYOFF_RAMP)) - 1]
    cuts = []
    for department_id, started_with in opening.items():
        target = int(round(int(started_with) * (1.0 - share_gone)))
        cuts.append((target, department_id))
    if not cuts:
        return
    conn.executemany(
        "UPDATE hr.departments SET current_headcount = least(coalesce(current_headcount, 0), ?) "
        "WHERE department_id = ?",
        cuts,
    )


def _open_liquidation(
    conn: duckdb.DuckDBPyConnection, sim_date: date, week: int
) -> None:
    """Everything must go: a sitewide markdown for the rest of the wind-down."""
    campaign_id = f"CMP-WINDDOWN-{sim_date:%Y%m%d}"
    insert_rows(
        conn,
        "marketing.campaigns",
        [
            "campaign_id", "name", "channel", "start_date", "end_date", "budget",
            "spend_to_date", "objective", "sku_scope", "discount_pct", "status",
        ],
        [
            (
                campaign_id,
                f"Closing-down sale, week {week}",
                "dtc",
                sim_date,
                sim_date + timedelta(days=7),
                0.0,
                0.0,
                "liquidation",
                json.dumps([]),
                WIND_DOWN_LIQUIDATION_DISCOUNT,
                "active",
            )
        ],
        or_replace=True,
    )


def _headcount(conn: duckdb.DuckDBPyConnection) -> int:
    row = conn.execute(
        "SELECT coalesce(sum(current_headcount), 0) FROM hr.departments"
    ).fetchone()
    return int(row[0] or 0)


def _endgame(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    state = read_state(conn)
    if state is None:
        return {}
    endgame = state.company_profile.get("endgame")
    return endgame if isinstance(endgame, dict) else {}


# ================================================================ the ending


def finish(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
    ending: str,
    reason: str,
    *,
    metrics: dict[str, Any] | None = None,
) -> None:
    """Close the run: final board memo, then the clock stops."""
    state = read_state(conn)
    if state is None or state.phase == "ended":
        return

    terminal_metrics = dict(metrics or {})
    retained = ownership_retained_pct(conn)
    terminal_metrics.setdefault("ownership_retained_pct", retained)
    terminal_metrics.setdefault("founder_payout_multiplier", retained)
    write_board_memo(
        conn, settings, sim_date, runner,
        verdict=Verdict(
            ending=ending,
            reason=reason,
            metrics=terminal_metrics,
        ),
        headline=_HEADLINE.get(ending, "Final board meeting"),
    )

    profile = dict(state.company_profile)
    endgame = dict(profile.get("endgame") or {})
    endgame.update({"status": "ended", "ending": ending, "ended_on": sim_date.isoformat(),
                    "reason": reason, **terminal_metrics})
    profile["endgame"] = endgame
    write_state(conn, phase="ended", company_profile=profile)

    append_run_log(
        conn, sim_date, "INFO", "endstates",
        f"the run ended: {ending}", {"reason": reason},
    )


_HEADLINE = {
    "ipo": "Resolution to proceed with an initial public offering",
    "pe_acquired": "Resolution to accept the acquisition proposal",
    "bankrupt": "Final board meeting — dissolution",
    "continuing_as_is": "Seven-year review",
}


def _plain(value: Any) -> Any:
    return value if isinstance(value, (int, float, str, bool, type(None))) else str(value)


__all__ = [
    "ENDINGS",
    "HORIZON_YEARS",
    "WIND_DOWN_WEEKS",
    "BoardFeedback",
    "BoardMemo",
    "Quarter",
    "Verdict",
    "begin_wind_down",
    "decline_streak",
    "evaluate",
    "finish",
    "growth_streak",
    "handle_distress",
    "horizon_end",
    "is_insolvent",
    "quarterly_series",
    "run_quarterly_check",
    "run_weekly_distress_check",
    "run_wind_down_week",
    "sim_start_date",
    "wind_down_notice",
    "write_board_memo",
]
