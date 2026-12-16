"""Monthly forecast-bias measurement, and the nudges that keep it in band.

Once a month this compares the S&OP forecast the company committed to against
what actually shipped, splits the SKUs into cohorts, and records the realized
bias in `ground_truth.forecast_calibration`.

Read the direction of the nudges carefully, because it is counter-intuitive:
they push the bias **back into** the target band, not toward 1.0. The designed
behaviour of this company is that it under-forecasts proven winners and
over-forecasts new launches, and the bands encode that. When a month drifts out
of band the next briefing gets a line that steers the personas back — including,
when the company accidentally forecasts its core lines *accurately*, a line
telling it to anchor harder on last year. The calibration layer maintains the
dysfunction; it does not repair it. That is what makes the bias reliable enough
to be discoverable in the published data while still emerging from the personas
rather than from arithmetic.

Cohorts:
  * **launch**      — SKU live under six months at the start of the forecast
                      month. Target band: over-forecast (default 1.2–1.6).
  * **winner**      — live over six months and growing (the month's units beat
                      the previous month's). Target band: under-forecast
                      (default 0.85–0.95).
  * **established** — everything else. Measured, but no band and no nudge; a
                      flat or declining mature SKU carries no designed bias.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import duckdb

from agentic_company.config import Settings
from agentic_company.db.bulk import insert_rows
from agentic_company.engine.simtime import month_start

# A SKU younger than this at the start of the forecast month is a launch.
LAUNCH_WINDOW_DAYS = 183

LAUNCH = "launch"
WINNER = "winner"
ESTABLISHED = "established"

# Why a SKU-month can be measured but not counted. A forecast is only a forecast
# if the company spent the month trying to sell the SKU and was able to; when it
# wasn't, the ratio measures something else entirely and must not reach a cohort
# aggregate or a nudge.
EXCLUDED_DISCONTINUED = "discontinued"
EXCLUDED_SUPPLY_CONSTRAINED = "supply_constrained"
EXCLUDED_NO_SIGNAL = "no_demand_signal"

# A SKU must have been sellable for at least this share of the month for its
# shipments to support an estimate of unconstrained demand. Below it, scaling a
# handful of in-stock days up to a month is noise dressed as a measurement.
MIN_IN_STOCK_SHARE = 0.6


@dataclass(frozen=True)
class CohortBias:
    """One cohort's realized bias for a single closed month."""

    cohort: str
    forecast_month: date
    skus: int
    forecast_units: int
    actual_units: int
    bias: float | None
    band: tuple[float, float] | None
    in_band: bool
    nudge: str | None


def band_for(cohort: str, settings: Settings) -> tuple[float, float] | None:
    if cohort == WINNER:
        return (settings.bias.winners_low, settings.bias.winners_high)
    if cohort == LAUNCH:
        return (settings.bias.launches_low, settings.bias.launches_high)
    return None


def prior_month(sim_date: date) -> date:
    """The month that closed before `sim_date`."""
    return month_start(month_start(sim_date) - timedelta(days=1))


# ---------------------------------------------------------------- measurement


