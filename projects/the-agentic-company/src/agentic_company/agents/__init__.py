"""The company agent layer.

`build_all_hooks` is the seam between this package and the turn loop: it hands
`run_tick` the cadence callables it invokes on Mondays, first-Mondays, quarter
boundaries, and after daily physics, with the settings and LLM backend bound. Passing
`backend=` swaps in a canned client, which is how the tests run the whole
cadence without a network.

Ordering inside each hook is deliberate and matches the plan:

    quarterly   line reviews (Sales x each account), then the end-state check —
                the check has to see this quarter's placements. The check also
                holds the board meeting: last quarter's department KPIs are
                graded mechanically, hits are queued as payroll bonuses, the CEO
                sets next quarter's targets, and the DM answers as the board
    monthly     the DM writes its market brief, then Sales/Product draft, CEO
                arbitrates S&OP, then quotes
    after_day   launch reception for SKUs materialized by today's physics
    weekly      the DM takes its world turn *before* Sales/Product exception
                turns, Finance policy, operating roles, and Finance rulings, so
                decisions see the changed week. The exception turns are gated
                deterministically and make no call in a week with nothing owed.

Nothing in a hook is allowed to kill the day. Each phase catches its own
failures — see `departments.py` and `dm.py` — and a phase that fails leaves the
previous period's levers in force.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from typing import Callable

import duckdb

from agentic_company.agents.base import AgentRunner, ChatBackend
from agentic_company.agents.departments import run_monthly_sop, run_weekly_agents
from agentic_company.config import Settings

# Matches `simulation.PhaseHook`, spelled out here so the agent layer does not
# have to import the turn loop it is called from.
PhaseHook = Callable[[duckdb.DuckDBPyConnection, date], None]


@dataclass(frozen=True)
class Hooks:
    weekly: PhaseHook
    monthly: PhaseHook
    quarterly: PhaseHook
    after_day: PhaseHook


def build_all_hooks(settings: Settings, backend: ChatBackend | None = None) -> Hooks:
    """Every LLM phase of the turn loop, bound to one shared runner.

    One runner is shared across the run so a single OpenAI client (and its
    connection pool) serves every role, the DM included.

    The API key is checked here rather than on first use, so a missing key fails
    before the first day rather than stopping the line on it.
    """
    runner = _runner(settings, backend)

    # Imported here rather than at module scope: `endstates` imports the agent
    # package back — directly for the rescue negotiation, and through
    # `board_meeting` for the DM persona and the board-memo prompt.
    from agentic_company import endstates
    from agentic_company.agents import (
        account_acquisition,
        account_pitch,
        crisis_negotiations,
        dm,
        negotiation,
    )
    from agentic_company.engine import crisis_cadence

    def weekly(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
        dm.run_weekly_turn(conn, settings, sim_date, runner)
        # After the DM, so a discretionary opportunity takes the single
        # pipeline slot and the cadence only covers the weeks it does not.
        account_acquisition.run_prospect_cadence(conn, sim_date)
        distress = crisis_cadence.evaluate(conn, sim_date)
        ceo_already_ran = bool(
            conn.execute(
                "SELECT 1 FROM ground_truth.decisions "
                "WHERE sim_date = ? AND decision_type = 'ceo_decision'",
                [sim_date],
            ).fetchone()
        )
        if distress.convene_emergency_sop and not ceo_already_ran:
            banner = crisis_cadence.distress_banner(conn, sim_date)
            run_monthly_sop(
                conn,
                settings,
                sim_date,
                runner=runner,
                extra_nudges=[banner] if banner else (),
                preflight_enabled=True,
            )
        run_weekly_agents(
            conn, settings, sim_date, runner=runner,
            extra_nudges=endstates.wind_down_notice(conn, sim_date),
            split_finance=True,
            preflight_enabled=True,
            exception_turns=True,
        )
        crisis_negotiations.run_pending_defensive_negotiations(
            conn, settings, sim_date, runner
        )
        negotiation.run_pending_loan_requests(conn, settings, sim_date, runner)
        if not endstates.run_wind_down_week(conn, settings, sim_date, runner):
            endstates.run_weekly_distress_check(conn, settings, sim_date, runner)

    def monthly(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
        # The simulation invokes the first-Monday monthly hook before the
        # weekly hook. Evaluate here as well so a newly breached company enters
        # distress before that day's S&OP briefing rather than immediately
        # after it. The cadence evaluator is same-date idempotent.
        crisis_cadence.evaluate(conn, sim_date)
        dm.run_market_brief(conn, settings, sim_date, runner)
        run_monthly_sop(
            conn, settings, sim_date, runner=runner,
            extra_nudges=endstates.wind_down_notice(conn, sim_date),
            preflight_enabled=True,
        )
        account_pitch.run_account_pitches(conn, settings, sim_date, runner)
        negotiation.run_platform_supplier_quotes(conn, settings, sim_date, runner)

    def after_day(
        conn: duckdb.DuckDBPyConnection, sim_date: date
    ) -> None:
        dm.run_launch_receptions(conn, settings, sim_date, runner)

    def quarterly(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
        negotiation.run_line_reviews(conn, settings, sim_date, runner)
        endstates.run_quarterly_check(conn, settings, sim_date, runner)

    return Hooks(
        weekly=weekly,
        monthly=monthly,
        quarterly=quarterly,
        after_day=after_day,
    )


def build_hooks(
    settings: Settings, backend: ChatBackend | None = None
) -> tuple[PhaseHook, PhaseHook]:
    """The department cadence on its own, with no market and no end states.

    A run wired this way is the company deciding against pure physics: useful
    for exercising the department layer in isolation, and not what `sim tick`
    uses. `build_all_hooks` is the real game.
    """
    runner = _runner(settings, backend)

    def weekly(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
        run_weekly_agents(conn, settings, sim_date, runner=runner)

    def monthly(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
        run_monthly_sop(conn, settings, sim_date, runner=runner)

    return weekly, monthly


def _runner(settings: Settings, backend: ChatBackend | None) -> AgentRunner:
    if backend is None and not os.environ.get(settings.openrouter.api_key_env):
        raise RuntimeError(
            f"{settings.openrouter.api_key_env} is not set, so the agent layer "
            "has nothing to call. Export it, or run with --no-agents."
        )
    return AgentRunner(settings, backend=backend)


__all__ = ["AgentRunner", "Hooks", "PhaseHook", "build_all_hooks", "build_hooks"]
