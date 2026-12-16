"""Deterministic forecast scenarios for operational briefings.

The Product forecast remains the official ``forecast_units`` value (including
the intentionally biased calibration bands).  This module adds evidence around
that point estimate so Supply can choose a service posture explicitly.  It
never writes forecasts or feeds scenario values back into ERP calculations.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Iterable

import duckdb

from agentic_company.agents.calibration import LAUNCH_WINDOW_DAYS
from agentic_company.engine.simtime import month_start

_FALLBACK_RESIDUALS: dict[str, tuple[float, float]] = {
    # Actual / official forecast multipliers.  These are deliberately broad;
    # they describe planning uncertainty, not a correction to the forecast.
    "launch": (0.65, 1.70),
    "winner": (0.75, 1.25),
    "established": (0.80, 1.35),
}


def _quantile(values: list[float], probability: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    if len(values) == 1:
        return values[0]
    index = (len(values) - 1) * probability
    lower = int(index)
    upper = min(lower + 1, len(values) - 1)
    fraction = index - lower
    return values[lower] + (values[upper] - values[lower]) * fraction


def _historical_multipliers(
    conn: duckdb.DuckDBPyConnection,
) -> tuple[dict[str, list[float]], dict[str, int]]:
    """Return residual multipliers and censored-observation counts by cohort."""
    rows = conn.execute(
        """
        SELECT cohort, forecast_units, actual_units, unconstrained_units,
               excluded_reason
        FROM ground_truth.forecast_calibration
        WHERE forecast_units > 0
          AND (actual_units > 0 OR coalesce(unconstrained_units, 0) > 0)
        """
    ).fetchall()
    by_cohort: dict[str, list[float]] = {}
    censored: dict[str, int] = {}
    for cohort, forecast, actual, unconstrained, excluded_reason in rows:
        denominator = float(forecast or 0)
        if denominator <= 0:
            continue
        is_censored = excluded_reason == "supply_constrained" and unconstrained
        numerator = float(unconstrained if is_censored else actual or 0)
        if numerator <= 0:
            continue
        key = str(cohort or "established")
        by_cohort.setdefault(key, []).append(numerator / denominator)
        if is_censored:
            censored[key] = censored.get(key, 0) + 1
    return by_cohort, censored


def _cohort_for(
    launch_date: date | None,
    forecast_month: date,
    historical_cohort: str | None,
) -> str:
    if launch_date is not None and (forecast_month - launch_date).days < LAUNCH_WINDOW_DAYS:
        return "launch"
    if historical_cohort in {"launch", "winner", "established"}:
        return str(historical_cohort)
    return "established"


def forecast_scenarios(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    months: Iterable[date] | None = None,
    limit: int = 24,
) -> list[dict[str, Any]]:
    """Return official forecast plus deterministic downside/base/upside units.

    Confidence narrows the historical cohort range toward the official point;
    low confidence exposes the full residual range.  Historical rows marked
    supply-constrained contribute their ``unconstrained_units`` when present,
    so stockout-censored demand informs the range without rewriting the plan.
    """
    selected_months = list(months or [])
    if not selected_months:
        selected_months = [
            month_start(sim_date),
            month_start(month_start(sim_date) + timedelta(days=32)),
            month_start(month_start(sim_date) + timedelta(days=64)),
        ]
    if not selected_months:
        return []
    placeholders = ", ".join("?" for _ in selected_months)
    rows = conn.execute(
        f"""
        WITH eligible AS (
            SELECT f.*,
                   max(f.sim_date) OVER (
                       PARTITION BY f.sku, f.forecast_month,
                                    f.author_role, coalesce(f.channel, '')
                   ) AS latest_sim_date
            FROM comms.forecasts f
            WHERE f.sku IS NOT NULL
              AND f.forecast_month IN ({placeholders})
              AND f.sim_date <= ?
        )
        SELECT f.sku, f.forecast_month,
               sum(f.forecast_units)::DOUBLE AS forecast_units,
               avg(coalesce(f.confidence, 0.5))::DOUBLE AS confidence,
               max(s.launch_date) AS launch_date
        FROM eligible f
        LEFT JOIN catalog.skus s ON s.sku = f.sku
        WHERE f.sim_date = f.latest_sim_date
        GROUP BY f.sku, f.forecast_month
        ORDER BY forecast_units DESC, f.sku, f.forecast_month
        LIMIT ?
        """,
        [*selected_months, sim_date, max(1, int(limit))],
    ).fetchall()
    if not rows:
        return []

    history, censored = _historical_multipliers(conn)
    historical_cohorts = {
        str(sku): str(cohort)
        for sku, cohort in conn.execute(
            """
            SELECT sku, cohort FROM ground_truth.forecast_calibration c
            WHERE forecast_month = (
                SELECT max(c2.forecast_month)
                FROM ground_truth.forecast_calibration c2
                WHERE c2.sku = c.sku AND c2.forecast_month < ?
            )
            """,
            [min(selected_months)],
        ).fetchall()
    }
    result: list[dict[str, Any]] = []
    for sku, forecast_month, forecast, confidence, launch_date in rows:
        official = max(0, int(round(float(forecast or 0))))
        confidence_value = min(1.0, max(0.0, float(confidence if confidence is not None else 0.5)))
        cohort = _cohort_for(launch_date, forecast_month, historical_cohorts.get(str(sku)))
        residuals = history.get(cohort) or list(_FALLBACK_RESIDUALS[cohort])
        lower_q = _quantile(residuals, 0.10) or _FALLBACK_RESIDUALS[cohort][0]
        upper_q = _quantile(residuals, 0.90) or _FALLBACK_RESIDUALS[cohort][1]
        # High confidence keeps a useful but narrower range; low confidence
        # exposes the full historical spread.  Clamp around the official point
        # so the scenario cannot silently become a forecast correction.
        spread = 0.5 + (1.0 - confidence_value)
        lower_multiplier = min(1.0, 1.0 - (1.0 - lower_q) * spread)
        upper_multiplier = max(1.0, 1.0 + (upper_q - 1.0) * spread)
        result.append(
            {
                "sku": str(sku),
                "forecast_month": forecast_month,
                "forecast_units": official,
                "confidence": confidence_value,
                "cohort": cohort,
                "downside_units": max(0, int(round(official * max(0.0, lower_multiplier)))),
                "base_units": official,
                "upside_units": max(official, int(round(official * upper_multiplier))),
                "historical_observations": len(history.get(cohort, [])),
                "censored_observations": censored.get(cohort, 0),
            }
        )
    return result


# Friendly alias for callers that prefer the noun used in briefings.
forecast_uncertainty = forecast_scenarios

__all__ = ["forecast_scenarios", "forecast_uncertainty"]
