"""Supplier quality -> defect rates, split between inbound QC and the customer.

A supplier's `catalog.suppliers.quality_score` sets a **latent** defect rate for
the units it makes:

    latent = supply.defect_rate + (1 - quality_score) * DEFECT_SEVERITY

Inbound QC at receiving catches `QC_DETECTION_SHARE` of those units — they land
as `qty_damaged` on the goods receipt and never reach the shelf. The rest escape
detection, ship to customers, and come back as `defective` returns. That is why
a bad factory shows up on the dock immediately and in the return rate weeks
later, and why second-sourcing a SKU moves both numbers.

Nothing here is persisted. Every rate is derived at use from the supplier master
and the recent receipt history, so replaying a day recomputes exactly the same
figure, and the only randomness is a seeded per-SKU wave factor. Derived-at-use
only stays honest if every input is bound to the date being asked about rather
than to today — the receipt window and the parameters the rates come out of
alike, since a quality event is as much a fact about a date as a container is.
That is what `as_of` is for.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Iterable, Mapping

import duckdb

from agentic_company.engine.context import DayContext
from agentic_company.engine.params import WorldParams, resolve_params

# Share of latent defects inbound QC catches at receiving. The rest is what
# reaches the customer: we only detect half the issues, so the other half turns
# into defective returns.
QC_DETECTION_SHARE = 0.5

# Slope of the quality -> defect mapping. Calibrated so a 0.95-quality factory
# sits near the historical flat 1.2% receiving-damage rate and a 0.60-quality
# factory runs roughly five times worse.
DEFECT_SEVERITY = 0.25

# Suppliers with no score on file read as merely average, never as perfect, so
# missing master data cannot look like a quality win.
DEFAULT_QUALITY_SCORE = 0.90

# Even a catastrophic factory cannot ship more than a quarter of its units bad.
MAX_LATENT_DEFECT_RATE = 0.25

# How far back receipts count when attributing a SKU's defects to the suppliers
# whose units are actually on the shelf. Roughly two ocean lead times.
RECEIPT_LOOKBACK_DAYS = 180

# Multiplicative spread on a SKU's escaped rate for one day: quality problems
# arrive in waves, not as a constant trickle.
DEFECT_NOISE_SPAN = 0.35


def quality_scores(conn: duckdb.DuckDBPyConnection) -> dict[str, float]:
    """`quality_score` per supplier, straight from the supplier master."""
    rows = conn.execute(
        "SELECT supplier_id, quality_score FROM catalog.suppliers"
    ).fetchall()
    return {
        str(supplier_id): float(score)
        for supplier_id, score in rows
        if supplier_id is not None and score is not None
    }


def latent_defect_rate(
    params: WorldParams,
    supplier_id: str | None,
    quality_by_supplier: Mapping[str, float],
) -> float:
    """Share of a supplier's units that leave the factory defective."""
    quality = DEFAULT_QUALITY_SCORE
    multiplier = 1.0
    if supplier_id:
        quality = float(
            quality_by_supplier.get(supplier_id, DEFAULT_QUALITY_SCORE)
        )
        overlay = params.suppliers.get(supplier_id)
        if overlay is not None:
            multiplier = float(overlay.quality_multiplier)
    rate = params.supply.defect_rate + max(0.0, 1.0 - quality) * DEFECT_SEVERITY
    # A DM quality event lowers the multiplier, which inflates the rate.
    return min(MAX_LATENT_DEFECT_RATE, rate / max(0.05, multiplier))


def qc_detected_defect_rate(
    params: WorldParams,
    supplier_id: str | None,
    quality_by_supplier: Mapping[str, float],
) -> float:
    """The half inbound QC rejects at the dock."""
    return (
        latent_defect_rate(params, supplier_id, quality_by_supplier)
        * QC_DETECTION_SHARE
    )


def escaped_defect_rate(
    params: WorldParams,
    supplier_id: str | None,
    quality_by_supplier: Mapping[str, float],
) -> float:
    """The half QC misses, which ships to a customer."""
    return latent_defect_rate(params, supplier_id, quality_by_supplier) * (
        1.0 - QC_DETECTION_SHARE
    )


