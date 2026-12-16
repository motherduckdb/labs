"""The quarterly accountability loop: one KPI per department, with consequences.

The board meeting used to be a memo nobody was measured against. This module is
the mechanism that gives it teeth, and it is deliberately mechanical:

    propose   at each board meeting the CEO names ONE metric and ONE numeric
              target per department for the quarter that starts today. The
              choice is bounded by the registry below — a metric the company
              cannot compute is not a target, it is a slogan.
    grade     at the *next* board meeting each of those rows is graded by
              re-running its evaluator over the quarter that just closed and
              comparing the number to the target. No LLM is asked whether the
              quarter went well. `verdict` is arithmetic.
    pay       a department that hit its target earns a quarter-month (about a
              week) of its own base payroll as a bonus, paid through the
              ordinary payroll run that covers `bonus_due_date`. Real cash, in
              the P&L and in cash_daily.

Everything here is a pure function of persisted rows, which is what makes it
replay-safe. Grading only ever touches rows still marked `pending`, so replaying
a board day cannot re-award a bonus, and the bonus lands on whichever payroll
period contains its due date — exactly one period contains any given date.

The metric set is small on purpose. Seven departments, one computable number
each, all of them already produced by the daily engine.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from math import isfinite
from typing import Any, Callable, Literal, Sequence

import duckdb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentic_company.engine.simtime import fiscal_quarter, quarter_start

HIGHER_IS_BETTER = "higher_is_better"
LOWER_IS_BETTER = "lower_is_better"
# Some numbers are only good in a band. Inventory days on hand is the example:
# graded lower-is-better, an empty warehouse scores perfectly, so the incentive
# pays the planner for starving the shelf. A banded metric is hit by landing near
# its target from either side.
WITHIN_BAND = "within_band"

# How far either side of a banded target still counts as hitting it. Wide enough
# that a receipt landing a few days early or late is not a miss, tight enough
# that half the target is. The supply briefing reads days of inventory against
# the same band, so what the planner is told to hold is what the bonus pays for.
BAND_LOW = 0.75
BAND_HIGH = 1.25

VERDICT_PENDING = "pending"
VERDICT_HIT = "hit"
VERDICT_MISS = "miss"
VERDICT_NO_DATA = "no_data"

# Who chose the number. A memo is allowed to name fewer than seven departments,
# and the registry fills the silence so no seat spends a quarter unmeasured — but
# a filled silence is not a commitment, and the row has to say which it was. A
# default is graded, because the HR consequences of a miss are the reason the
# fallback exists; it earns no bonus, because a bonus is payment against a
# promise and nobody made one.
SOURCE_CEO = "ceo"
SOURCE_DEFAULT = "default"

# A quarter-month (about a week) of the department's own base payroll. Visible
# in the month's cash and P&L without paying out an unrealistic comp bump: a
# department hitting every quarterly target all year earns roughly one month of
# payroll across the year, not one month per quarter.
BONUS_MONTHS_OF_PAYROLL = 0.25

# Revenue attributed to paid media must clear both the media dollar and a
# conservative product-cost allowance before it counts as paid contribution.
# Unlike blended ROAS, the resulting dollar measure rewards profitable scale
# instead of rewarding Marketing for keeping an efficient denominator tiny.
PAID_CONTRIBUTION_REVENUE_HURDLE = 1.5
PAID_ATTRIBUTED_GROSS_MARGIN_RATE = (
    1.0 / PAID_CONTRIBUTION_REVENUE_HURDLE
)

Evaluator = Callable[[duckdb.DuckDBPyConnection, date, date], float | None]


@dataclass(frozen=True)
class Metric:
    """One computable department number and how to read it.

    `evaluate(conn, start, end)` measures the half-open window `[start, end)`
    and returns None when the window genuinely holds no data — a quarter with no
    ad spend has no ROAS, and scoring that as a miss would punish a department
    for a decision it did not make.
    """

    key: str
    department_id: str
    role: str  # "" where the department has no agent of its own
    label: str
    unit: str
    direction: str
    default_target: float
    # The range a target may be set inside. The floor is where hitting the
    # number stops being an achievement worth a week of payroll — a target of
    # zero launches is met by doing nothing, and the bonus is real cash. The
    # ceiling is where a target stops being a plan; it also closes the mirror
    # loophole on any lower-is-better or banded metric, where an enormous
    # target is the one nobody can miss. Both are wide of the default on
    # purpose: the board is meant to choose, including to choose modestly after
    # a bad quarter.
    min_target: float
    max_target: float
    evaluate: Evaluator

    def format_value(self, value: float | None) -> str:
        if value is None:
            return "no data"
        if self.unit == "$":
            return f"${value:,.0f}"
        if self.unit == "x":
            return f"{value:.2f}x"
        if self.unit == "":
            return f"{value:,.1f}"
        return f"{value:,.1f} {self.unit}"

    def grade_against(self, actual: float | None, target: float) -> str:
        if actual is None:
            return VERDICT_NO_DATA
        if self.direction == WITHIN_BAND:
            low, high = self.band(target)
            return VERDICT_HIT if low <= actual <= high else VERDICT_MISS
        if self.direction == LOWER_IS_BETTER:
            return VERDICT_HIT if actual <= target else VERDICT_MISS
        return VERDICT_HIT if actual >= target else VERDICT_MISS

    def band(self, target: float) -> tuple[float, float]:
        """The inclusive range a banded target is hit inside."""
        return target * BAND_LOW, target * BAND_HIGH

    def target_error(self, target: float) -> str | None:
        """Why this number cannot be a paid commitment, or None if it can."""
        if not isfinite(target):
            return f"the {self.label} target has to be a finite number"
        if not self.min_target <= target <= self.max_target:
            return (
                f"a {self.label} target has to be between "
                f"{self.format_value(self.min_target)} and "
                f"{self.format_value(self.max_target)}; "
                f"{self.format_value(target)} is outside the range the board "
                "can pay a bonus against"
            )
        return None


# ---------------------------------------------------------------- evaluators


def _scalar(
    conn: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()
) -> Any:
    row = conn.execute(sql, list(params)).fetchone()
    return row[0] if row else None


def _optional(value: Any) -> float | None:
    return None if value is None else float(value)


def _daily_average(column: str) -> Evaluator:
    """Mean of a `finance.kpi_daily` column across the window.

    A quarterly figure rather than the closing day's: the department is
    accountable for the whole quarter, and a single good Friday should not
    settle it.

    Every day the engine could measure counts, zeros included. Only a NULL is
    skipped, and a NULL means the day was not measurable at all — which is why
    `engine.finance` writes one instead of a zero when the denominator is
    missing. Filtering out the zeros as well let a stockout delete itself from
    the average, so a quarter that ran dry every other day scored better than
    one that held its band.
    """

    def evaluate(
        conn: duckdb.DuckDBPyConnection, start: date, end: date
    ) -> float | None:
        return _optional(
            _scalar(
                conn,
                f"SELECT avg({column}) FROM finance.kpi_daily "
                f"WHERE sim_date >= ? AND sim_date < ? AND {column} IS NOT NULL",
                [start, end],
            )
        )

    return evaluate


def _wholesale_revenue_per_account(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> float | None:
    """Invoiced wholesale revenue in the quarter, per active retail account.

    Measured off `finance.ar_invoices` rather than the consolidated P&L because
    that is the same surface Sales is allowed to see — the number it is graded
    on has to be one it can watch.
    """
    accounts = int(
        _scalar(
            conn,
            "SELECT count(*) FROM wholesale.retail_accounts "
            "WHERE coalesce(status, 'active') = 'active'",
        )
        or 0
    )
    if accounts <= 0:
        return None
    invoiced = _scalar(
        conn,
        "SELECT sum(amount)::DOUBLE FROM finance.ar_invoices "
        "WHERE sim_date >= ? AND sim_date < ?",
        [start, end],
    )
    if invoiced is None:
        return None
    return float(invoiced) / accounts


def _marketing_roas(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> float | None:
    row = conn.execute(
        "SELECT coalesce(sum(spend), 0)::DOUBLE, "
        "       coalesce(sum(attributed_revenue), 0)::DOUBLE "
        "FROM marketing.ad_spend_daily WHERE sim_date >= ? AND sim_date < ?",
        [start, end],
    ).fetchone() or (0.0, 0.0)
    spend = float(row[0] or 0.0)
    if spend <= 0:
        return None
    return float(row[1] or 0.0) / spend


def _marketing_paid_contribution(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> float | None:
    row = conn.execute(
        "SELECT coalesce(sum(spend), 0)::DOUBLE, "
        "       coalesce(sum(attributed_revenue), 0)::DOUBLE "
        "FROM marketing.ad_spend_daily WHERE sim_date >= ? AND sim_date < ?",
        [start, end],
    ).fetchone() or (0.0, 0.0)
    spend = float(row[0] or 0.0)
    if spend <= 0:
        return None
    attributed_revenue = float(row[1] or 0.0)
    return attributed_revenue * PAID_ATTRIBUTED_GROSS_MARGIN_RATE - spend


def _units_shipped_per_head(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> float | None:
    """Units shipped per scheduled head per day, across the quarter's shifts."""
    row = conn.execute(
        "SELECT coalesce(sum(units_shipped_actual), 0)::DOUBLE, "
        "       coalesce(sum(headcount_scheduled), 0)::DOUBLE "
        "FROM ops.warehouse_shifts "
        "WHERE sim_date >= ? AND sim_date < ? AND coalesce(headcount_scheduled, 0) > 0",
        [start, end],
    ).fetchone() or (0.0, 0.0)
    heads = float(row[1] or 0.0)
    if heads <= 0:
        return None
    return float(row[0] or 0.0) / heads


