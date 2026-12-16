"""Shared liquidity reservation controls for same-day management spend."""

from __future__ import annotations

import math
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from hashlib import sha256

import duckdb

DEFAULT_MINIMUM_CASH_BUFFER = 750_000.0

# Raising money the company already has is not free: it books fees, it accrues
# interest on cash that sits in the account, and it spends the counterparty's
# willingness to lend on nothing. Past this much coverage a raise has to be
# argued for rather than assumed.
RAISE_WITHOUT_NEED_MONTHS = 6.0
_WEEKS_PER_MONTH = 52.0 / 12.0


@dataclass(frozen=True)
class LiquidityReservation:
    available_liquidity: float
    minimum_cash_buffer: float
    committed_spend: float
    proposed_amount: float
    remaining_liquidity: float

    @property
    def affordable(self) -> bool:
        return self.remaining_liquidity >= self.minimum_cash_buffer

    @property
    def available_above_buffer(self) -> float:
        return max(
            0.0,
            self.available_liquidity
            - self.minimum_cash_buffer
            - self.committed_spend,
        )


@dataclass(frozen=True)
class LiquidityCoverage:
    """How long the liquidity on hand funds the company as it currently runs."""

    available_liquidity: float
    monthly_operating_burn: float
    # None when the company has no measured burn yet: coverage is unknown, not
    # infinite, and a check that fires on unknown data is a check that fires on
    # day one of every run.
    months_covered: float | None

    @property
    def far_above_need(self) -> bool:
        return (
            self.months_covered is not None
            and self.months_covered > RAISE_WITHOUT_NEED_MONTHS
        )


def liquidity_coverage(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> LiquidityCoverage:
    """Months of operating burn the current liquidity covers."""
    available = _prior_available_liquidity(conn, sim_date)
    monthly_burn = round(_weekly_operating_burn(conn, sim_date) * _WEEKS_PER_MONTH, 2)
    months = (
        round(available / monthly_burn, 2)
        if monthly_burn > 0 and available > 0
        else (0.0 if monthly_burn > 0 else None)
    )
    return LiquidityCoverage(
        available_liquidity=round(available, 2),
        monthly_operating_burn=monthly_burn,
        months_covered=months,
    )


def _weekly_operating_burn(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float:
    """Weekly cash burn, on the operating basis where there is one.

    ``operating_burn_weekly`` is collections net of what the company pays out, so
    it is zero for a business currently funding itself. That is not "no burn to
    cover" — it is "no gap" — and dividing liquidity by it would make coverage
    infinite. Falling back to the cost-only fixed burn keeps the ratio meaningful
    for a company that is not consuming cash today but still has payroll.
    """
    row = conn.execute(
        "SELECT coalesce(operating_burn_weekly, 0)::DOUBLE, "
        "       coalesce(payroll_burn_weekly, 0)::DOUBLE "
        "       + coalesce(warehouse_burn_weekly, 0)::DOUBLE "
        "       + coalesce(other_opex_burn_weekly, 0)::DOUBLE "
        "       + coalesce(interest_burn_weekly, 0)::DOUBLE "
        "FROM finance.kpi_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if row is None:
        return 0.0
    return float(row[0] or 0.0) or float(row[1] or 0.0)


def evaluate_liquidity_reservation(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    proposed_amount: float,
    *,
    available_liquidity: float | None = None,
    minimum_cash_buffer: float | None = None,
    exclude_capex_id: str | None = None,
    exclude_capex_ids: Collection[str] = (),
) -> LiquidityReservation:
    """Evaluate a spend after every durable, not-yet-consumed commitment.

    Agent phases run sequentially before the daily ledger exists. Counting
    same-day ``finance.capex`` commitments here prevents two independently
    affordable actions from spending the same liquidity. Authorized Product
    developments also reserve their tooling amount until completion turns the
    reservation into a payable capex document. ``exclude_capex_id`` keeps a
    deterministic replay from reserving its own existing document twice.
    """
    amount = float(proposed_amount)
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("proposed_amount must be a finite non-negative number")

    if available_liquidity is None:
        available_liquidity = _prior_available_liquidity(conn, sim_date)
    if minimum_cash_buffer is None:
        minimum_cash_buffer = _minimum_cash_buffer(conn, sim_date)
    # Distressed companies can legitimately have negative cash after exhausting
    # their credit line. Preserve that deficit so callers can report it; the
    # affordability checks below already reduce spendable liquidity to zero.
    available = _finite("available_liquidity", available_liquidity)
    minimum = _finite_non_negative(
        "minimum_cash_buffer", minimum_cash_buffer
    )

    excluded = {
        str(capex_id)
        for capex_id in exclude_capex_ids
        if str(capex_id)
    }
    if exclude_capex_id:
        excluded.add(str(exclude_capex_id))
    committed = sum(
        float(amount or 0.0)
        for capex_id, amount in conn.execute(
            "SELECT capex_id, amount FROM finance.capex WHERE sim_date = ?",
            [sim_date],
        ).fetchall()
        if str(capex_id) not in excluded
    )
    committed += sum(
        float(amount or 0.0)
        for quote_id, amount in conn.execute(
            "SELECT quote_id, tooling_cost "
            "FROM ops.supplier_quote_commitments "
            "WHERE status = 'developing'"
        ).fetchall()
        if f"CPX-PLT-{_quote_digest(str(quote_id))}" not in excluded
    )
    committed = max(0.0, committed)
    return LiquidityReservation(
        available_liquidity=round(available, 2),
        minimum_cash_buffer=round(minimum, 2),
        committed_spend=round(committed, 2),
        proposed_amount=round(amount, 2),
        remaining_liquidity=round(available - committed - amount, 2),
    )


def _prior_available_liquidity(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float:
    row = conn.execute(
        "SELECT closing_cash, credit_line_limit, credit_line_drawn, "
        "       available_liquidity "
        "FROM finance.cash_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if row is None:
        return 0.0
    if row[3] is not None:
        return float(row[3])
    return float(row[0] or 0.0) + max(
        0.0, float(row[1] or 0.0) - float(row[2] or 0.0)
    )


def _minimum_cash_buffer(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float:
    row = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'finance.min_cash_buffer' AND sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return (
        float(row[0])
        if row is not None and row[0] is not None
        else DEFAULT_MINIMUM_CASH_BUFFER
    )


def _finite_non_negative(name: str, value: float) -> float:
    normalized = _finite(name, value)
    if normalized < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return normalized


def _finite(name: str, value: float) -> float:
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{name} must be a finite number")
    return normalized


def _quote_digest(quote_id: str) -> str:
    return sha256(quote_id.encode("utf-8")).hexdigest()[:10].upper()


__all__ = [
    "LiquidityCoverage",
    "LiquidityReservation",
    "RAISE_WITHOUT_NEED_MONTHS",
    "evaluate_liquidity_reservation",
    "liquidity_coverage",
]
