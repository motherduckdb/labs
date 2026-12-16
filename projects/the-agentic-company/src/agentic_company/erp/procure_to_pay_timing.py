"""How long a purchase takes, in one place.

Production terms, the supplier's disruption overlay, and freight transit decide
when a buy placed today lands. The release path writes those dates onto the
purchase order, and anything that has to predict them *before* a release exists
— a reorder point above all — reads them from here rather than restating the
arithmetic. A reserve sized against a pipeline the ERP does not run stocks out
during exactly the disruption it was meant to cover.

**The model stops at the port; the shelf is further away.** `purchase_timing`
predicts an *arrival* — production, then transit — and a planner needs the date
the units become sellable. Between the two sit discharge, the receiving crew's
throughput, and containers queueing at the dock, none of which the arithmetic
above knows about. In a real run that gap was not noise: order to final receipt
averaged 74–93 days against a quote of 40–46, so every reorder point built on
the quote was structurally about half of what the pipeline needed.

:func:`realized_lead_time_ratios` measures that gap from closed purchase orders
and hands back a multiplier, so planning keeps using this model and corrects it
by what the model has actually been missing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta

import duckdb

from agentic_company.engine.params import FreightModeParams

# No supplier ships the day the order lands, however the overlays compose.
MIN_PRODUCTION_DAYS = 5
# Production days for a supplier whose terms name none.
DEFAULT_PRODUCTION_DAYS = 35
# Freight AP is due three weeks after the factory shipment.
FREIGHT_PAYMENT_TERMS_DAYS = 21


# Trailing window of finally-received purchase orders the realized ratio is
# measured over. Long enough that a quarter's worth of ocean cycles have closed,
# short enough that a supplier the company fixed last spring is not still being
# planned against its old slippage.
REALIZED_WINDOW_DAYS = 180
# Closed purchase orders a ratio needs before it is trusted. Below this a single
# unlucky container would reprice a supplier's whole reserve, so the estimate
# falls back to the company-wide figure and then to the model as quoted.
MIN_CLOSED_POS = 3
# The ratio never shortens the modeled lead time. Sparse or lucky history can
# produce a figure below one, and acting on it would cut stockout protection
# across a pipeline nothing has actually made faster; the costs are not
# symmetric, which is the same reason the seasonal lookahead in
# `agents.operating_policy.reorder_policy_formula` only ever moves up.
MIN_REALIZED_RATIO = 1.0
# And it never more than doubles it either. Past this the input is a data
# problem — a PO reopened by an integrity repair, a receipt backdated across a
# replay — rather than a supplier that got two and a half times slower, and a
# reserve built on it would tie up cash the company needs elsewhere.
MAX_REALIZED_RATIO = 2.5


def resolve_payment_terms_days(
    *,
    quoted_terms_days: int | float | None,
    supplier_terms_days: int | float | None,
    policy_default_days: int | float,
) -> tuple[int, str]:
    """Resolve supplier payment terms in the canonical P2P precedence order."""
    for value, source in (
        (quoted_terms_days, "sku_supplier_quote"),
        (supplier_terms_days, "supplier_terms"),
        (policy_default_days, "policy_default"),
    ):
        if value is not None:
            return max(0, int(round(float(value)))), source
    raise ValueError("policy_default_days must not be None")


def effective_ship_date(
    order_date: date, base_ship_date: date, lead_time_delta_days: float
) -> date:
    """The negotiated ship date after the supplier's disruption overlay."""
    return max(
        order_date + timedelta(days=MIN_PRODUCTION_DAYS),
        base_ship_date + timedelta(days=int(round(lead_time_delta_days))),
    )


@dataclass(frozen=True)
class PurchaseTiming:
    """The dates a buy placed on `order_date` would hit."""

    order_date: date
    base_ship_date: date
    ship_date: date
    arrival_date: date

    @property
    def lead_time_days(self) -> int:
        """Days from placing the buy to having it on the shelf."""
        return (self.arrival_date - self.order_date).days


