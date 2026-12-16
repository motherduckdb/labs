"""What a wholesale door is worth, beyond the number of doors.

Doors are the lever the line review negotiates, but a door is not a fixed
quantity of demand. Two things the company controls move it:

Sales coverage. A rep team that is under water services the shelf badly —
replenishment is late, planograms drift, the buyer is not visited — and the same
door sells less. Coverage here is read off the published Sales load, so it
tightens on its own as the book grows (workload is SKUs x accounts) and loosens
when a head is hired. That is the loop that makes a Sales requisition pay for
itself twice: once in prospecting, once in yield.

Marketing halo. Paid media is bought for DTC, but a shopper who has seen the
brand this month is likelier to pick it off a retail shelf too. The halo is a
modest multiplier on adstocked spend, deliberately narrower than the DTC
response: marketing must not become a way to buy wholesale revenue outright.

Both bands are narrow by design — the door count stays the dominant term — and
both are single named constants. Setting a band to ``(1.0, 1.0)`` removes that
factor from the physics without touching any caller.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import duckdb

from agentic_company.engine import backoffice_capacity, marketing_capacity
from agentic_company.engine.params import PAID_CHANNELS, WorldParams, resolve_params
from agentic_company.state import read_state

# Set to (1.0, 1.0) to take Sales coverage out of per-door yield entirely.
SALES_COVERAGE_BAND = (0.85, 1.15)

# Set to (1.0, 1.0) to remove the wholesale halo from marketing spend entirely.
MARKETING_HALO_BAND = (0.90, 1.15)

HALO_LOOKBACK_DAYS = 30


@dataclass(frozen=True)
class SellthroughFactors:
    """The two company-controlled multipliers on weekly sellthrough per door."""

    coverage: float
    halo: float
    sales_headcount: int
    sales_utilization: float
    sales_spare_heads: int
    halo_adstock: float
    halo_reference: float

    @property
    def combined(self) -> float:
        return round(self.coverage * self.halo, 4)

    def summary(self) -> str:
        """One line for a briefing or negotiation context."""
        return (
            f"Sales coverage factor {self.coverage:.2f} "
            f"({self.sales_headcount} head(s), "
            f"{self.sales_utilization:.0%} utilized, "
            f"{self.sales_spare_heads} whole spare) and marketing halo "
            f"{self.halo:.2f} (${self.halo_adstock:,.0f} of adstocked spend "
            f"against a ${self.halo_reference:,.0f} reference) put weekly "
            f"sellthrough per door at {self.combined:.2f}x its base rate."
        )


def sellthrough_factors(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    params: WorldParams | None = None,
) -> SellthroughFactors:
    """Resolve both per-door yield factors for one day."""
    params = params or _params(conn, sim_date)
    coverage_state = backoffice_capacity.sales_capacity_for(conn, sim_date)
    adstock, reference = _halo_inputs(conn, sim_date, params)
    return SellthroughFactors(
        coverage=_coverage_factor(coverage_state),
        halo=_halo_factor(adstock, reference),
        sales_headcount=coverage_state.headcount,
        sales_utilization=coverage_state.utilization_pct,
        sales_spare_heads=coverage_state.whole_spare_heads,
        halo_adstock=adstock,
        halo_reference=reference,
    )


def _coverage_factor(
    state: backoffice_capacity.SalesCapacityState,
) -> float:
    low, high = SALES_COVERAGE_BAND
    if state.capacity <= 0:
        # No Sales function at all is the understaffed end, not the idle one.
        return low
    headroom = max(0.0, min(1.0, 1.0 - state.utilization_pct))
    return round(low + (high - low) * headroom, 4)


def _halo_factor(adstock: float, reference: float) -> float:
    low, high = MARKETING_HALO_BAND
    if reference <= 0:
        return 1.0
    # Saturating, so doubling spend does not double the halo: half the band is
    # already spent by the time adstock reaches the reference level.
    saturation = adstock / (adstock + reference)
    return round(low + (high - low) * saturation, 4)


def _halo_inputs(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    params: WorldParams,
) -> tuple[float, float]:
    """Adstocked paid spend, and the spend level the DTC response calls neutral.

    The reference is the sum of the channels' saturation constants, which is the
    scale the same adstock is measured against in `engine.dtc` — so "normal
    spend" means the same thing in both places.
    """
    carry = marketing_capacity.effective_adstock_carry(
        conn,
        start_date=sim_date - timedelta(days=HALO_LOOKBACK_DAYS),
        end_date=sim_date,
        channel_decay={
            channel: channel_params.adstock_decay
            for channel, channel_params in params.channels.items()
        },
        overflow_efficiency=params.backoffice.marketing_overflow_efficiency,
    )
    adstock = sum(
        float(spend or 0.0)
        for channel, spend in carry.items()
        if channel in PAID_CHANNELS
    )
    reference = sum(
        float(params.channel(channel).saturation_spend)
        for channel in PAID_CHANNELS
    )
    return round(adstock, 2), round(reference, 2)


def _params(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> WorldParams:
    state = read_state(conn)
    return resolve_params(
        conn,
        sim_date,
        company_profile=state.company_profile,
        persist=False,
    )


__all__ = [
    "HALO_LOOKBACK_DAYS",
    "MARKETING_HALO_BAND",
    "SALES_COVERAGE_BAND",
    "SellthroughFactors",
    "sellthrough_factors",
]
