"""Registry and dispatch for independently owned role briefings.

Dispatch also appends the two blocks every role gets regardless of seat: its
private working notes, and the board accountability block. The latter lives here
rather than in seven role templates because it is the same contract for all of
them — the CEO sees the last minute, the board's reaction and the whole graded
scorecard; a department head sees its own target and its own last verdict, and
nothing about anybody else's.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Callable, Sequence

import duckdb

from agentic_company import department_kpis
from agentic_company.agents.dashboard_ceo import render_ceo
from agentic_company.agents.dashboard_finance import render_finance
from agentic_company.agents.dashboard_marketing import render_marketing
from agentic_company.agents.dashboard_product import render_product
from agentic_company.agents.dashboard_sales import render_sales
from agentic_company.agents.dashboard_supply_chain import render_supply_chain
from agentic_company.agents.dashboard_support import latest_journal
from agentic_company.agents.dashboard_warehouse import render_warehouse
from agentic_company.config import Settings

Renderer = Callable[..., str]

_JOURNAL_BOOTSTRAP = (
    "(none yet — whatever you write in `journal` this turn appears here next time)"
)


@dataclass(frozen=True)
class Dashboard:
    """A role renderer and the dependencies dispatch must pass to it."""

    render: Renderer
    uses_settings: bool = False


DASHBOARDS: dict[str, Dashboard] = {
    "ceo": Dashboard(render_ceo, uses_settings=True),
    "sales": Dashboard(render_sales),
    "product": Dashboard(render_product),
    "marketing": Dashboard(render_marketing),
    "supply_chain": Dashboard(render_supply_chain, uses_settings=True),
    "warehouse": Dashboard(render_warehouse),
    "finance": Dashboard(render_finance, uses_settings=True),
}

# Kept as a public function mapping for backwards compatibility.
RENDERERS: dict[str, Renderer] = {
    role: dashboard.render for role, dashboard in DASHBOARDS.items()
}


def render_briefing(
    role: str,
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    nudges: Sequence[str] = (),
    settings: Settings | None = None,
) -> str:
    try:
        dashboard = DASHBOARDS[role]
    except KeyError:
        known_roles = sorted(DASHBOARDS)
        raise KeyError(
            f"no dashboard for role {role!r}; known roles: {known_roles}"
        ) from None

    if dashboard.uses_settings:
        briefing = dashboard.render(conn, sim_date, nudges, settings)
    else:
        briefing = dashboard.render(conn, sim_date, nudges)

    journal = latest_journal(conn, role, sim_date)
    working_notes = journal if journal else _JOURNAL_BOOTSTRAP
    return (
        briefing.rstrip("\n")
        + _board_accountability(conn, sim_date, role)
        + "\n\n## Your working notes\n"
        + working_notes
        + "\n"
    )


def _board_accountability(
    conn: duckdb.DuckDBPyConnection, sim_date: date, role: str
) -> str:
    """The quarterly loop, closed. Absent until the first board meeting runs."""
    lines = (
        department_kpis.board_accountability_lines(conn, sim_date)
        if role == "ceo"
        else department_kpis.role_accountability_lines(conn, sim_date, role)
    )
    if not lines:
        return ""
    return "\n\n## Board accountability\n" + "\n".join(lines)