def purchase_timing(
    order_date: date,
    *,
    production_days: float,
    lead_time_delta_days: float,
    transit: FreightModeParams,
) -> PurchaseTiming:
    """When a buy ships and lands, under today's supplier and freight overlays."""
    base_ship_date = order_date + timedelta(
        days=max(MIN_PRODUCTION_DAYS, int(round(production_days)))
    )
    ship_date = effective_ship_date(
        order_date, base_ship_date, lead_time_delta_days
    )
    return PurchaseTiming(
        order_date=order_date,
        base_ship_date=base_ship_date,
        ship_date=ship_date,
        arrival_date=ship_date
        + timedelta(
            days=max(
                1, int(round(transit.transit_days + transit.transit_delta_days))
            )
        ),
    )


@dataclass(frozen=True)
class LeadTimeRealization:
    """What a run of closed purchase orders took against what was predicted.

    Totals rather than per-PO averages, because the ratio is taken as
    ``sum(realized) / sum(modeled)``. A mean of per-PO ratios would weight a
    two-week air shipment the same as a ten-week ocean container, and it is the
    long pipelines the reserve has to cover.
    """

    purchase_orders: int
    realized_days: float
    modeled_days: float

    @property
    def mean_realized_days(self) -> float:
        return self._per_po(self.realized_days)

    @property
    def mean_modeled_days(self) -> float:
        return self._per_po(self.modeled_days)

    def _per_po(self, total: float) -> float:
        return total / self.purchase_orders if self.purchase_orders else 0.0

    @property
    def raw_ratio(self) -> float:
        """Realized over modeled, before the band is applied."""
        if self.modeled_days <= 0.0:
            return MIN_REALIZED_RATIO
        return self.realized_days / self.modeled_days

    @property
    def ratio(self) -> float:
        """The multiplier planning applies, held inside its band."""
        return clamp_realized_ratio(self.raw_ratio)

    @property
    def is_sufficient(self) -> bool:
        return self.purchase_orders >= MIN_CLOSED_POS and self.modeled_days > 0.0


@dataclass(frozen=True)
class LeadTimeRealizations:
    """The realized-versus-modeled record, per supplier and for the company."""

    company: LeadTimeRealization | None
    by_supplier: Mapping[str, LeadTimeRealization]

    def realization(self, supplier_id: str | None) -> LeadTimeRealization | None:
        """The record a supplier is planned against: its own, else the company's."""
        if supplier_id is not None:
            own = self.by_supplier.get(str(supplier_id))
            if own is not None and own.is_sufficient:
                return own
        if self.company is not None and self.company.is_sufficient:
            return self.company
        return None

    def ratio(self, supplier_id: str | None = None) -> float:
        """The multiplier for a supplier, or 1.0 where there is no history."""
        realization = self.realization(supplier_id)
        return MIN_REALIZED_RATIO if realization is None else realization.ratio


def clamp_realized_ratio(value: float) -> float:
    return max(MIN_REALIZED_RATIO, min(MAX_REALIZED_RATIO, float(value)))


