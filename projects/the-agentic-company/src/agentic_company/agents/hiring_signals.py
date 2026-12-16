"""Staffing proposals the CEO rules on: HR proposes, the CEO approves.

A utilization number is not a decision, and a nudge that says a department "has
been over capacity for 21 days" leaves the CEO to invent the department id, the
head count, and the salary — which is how a real shortage turns into no
requisition at all. So the deterministic physics here go all the way to a
concrete proposal: this department, this many heads, this rationale, ranked. The
CEO approves by copying it into `headcount_requests`, or rejects it by not doing
so; Finance still rules on the funding afterwards.

The control band is stated, not implied. 80% utilization is the target.

  * **Hire** when utilization has run above 90% and stayed there — a four-week
    window, at least a fortnight of published loads inside it, the window mean
    and the latest day above 90%, and three days in four above it. One quiet day
    inside a month of overload is not a recovery; a single spike is not a
    shortage.
  * **Cut** when utilization has run below 60% for twelve weeks, with at least
    six weeks of published loads and nine days in ten below the floor. Releasing
    people needs a far longer look than hiring them, because the cost of being
    wrong is not symmetric.

Where a demand projection exists the hire test is forward-looking: departments
whose work scales with unit volume (the dock, the CX desk) are measured against
the demand the company has planned for the coming four weeks rather than the
demand it just served. Everyone else is measured on the trailing window, because
their workload is driven by the portfolio and the account book, which no forecast
in this world projects. The projection restates every day of the window at the
planned level and then applies the same three tests to it, so a desk that has
been comfortable can be a hire on the demand it is about to face — while the
evidence floor still counts real published days, which no forecast can supply.

The proposed count closes the gap to the target band, not to 100%: a department
staffed to exactly its current load has no slack for the next order.

Two signals stay outside the utilization band because their evidence is better
than a ratio. A starved development queue is what actually gates Product, and a
new-account cadence that keeps finding no spare Sales head is direct evidence of
what an empty pipeline costs.

Priority is not cosmetic. Product capacity is the first hire: without a
development slot nothing new reaches the catalog and every other department is
selling the portfolio it had last quarter. Sales is second, because spare Sales
coverage is what lets the account book grow at all. Supporting functions come
after; they scale with volume that has to exist first.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, Literal

import duckdb

from agentic_company.agents import account_acquisition
from agentic_company.engine.operational_load import (
    CX_DEPARTMENT,
    WAREHOUSE_DEPARTMENT,
)

# The stated band.
TARGET_UTILIZATION = 0.80
HIRE_UTILIZATION = 0.90
CUT_UTILIZATION = 0.60

# Hiring looks four weeks back (or forward, where a projection exists); cutting
# looks twelve.
HIRE_WINDOW_DAYS = 28
CUT_WINDOW_DAYS = 84

# Evidence floors inside each window. `SUSTAINED_DAYS` keeps its old name: two
# weekly cadences remains the shortest run that justifies a requisition.
SUSTAINED_DAYS = 14
MIN_HIRE_OBSERVATIONS = SUSTAINED_DAYS
MIN_CUT_OBSERVATIONS = 42

# How consistently the window has to sit on one side of the line.
HIRE_BREACH_SHARE = 0.75
CUT_SLACK_SHARE = 0.90

# One cadence never proposes an unbounded hire; a shortage larger than this is a
# structural problem for the CEO to solve deliberately.
MAX_PROPOSED_HEADS = 5

# The stated hiring order, and the order proposals are emitted in.
HIRING_ORDER = (
    "DEPT-PRODUCT",
    "DEPT-SALES",
    "DEPT-SUPPLYCHAIN",
    WAREHOUSE_DEPARTMENT,
    CX_DEPARTMENT,
    "DEPT-MARKETING",
    "DEPT-FINANCE",
)

# Departments whose workload scales with unit volume, and can therefore be
# projected from the demand plan rather than only measured backwards.
DEMAND_SCALED_DEPARTMENTS = frozenset({WAREHOUSE_DEPARTMENT, CX_DEPARTMENT})

# A projection is a plan, not a fact. Clamp it the way the inventory lookahead is
# clamped, so one wild forecast month cannot conjure a hiring wave.
MIN_PROJECTION_FACTOR = 0.5
MAX_PROJECTION_FACTOR = 2.0

_ROLE_TITLES = {
    "DEPT-PRODUCT": "Product developer",
    "DEPT-SALES": "Account manager",
    "DEPT-SUPPLYCHAIN": "Supply planner",
    WAREHOUSE_DEPARTMENT: "Warehouse associate",
    CX_DEPARTMENT: "CX agent",
    "DEPT-MARKETING": "Marketing manager",
    "DEPT-FINANCE": "Financial analyst",
}

_ORDER_NOTE = (
    "Hiring order when more than one department is short: Product first, "
    "then Sales, then supporting functions."
)


@dataclass(frozen=True)
class StaffingProposal:
    """One concrete requisition or reduction, ready for a CEO ruling."""

    proposal_id: str
    kind: Literal["requisition", "reduction"]
    department_id: str
    department_name: str
    role_title: str
    headcount: int
    avg_salary: float
    proposed_count: int
    utilization: float
    observed_days: int
    window_days: int
    basis: str
    rationale: str
    priority: int

    @property
    def is_hire(self) -> bool:
        return self.kind == "requisition"

    def as_line(self) -> str:
        verb = "Open" if self.is_hire else "Reduce"
        return (
            f"- {verb} {self.proposed_count} head(s) in "
            f"{self.department_name} ({self.department_id}): {self.rationale}"
        )

    def as_row(self) -> dict[str, Any]:
        """The briefing's view of one proposal."""
        return {
            "proposal_id": self.proposal_id,
            "kind": self.kind,
            "department_id": self.department_id,
            "department_name": self.department_name,
            "role_title": self.role_title,
            "headcount": self.headcount,
            "avg_salary": self.avg_salary,
            "proposed_count": self.proposed_count,
            "utilization": self.utilization,
            "observed_days": self.observed_days,
            "window_days": self.window_days,
            "basis": self.basis,
            "rationale": self.rationale,
        }


