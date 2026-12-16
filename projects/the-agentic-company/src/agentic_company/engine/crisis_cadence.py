"""Runway-triggered emergency operating cadence and distress banner."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import duckdb

from agentic_company.erp import audit
from agentic_company.state import read_state

ENTER_RUNWAY_DAYS = 56.0
EXIT_RUNWAY_DAYS = 91.0
EXIT_CONFIRMATION_WEEKS = 2
RUNWAY_WARNING_WEEKS = 13.0


@dataclass(frozen=True)
class DistressCheck:
    in_distress: bool
    entered: bool
    exited: bool
    runway_days: float | None
    daily_fixed_burn: float
    available_liquidity: float
    min_cash_buffer: float

    @property
    def convene_emergency_sop(self) -> bool:
        return self.in_distress


def evaluate(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> DistressCheck:
    """Evaluate the prior close and persist weekly entry/exit state."""
    cash_row = conn.execute(
        "SELECT available_liquidity FROM finance.cash_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    available_liquidity = float(cash_row[0] or 0.0) if cash_row else 0.0
    burn = fixed_cost_breakdown(conn, sim_date)
    fixed_burn_28d = sum(burn.values())
    daily_burn = fixed_burn_28d / 28.0
    kpi = conn.execute(
        "SELECT runway_weeks FROM finance.kpi_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    runway = (
        float(kpi[0]) * 7.0
        if kpi and kpi[0] is not None
        else (
            available_liquidity / daily_burn
            if daily_burn > 0.005
            else None
        )
    )
    min_buffer = _minimum_cash_buffer(conn, sim_date)

    prior = conn.execute(
        "SELECT in_distress, entered_date, exited_date, consecutive_exit_weeks, "
        "last_check_date "
        "FROM sim.distress_state WHERE id = 1"
    ).fetchone()
    was_distressed = bool(prior and prior[0])
    entered_date = prior[1] if prior else None
    exited_date = prior[2] if prior else None
    exit_weeks = int(prior[3] or 0) if prior else 0
    last_check_date = prior[4] if prior else None
    breach = available_liquidity < min_buffer or (
        runway is not None and runway < ENTER_RUNWAY_DAYS
    )
    entered = not was_distressed and breach
    healthy_exit_week = bool(
        was_distressed
        and available_liquidity > min_buffer
        and (
            (runway is None and daily_burn <= 0.005)
            or (runway is not None and runway > EXIT_RUNWAY_DAYS)
        )
    )
    if healthy_exit_week:
        if (
            last_check_date is None
            or sim_date >= last_check_date + timedelta(days=7)
        ):
            exit_weeks += 1
    else:
        exit_weeks = 0
    exited = was_distressed and exit_weeks >= EXIT_CONFIRMATION_WEEKS
    in_distress = (was_distressed or entered) and not exited

    conn.execute(
        """
        INSERT INTO sim.distress_state
        (id, in_distress, entered_date, exited_date, consecutive_exit_weeks,
         last_check_date, runway_days, daily_fixed_burn, available_liquidity,
         min_cash_buffer)
        VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET
            in_distress = excluded.in_distress,
            entered_date = excluded.entered_date,
            exited_date = excluded.exited_date,
            consecutive_exit_weeks = excluded.consecutive_exit_weeks,
            last_check_date = excluded.last_check_date,
            runway_days = excluded.runway_days,
            daily_fixed_burn = excluded.daily_fixed_burn,
            available_liquidity = excluded.available_liquidity,
            min_cash_buffer = excluded.min_cash_buffer
        """,
        [
            in_distress,
            sim_date if entered else entered_date,
            sim_date if exited else (None if entered else exited_date),
            0 if exited else exit_weeks,
            sim_date,
            runway,
            daily_burn,
            available_liquidity,
            min_buffer,
        ],
    )
    if entered or exited:
        phase = "entered" if entered else "exited"
        period_start = entered_date or sim_date
        period_id = (
            f"DISTRESS-{sim_date:%Y%m%d}"
            if entered
            else f"DISTRESS-{period_start:%Y%m%d}"
        )
        audit.record_event(
            conn,
            event_id=f"EVT-DISTRESS-{phase.upper()}-{sim_date:%Y%m%d}",
            sim_date=sim_date,
            workflow="finance_controls",
            event_type=f"distress_{phase}",
            actor_type="system",
            actor_id="crisis_cadence",
            causation_type="policy",
            causation_id="runway_and_cash_buffer",
            correlation_id=period_id,
            document_type="distress_period",
            document_id=period_id,
            from_status="normal" if entered else "distress",
            to_status="distress" if entered else "normal",
            outcome="accepted",
            reason_code=(
                "runway_or_buffer_breach"
                if entered
                else "runway_recovered_two_weeks"
            ),
        )
    return DistressCheck(
        in_distress=in_distress,
        entered=entered,
        exited=exited,
        runway_days=runway,
        daily_fixed_burn=daily_burn,
        available_liquidity=available_liquidity,
        min_cash_buffer=min_buffer,
    )


def distress_banner(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> str | None:
    row = conn.execute(
        "SELECT in_distress, runway_days, daily_fixed_burn, available_liquidity, "
        "min_cash_buffer FROM sim.distress_state WHERE id = 1"
    ).fetchone()
    if not row or not row[0]:
        return None
    breakdown = fixed_cost_breakdown(conn, sim_date)
    runway = "not meaningful" if row[1] is None else f"{float(row[1]) / 7.0:.1f} weeks"
    return (
        "DISTRESS CADENCE — emergency S&OP is active. "
        f"Runway {runway}; available liquidity ${float(row[3] or 0):,.0f}; minimum buffer "
        f"${float(row[4] or 0):,.0f}; trailing-28d fixed cost "
        f"${sum(breakdown.values()):,.0f} "
        f"(payroll ${breakdown['payroll']:,.0f}, warehouse "
        f"${breakdown['warehouse']:,.0f}, other opex "
        f"${breakdown['other_opex']:,.0f}, interest "
        f"${breakdown['interest']:,.0f}). "
        "Use the defensive actions while they are still cheaper than failure."
    )


def runway_warning(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> str | None:
    """Return the shared warning line all roles see inside 13 weeks."""
    row = conn.execute(
        """
        SELECT runway_weeks, fixed_burn_weekly, payroll_burn_weekly,
               warehouse_burn_weekly, other_opex_burn_weekly,
               interest_burn_weekly
        FROM finance.kpi_daily
        WHERE sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    ).fetchone()
    if not row or row[0] is None or float(row[0]) >= RUNWAY_WARNING_WEEKS:
        return None
    return (
        f"RUNWAY WARNING — {float(row[0]):.1f} weeks remaining; fixed burn "
        f"${float(row[1] or 0):,.0f}/week (payroll ${float(row[2] or 0):,.0f}, "
        f"warehouse ${float(row[3] or 0):,.0f}, other opex "
        f"${float(row[4] or 0):,.0f}, interest ${float(row[5] or 0):,.0f})."
    )


