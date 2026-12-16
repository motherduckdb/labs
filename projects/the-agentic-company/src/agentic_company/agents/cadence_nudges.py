"""Operational warning messages shared by monthly and weekly briefings."""

from __future__ import annotations

from datetime import date

import duckdb

from agentic_company.agents import calibration, hiring_signals
from agentic_company.config import Settings
from agentic_company.engine.crisis_cadence import distress_banner, runway_warning


def nudges(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
) -> list[str]:
    try:
        # A department starved for weeks is a hiring decision the CEO has to
        # make and the starved department has to know about, so the capacity
        # signals ride the shared nudge channel rather than one briefing.
        # Neither source may take the day down: a briefing without its nudges is
        # degraded, not a failed business day.
        messages = [
            *calibration.briefing_nudges(conn, settings, sim_date),
            *hiring_signals.hiring_nudges(conn, sim_date),
        ]
    except Exception:
        messages = []
    banner = distress_banner(conn, sim_date)
    if banner:
        messages.append(banner)
    else:
        warning = runway_warning(conn, sim_date)
        if warning:
            messages.append(warning)
    return messages


__all__ = ["nudges"]