def proposals(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[StaffingProposal]:
    """Every staffing proposal the published loads justify, in hiring order."""
    departments = _departments(conn)
    projection = _demand_projection_factor(conn, sim_date)
    found: list[StaffingProposal] = []
    for priority, department_id in enumerate(HIRING_ORDER):
        department = departments.get(department_id)
        if department is None:
            continue
        hire = _hire_proposal(conn, sim_date, department, priority, projection)
        if hire is not None:
            found.append(hire)
            continue
        cut = _cut_proposal(conn, sim_date, department, priority)
        if cut is not None:
            found.append(cut)
    return found


def briefing_rows(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[dict[str, Any]]:
    """Proposal rows for the CEO briefing's staffing table."""
    return [proposal.as_row() for proposal in proposals(conn, sim_date)]


def hiring_nudges(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[str]:
    """The same proposals as prose, for the shared nudge channel.

    A starved department has to hear about its own shortage, not only the CEO,
    and the nudge channel already reaches every role. These lines are rendered
    from the typed proposals rather than derived separately, so the prose and the
    CEO's proposal table cannot disagree.
    """
    found = proposals(conn, sim_date)
    lines = [proposal.as_line() for proposal in found]
    if len([item for item in found if item.is_hire]) > 1:
        lines.append(f"- {_ORDER_NOTE}")
    lines.extend(_saturation_notes(conn, sim_date))
    return lines


# ---------------------------------------------------------------- departments


@dataclass(frozen=True)
class _Department:
    department_id: str
    name: str
    headcount: int
    avg_salary: float
    open_reqs: int
    pending_reductions: int


def _departments(conn: duckdb.DuckDBPyConnection) -> dict[str, _Department]:
    rows = conn.execute(
        """
        SELECT d.department_id, coalesce(d.name, d.department_id),
               coalesce(d.current_headcount, 0),
               coalesce(d.avg_salary, 0)::DOUBLE,
               (SELECT count(*) FROM hr.requisitions r
                 WHERE r.department_id = d.department_id
                   AND r.status IN ('pending', 'approved')),
               (SELECT count(*) FROM hr.headcount_reductions x
                 WHERE x.department_id = d.department_id
                   AND x.status IN ('pending', 'approved'))
        FROM hr.departments d
        """
    ).fetchall()
    return {
        str(row[0]): _Department(
            department_id=str(row[0]),
            name=str(row[1]),
            headcount=int(row[2] or 0),
            avg_salary=float(row[3] or 0.0),
            open_reqs=int(row[4] or 0),
            pending_reductions=int(row[5] or 0),
        )
        for row in rows
    }


# ---------------------------------------------------------------- utilization


@dataclass(frozen=True)
class _Window:
    """A department's published utilization across one window.

    The daily values are kept rather than only their summaries, because every
    test the window has to answer — the level, the latest day, how consistently
    it sat past a line — is a question about the same series, and a projection
    restates the series. Keeping the summaries as stored fields let one of them
    go on describing a level the others had already left behind.
    """

    department_id: str
    window_days: int
    utilization: tuple[float, ...]  # one published day each, oldest first
    detail: dict[str, Any]

    @property
    def observed_days(self) -> int:
        return len(self.utilization)

    @property
    def mean(self) -> float:
        if not self.utilization:
            return 0.0
        return sum(self.utilization) / len(self.utilization)

    @property
    def latest(self) -> float:
        return self.utilization[-1] if self.utilization else 0.0

    @property
    def breach_share(self) -> float:
        """Share of the days sitting above the hire line."""
        return self._share(HIRE_UTILIZATION, above=True)

    @property
    def slack_share(self) -> float:
        """Share of the days sitting below the cut floor."""
        return self._share(CUT_UTILIZATION, above=False)

    def _share(self, threshold: float, *, above: bool) -> float:
        if not self.utilization:
            return 0.0
        matching = sum(
            1.0
            for value in self.utilization
            if (value > threshold if above else value < threshold)
        )
        return matching / len(self.utilization)

    def sustained_above(self, threshold: float) -> bool:
        return (
            self.observed_days >= MIN_HIRE_OBSERVATIONS
            and self.mean > threshold
            and self.latest > threshold
            and self.breach_share >= HIRE_BREACH_SHARE
        )

    def sustained_below(self, threshold: float) -> bool:
        return (
            self.observed_days >= MIN_CUT_OBSERVATIONS
            and self.mean < threshold
            and self.latest < threshold
            and self.slack_share >= CUT_SLACK_SHARE
        )


def _window(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    department_id: str,
    *,
    window_days: int,
) -> _Window:
    rows = conn.execute(
        """
        SELECT coalesce(utilization_pct, 0), workload_detail::VARCHAR
        FROM hr.department_load_daily
        WHERE department_id = ? AND sim_date <= ? AND sim_date > ?
        ORDER BY sim_date
        """,
        [
            department_id,
            sim_date,
            sim_date - timedelta(days=window_days),
        ],
    ).fetchall()
    return _Window(
        department_id=department_id,
        window_days=window_days,
        utilization=tuple(float(row[0] or 0.0) for row in rows),
        detail=_detail(rows[-1][1]) if rows else {},
    )


def _detail(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return dict(raw) if isinstance(raw, dict) else {}


# ---------------------------------------------------------------- projection


def _demand_projection_factor(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> float | None:
    """Planned unit demand for the coming four weeks over the trailing four.

    The plan is Sales' published channel forecast, taken at its latest
    submission per channel-month: a revision replaces what it revises, and
    Product's SKU rows describe the same units so they are not added to it.

    ``None`` when no forecast covers the horizon or there is no trailing demand
    to scale — the honest answer for a company that has not planned ahead, and
    the case where the trailing window is all the evidence there is.
    """
    horizon_end = sim_date + timedelta(days=HIRE_WINDOW_DAYS)
    # One demand surface, the latest word on it, and only the part of it still
    # ahead. Three things were wrong here in turn: `max(forecast_units)` across
    # every submission meant a downward revision could never take effect;
    # grouping by channel *and* sku summed Sales' channel rows together with
    # Product's SKU rows, two descriptions of the same units counted twice; and
    # taking each touched month whole then dividing by thirty days apiece put
    # elapsed demand into a forward view — on 31 May the whole of May's plan
    # scaled a window that contained one May day, so a ramp already worked pinned
    # the factor at its cap while the month the hire would work sat flat.
    #
    # Each month now contributes only its overlap with `[sim_date, horizon_end)`,
    # at that month's own daily rate, over the forward days actually covered —
    # counted once per month rather than once per channel-month, since DTC and
    # wholesale sell on the same calendar days and dividing by both channels'
    # days read a two-channel plan as half of itself.
    # Sales' channel forecast is the authoritative surface either way, the same
    # one the projection grid plans against.
    planned = conn.execute(
        """
        WITH ranked AS (
            SELECT forecast_month, lower(trim(channel)) AS channel,
                   forecast_units,
                   row_number() OVER (
                       PARTITION BY forecast_month, lower(trim(channel))
                       ORDER BY sim_date DESC, forecast_id DESC
                   ) AS recency
            FROM comms.forecasts
            WHERE sim_date <= ? AND forecast_month IS NOT NULL
              AND author_role = 'sales'
              AND channel IS NOT NULL
              AND sku IS NULL
              AND forecast_month >= date_trunc('month', ?::DATE)
              AND forecast_month < ?
        ), monthly AS (
            -- Every channel selling in a month adds its units to that month's
            -- plan, but they all sell on the same calendar days. Collapse the
            -- channels first so a day is counted once in the denominator below.
            SELECT forecast_month, sum(forecast_units) AS forecast_units
            FROM ranked WHERE recency = 1
            GROUP BY forecast_month
        ), forward AS (
            SELECT forecast_units,
                   datediff(
                       'day',
                       forecast_month,
                       (forecast_month + INTERVAL 1 MONTH)::DATE
                   ) AS month_days,
                   greatest(
                       0,
                       datediff(
                           'day',
                           greatest(forecast_month, ?::DATE),
                           least(
                               (forecast_month + INTERVAL 1 MONTH)::DATE,
                               ?::DATE
                           )
                       )
                   ) AS covered_days
            FROM monthly
        )
        SELECT coalesce(
                   sum(forecast_units * covered_days / month_days), 0
               )::DOUBLE,
               coalesce(sum(covered_days), 0)
        FROM forward WHERE covered_days > 0 AND month_days > 0
        """,
        [sim_date, sim_date, horizon_end, sim_date, horizon_end],
    ).fetchone()
    planned_units = float(planned[0] or 0.0) if planned else 0.0
    covered_days = int(planned[1] or 0) if planned else 0
    if covered_days <= 0 or planned_units <= 0:
        return None
    planned_daily = planned_units / covered_days

    window_start = sim_date - timedelta(days=HIRE_WINDOW_DAYS)
    actual = conn.execute(
        """
        SELECT coalesce(sum(units), 0)::DOUBLE FROM (
            SELECT sum(qty) AS units FROM dtc.order_items
            WHERE sim_date > ? AND sim_date <= ?
            UNION ALL
            SELECT sum(qty) AS units FROM wholesale.wholesale_order_items
            WHERE sim_date > ? AND sim_date <= ?
        )
        """,
        [window_start, sim_date, window_start, sim_date],
    ).fetchone()
    actual_daily = (
        float(actual[0] or 0.0) / HIRE_WINDOW_DAYS if actual else 0.0
    )
    if actual_daily <= 0:
        return None
    return min(
        MAX_PROJECTION_FACTOR,
        max(MIN_PROJECTION_FACTOR, planned_daily / actual_daily),
    )


# ---------------------------------------------------------------- proposals


def _hire_proposal(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    department: _Department,
    priority: int,
    projection: float | None,
) -> StaffingProposal | None:
    window = _window(
        conn, sim_date, department.department_id, window_days=HIRE_WINDOW_DAYS
    )
    forward = (
        projection
        if projection is not None
        and department.department_id in DEMAND_SCALED_DEPARTMENTS
        else None
    )
    projected = _project(window, forward)
    qualified = projected.sustained_above(HIRE_UTILIZATION)
    basis = (
        "four-week forward demand projection"
        if forward is not None
        else "four-week trailing load"
    )
    evidence = ""

    if department.department_id == "DEPT-PRODUCT":
        # Binding on portfolio maintenance alone is a discontinuation decision,
        # not a hire. What justifies a Product head is development that cannot
        # start.
        queued = int(window.detail.get("development_queued") or 0)
        developing = int(window.detail.get("development_in_progress") or 0)
        if not queued and not developing:
            return None
        if qualified:
            slots = int(window.detail.get("development_slots") or 0)
            evidence = (
                f"{int(window.detail.get('active_skus') or 0)} active SKU(s) "
                f"leave {slots} development slot(s), with {developing} "
                f"program(s) running and {queued} waiting"
            )
    elif department.department_id == "DEPT-SALES":
        suppressed = account_acquisition.suppressed_cadences_since(
            conn, sim_date, days=SUSTAINED_DAYS
        )
        if suppressed >= 2:
            qualified = True
            basis = "suppressed new-account cadences"
            evidence = (
                "the new-account cadence found no spare Sales head "
                f"{suppressed} time(s) in the last {SUSTAINED_DAYS} days, so "
                "no prospect reached the pipeline"
            )
    elif department.department_id == WAREHOUSE_DEPARTMENT:
        if qualified and not _dock_heads_add_capacity(window, department):
            # Past a full crew the dock's lever is a shift or more space, and
            # asking the CEO to hire would spend payroll on hours nobody can
            # schedule. `_saturation_notes` says so in the briefing instead.
            return None

    if not qualified:
        return None

    # Heads already in the pipeline count: a requisition approved last month is
    # five weeks from being a head, and re-proposing it every cadence is how a
    # department ends up overstaffed once they all arrive.
    count = min(
        MAX_PROPOSED_HEADS,
        _heads_to_target(department.headcount, projected.latest)
        - department.open_reqs,
    )
    if count <= 0:
        return None

    return StaffingProposal(
        proposal_id=f"HRP-{sim_date:%Y%m%d}-HIRE-{department.department_id}",
        kind="requisition",
        department_id=department.department_id,
        department_name=department.name,
        role_title=_ROLE_TITLES.get(
            department.department_id, "Individual contributor"
        ),
        headcount=department.headcount,
        avg_salary=department.avg_salary,
        proposed_count=count,
        utilization=projected.latest,
        observed_days=window.observed_days,
        window_days=HIRE_WINDOW_DAYS,
        basis=basis,
        rationale=_hire_rationale(
            department, projected, basis, evidence, count
        ),
        priority=priority,
    )


def _cut_proposal(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    department: _Department,
    priority: int,
) -> StaffingProposal | None:
    if department.headcount <= 1 or department.pending_reductions:
        return None
    window = _window(
        conn, sim_date, department.department_id, window_days=CUT_WINDOW_DAYS
    )
    if not window.sustained_below(CUT_UTILIZATION):
        return None
    surplus = department.headcount - _heads_for_load(
        department.headcount, window.mean
    )
    count = max(0, min(surplus, department.headcount - 1))
    if count <= 0:
        return None
    return StaffingProposal(
        proposal_id=f"HRP-{sim_date:%Y%m%d}-CUT-{department.department_id}",
        kind="reduction",
        department_id=department.department_id,
        department_name=department.name,
        role_title=_ROLE_TITLES.get(
            department.department_id, "Individual contributor"
        ),
        headcount=department.headcount,
        avg_salary=department.avg_salary,
        proposed_count=count,
        utilization=window.mean,
        observed_days=window.observed_days,
        window_days=CUT_WINDOW_DAYS,
        basis="twelve-week trailing load",
        rationale=(
            f"{window.observed_days} published day(s) of the last "
            f"{CUT_WINDOW_DAYS} average {window.mean:.0%}, without reaching "
            f"the {CUT_UTILIZATION:.0%} floor. Releasing {count} of "
            f"{department.headcount} head(s) returns it to the "
            f"{TARGET_UTILIZATION:.0%} target band; Finance rules on the "
            "severance."
        ),
        priority=priority,
    )


def _project(window: _Window, factor: float | None) -> _Window:
    """Restate every day of a window at a projected demand level.

    The whole series moves, so the consistency test is asked at the level the
    department is about to face rather than the one it has left: a desk that sat
    flat at 70% with twice its demand already planned is projected past the line
    on every one of those days, and that is the case the forward view exists to
    catch. Scaling only the mean and the latest value left the breach share
    describing the old level, so a forecast could add heads to a desk the
    trailing load had already qualified and do nothing for any other.

    What a factor cannot do is invent observations. The day count is untouched,
    so a department with a fortnight of silence still fails the evidence floor
    however large its forecast.
    """
    if factor is None or factor == 1.0:
        return window
    return replace(
        window,
        utilization=tuple(value * factor for value in window.utilization),
    )


def _heads_to_target(headcount: int, utilization: float) -> int:
    """Heads that bring the current load back inside the target band."""
    if headcount <= 0:
        return 1
    return max(1, _heads_for_load(headcount, utilization) - headcount)


def _heads_for_load(headcount: int, utilization: float) -> int:
    """The head count this load would sit inside the target band on."""
    if headcount <= 0:
        return 1
    load = headcount * max(0.0, utilization)
    return max(1, math.ceil(load / TARGET_UTILIZATION - 1e-9))


def _hire_rationale(
    department: _Department,
    window: _Window,
    basis: str,
    evidence: str,
    count: int,
) -> str:
    head = (
        f"{window.observed_days} published day(s) in the last "
        f"{window.window_days} average {window.mean:.0%} against the capacity "
        f"{department.headcount} head(s) produce ({basis})"
        if window.observed_days
        else f"the {basis} is over the line"
    )
    if evidence:
        head += f": {evidence}"
    tail = (
        f". {count} more head(s) returns it to the "
        f"{TARGET_UTILIZATION:.0%} target band"
    )
    if department.open_reqs:
        tail += (
            f", net of {department.open_reqs} already in the pipeline"
        )
    return head + tail + "."


def _dock_heads_add_capacity(
    window: _Window,
    department: _Department,
) -> bool:
    """Whether a warehouse head would actually buy dock hours.

    The concurrent crew is capped by the building's planned crew, so beyond a
    full complement heads add nothing: the levers are then the shift count the
    Warehouse agent owns and the space the CEO buys.
    """
    cap = int(window.detail.get("heads_per_shift_cap") or 0)
    if cap <= 0:
        return True
    return department.headcount < cap


def _saturation_notes(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[str]:
    """Overload no requisition can fix, said out loud rather than dropped."""
    window = _window(
        conn, sim_date, WAREHOUSE_DEPARTMENT, window_days=HIRE_WINDOW_DAYS
    )
    if not window.sustained_above(HIRE_UTILIZATION):
        return []
    department = _departments(conn).get(WAREHOUSE_DEPARTMENT)
    if department is None or _dock_heads_add_capacity(window, department):
        return []
    shifts = int(window.detail.get("shifts") or 0)
    max_shifts = int(window.detail.get("max_shifts") or 0)
    lever = (
        "the shift count is already at its ceiling, so the remaining levers "
        "are pallet space and 3PL overflow"
        if max_shifts and shifts >= max_shifts
        else (
            f"the next lever is a shift, not a head ({shifts} of "
            f"{max_shifts} scheduled)"
        )
    )
    return [
        f"- Warehouse has run at {window.mean:.0%} of scheduled labour hours "
        f"across {window.observed_days} published day(s) with a full crew of "
        f"{department.headcount}: {lever}."
    ]


__all__ = [
    "CUT_UTILIZATION",
    "CUT_WINDOW_DAYS",
    "HIRE_UTILIZATION",
    "HIRE_WINDOW_DAYS",
    "HIRING_ORDER",
    "MIN_CUT_OBSERVATIONS",
    "MIN_HIRE_OBSERVATIONS",
    "SUSTAINED_DAYS",
    "StaffingProposal",
    "TARGET_UTILIZATION",
    "briefing_rows",
    "hiring_nudges",
    "proposals",
]