def requires_liquidity_stance(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> bool:
    """Whether this CEO turn must record preserve-versus-invest posture."""
    row = conn.execute(
        "SELECT runway_weeks FROM finance.kpi_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return bool(
        row
        and row[0] is not None
        and float(row[0]) < RUNWAY_WARNING_WEEKS
    )


def fixed_cost_breakdown(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> dict[str, float]:
    kpi = conn.execute(
        """
        SELECT payroll_burn_weekly, warehouse_burn_weekly,
               other_opex_burn_weekly, interest_burn_weekly
        FROM finance.kpi_daily
        WHERE sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    ).fetchone()
    if kpi:
        return {
            "payroll": max(0.0, float(kpi[0] or 0.0) * 4.0),
            "warehouse": max(0.0, float(kpi[1] or 0.0) * 4.0),
            "other_opex": max(0.0, float(kpi[2] or 0.0) * 4.0),
            "interest": max(0.0, float(kpi[3] or 0.0) * 4.0),
        }
    start = sim_date - timedelta(days=28)
    trailing = conn.execute(
        "SELECT coalesce(sum(payroll), 0), "
        "coalesce(sum(warehouse_cost), 0), "
        "coalesce(sum(other_opex), 0), "
        "coalesce(sum(interest_expense), 0) "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [start, sim_date],
    ).fetchone() or (0, 0, 0, 0)
    return {
        "payroll": max(0.0, float(trailing[0] or 0.0)),
        "warehouse": max(0.0, float(trailing[1] or 0.0)),
        "other_opex": max(0.0, float(trailing[2] or 0.0)),
        "interest": max(0.0, float(trailing[3] or 0.0)),
    }


def _minimum_cash_buffer(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> float:
    row = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'finance.min_cash_buffer' AND sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if row and row[0] is not None:
        return float(row[0])
    state = read_state(conn)
    if state is None:
        return 0.0
    profile = state.company_profile or {}
    params = profile.get("params") or {}
    return float(params.get("finance.min_cash_buffer") or 0.0)


__all__ = [
    "DistressCheck",
    "ENTER_RUNWAY_DAYS",
    "EXIT_CONFIRMATION_WEEKS",
    "EXIT_RUNWAY_DAYS",
    "RUNWAY_WARNING_WEEKS",
    "distress_banner",
    "evaluate",
    "fixed_cost_breakdown",
    "requires_liquidity_stance",
    "runway_warning",
]
