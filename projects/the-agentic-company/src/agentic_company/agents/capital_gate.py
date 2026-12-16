"""One deterministic screen on financing asks the company does not need.

A raise is a real cost even when the counterparty says yes: fees at signing,
interest on money that then sits in the account, dilution that never comes back,
and a credit committee that remembers being asked for money the statements said
was already there. So an ask made while liquidity already covers many months of
burn does not go to the counterparty on its own — it goes back to Finance as a
visible exception, and only an explicit justification naming what the money funds
lets it through.

The screen is deliberately not a refusal on the merits. That judgment belongs to
the bank or the investor, which is why the negotiation briefings show them the
cash position; this only stops the ask that nobody argued for.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import duckdb

from agentic_company.agents.schemas import (
    SURPLUS_LIQUIDITY_JUSTIFICATION_MIN_LENGTH,
)
from agentic_company.erp.liquidity import (
    RAISE_WITHOUT_NEED_MONTHS,
    LiquidityCoverage,
    liquidity_coverage,
)

REASON_CODE = "liquidity_above_need"


@dataclass(frozen=True)
class RaiseScreen:
    """Whether one financing ask may open a negotiation, and the arithmetic."""

    coverage: LiquidityCoverage
    justified: bool

    @property
    def far_above_need(self) -> bool:
        return self.coverage.far_above_need

    @property
    def blocked(self) -> bool:
        return self.far_above_need and not self.justified

    @property
    def evidence(self) -> dict[str, float | None | bool]:
        return {
            "available_liquidity": self.coverage.available_liquidity,
            "monthly_operating_burn": self.coverage.monthly_operating_burn,
            "liquidity_months_of_burn": self.coverage.months_covered,
            "months_threshold": RAISE_WITHOUT_NEED_MONTHS,
            "justified": self.justified,
        }

    @property
    def message(self) -> str:
        months = self.coverage.months_covered
        return (
            f"the ask arrives with ${self.coverage.available_liquidity:,.0f} of "
            f"liquidity, {months:.1f} months of the "
            f"${self.coverage.monthly_operating_burn:,.0f} monthly operating burn"
            if months is not None
            else "the ask arrives with unmeasured burn"
        )


def screen_raise(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    justification: str | None,
) -> RaiseScreen:
    """Screen one loan or capital-raise ask against the liquidity on hand."""
    text = (justification or "").strip()
    return RaiseScreen(
        coverage=liquidity_coverage(conn, sim_date),
        justified=len(text) >= SURPLUS_LIQUIDITY_JUSTIFICATION_MIN_LENGTH,
    )


__all__ = [
    "RAISE_WITHOUT_NEED_MONTHS",
    "REASON_CODE",
    "RaiseScreen",
    "screen_raise",
]