def _launches_in_quarter(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> float | None:
    """SKUs that actually reached the catalog. Zero is a real answer here."""
    return float(
        _scalar(
            conn,
            "SELECT count(*) FROM catalog.skus "
            "WHERE created_sim_date >= ? AND created_sim_date < ?",
            [start, end],
        )
        or 0
    )


def _csat(conn: duckdb.DuckDBPyConnection, start: date, end: date) -> float | None:
    return _optional(
        _scalar(
            conn,
            "SELECT avg(score) FROM cx.csat_responses "
            "WHERE sim_date >= ? AND sim_date < ?",
            [start, end],
        )
    )


# ---------------------------------------------------------------- the registry

METRICS: dict[str, Metric] = {
    metric.key: metric
    for metric in (
        Metric(
            key="operating_runway_weeks",
            department_id="DEPT-FINANCE",
            role="finance",
            label="operating runway",
            unit="weeks",
            direction=HIGHER_IS_BETTER,
            default_target=26.0,
            # Two months of runway is not an achievement; ten years is not a plan.
            min_target=8.0,
            max_target=520.0,
            # Not `runway_weeks`: that one divides liquidity by a cost-only
            # basis, so it never moves when the revenue engine dies and would
            # pay Finance a bonus on a company collecting nothing.
            evaluate=_daily_average("operating_runway_weeks"),
        ),
        Metric(
            key="inventory_days_on_hand",
            department_id="DEPT-SUPPLYCHAIN",
            role="supply_chain",
            label="inventory days on hand",
            unit="days",
            # Banded, not lower-is-better: cover is a cost when it is too deep
            # and a stockout when it is too thin, and only one of those used to
            # be gradeable. One day of inventory beat the target outright.
            direction=WITHIN_BAND,
            # Sixty sits *below* the ~70-day production-plus-ocean lead time on
            # purpose, and the mismatch is not an oversight. `dio` counts the
            # shelf and nothing else — `inventory_value` is `on_hand * cost`
            # (engine/inventory.py) over trailing daily COGS — while the goods
            # covering that lead time are still on the water, carried in
            # `on_order`. Covering the pipeline is the replenishment policy's
            # job, not this metric's: it buys against the inventory *position*,
            # `on_hand + on_order - allocated`, at reorder_point_days=100 up to
            # target_days_of_supply=165 (engine/params.py). So a shelf holding
            # far less than a lead time is what a correctly run importer looks
            # like, and raising this target to "clear" the lead time would grade
            # the position twice and make the band unreachable. The shipped runs
            # bear that out: quarterly averages cluster in the tens of days, and
            # 60 ± 25% is the band that contains them from both sides.
            default_target=60.0,
            # Banded, so both ends are exploits: 20 days keeps the floor above a
            # shelf run deliberately dry, 180 above a warehouse nobody empties.
            min_target=20.0,
            max_target=180.0,
            evaluate=_daily_average("dio"),
        ),
        Metric(
            key="wholesale_revenue_per_account",
            department_id="DEPT-SALES",
            role="sales",
            label="invoiced wholesale revenue per active account",
            unit="$",
            direction=HIGHER_IS_BETTER,
            default_target=1_000_000.0,
            min_target=100_000.0,
            max_target=20_000_000.0,
            evaluate=_wholesale_revenue_per_account,
        ),
        Metric(
            key="marketing_paid_contribution",
            department_id="DEPT-MARKETING",
            role="marketing",
            label="paid contribution after media and product-cost allowance",
            unit="$",
            direction=HIGHER_IS_BETTER,
            default_target=100_000.0,
            min_target=1_000.0,
            max_target=100_000_000.0,
            evaluate=_marketing_paid_contribution,
        ),
        Metric(
            key="marketing_roas",
            department_id="DEPT-MARKETING",
            role="marketing",
            label="blended ROAS",
            unit="x",
            direction=HIGHER_IS_BETTER,
            default_target=3.0,
            # Below 1.5x the ad spend has not paid for the goods it sold.
            min_target=1.5,
            max_target=20.0,
            evaluate=_marketing_roas,
        ),
        Metric(
            key="units_shipped_per_head",
            department_id="DEPT-WAREHOUSE",
            role="warehouse",
            label="units shipped per scheduled head per day",
            unit="units",
            direction=HIGHER_IS_BETTER,
            default_target=150.0,
            min_target=50.0,
            max_target=1_000.0,
            evaluate=_units_shipped_per_head,
        ),
        Metric(
            key="launches_per_quarter",
            department_id="DEPT-PRODUCT",
            role="product",
            label="SKUs launched in the quarter",
            unit="",
            direction=HIGHER_IS_BETTER,
            default_target=1.0,
            # A quarter that ships nothing cannot be the quarter Product is paid
            # for, so one launch is the floor rather than zero.
            min_target=1.0,
            max_target=12.0,
            evaluate=_launches_in_quarter,
        ),
        Metric(
            key="csat",
            department_id="DEPT-CX",
            role="",
            label="average CSAT",
            unit="",
            direction=HIGHER_IS_BETTER,
            default_target=4.2,
            # CSAT is scored 1-5, so a floor of 3.5 is the bottom of "served well".
            min_target=3.5,
            max_target=5.0,
            evaluate=_csat,
        ),
    )
}

# department -> the metric keys the CEO may choose from for it. One each today;
# the shape is a tuple so a second computable metric is an additive change.
DEPARTMENT_METRICS: dict[str, tuple[str, ...]] = {}
for _metric in METRICS.values():
    DEPARTMENT_METRICS.setdefault(_metric.department_id, ())
    DEPARTMENT_METRICS[_metric.department_id] += (_metric.key,)

METRICS_BY_ROLE: dict[str, tuple[str, ...]] = {}
for _metric in METRICS.values():
    if _metric.role:
        METRICS_BY_ROLE.setdefault(_metric.role, ())
        METRICS_BY_ROLE[_metric.role] += (_metric.key,)

_DEPARTMENT_IDS = tuple(sorted(DEPARTMENT_METRICS))
_METRIC_KEYS = tuple(sorted(METRICS))


# ---------------------------------------------------------------- the CEO's proposal


class DepartmentKPITarget(BaseModel):
    """One department's KPI for the coming quarter, as the CEO sets it."""

    model_config = ConfigDict(extra="forbid")

    department_id: Literal[_DEPARTMENT_IDS] = Field(  # type: ignore[valid-type]
        description="Exact department id from the board briefing.",
    )
    metric_key: Literal[_METRIC_KEYS] = Field(  # type: ignore[valid-type]
        description="Exact metric key offered for that department.",
    )
    target: float = Field(
        description=(
            "The numeric target, in the unit the briefing states, and inside "
            "the range the briefing gives for that metric. It is graded "
            "mechanically at the next board meeting and a hit is paid in cash, "
            "so a number the department cannot miss is not available."
        )
    )

    @model_validator(mode="after")
    def _metric_belongs_to_the_department(self) -> "DepartmentKPITarget":
        allowed = DEPARTMENT_METRICS.get(self.department_id, ())
        if self.metric_key not in allowed:
            raise ValueError(
                f"{self.metric_key} is not a metric of {self.department_id}; "
                f"choose one of {', '.join(allowed) or 'none'}"
            )
        return self

    @model_validator(mode="after")
    def _target_is_something_to_achieve(self) -> "DepartmentKPITarget":
        """A target is a promise the company pays for keeping.

        The grader is arithmetic and the bonus is real cash, so a target set
        below the floor of its metric would be a week of payroll awarded for
        the quarter happening at all. The range is the registry's, not a
        judgement about ambition: the board is free to be modest inside it.
        """
        error = METRICS[self.metric_key].target_error(self.target)
        if error is not None:
            raise ValueError(error)
        return self


# ---------------------------------------------------------------- windows


def previous_quarter_window(sim_date: date) -> tuple[date, date]:
    """The last full quarter before the one containing `sim_date`."""
    current = quarter_start(sim_date)
    return quarter_start(current - timedelta(days=1)), current


def quarter_to_date_window(sim_date: date) -> tuple[date, date]:
    """The quarter in progress, up to but excluding today."""
    return quarter_start(sim_date), sim_date


# ---------------------------------------------------------------- bonus sizing


def bonus_for(conn: duckdb.DuckDBPyConnection, department_id: str) -> float:
    """A quarter-month (about a week) of the department's base payroll, at today's roster.

    Base salary only: a bonus does not carry the benefits load the recurring
    payroll rows carry, and pretending otherwise would inflate the award beyond
    what the constant says.
    """
    row = conn.execute(
        "SELECT coalesce(current_headcount, 0), coalesce(avg_salary, 0)::DOUBLE "
        "FROM hr.departments WHERE department_id = ?",
        [department_id],
    ).fetchone()
    if not row:
        return 0.0
    heads, salary = int(row[0] or 0), float(row[1] or 0.0)
    if heads <= 0 or salary <= 0:
        return 0.0
    return round(heads * salary * BONUS_MONTHS_OF_PAYROLL / 12.0, 2)


def due_bonuses(
    conn: duckdb.DuckDBPyConnection, period_start: date, period_end: date
) -> dict[str, float]:
    """Awarded bonuses whose due date falls in this payroll period.

    Exactly one payroll period contains any given due date, so the award needs
    no paid flag — which is what keeps a replayed payroll day from paying twice.
    """
    rows = conn.execute(
        "SELECT department_id, sum(bonus_amount)::DOUBLE FROM comms.department_kpis "
        "WHERE verdict = ? AND bonus_amount IS NOT NULL AND bonus_amount > 0 "
        "AND bonus_due_date >= ? AND bonus_due_date <= ? "
        "GROUP BY department_id",
        [VERDICT_HIT, period_start, period_end],
    ).fetchall()
    return {str(row[0]): float(row[1] or 0.0) for row in rows}


# ---------------------------------------------------------------- read


def _rows(
    conn: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    cur = conn.execute(sql, list(params))
    if cur.description is None:
        return []
    columns = [description[0] for description in cur.description]
    return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


def current_target(
    conn: duckdb.DuckDBPyConnection, sim_date: date, department_id: str
) -> dict[str, Any] | None:
    """The department's live target for the quarter containing `sim_date`."""
    found = _rows(
        conn,
        "SELECT kpi_id, fiscal_quarter, metric_key, target, verdict, target_source "
        "FROM comms.department_kpis "
        "WHERE department_id = ? AND fiscal_quarter = ? "
        "ORDER BY kpi_id LIMIT 1",
        [department_id, fiscal_quarter(sim_date)],
    )
    return found[0] if found else None


def last_verdict(
    conn: duckdb.DuckDBPyConnection, sim_date: date, department_id: str
) -> dict[str, Any] | None:
    """The most recent graded quarter for the department."""
    found = _rows(
        conn,
        "SELECT fiscal_quarter, metric_key, target, actual, verdict, bonus_amount, "
        "       target_source FROM comms.department_kpis "
        "WHERE department_id = ? AND verdict <> ? AND graded_date IS NOT NULL "
        "AND graded_date <= ? ORDER BY graded_date DESC, kpi_id DESC LIMIT 1",
        [department_id, VERDICT_PENDING, sim_date],
    )
    return found[0] if found else None


def graded_quarter(
    conn: duckdb.DuckDBPyConnection, fiscal_quarter_label: str
) -> list[dict[str, Any]]:
    return _rows(
        conn,
        "SELECT department_id, metric_key, target, target_source, actual, verdict, "
        "       bonus_amount, bonus_due_date FROM comms.department_kpis "
        "WHERE fiscal_quarter = ? ORDER BY department_id",
        [fiscal_quarter_label],
    )


# ---------------------------------------------------------------- write


def _complete_slate(
    targets: Sequence[DepartmentKPITarget],
) -> list[tuple[DepartmentKPITarget, str]]:
    """The board's slate, with any department it did not name filled in.

    Each row is paired with who chose it. Order is the board's own first, so a
    duplicate resolves to what the CEO actually said rather than to the default
    standing in for it.
    """
    named = {item.department_id for item in targets}
    filled = [(item, SOURCE_CEO) for item in targets]
    for department_id in _DEPARTMENT_IDS:
        if department_id in named:
            continue
        key = DEPARTMENT_METRICS[department_id][0]
        filled.append(
            (
                DepartmentKPITarget(
                    department_id=department_id,
                    metric_key=key,
                    target=METRICS[key].default_target,
                ),
                SOURCE_DEFAULT,
            )
        )
    return filled


def set_targets(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    targets: Sequence[DepartmentKPITarget],
) -> list[str]:
    """Persist the CEO's targets for the quarter starting at `sim_date`.

    Ids are `KPI-<quarter>-<department>`, and the quarter's rows are cleared
    first, so replaying a board day rewrites the quarter rather than doubling
    it.

    Every department is measured every quarter. The slate the model returns is
    allowed to be partial — the field defaults to empty and a memo that names
    two departments is schema-valid — but a skipped seat is not an unmeasured
    one: it falls back to that department's first registry metric at its default
    target. Leaving the gap open would make a promise every persona is given
    ("the board sets your department one number a quarter") false for the whole
    quarter, and would silently switch off the HR consequences that ride on the
    verdict. The board still owns every number it actually states; the default
    only fills a silence, and `target_source` records which of the two each row
    is so a filled silence is never rendered, or paid for, as a commitment.
    Duplicate departments keep the first mention.
    """
    quarter = fiscal_quarter(sim_date)
    conn.execute(
        "DELETE FROM comms.department_kpis WHERE fiscal_quarter = ?", [quarter]
    )
    written: list[str] = []
    seen: set[str] = set()
    for item, source in _complete_slate(targets):
        if item.department_id in seen:
            continue
        seen.add(item.department_id)
        kpi_id = f"KPI-{quarter}-{item.department_id}"
        conn.execute(
            "INSERT INTO comms.department_kpis (kpi_id, sim_date, fiscal_quarter, "
            "department_id, metric_key, target, target_source, actual, verdict, "
            "graded_date, bonus_amount, bonus_due_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, NULL)",
            [
                kpi_id,
                sim_date,
                quarter,
                item.department_id,
                item.metric_key,
                float(item.target),
                source,
                VERDICT_PENDING,
            ],
        )
        written.append(kpi_id)
    return written


def grade_previous_quarter(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    award_bonuses: bool = True,
) -> list[dict[str, Any]]:
    """Compute verdicts for the quarter that just closed. No judgment involved.

    Only `pending` rows are touched, which makes the call idempotent: a replayed
    board day re-reads the same graded rows instead of re-awarding their
    bonuses.
    """
    start, end = previous_quarter_window(sim_date)
    quarter = fiscal_quarter(start)
    pending = _rows(
        conn,
        "SELECT kpi_id, department_id, metric_key, target, target_source "
        "FROM comms.department_kpis "
        "WHERE fiscal_quarter = ? AND verdict = ? ORDER BY kpi_id",
        [quarter, VERDICT_PENDING],
    )
    for row in pending:
        metric = METRICS.get(str(row["metric_key"]))
        if metric is None:
            continue
        target = float(row["target"] if row["target"] is not None else metric.default_target)
        actual = metric.evaluate(conn, start, end)
        verdict = metric.grade_against(actual, target)
        # A default is measured and its miss carries, but cash only follows a
        # number the board actually committed to.
        promised = row["target_source"] != SOURCE_DEFAULT
        bonus = (
            bonus_for(conn, str(row["department_id"]))
            if award_bonuses and promised and verdict == VERDICT_HIT
            else 0.0
        )
        conn.execute(
            "UPDATE comms.department_kpis SET actual = ?, verdict = ?, "
            "graded_date = ?, bonus_amount = ?, bonus_due_date = ? WHERE kpi_id = ?",
            [
                actual,
                verdict,
                sim_date,
                bonus,
                sim_date if bonus > 0 else None,
                row["kpi_id"],
            ],
        )
    return graded_quarter(conn, quarter)


# ---------------------------------------------------------------- rendering


def _verdict_phrase(row: dict[str, Any]) -> str:
    metric = METRICS.get(str(row["metric_key"]))
    if metric is None:
        return str(row["verdict"])
    actual = metric.format_value(
        None if row["actual"] is None else float(row["actual"])
    )
    target = metric.format_value(
        None if row["target"] is None else float(row["target"])
    )
    bonus = float(row.get("bonus_amount") or 0.0)
    tail = f", bonus ${bonus:,.0f} paid" if bonus > 0 else ""
    # A verdict against a filled silence has to read as one, or the CEO takes
    # credit for a target it never set and cannot explain why no bonus followed.
    if row.get("target_source") == SOURCE_DEFAULT:
        tail += " (board default, no bonus attached)"
    return (
        f"{metric.label} {actual} vs target {target} — "
        f"**{str(row['verdict']).upper()}**{tail}"
    )


def board_accountability_lines(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> list[str]:
    """The CEO's memory of the board: last minute, board reaction, verdicts.

    Reads only the two comms tables, so it stays inside every role's purview and
    costs one query each.
    """
    lines: list[str] = []
    minute = _rows(
        conn,
        "SELECT sim_date, fiscal_quarter, body, board_feedback "
        "FROM comms.board_minutes WHERE sim_date <= ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    if minute:
        record = minute[0]
        lines.append(
            f"- Last board minute ({record['fiscal_quarter']}, "
            f"{record['sim_date']}): {_clip(record['body'], 700)}"
        )
        if record.get("board_feedback"):
            lines.append(
                f"- The board's reaction: {_clip(record['board_feedback'], 700)}"
            )
    graded = _rows(
        conn,
        "SELECT fiscal_quarter, department_id, metric_key, target, actual, verdict, "
        "       bonus_amount, target_source FROM comms.department_kpis "
        "WHERE graded_date IS NOT NULL AND graded_date <= ? "
        "AND graded_date = (SELECT max(graded_date) FROM comms.department_kpis "
        "                   WHERE graded_date <= ?) "
        "ORDER BY department_id",
        [sim_date, sim_date],
    )
    if graded:
        lines.append(f"- Last graded quarter ({graded[0]['fiscal_quarter']}):")
        lines += [
            f"  - {row['department_id']}: {_verdict_phrase(row)}" for row in graded
        ]
    live = _rows(
        conn,
        "SELECT department_id, metric_key, target, target_source "
        "FROM comms.department_kpis "
        "WHERE fiscal_quarter = ? ORDER BY department_id",
        [fiscal_quarter(sim_date)],
    )

    def stated(row: dict[str, Any]) -> str:
        metric = METRICS[str(row["metric_key"])]
        return (
            f"{row['department_id']} {metric.label} "
            f"{metric.format_value(float(row['target']))}"
        )

    usable = [
        row
        for row in live
        if str(row["metric_key"]) in METRICS and row["target"] is not None
    ]
    # Split by provenance. Telling the CEO it set a number it never proposed is
    # how a department ends up graded against a target nobody in the room chose.
    chosen = [row for row in usable if row["target_source"] != SOURCE_DEFAULT]
    filled = [row for row in usable if row["target_source"] == SOURCE_DEFAULT]
    if chosen:
        lines.append(
            f"- Targets you set for {fiscal_quarter(sim_date)}: "
            + "; ".join(stated(row) for row in chosen)
        )
    if filled:
        lines.append(
            "- Seats your memo did not name, on the board's standing default "
            "(measured and graded, but no bonus rides on them): "
            + "; ".join(stated(row) for row in filled)
        )
    return lines


def role_accountability_lines(
    conn: duckdb.DuckDBPyConnection, sim_date: date, role: str
) -> list[str]:
    """The two lines a department head gets: its live target, and last quarter.

    In-quarter tracking rides the target line rather than a third one — a target
    with no running number is decoration, and the briefing budget is hard.
    """
    department_ids = {
        METRICS[key].department_id for key in METRICS_BY_ROLE.get(role, ())
    }
    if not department_ids:
        return []
    department_id = sorted(department_ids)[0]

    lines: list[str] = []
    live = current_target(conn, sim_date, department_id)
    if live and str(live["metric_key"]) in METRICS and live["target"] is not None:
        metric = METRICS[str(live["metric_key"])]
        start, end = quarter_to_date_window(sim_date)
        so_far = metric.evaluate(conn, start, end) if end > start else None
        target = float(live["target"])
        if metric.direction == WITHIN_BAND:
            low, high = metric.band(target)
            stated = (
                f"{metric.format_value(target)}, and a hit is anywhere from "
                f"{metric.format_value(low)} to {metric.format_value(high)}"
            )
        else:
            qualifier = (
                "at least" if metric.direction == HIGHER_IS_BETTER else "at most"
            )
            stated = f"{qualifier} {metric.format_value(target)}"
        # The head has to know whether this is a number the CEO argued for or the
        # standing default that filled a silence — the second carries no bonus,
        # and it is the one worth asking the CEO about.
        origin = (
            " (the standing default, not named in the board memo; no bonus "
            "attached)"
            if live.get("target_source") == SOURCE_DEFAULT
            else ""
        )
        lines.append(
            f"- Your {live['fiscal_quarter']} board target: {metric.label} "
            f"{stated}{origin}. Quarter to date: {metric.format_value(so_far)}."
        )
    previous = last_verdict(conn, sim_date, department_id)
    if previous:
        lines.append(f"- Last quarter ({previous['fiscal_quarter']}): {_verdict_phrase(previous)}.")
    return lines


def _clip(text: Any, limit: int) -> str:
    text = str(text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def metric_menu_lines() -> list[str]:
    """The exact ids, keys, units and directions the board prompt must state."""
    lines = []
    for department_id in _DEPARTMENT_IDS:
        for key in DEPARTMENT_METRICS[department_id]:
            metric = METRICS[key]
            if metric.direction == WITHIN_BAND:
                low, high = metric.band(metric.default_target)
                direction = (
                    "hold it near the target — a hit is "
                    f"{metric.format_value(low)} to {metric.format_value(high)}, "
                    "so starving the shelf misses too"
                )
            elif metric.direction == HIGHER_IS_BETTER:
                direction = "higher is better"
            else:
                direction = "lower is better"
            unit = f", in {metric.unit}" if metric.unit else ""
            lines.append(
                f"- `{department_id}` — `{key}`: {metric.label}{unit} "
                f"({direction}; a defensible starting point is around "
                f"{metric.format_value(metric.default_target)}, and the target "
                f"has to fall between {metric.format_value(metric.min_target)} "
                f"and {metric.format_value(metric.max_target)})"
            )
    return lines


__all__ = [
    "BONUS_MONTHS_OF_PAYROLL",
    "DEPARTMENT_METRICS",
    "BAND_HIGH",
    "BAND_LOW",
    "HIGHER_IS_BETTER",
    "LOWER_IS_BETTER",
    "WITHIN_BAND",
    "METRICS",
    "METRICS_BY_ROLE",
    "VERDICT_HIT",
    "VERDICT_MISS",
    "VERDICT_NO_DATA",
    "VERDICT_PENDING",
    "SOURCE_CEO",
    "SOURCE_DEFAULT",
    "DepartmentKPITarget",
    "Metric",
    "board_accountability_lines",
    "bonus_for",
    "due_bonuses",
    "grade_previous_quarter",
    "graded_quarter",
    "current_target",
    "last_verdict",
    "metric_menu_lines",
    "previous_quarter_window",
    "quarter_to_date_window",
    "role_accountability_lines",
    "set_targets",
]