def _units_by_sku(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> dict[str, int]:
    rows = conn.execute(
        """
        SELECT sku, sum(units)::BIGINT FROM (
            SELECT sku, sum(qty) AS units FROM dtc.order_items
            WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
            UNION ALL
            SELECT sku, sum(qty_shipped) AS units FROM wholesale.wholesale_shipments
            WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
        ) GROUP BY sku
        """,
        [start, end, start, end],
    ).fetchall()
    return {sku: int(units or 0) for sku, units in rows}


def classify(
    launch_date: date | None,
    month: date,
    units_this_month: int,
    units_prior_month: int,
) -> str:
    if launch_date is not None and (month - launch_date).days < LAUNCH_WINDOW_DAYS:
        return LAUNCH
    if units_this_month > units_prior_month:
        return WINNER
    return ESTABLISHED


def run_calibration(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    forecast_month: date | None = None,
) -> list[CohortBias]:
    """Measure the closed month's forecast bias and record it.

    Idempotent: re-running for the same month replaces its rows.
    """
    month = forecast_month or prior_month(sim_date)
    month_end = month_start(month + timedelta(days=32))
    window_end = min(month_end, sim_date)

    forecasts = conn.execute(
        "SELECT sku, sum(forecast_units)::BIGINT FROM comms.forecasts "
        "WHERE forecast_month = ? AND sku IS NOT NULL GROUP BY sku",
        [month],
    ).fetchall()
    if not forecasts:
        return []

    actual = _units_by_sku(conn, month, window_end)
    previous = _units_by_sku(conn, month_start(month - timedelta(days=1)), month)
    lifecycle = {
        sku: (launch, discontinued)
        for sku, launch, discontinued in conn.execute(
            "SELECT sku, launch_date, discontinued_date FROM catalog.skus"
        ).fetchall()
    }
    availability = _availability(conn, month, window_end)

    measured: list[_Measurement] = []
    for sku, forecast_units in forecasts:
        forecast_units = int(forecast_units or 0)
        actual_units = actual.get(sku, 0)
        cohort = classify(
            lifecycle.get(sku, (None, None))[0], month, actual_units, previous.get(sku, 0)
        )
        in_stock, measured_days = availability.get(sku, (0, 0))
        measured.append(
            _measure(
                sku=sku,
                cohort=cohort,
                forecast_units=forecast_units,
                actual_units=actual_units,
                in_stock_days=in_stock,
                measured_days=measured_days,
                discontinued=lifecycle.get(sku, (None, None))[1],
                month=month,
                month_end=month_end,
            )
        )

    cohorts = _aggregate(measured, month, settings)
    nudge_by_cohort = {c.cohort: c.nudge for c in cohorts}

    rows = []
    for m in measured:
        band = band_for(m.cohort, settings)
        # `is_in_band` is a verdict on the band, so it stays NULL where there is
        # no band to be in (the `established` cohort) or nothing to judge.
        in_band = (
            None
            if band is None or m.bias is None or m.excluded_reason
            else bool(band[0] <= m.bias <= band[1])
        )
        rows.append(
            (
                f"CAL-{month:%Y%m}-{m.sku}",
                sim_date,
                month,
                m.sku,
                m.cohort,
                m.forecast_units,
                m.actual_units,
                m.bias,
                band[0] if band else None,
                band[1] if band else None,
                in_band,
                None if m.excluded_reason else nudge_by_cohort.get(m.cohort),
                m.in_stock_days,
                m.measured_days,
                m.unconstrained_units,
                m.excluded_reason,
            )
        )

    conn.execute(
        "DELETE FROM ground_truth.forecast_calibration WHERE forecast_month = ?", [month]
    )
    insert_rows(
        conn,
        "ground_truth.forecast_calibration",
        [
            "calibration_id", "sim_date", "forecast_month", "sku", "cohort",
            "forecast_units", "actual_units", "bias_ratio", "target_band_low",
            "target_band_high", "is_in_band", "nudge_applied",
            "in_stock_days", "measured_days", "unconstrained_units", "excluded_reason",
        ],
        rows,
    )
    return cohorts


@dataclass(frozen=True)
class _Measurement:
    """One SKU-month, and whether it says anything about forecasting skill."""

    sku: str
    cohort: str
    forecast_units: int
    actual_units: int
    in_stock_days: int
    measured_days: int
    unconstrained_units: int | None
    bias: float | None
    excluded_reason: str | None


def _measure(
    *,
    sku: str,
    cohort: str,
    forecast_units: int,
    actual_units: int,
    in_stock_days: int,
    measured_days: int,
    discontinued: date | None,
    month: date,
    month_end: date,
) -> _Measurement:
    """Turn shipments into a bias ratio, or say why they cannot be one.

    Two things make a ratio meaningless, and both showed up in the first live
    run. A SKU **discontinued** during the month stops selling because the
    company decided to stop selling it — a 15,500-unit plan against 33 shipped
    units measures a portfolio call, not a forecast. And a SKU that was **out of
    stock** for much of the month shipped less than it could have sold, so its
    actuals understate demand and the forecast looks high for a supply reason.

    Where there is enough in-stock time to extrapolate, the denominator becomes
    estimated unconstrained demand rather than raw shipments, which is what the
    forecast was actually a prediction of.
    """
    def excluded(reason: str, unconstrained: int | None = None) -> _Measurement:
        return _Measurement(
            sku, cohort, forecast_units, actual_units, in_stock_days, measured_days,
            unconstrained, (forecast_units / actual_units) if actual_units > 0 else None,
            reason,
        )

    if discontinued is not None and discontinued < month_end:
        return excluded(EXCLUDED_DISCONTINUED)
    if measured_days <= 0 or in_stock_days <= 0:
        return excluded(EXCLUDED_NO_SIGNAL)
    if in_stock_days < MIN_IN_STOCK_SHARE * measured_days:
        return excluded(EXCLUDED_SUPPLY_CONSTRAINED)

    unconstrained = int(round(actual_units * measured_days / in_stock_days))
    bias = (forecast_units / unconstrained) if unconstrained > 0 else None
    return _Measurement(
        sku, cohort, forecast_units, actual_units, in_stock_days, measured_days,
        unconstrained, bias, None,
    )


def _availability(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> dict[str, tuple[int, int]]:
    """Per SKU: `(days in stock, days measured)` over `[start, end)`."""
    rows = conn.execute(
        "SELECT sku, sum(CASE WHEN coalesce(is_stocked_out, false) THEN 0 ELSE 1 END), "
        "       count(*) FROM ops.inventory_snapshots "
        "WHERE sim_date >= ? AND sim_date < ? GROUP BY sku",
        [start, end],
    ).fetchall()
    return {sku: (int(in_stock or 0), int(total or 0)) for sku, in_stock, total in rows}


def _aggregate(
    measured: list[_Measurement],
    month: date,
    settings: Settings,
) -> list[CohortBias]:
    """Roll SKUs into cohorts.

    Aggregate bias is unit-weighted, not a mean of ratios — one 40-unit SKU
    forecast at 8x should not swing the cohort. Excluded SKU-months are dropped
    entirely rather than down-weighted: a discontinued line's ratio is not a
    small amount of evidence about forecasting, it is none.
    """
    out: list[CohortBias] = []
    for cohort in (LAUNCH, WINNER, ESTABLISHED):
        members = [
            m for m in measured if m.cohort == cohort and m.excluded_reason is None
        ]
        if not members:
            continue
        forecast_units = sum(m.forecast_units for m in members)
        # Against unconstrained demand, for the same reason each ratio is.
        actual_units = sum(m.unconstrained_units or 0 for m in members)
        bias = (forecast_units / actual_units) if actual_units > 0 else None
        band = band_for(cohort, settings)
        in_band = bool(band and bias is not None and band[0] <= bias <= band[1])
        out.append(
            CohortBias(
                cohort=cohort,
                forecast_month=month,
                skus=len(members),
                forecast_units=forecast_units,
                actual_units=actual_units,
                bias=bias,
                band=band,
                in_band=in_band,
                nudge=None if (in_band or band is None or bias is None)
                else _nudge_text(cohort, bias, band, month),
            )
        )
    return out


# ---------------------------------------------------------------- nudges


def _nudge_text(
    cohort: str, bias: float, band: tuple[float, float], month: date
) -> str:
    low, high = band
    stamp = f"{month:%B %Y}"
    if cohort == WINNER:
        if bias > high:
            return (
                f"Forecast review, {stamp}: established lines were planned at "
                f"{bias:.2f}x what actually shipped. We are talking ourselves into "
                "growth on mature SKUs again. Anchor next month's established-line "
                "numbers on the same period last year and take the conservative "
                "read off that anchor."
            )
        return (
            f"Forecast review, {stamp}: established lines were planned at "
            f"{bias:.2f}x actual — far enough under that we took stockouts we did "
            f"not need to. Keep anchoring on last year, but stop discounting the "
            f"anchor; a {low:.2f}x-{high:.2f}x read off last year's actual is where "
            "this should land."
        )
    if cohort == LAUNCH:
        if bias > high:
            return (
                f"Forecast review, {stamp}: launch forecasts came in at {bias:.2f}x "
                "actual and we are carrying the excess. Stay ambitious on newness, "
                "but size launches against what comparable launches actually did in "
                f"their first quarter — {low:.1f}x-{high:.1f}x of the early read, not "
                "several times it."
            )
        return (
            f"Forecast review, {stamp}: launch forecasts came in at {bias:.2f}x "
            "actual. We under-planned newness and the shelf was thin during the only "
            "window a launch gets. Early sell-through understates a launch — plan "
            "these for the outcome we are building toward, not the first few weeks."
        )
    return ""


def briefing_nudges(
    conn: duckdb.DuckDBPyConnection, settings: Settings, sim_date: date
) -> list[str]:
    """Lines to append to the next S&OP briefings.

    Read back from `ground_truth.forecast_calibration` rather than recomputed, so
    a briefing rendered days after the calibration ran says the same thing.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT cohort, nudge_applied
        FROM ground_truth.forecast_calibration
        WHERE nudge_applied IS NOT NULL AND nudge_applied <> ''
          AND forecast_month = (
              SELECT max(forecast_month) FROM ground_truth.forecast_calibration
              WHERE sim_date <= ?
          )
        ORDER BY cohort
        """,
        [sim_date],
    ).fetchall()
    return [text for _cohort, text in rows]


def latest_cohorts(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> list[dict[str, object]]:
    """Cohort-level summary of the most recent calibration, for briefings."""
    rows = conn.execute(
        """
        SELECT cohort, count(*), sum(forecast_units)::BIGINT,
               sum(coalesce(unconstrained_units, actual_units))::BIGINT,
               max(target_band_low), max(target_band_high)
        FROM ground_truth.forecast_calibration
        WHERE forecast_month = (
            SELECT max(forecast_month) FROM ground_truth.forecast_calibration
            WHERE sim_date <= ?
        )
          AND excluded_reason IS NULL
        GROUP BY cohort ORDER BY cohort
        """,
        [sim_date],
    ).fetchall()
    out = []
    for cohort, skus, forecast_units, actual_units, low, high in rows:
        actual_units = int(actual_units or 0)
        out.append(
            {
                "cohort": cohort,
                "skus": int(skus),
                "forecast_units": int(forecast_units or 0),
                "actual_units": actual_units,
                "bias": (int(forecast_units or 0) / actual_units) if actual_units else None,
                "band": (low, high) if low is not None else None,
            }
        )
    return out


__all__ = [
    "ESTABLISHED",
    "LAUNCH",
    "LAUNCH_WINDOW_DAYS",
    "WINNER",
    "CohortBias",
    "band_for",
    "briefing_nudges",
    "classify",
    "latest_cohorts",
    "prior_month",
    "run_calibration",
]
