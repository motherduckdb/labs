"""Canonical interpretation of the CEO's Marketing spend envelope."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import duckdb

from agentic_company.agents.dashboard_support import latest_decision_payload
from agentic_company.engine.params import resolve_params
from agentic_company.state import read_state

MONTH_DAYS = 30.0
WEEK_DAYS = 7.0
MARKETING_ENVELOPE_KEYS = ("marketing", "Marketing", "DTC Marketing")
PAID_SPEND_PATHS = {
    "paid_search": "channels.paid_search.daily_spend",
    "paid_social": "channels.paid_social.daily_spend",
    "affiliate": "channels.affiliate.daily_spend",
}


@dataclass(frozen=True)
class MarketingBudgetPosition:
    """The monthly guidance and its executable weekly interpretation.

    The CEO number is a run-rate ceiling, not a balance depleted by trailing
    spend. ``weekly_headroom`` therefore compares two run rates and never uses
    month-to-date or trailing-28-day cash outflow.
    """

    monthly_envelope: float | None
    weekly_ceiling: float | None
    current_weekly_plan: float
    weekly_headroom: float | None
    team_monthly_capacity: float | None


def marketing_budget_position(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    current_weekly_plan: float | None = None,
    team_monthly_capacity: float | None = None,
) -> MarketingBudgetPosition:
    """Read the standing CEO guidance and return like-for-like run rates."""
    payload = latest_decision_payload(conn, "ceo_decision", sim_date)
    envelopes = payload.get("budget_envelopes") or {}
    monthly = next(
        (
            float(envelopes[key])
            for key in MARKETING_ENVELOPE_KEYS
            if key in envelopes
        ),
        None,
    )
    weekly = monthly * WEEK_DAYS / MONTH_DAYS if monthly is not None else None

    current = (
        float(current_weekly_plan)
        if current_weekly_plan is not None
        else _standing_weekly_spend(conn, sim_date)
    )
    capacity = (
        float(team_monthly_capacity)
        if team_monthly_capacity is not None
        else _latest_team_capacity(conn, sim_date)
    )
    return MarketingBudgetPosition(
        monthly_envelope=monthly,
        weekly_ceiling=weekly,
        current_weekly_plan=current,
        weekly_headroom=(weekly - current if weekly is not None else None),
        team_monthly_capacity=capacity,
    )


def _standing_weekly_spend(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float:
    by_channel = standing_weekly_spend_by_channel(conn, sim_date)
    return sum(by_channel.values()) if by_channel is not None else 0.0


def standing_weekly_spend_by_channel(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> dict[str, float]:
    """Return the last executed paid plan, before ``sim_date``.

    A same-day draft is recorded before coordinated preflight and before its
    applier runs.  Reading that decision through ``resolve_params`` would make
    the draft become its own comparison baseline.  The prior persisted params
    snapshot is the authoritative plan that actually reached the engine.
    Before the first executed day, derive the company-profile/default plan while
    excluding the just-recorded standard draft id. That keeps coordinated
    preflight on day one from treating the proposal as its own baseline too.
    """
    snapshot = conn.execute(
        "SELECT max(sim_date) FROM ground_truth.params_daily WHERE sim_date < ?",
        [sim_date],
    ).fetchone()
    snapshot_date = snapshot[0] if snapshot else None
    if snapshot_date is None:
        state = read_state(conn)
        params = resolve_params(
            conn,
            sim_date,
            company_profile=state.company_profile if state else None,
            persist=False,
            exclude_decision_ids=(f"DEC-{sim_date:%Y%m%d}-marketing",),
        )
        return {
            channel: max(0.0, float(params.channel(channel).daily_spend))
            * WEEK_DAYS
            for channel in PAID_SPEND_PATHS
        }
    values = {
        str(path): float(value or 0.0)
        for path, value in conn.execute(
            "SELECT param_path, value FROM ground_truth.params_daily "
            "WHERE sim_date = ? AND param_path IN (?, ?, ?)",
            [snapshot_date, *PAID_SPEND_PATHS.values()],
        ).fetchall()
    }
    return {
        channel: values.get(path, 0.0) * WEEK_DAYS
        for channel, path in PAID_SPEND_PATHS.items()
    }


def _latest_team_capacity(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float | None:
    row = conn.execute(
        "SELECT capacity::DOUBLE FROM hr.department_load_daily "
        "WHERE department_id = 'DEPT-MARKETING' AND sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else None


__all__ = [
    "MARKETING_ENVELOPE_KEYS",
    "PAID_SPEND_PATHS",
    "MarketingBudgetPosition",
    "marketing_budget_position",
    "standing_weekly_spend_by_channel",
]