def sku_escaped_defect_rates(
    ctx: DayContext, skus: Iterable[str], *, as_of: date | None = None
) -> dict[str, float]:
    """Per-SKU incidence of escaped defects among the units on the shelf.

    A SKU's rate is the receipt-weighted blend of the escaped rates of the
    suppliers whose units were actually received in the lookback window, so
    second-sourcing away from a bad factory dilutes the SKU's defect rate as the
    better supplier's units arrive. A SKU with no receipts in the window falls
    back to its primary supplier.

    ``as_of`` is the date the mix is read at, and it must be the date the units
    left the building rather than today. A return is generated a fortnight after
    delivery, and reading receipts through *that* day let a container discharged
    in the meantime decide whether units already in a customer's hands had been
    defective — which destroys supplier attribution and makes the result depend
    on unrelated later inventory. Defaults to ``ctx.sim_date`` for callers asking
    about the shelf as it stands right now.

    It governs the rates as well as the mix. Which suppliers' units were on the
    shelf and how bad those suppliers were are the same question asked of the
    same day: a DM disruption beginning after a line shipped must not make those
    units retroactively defective, and one that ended before the return was
    generated must not be erased from a cohort it genuinely spoiled.

    The per-day wave factor stays anchored to ``ctx.sim_date``: it is noise on
    the incidence observed today, not part of a shipment's attribution.
    """
    wanted = sorted({sku for sku in skus if sku})
    if not wanted:
        return {}

    measured_at = as_of or ctx.sim_date
    params = _params_as_of(ctx, measured_at)
    quality_by_supplier = quality_scores(ctx.conn)
    window_start = measured_at - timedelta(days=RECEIPT_LOOKBACK_DAYS)
    receipt_rows = ctx.conn.execute(
        """
        SELECT r.sku, p.supplier_id, sum(coalesce(r.qty_received, 0))::BIGINT
        FROM ops.po_receipts r
        JOIN ops.purchase_orders p ON p.po_id = r.po_id
        WHERE r.sku IN (SELECT unnest(?::VARCHAR[]))
          AND r.received_date >= ? AND r.received_date <= ?
        GROUP BY r.sku, p.supplier_id
        ORDER BY r.sku, p.supplier_id
        """,
        [wanted, window_start, measured_at],
    ).fetchall()

    mix: dict[str, dict[str, float]] = {}
    for sku, supplier_id, units in receipt_rows:
        if not supplier_id or not units or int(units) <= 0:
            continue
        mix.setdefault(str(sku), {})[str(supplier_id)] = float(units)

    rates: dict[str, float] = {}
    for sku in wanted:
        weights = mix.get(sku)
        if not weights:
            info = ctx.skus.get(sku)
            primary = info.supplier_id if info else None
            weights = {primary: 1.0} if primary else {None: 1.0}
        total = sum(weights.values()) or 1.0
        blended = (
            sum(
                escaped_defect_rate(params, supplier_id, quality_by_supplier)
                * units
                for supplier_id, units in weights.items()
            )
            / total
        )
        rates[sku] = max(0.0, blended * _wave_factor(ctx, sku))
    return rates


def _params_as_of(ctx: DayContext, measured_at: date) -> WorldParams:
    """The world parameters as they stood on ``measured_at``.

    Rebuilt from the same layers the tick itself resolves — profile, standing
    levers, promos, then the DM events active that day — so a historical read is
    the day's own parameters rather than a reconstruction. Nothing is persisted:
    the snapshot for a past day was written when that day ran and must not be
    rewritten by a question asked about it later.
    """
    if measured_at == ctx.sim_date:
        return ctx.params
    return resolve_params(
        ctx.conn,
        measured_at,
        company_profile=ctx.tick.company_profile,
        persist=False,
    )


def _wave_factor(ctx: DayContext, sku: str) -> float:
    """Seeded per-SKU, per-day spread around the structural escape rate.

    Its own stream per SKU rather than one shared draw, so the factor does not
    depend on how many SKUs happen to be in today's return window.
    """
    rng = ctx.rng(f"returns_defect:{sku}")
    return 1.0 + rng.uniform(-DEFECT_NOISE_SPAN, DEFECT_NOISE_SPAN)