def realized_lead_time_ratios(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    window_days: int = REALIZED_WINDOW_DAYS,
) -> LeadTimeRealizations:
    """How much longer a buy actually takes than the timing model says.

        realized = final receipt date - order date
        modeled  = the production leg the order shipped against
                   + the transit leg the departure recorded
        ratio    = sum(realized) / sum(modeled), per supplier

    Both legs of ``modeled`` are the ERP's own figures rather than a
    re-derivation from today's parameters: ``purchase_orders.expected_ship_date``
    is the ship date the order actually left on, and a container's
    ``eta_date - depart_date`` is the transit the carrier was booked for. What is
    left over — discharge, the receiving crew's throughput, a container waiting
    at the dock, a receipt split across days — is exactly the stretch the model
    has no term for, and exactly what the ratio restores.

    **Not ``base_ship_date``.** The stored base is the pre-overlay production
    quote, so a supplier's disruption delay sits outside it. The consumer,
    :func:`agents.operating_policy._lead_times`, prorates a
    :func:`purchase_timing` forecast that already applies the current overlay, so
    measuring against the base would charge that delay twice: 40 production days,
    30 transit days and a 30-day supplier delay would read 100/70 = 1.43 and
    stretch an already-correct 100-day forecast to 143. Against the realized ship
    date the same history reads 1.0, which is right — the model had that delay.

    Read-path only: nothing here writes, so replaying a day re-derives the same
    figure from the same closed purchase orders rather than needing reset
    coverage.

    **Final receipt, not first.** A partially received PO is still in the
    pipeline, so only orders the receiving path closed count — ``received`` when
    the container came in whole, ``short_closed`` when the supplier shipped
    short and the order was closed against it. Cancelled orders never landed and
    are excluded; counting them would measure a decision, not a lead time.

    The window is keyed on the final receipt rather than the order date so a
    long-running PO enters the measurement when it finishes, which is when its
    duration is first known.
    """
    rows = conn.execute(
        """
        SELECT p.supplier_id,
               count(*)::BIGINT AS purchase_orders,
               sum(date_diff('day', p.order_date, f.final_receipt))::DOUBLE
                   AS realized_days,
               sum(date_diff('day', p.order_date, p.expected_ship_date)
                   + t.transit_days)::DOUBLE AS modeled_days
        FROM ops.purchase_orders p
        JOIN (
            SELECT po_id, max(received_date) AS final_receipt
            FROM ops.po_receipts
            WHERE po_id IS NOT NULL AND received_date IS NOT NULL
            GROUP BY po_id
        ) f ON f.po_id = p.po_id
        JOIN (
            SELECT po_id,
                   avg(date_diff('day', depart_date, eta_date))::DOUBLE
                       AS transit_days
            FROM ops.inbound_containers
            WHERE po_id IS NOT NULL
              AND depart_date IS NOT NULL AND eta_date IS NOT NULL
            GROUP BY po_id
        ) t ON t.po_id = p.po_id
        WHERE p.status IN ('received', 'short_closed')
          AND p.order_date IS NOT NULL
          AND p.expected_ship_date IS NOT NULL
          AND f.final_receipt >= ? AND f.final_receipt < ?
          AND f.final_receipt > p.order_date
          AND date_diff('day', p.order_date, p.expected_ship_date)
              + t.transit_days > 0
        GROUP BY p.supplier_id
        """,
        [sim_date - timedelta(days=max(1, int(window_days))), sim_date],
    ).fetchall()
    by_supplier = {
        str(supplier_id): LeadTimeRealization(
            purchase_orders=int(purchase_orders or 0),
            realized_days=float(realized or 0.0),
            modeled_days=float(modeled or 0.0),
        )
        for supplier_id, purchase_orders, realized, modeled in rows
        if supplier_id is not None
    }
    company = (
        LeadTimeRealization(
            purchase_orders=sum(
                item.purchase_orders for item in by_supplier.values()
            ),
            realized_days=sum(item.realized_days for item in by_supplier.values()),
            modeled_days=sum(item.modeled_days for item in by_supplier.values()),
        )
        if by_supplier
        else None
    )
    return LeadTimeRealizations(company=company, by_supplier=by_supplier)


__all__ = [
    "DEFAULT_PRODUCTION_DAYS",
    "FREIGHT_PAYMENT_TERMS_DAYS",
    "MAX_REALIZED_RATIO",
    "MIN_CLOSED_POS",
    "MIN_PRODUCTION_DAYS",
    "MIN_REALIZED_RATIO",
    "REALIZED_WINDOW_DAYS",
    "LeadTimeRealization",
    "LeadTimeRealizations",
    "PurchaseTiming",
    "clamp_realized_ratio",
    "effective_ship_date",
    "purchase_timing",
    "realized_lead_time_ratios",
    "resolve_payment_terms_days",
]
