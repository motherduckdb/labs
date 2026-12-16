"""Economic scale and opening-position derivation for generated companies."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from math import ceil
from typing import Any, Mapping, Sequence

from agentic_company.engine.params import WorldParams, default_params
from agentic_company.engine.warehouse import WEEKLY_LABOR_FACTOR
from agentic_company.erp.procure_to_pay_timing import (
    FREIGHT_PAYMENT_TERMS_DAYS,
    MIN_PRODUCTION_DAYS,
    resolve_payment_terms_days,
)
from agentic_company.genesis_models import (
    DEPARTMENT_SLOTS,
    BrandPortfolio,
    Catalog,
    CatalogSku,
    CompanyProfile,
    DepartmentPlan,
    GenesisProfile,
    OpeningBalanceSheet,
    SupplierSpec,
    ToolingSpec,
)

MIN_OPENING_EQUITY_RATIO = 0.10
REVOLVER_TERM_DAYS = 365
OPENING_BACKOFFICE_TARGET_UTILIZATION = 0.80
GROWTH_REVOLVER_HEADROOM_MULTIPLE = 1.25
# Growth capacity is a one-year planning commitment, independent of legacy debt.
GROWTH_COMMITMENT_TERM_DAYS = 365
# Retailers are already trading when the simulation opens, so genesis seeds their
# shelves rather than starting them empty. Anything that reasons about the orders
# those shelves will raise has to open from the same position or it measures a
# one-off shelf fill instead of the business.
RETAIL_OPENING_WEEKS_OF_SUPPLY = 3.2

_OPENING_BACKOFFICE_BOUNDS: dict[str, tuple[int, int]] = {
    "marketing": (2, 14),
    "sales": (2, 14),
    "product": (2, 12),
    "supply_chain": (2, 12),
    "finance": (1, 10),
}


@dataclass
class Scale:
    """Engine parameters and purchasing limits derived from company economics."""

    params: dict[str, Any] = field(default_factory=dict)
    purchasing: dict[str, float] = field(default_factory=dict)
    diagnostics: dict[str, float] = field(default_factory=dict)
    daily_units_by_sku: dict[str, float] = field(default_factory=dict)
    opening_cover_days_by_sku: dict[str, float] = field(default_factory=dict)


def estimate_daily_units(
    portfolio: BrandPortfolio, catalog: Catalog
) -> dict[str, float]:
    """Estimate per-SKU daily volume before retail placements are available."""
    weight_total = sum(row.spec.demand_share for row in catalog.skus) or 1.0
    avg_list = (
        sum(
            row.spec.list_price * row.spec.demand_share
            for row in catalog.skus
        )
        / weight_total
    )
    avg_wholesale = (
        sum(
            row.spec.wholesale_price * row.spec.demand_share
            for row in catalog.skus
        )
        / weight_total
    )
    daily_revenue = portfolio.target_annual_revenue / 365.0
    total = (
        daily_revenue * portfolio.dtc_revenue_share / max(0.01, avg_list)
        + daily_revenue
        * (1.0 - portfolio.dtc_revenue_share)
        / max(0.01, avg_wholesale)
    )
    return {
        row.sku: total * row.spec.demand_share / weight_total
        for row in catalog.skus
    }


def supply_pipeline_days(portfolio: BrandPortfolio) -> int:
    """Days between placing a replenishment order and having it on the shelf."""
    return max(
        supplier.lead_time_days + supplier.ocean_transit_days
        for supplier in portfolio.suppliers
    )


def replenishment_horizons(
    portfolio: BrandPortfolio,
) -> tuple[float, float]:
    """Reorder point and order-up-to target, in days of cover.

    Both have to clear the import pipeline: a reorder point inside the lead time
    fires after the shelf is already committed to empty. The 65-day gap between
    them is the order cycle, which is what makes each purchase order large enough
    to be worth a container and a supplier minimum.
    """
    reorder_point_days = float(supply_pipeline_days(portfolio) + 32)
    return reorder_point_days, reorder_point_days + 65.0


def opening_backoffice_workloads(
    profile: GenesisProfile,
    catalog: Catalog,
    scale: Scale,
) -> dict[str, tuple[float, float]]:
    """Return opening ``(workload, per-head capacity)`` by modeled team.

    These are the pre-seed equivalents of the live daily writer's formulas:

    * Marketing = resolved paid daily spend × 30.
    * Sales = active SKUs × active retail accounts × cell load.
    * Product = active SKUs.
    * Supply = active SKUs × SKU load + one planned opening PO per SKU
      × PO load + the containers the import pipeline keeps in flight
      × container load.
    * Finance = one expected AP settlement item per 2.5 active SKUs plus one
      collectible AR item per active retail account, plus one FTE-equivalent
      for the opening revolver and one for each opening term-debt commitment.

    The PO, container, AP, and AR counts are deterministic opening workload
    proxies because no live ERP documents exist until after ``seed_world``.

    Containers are the proxy that has to be earned rather than assumed. Every
    SKU reorders once per replenishment cycle and each of those shipments
    occupies a container for its ocean transit, so the steady-state count is
    ``active SKUs × ocean transit ÷ cycle length`` — for a three-month ocean
    lead time that is several times the number of suppliers. Understating it
    opens Supply Chain above 100% utilization, and the release-capacity gate
    then grants a zero purchase-order release budget, which starves
    replenishment no matter how much budget or inventory the company has.
    """
    defaults = default_params(date(2026, 1, 1))
    policy = defaults.backoffice
    active_skus = len(catalog.skus)
    active_accounts = len(profile.commercial.accounts)
    active_placements = sum(
        len(account.placements) for account in profile.commercial.accounts
    )
    containers_in_flight = _containers_in_flight(profile, catalog, scale)
    paid_monthly = 30.0 * sum(
        float(
            scale.params.get(
                f"channels.{name}.daily_spend",
                channel.daily_spend,
            )
        )
        for name, channel in defaults.channels.items()
        if channel.kind == "paid"
    )
    opening_balance_sheet = profile.commercial.balance_sheet
    effective_revolver_limit = float(
        scale.params.get(
            "finance.revolver_limit",
            opening_balance_sheet.revolver_limit,
        )
    )
    growth_term_debt_target = float(
        scale.params.get("finance.growth_term_debt_target", 0.0)
    )
    finance_admin_fte = (
        policy.finance_revolver_fte
        if effective_revolver_limit > 0
        else 0.0
    ) + (
        policy.finance_term_debt_fte
        if opening_balance_sheet.term_debt > 0
        else 0.0
    ) + (
        policy.finance_term_debt_fte
        if growth_term_debt_target > 0
        else 0.0
    )
    return {
        "marketing": (
            paid_monthly,
            policy.marketing_spend_per_head_month,
        ),
        "sales": (
            active_placements * policy.sales_cell_load,
            policy.sales_capacity_per_head,
        ),
        "product": (
            float(active_skus),
            policy.product_skus_per_head,
        ),
        "supply_chain": (
            active_skus * policy.supply_sku_load
            + active_skus * policy.supply_po_load
            + containers_in_flight * policy.supply_container_load,
            policy.supply_capacity_per_head,
        ),
        "finance": (
            active_skus / 2.5
            + active_accounts
            + finance_admin_fte * policy.finance_items_per_head_day,
            policy.finance_items_per_head_day,
        ),
    }


def _containers_in_flight(
    profile: GenesisProfile,
    catalog: Catalog,
    scale: Scale,
) -> float:
    """Steady-state inbound containers implied by the import pipeline.

    Each SKU reorders roughly once per replenishment cycle and each of those
    purchase orders rides one container, so the count on the water is the
    shipment rate times the ocean transit it has to cross. Never fewer than one
    per supplier: a company with an active supplier always has something coming.
    """
    suppliers = profile.portfolio.suppliers
    ocean_days = sum(s.ocean_transit_days for s in suppliers) / len(suppliers)
    cycle_days = max(
        7.0,
        float(scale.params.get("supply.target_days_of_supply", 165.0))
        - float(scale.params.get("supply.reorder_point_days", 100.0)),
    )
    return max(
        float(len(suppliers)),
        len(catalog.skus) * ocean_days / cycle_days,
    )


def derive_opening_department_plan(
    profile: GenesisProfile,
    catalog: Catalog,
    scale: Scale,
) -> DepartmentPlan:
    """Right-size modeled opening teams without changing company headcount.

    Each affected team starts at the integer headcount closest to 80%
    utilization, clipped to the validated ``DepartmentPlan`` bounds. Warehouse
    and CX are never touched. General & Administrative is the first balancing
    pool because it is explicitly exempt from the capacity model; any seats
    beyond its bounds are distributed to the currently most-utilized modeled
    team. If the fixed total is tight, seats come from the least-utilized
    modeled team. The returned ``DepartmentPlan`` revalidates the 40–70 company
    total and every schema bound.
    """
    current = profile.commercial.departments
    workloads = opening_backoffice_workloads(profile, catalog, scale)
    seats: dict[str, int] = {}
    for slot, (workload, per_head) in workloads.items():
        minimum, maximum = _OPENING_BACKOFFICE_BOUNDS[slot]
        ideal = workload / (
            max(per_head, 1e-9) * OPENING_BACKOFFICE_TARGET_UTILIZATION
        )
        seats[slot] = min(maximum, max(minimum, int(ideal + 0.5)))

    available = current.total - current.warehouse - current.cx
    general_admin = min(10, max(1, available - sum(seats.values())))

    def utilization(slot: str, headcount: int) -> float:
        workload, per_head = workloads[slot]
        return workload / max(per_head * headcount, 1e-9)

    assigned = sum(seats.values()) + general_admin
    while assigned < available:
        candidates = [
            slot
            for slot, (_minimum, maximum) in _OPENING_BACKOFFICE_BOUNDS.items()
            if seats[slot] < maximum
        ]
        if not candidates:
            raise ValueError("opening department plan has no seat capacity")
        slot = max(
            candidates,
            key=lambda candidate: (
                utilization(candidate, seats[candidate]),
                candidate,
            ),
        )
        seats[slot] += 1
        assigned += 1

    while assigned > available:
        candidates = [
            slot
            for slot, (minimum, _maximum) in _OPENING_BACKOFFICE_BOUNDS.items()
            if seats[slot] > minimum
        ]
        if not candidates:
            raise ValueError("opening department plan cannot preserve total")
        slot = min(
            candidates,
            key=lambda candidate: (
                abs(
                    utilization(candidate, seats[candidate] - 1)
                    - OPENING_BACKOFFICE_TARGET_UTILIZATION
                ),
                candidate,
            ),
        )
        seats[slot] -= 1
        assigned -= 1

    payload = current.model_dump()
    payload.update(seats)
    payload["general_admin"] = general_admin
    adjusted = DepartmentPlan.model_validate(payload)
    if adjusted.total != current.total:
        raise ValueError("opening department plan changed total headcount")
    return adjusted


def estimate_daily_dtc_orders(params: WorldParams) -> float:
    """Average DTC orders per day implied by channel parameters."""
    dp = params.dtc
    total = 0.0
    for channel in params.channels.values():
        base = channel.base_sessions
        response = 0.0
        if channel.kind == "paid" and channel.daily_spend > 0:
            effective = channel.daily_spend / max(
                0.05, 1.0 - channel.adstock_decay
            )
            k = max(1.0, channel.saturation_spend)
            response = (
                base * channel.max_lift * effective / (effective + k)
            )
        rate = min(
            dp.conversion_ceiling,
            max(
                dp.conversion_floor,
                dp.base_conversion * channel.conversion_index,
            ),
        )
        total += (base + response) * rate
    return total * mean_seasonality_index(params)


def mean_seasonality_index(
    params: WorldParams, year: int = 2026
) -> float:
    """Average the daily seasonality index across a full year."""
    start = date(year, 1, 1)
    days = 366 if year % 4 == 0 else 365
    total = sum(
        params.seasonality_index(start + timedelta(days=offset))
        for offset in range(days)
    )
    return total / days


def peak_seasonality_ratio(
    params: WorldParams,
    window_days: int = 7,
    year: int = 2026,
) -> float:
    """How much busier the peak week is than the average one."""
    start = date(year, 1, 1)
    days = 366 if year % 4 == 0 else 365
    index = [
        params.seasonality_index(start + timedelta(days=offset))
        for offset in range(days)
    ]
    mean = sum(index) / days
    if mean <= 0:
        return 1.0
    window = max(1, min(window_days, days))
    peak = max(
        sum(index[offset : offset + window]) / window
        for offset in range(days - window + 1)
    )
    return peak / mean


def peak_wholesale_order_ratio(
    params: WorldParams,
    target_weeks_of_supply: float,
    year: int = 2026,
) -> float:
    """Peak weekly retail order rate, against average weekly sell-through.

    The dock feels retail orders, not retail sell-through, and the two have
    different shapes. A buyer holding a weeks-of-supply target has to order the
    coming weeks' sales *and* deepen the shelf behind them, so a season that
    doubles sell-through more than doubles the order it arrives as. Replaying the
    same rule :mod:`engine.wholesale` uses against a year of seasonality is the
    only way to get that number without guessing at a multiplier.

    The replay opens at the shelf position genesis seeds. From an empty shelf the
    first week is a whole cover's worth of fill and nothing in the season ever
    beats it, so the answer would describe a company that has never traded rather
    than the seasonal peak the dock is being sized for.
    """
    start = date(year, 1, 1)
    days = 366 if year % 4 == 0 else 365
    index = [
        params.seasonality_index(start + timedelta(days=offset))
        for offset in range(days)
    ]
    mean_daily = sum(index) / days
    if mean_daily <= 0:
        return 1.0
    weeks = max(1, days // 7)
    cover_days = max(1, int(round(target_weeks_of_supply * 7)))
    on_hand = mean_daily * 7.0 * RETAIL_OPENING_WEEKS_OF_SUPPLY
    peak_order = 0.0
    for week in range(weeks):
        this_week = index[week * 7 : week * 7 + 7]
        forward = index[week * 7 : week * 7 + cover_days] or this_week
        demand = sum(this_week)
        target = sum(forward) / len(forward) * cover_days
        on_hand -= min(on_hand, demand)
        order = max(0.0, target - on_hand)
        # A healthy company ships the order, which is the case being sized for.
        on_hand += order
        peak_order = max(peak_order, order)
    return peak_order / (mean_daily * 7)


def _growth_inventory_cash_for_sku(
    *,
    daily_units: float,
    unit_cost: float,
    freight_per_unit: float,
    supplier: SupplierSpec,
    freight_transit_days: float,
    balance_terms_days: float,
    growth_target_pct: float,
) -> float:
    """Estimate pre-receipt cash tied up by one incremental SKU flow.

    This follows the P2P cash schedule: the goods deposit is paid on order and
    remains tied up until receipt, the goods balance is due at factory shipment
    plus the resolved supply terms, and freight is due at factory shipment plus
    the canonical freight AP terms.
    """
    production_days = max(
        MIN_PRODUCTION_DAYS,
        int(round(supplier.lead_time_days)),
    )
    transit_days = max(1, int(round(freight_transit_days)))
    payment_terms_days = max(0, int(round(balance_terms_days)))
    annual_goods_cost = daily_units * unit_cost * 365.0
    annual_freight_cost = daily_units * freight_per_unit * 365.0
    deposit = annual_goods_cost * supplier.deposit_pct
    goods_balance = annual_goods_cost - deposit
    balance_pre_receipt_days = max(
        0,
        transit_days - payment_terms_days,
    )
    freight_pre_receipt_days = max(
        0,
        transit_days - FREIGHT_PAYMENT_TERMS_DAYS,
    )
    pre_receipt_cash = (
        deposit * (production_days + transit_days) / 365.0
        + goods_balance * balance_pre_receipt_days / 365.0
        + annual_freight_cost * freight_pre_receipt_days / 365.0
    )
    return growth_target_pct * pre_receipt_cash


def derive_scale(profile: GenesisProfile, catalog: Catalog) -> Scale:
    """Recompute engine parameters and purchasing limits for this company."""
    portfolio = profile.portfolio
    commercial = profile.commercial
    defaults = default_params(date(2026, 1, 1))
    overrides: dict[str, Any] = {}
    diagnostics: dict[str, float] = {}

    weight_total = (
        sum(row.spec.demand_share for row in catalog.skus) or 1.0
    )
    avg_list_price = (
        sum(
            row.spec.list_price * row.spec.demand_share
            for row in catalog.skus
        )
        / weight_total
    )
    avg_unit_cost = (
        sum(
            row.spec.unit_cost * row.spec.demand_share
            for row in catalog.skus
        )
        / weight_total
    )
    revenue_per_order = (
        avg_list_price * defaults.dtc.units_per_order_mean
    )
    baseline_orders = estimate_daily_dtc_orders(defaults)
    baseline_dtc_revenue = baseline_orders * revenue_per_order
    dtc_target_daily = (
        portfolio.target_annual_revenue
        * portfolio.dtc_revenue_share
        / 365.0
    )
    dtc_scale = 1.0
    if baseline_dtc_revenue > 0:
        dtc_scale = min(
            25.0,
            max(0.04, dtc_target_daily / baseline_dtc_revenue),
        )
    for name, channel in defaults.channels.items():
        overrides[f"channels.{name}.base_sessions"] = round(
            channel.base_sessions * dtc_scale, 1
        )
        if channel.kind == "paid":
            overrides[f"channels.{name}.daily_spend"] = round(
                channel.daily_spend * dtc_scale, 2
            )
            overrides[f"channels.{name}.saturation_spend"] = round(
                channel.saturation_spend * dtc_scale, 2
            )

    dtc_daily_orders = baseline_orders * dtc_scale
    dtc_daily_units = (
        dtc_daily_orders * defaults.dtc.units_per_order_mean
    )
    daily_units = {
        row.sku: (
            dtc_daily_units * row.spec.demand_share / weight_total
        )
        for row in catalog.skus
    }
    wholesale_daily_units = 0.0
    for account in commercial.accounts:
        for placement in account.placements:
            per_day = placement.weekly_units / 7.0
            daily_units[placement.sku] = (
                daily_units.get(placement.sku, 0.0) + per_day
            )
            wholesale_daily_units += per_day

    total_daily_units = dtc_daily_units + wholesale_daily_units
    wholesale_revenue = profile.implied_wholesale_revenue(
        catalog.wholesale_prices()
    )

    pipeline_days = supply_pipeline_days(portfolio)
    reorder_point_days, target_days = replenishment_horizons(portfolio)
    overrides["supply.reorder_point_days"] = reorder_point_days
    overrides["supply.target_days_of_supply"] = target_days
    overrides["supply.deposit_pct"] = round(
        sum(s.deposit_pct for s in portfolio.suppliers)
        / len(portfolio.suppliers),
        3,
    )
    resolved_supplier_terms_days = float(
        round(
            sum(s.payment_terms_days for s in portfolio.suppliers)
            / len(portfolio.suppliers)
        )
    )
    overrides["supply.balance_terms_days"] = resolved_supplier_terms_days
    min_moq = min(
        supplier.moq_units for supplier in portfolio.suppliers
    )
    overrides["supply.min_order_units"] = float(min_moq)
    overrides["supply.order_multiple_units"] = float(
        max(50, min_moq // 10)
    )

    warehouse_heads = commercial.departments.headcount("warehouse")
    # The dock has a fixed crew all year but the year is not flat, so capacity is
    # sized on the peak week rather than the average day. Three things narrow the
    # headline number: only part of the crew is on the pick line, the weekend
    # runs a skeleton crew, and the fulfillment policy reserves part of the dock
    # for the DTC queue behind wholesale. Size for the average instead and the
    # peak week's orders sit in the yard past their promise date and cancel — a
    # fill-rate collapse with full shelves behind it.
    dtc_peak = dtc_daily_units * peak_seasonality_ratio(defaults)
    wholesale_peak = wholesale_daily_units * peak_wholesale_order_ratio(
        defaults, defaults.wholesale.target_weeks_of_supply
    )
    pick_line_share = max(0.1, 1.0 - defaults.warehouse.receiving_share_of_labor)
    # A peak week is an expectation, and retail sell-through varies around it.
    noise_margin = 1.0 + defaults.wholesale.sellthrough_noise_sigma / 2.0
    required_daily_ship = (
        max(
            dtc_peak + wholesale_peak,
            wholesale_peak / max(0.1, defaults.wholesale.max_capacity_share),
        )
        * noise_margin
    )
    ship_per_head = max(
        90.0,
        round(
            required_daily_ship
            / (
                max(1, warehouse_heads)
                * pick_line_share
                * WEEKLY_LABOR_FACTOR
            ),
            0,
        ),
    )
    overrides["warehouse.heads_per_shift"] = float(warehouse_heads)
    overrides["warehouse.ship_units_per_head_per_shift"] = ship_per_head
    overrides["warehouse.receive_units_per_head_per_shift"] = round(
        ship_per_head * 2.2, 0
    )
    overrides["warehouse.labor_cost_per_hour"] = round(
        commercial.departments.avg_salary.get(
            "warehouse", 48_000.0
        )
        / (52 * 40),
        2,
    )
    units_per_pallet = (
        sum(
            row.spec.units_per_carton
            * row.spec.cartons_per_pallet
            * row.spec.demand_share
            for row in catalog.skus
        )
        / weight_total
    )
    overrides["warehouse.units_per_pallet"] = round(
        units_per_pallet, 1
    )

    density = min(
        2.5,
        max(
            0.35,
            defaults.warehouse.units_per_pallet
            / max(1.0, units_per_pallet),
        ),
    )
    for mode in ("ocean", "air"):
        overrides[f"freight.{mode}.cost_per_unit"] = round(
            defaults.freight_mode(mode).cost_per_unit * density, 3
        )
    growth_target_pct = defaults.finance.annual_growth_target_pct
    supplier_by_id = {
        catalog.suppliers[supplier.name]: supplier
        for supplier in portfolio.suppliers
    }
    growth_inventory_cash = sum(
        _growth_inventory_cash_for_sku(
            daily_units=daily_units.get(row.sku, 0.0),
            unit_cost=row.spec.unit_cost,
            freight_per_unit=overrides["freight.ocean.cost_per_unit"],
            supplier=supplier_by_id[row.supplier_id],
            freight_transit_days=defaults.freight_mode("ocean").transit_days,
            balance_terms_days=resolve_payment_terms_days(
                quoted_terms_days=None,
                supplier_terms_days=supplier_by_id[
                    row.supplier_id
                ].payment_terms_days,
                policy_default_days=resolved_supplier_terms_days,
            )[0],
            growth_target_pct=growth_target_pct,
        )
        for row in catalog.skus
    )
    wholesale_prices = catalog.wholesale_prices()
    growth_receivables_cash = 0.0
    for account in commercial.accounts:
        account_revenue = sum(
            placement.weekly_units
            * 52.0
            * wholesale_prices.get(placement.sku, 0.0)
            * placement.price_index
            for placement in account.placements
        )
        growth_receivables_cash += (
            account_revenue
            * growth_target_pct
            * account.payment_terms_days
            / 365.0
        )
    growth_funding_target = round(
        max(0.0, growth_inventory_cash + growth_receivables_cash), 2
    )
    growth_revolver_target = round(
        growth_funding_target * GROWTH_REVOLVER_HEADROOM_MULTIPLE, 2
    )
    growth_term_debt_target = round(
        sum(product.spec.tooling.cost for product in catalog.products)
        * growth_target_pct,
        2,
    )
    overrides["finance.annual_growth_target_pct"] = growth_target_pct
    overrides["finance.growth_funding_target"] = growth_funding_target
    overrides["finance.growth_revolver_target"] = growth_revolver_target
    overrides["finance.growth_term_debt_target"] = growth_term_debt_target
    overrides["dtc.outbound_ship_cost_per_order"] = round(
        defaults.dtc.outbound_ship_cost_per_order * density**0.5, 2
    )
    overrides["dtc.free_shipping_threshold"] = round(
        avg_list_price * defaults.dtc.units_per_order_mean * 0.9, 2
    )
    cover_by_sku = opening_cover_days(
        catalog,
        daily_units,
        commercial.balance_sheet.opening_days_of_stock,
        reorder_point_days=reorder_point_days,
        target_days_of_supply=overrides["supply.target_days_of_supply"],
    )
    opening_units = opening_stock_units(catalog, daily_units, cover_by_sku)
    opening_pallets = _pallets_occupied(catalog, opening_units)
    policy_target_pallets = _pallets_for_daily_target(
        catalog,
        daily_units,
        overrides["supply.target_days_of_supply"],
    )
    capacity_floor = max(opening_pallets, policy_target_pallets)
    overrides["warehouse.pallet_capacity"] = round(
        max(
            400.0,
            ceil(opening_pallets / 0.62),
            ceil(policy_target_pallets),
        ),
        0,
    )
    overrides["warehouse.fixed_daily_cost"] = round(
        overrides["warehouse.pallet_capacity"] * 0.55, 2
    )

    cx_heads = commercial.departments.headcount("cx")
    return_rate = sum(
        p.expected_return_rate for p in portfolio.platforms
    ) / len(portfolio.platforms)
    expected_tickets = (
        dtc_daily_orders * defaults.support.tickets_per_order
        + dtc_daily_orders
        * return_rate
        * defaults.support.tickets_per_return
        + total_daily_units
        * defaults.supply.defect_rate
        * defaults.support.tickets_per_defect_unit
    )
    overrides["support.tickets_per_agent_per_day"] = max(
        15.0,
        round(expected_tickets * 2.0 / max(1, cx_heads), 1),
    )

    overrides["returns.policy_leniency"] = (
        commercial.cx_policy.refund_leniency
    )
    overrides["returns.restock_share"] = (
        commercial.cx_policy.restock_share
    )
    by_category: dict[str, list[float]] = {}
    for platform in portfolio.platforms:
        by_category.setdefault(platform.category, []).append(
            platform.expected_return_rate
        )
    for category, rates in by_category.items():
        overrides[f"returns.rate_by_category.{category}"] = round(
            sum(rates) / len(rates), 4
        )
    overrides["returns.base_rate"] = round(
        sum(sum(r) for r in by_category.values())
        / sum(len(r) for r in by_category.values()),
        4,
    )

    for slot, department_id, _name, _unit, _per_head in DEPARTMENT_SLOTS:
        salary = commercial.departments.avg_salary.get(slot)
        if salary is not None:
            overrides[
                f"hr.salary_by_department.{department_id}"
            ] = round(salary, 2)

    effective_revolver_limit = max(
        float(commercial.balance_sheet.revolver_limit),
        float(commercial.balance_sheet.revolver_drawn) + growth_revolver_target,
    )
    overrides["finance.revolver_limit"] = round(
        effective_revolver_limit,
        2,
    )
    overrides["finance.revolver_rate"] = round(
        commercial.balance_sheet.term_debt_rate + 0.01, 4
    )
    monthly_payroll = _monthly_payroll(
        commercial.departments, defaults
    )
    overrides["finance.min_cash_buffer"] = round(
        max(150_000.0, monthly_payroll * 0.75), 2
    )
    overrides["finance.other_opex_daily"] = round(
        portfolio.target_annual_revenue * 0.069 / 365.0, 2
    )
    overrides["finance.ap_terms_days"] = resolved_supplier_terms_days
    overrides["wholesale.default_terms_days"] = float(
        round(
            sum(
                a.payment_terms_days
                for a in commercial.accounts
            )
            / len(commercial.accounts)
        )
    )

    purchasing = _derive_purchasing(
        catalog=catalog,
        daily_units=daily_units,
        cover_days=(
            overrides["supply.target_days_of_supply"]
            - reorder_point_days
        ),
        moq_by_sku={
            row.sku: _moq_for(portfolio, row)
            for row in catalog.skus
        },
        freight_per_unit=overrides["freight.ocean.cost_per_unit"],
        realized_demand_ratio=mean_seasonality_index(defaults),
        peak_month_ratio=peak_seasonality_ratio(defaults, window_days=28),
    )
    diagnostics.update(
        {
            "dtc_scale_factor": round(dtc_scale, 4),
            "avg_list_price": round(avg_list_price, 2),
            "avg_unit_cost": round(avg_unit_cost, 2),
            "dtc_daily_orders": round(dtc_daily_orders, 1),
            "dtc_daily_units": round(dtc_daily_units, 1),
            "wholesale_daily_units": round(
                wholesale_daily_units, 1
            ),
            "implied_wholesale_revenue": round(
                wholesale_revenue, 2
            ),
            "implied_dtc_revenue": round(
                dtc_target_daily * 365.0, 2
            ),
            "growth_inventory_cash": round(growth_inventory_cash, 2),
            "growth_receivables_cash": round(growth_receivables_cash, 2),
            "supply_pipeline_days": float(pipeline_days),
            "monthly_payroll": round(monthly_payroll, 2),
            "warehouse_ship_units_per_head": ship_per_head,
            "warehouse_opening_pallets": round(opening_pallets, 2),
            "warehouse_policy_target_pallets": round(
                policy_target_pallets, 2
            ),
            "warehouse_capacity_floor": round(capacity_floor, 2),
        }
    )
    diagnostics.update(purchasing["diagnostics"])
    diagnostics["opening_cover_days_mean"] = round(
        sum(cover_by_sku.values()) / max(1, len(cover_by_sku)), 1
    )
    return Scale(
        params=overrides,
        purchasing=purchasing["thresholds"],
        diagnostics=diagnostics,
        daily_units_by_sku=daily_units,
        opening_cover_days_by_sku=cover_by_sku,
    )


def _moq_for(
    portfolio: BrandPortfolio, row: CatalogSku
) -> int:
    for supplier in portfolio.suppliers:
        if supplier.name == row.platform.supplier_name:
            return supplier.moq_units
    return 1000


def _monthly_payroll(
    departments: DepartmentPlan, defaults: WorldParams
) -> float:
    total = 0.0
    for slot, department_id, _name, _unit, _per_head in DEPARTMENT_SLOTS:
        salary = departments.avg_salary.get(
            slot,
            defaults.hr.salary_by_department.get(
                department_id, defaults.hr.default_salary
            ),
        )
        total += departments.headcount(slot) * salary / 12.0
    return total * (1.0 + defaults.hr.benefits_load_pct)


def _derive_purchasing(
    *,
    catalog: Catalog,
    daily_units: dict[str, float],
    cover_days: float,
    moq_by_sku: dict[str, int],
    freight_per_unit: float,
    realized_demand_ratio: float,
    peak_month_ratio: float,
) -> dict[str, Any]:
    po_values: list[float] = []
    monthly_landed = 0.0
    for row in catalog.skus:
        units_per_day = daily_units.get(row.sku, 0.0)
        qty = max(
            float(moq_by_sku.get(row.sku, 1000)),
            units_per_day * cover_days,
        )
        po_values.append(
            qty * (row.spec.unit_cost + freight_per_unit)
        )
        monthly_landed += (
            units_per_day
            * 30.4
            * (row.spec.unit_cost + freight_per_unit)
        )
    # Placement targets are a flat weekly plan and the engine applies the annual
    # seasonal curve on top of them, so a month of trading costs more than a
    # twelfth of the plan. Budgeting against the plan understates every month.
    monthly_landed *= max(1.0, realized_demand_ratio)

    p90 = _percentile(po_values, 0.90)
    median = _percentile(po_values, 0.50)
    # The budget has to fund the busiest buying month, not the average one, and
    # absorb the shape of the reorder policy on top. Purchasing peaks with the
    # season it is buying for, and each SKU buys a full cycle of cover in one
    # order, so a month in which the largest SKU reorders costs the average month
    # plus that whole order. Budget for the average and those months are refused
    # in full — and because a refused need reappears at the next review with a
    # lower position behind it, the next request is larger still. Once a company
    # is in that loop it never buys its way out; it just stops asking.
    # Rounded up, not to nearest: a budget rounded down below the requirement it
    # was just derived from is the same refusal with a tidier number on it.
    otb = _round_up_to(
        max(
            monthly_landed * peak_month_ratio,
            monthly_landed + max(po_values, default=0.0),
        ),
        50_000.0,
    )
    authority = _round_to(p90, 25_000.0)
    return {
        "thresholds": {
            "default_monthly_otb": max(100_000.0, otb),
            "po_authority_limit": max(50_000.0, authority),
            "air_expedite_limit": max(
                10_000.0, _round_to(otb * 0.02, 5_000.0)
            ),
            "board_escalation_multiple": 3.0,
        },
        "diagnostics": {
            "monthly_landed_cogs": round(monthly_landed, 2),
            "routine_po_median": round(median, 2),
            "routine_po_p90": round(p90, 2),
        },
    }


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = q * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (
        ordered[high] - ordered[low]
    ) * (position - low)


def _round_to(value: float, step: float) -> float:
    if step <= 0:
        return value
    return round(value / step) * step


def _round_up_to(value: float, step: float) -> float:
    if step <= 0:
        return value
    return ceil(value / step) * step


def _pallets_occupied(
    catalog: Catalog, units: dict[str, float | int]
) -> float:
    """Calculate physical pallet occupancy using each SKU's pack size."""
    return sum(
        max(0.0, float(units.get(row.sku, 0)))
        / max(
            1.0,
            float(row.spec.units_per_carton * row.spec.cartons_per_pallet),
        )
        for row in catalog.skus
    )


def _pallets_for_daily_target(
    catalog: Catalog,
    daily_units: dict[str, float],
    target_days: float,
) -> float:
    """Calculate pallets needed if every SKU reaches its policy target."""
    return _pallets_occupied(
        catalog,
        {
            row.sku: daily_units.get(row.sku, 0.0) * target_days
            for row in catalog.skus
        },
    )


@dataclass(frozen=True)
class OpeningPosition:
    """The balance sheet genesis will post on day zero."""

    cash: float
    inventory: float
    tooling_gross: float
    accumulated_depreciation: float
    revolver_drawn: float
    term_debt: float

    @property
    def assets(self) -> float:
        return round(
            self.cash + self.inventory + self.tooling_gross, 2
        )

    @property
    def claims(self) -> float:
        return round(
            self.accumulated_depreciation
            + self.revolver_drawn
            + self.term_debt,
            2,
        )

    @property
    def equity(self) -> float:
        return round(self.assets - self.claims, 2)

    @property
    def equity_ratio(self) -> float:
        return self.equity / self.assets if self.assets > 0 else 0.0


def opening_cover_days(
    catalog: Catalog,
    daily_units: dict[str, float],
    base_cover: float,
    *,
    reorder_point_days: float,
    target_days_of_supply: float,
) -> dict[str, float]:
    """Per-SKU opening cover, staggered inside the replenishment band.

    Opening stock is not a free choice: it is the first reading the reorder-point
    policy takes. A catalog seeded below the reorder point puts every SKU over
    the line on day one, and because day one is also the only day with nothing on
    the water, that first review asks for a whole pipeline's worth of inventory at
    once — far more than a month of open-to-buy can fund or a day of release
    capacity can process. Seeding inside ``[reorder point, order-up-to target]``
    instead lets each SKU cross its own reorder point in its own week, which is
    what an importer that has been trading for years actually looks like.

    The catalog is staggered by descending volume so the SKUs that carry the
    business are not the thinnest ones, and the CEO's ``opening_days_of_stock``
    survives as the tilt inside the band: a tightly run company opens near the
    reorder point, one that over-bought opens near the target.
    """
    band = max(1.0, target_days_of_supply - reorder_point_days)
    # 0.0 for the tightly run company the genesis brief describes at 60 days,
    # 1.0 for the one that over-bought at 120.
    tilt = min(1.0, max(0.0, (float(base_cover) - 60.0) / 60.0))
    ranked = sorted(
        catalog.skus,
        key=lambda row: (-daily_units.get(row.sku, 0.0), row.sku),
    )
    covers: dict[str, float] = {}
    for rank, row in enumerate(ranked):
        # Rank 0 is the biggest seller, so the step has to run down the ranking:
        # measured up it would hand the thinnest cover to the SKUs the business
        # is carried by.
        step = 1.0 - (rank + 0.5) / max(1, len(ranked))
        covers[row.sku] = reorder_point_days + band * (
            0.15 + 0.55 * step + 0.30 * tilt
        )
    return covers


def opening_stock_units(
    catalog: Catalog,
    daily_units: dict[str, float],
    cover_days: float | Mapping[str, float],
) -> dict[str, int]:
    """Opening units by SKU at a flat or per-SKU days-of-cover position."""
    units: dict[str, int] = {}
    for row in catalog.skus:
        units_per_day = daily_units.get(row.sku, 0.0)
        days_of_stock = (
            cover_days.get(row.sku, 0.0)
            if isinstance(cover_days, Mapping)
            else float(cover_days)
        )
        on_hand = int(
            round(units_per_day * days_of_stock / 50.0) * 50
        )
        units[row.sku] = (
            max(50, on_hand) if units_per_day > 0 else on_hand
        )
    return units


def warehouse_capacity_problem(
    profile: GenesisProfile,
    catalog: Catalog,
    scale: Scale,
) -> str | None:
    """Return a diagnostic when opening or target stock cannot fit physically."""
    opening_units = opening_stock_units(
        catalog,
        scale.daily_units_by_sku,
        scale.opening_cover_days_by_sku,
    )
    opening_pallets = _pallets_occupied(catalog, opening_units)
    target_pallets = _pallets_for_daily_target(
        catalog,
        scale.daily_units_by_sku,
        scale.params["supply.target_days_of_supply"],
    )
    capacity = float(scale.params["warehouse.pallet_capacity"])
    required = max(opening_pallets, target_pallets)
    if capacity + 1e-9 >= required:
        return None
    return (
        "warehouse capacity is impossible at opening: "
        f"warehouse.pallet_capacity is {capacity:,.0f} pallets, but "
        f"opening stock occupies {opening_pallets:,.1f} pallets and "
        f"supply.target_days_of_supply requires "
        f"{target_pallets:,.1f} pallets. Increase warehouse.pallet_capacity "
        "or reduce the opening stock/policy target before simulation."
    )


def opening_inventory_value(
    catalog: Catalog, units: dict[str, int]
) -> float:
    return round(
        sum(
            units.get(row.sku, 0) * round(row.spec.unit_cost, 2)
            for row in catalog.skus
        ),
        2,
    )


def tooling_depreciation(tooling: ToolingSpec) -> float:
    months = min(
        tooling.capitalized_months_ago,
        tooling.useful_life_months,
    )
    return round(
        tooling.cost * months / tooling.useful_life_months, 2
    )


def opening_position(
    profile: GenesisProfile, catalog: Catalog, scale: Scale
) -> OpeningPosition:
    balance_sheet = profile.commercial.balance_sheet
    units = opening_stock_units(
        catalog,
        scale.daily_units_by_sku,
        scale.opening_cover_days_by_sku,
    )
    return OpeningPosition(
        cash=balance_sheet.cash,
        inventory=opening_inventory_value(catalog, units),
        tooling_gross=round(
            sum(p.spec.tooling.cost for p in catalog.products), 2
        ),
        accumulated_depreciation=round(
            sum(
                tooling_depreciation(p.spec.tooling)
                for p in catalog.products
            ),
            2,
        ),
        revolver_drawn=balance_sheet.revolver_drawn,
        term_debt=balance_sheet.term_debt,
    )


def debt_maturities(
    balance_sheet: OpeningBalanceSheet, live_from: date
) -> dict[str, date]:
    """Facility maturities measured from the first live day."""
    return {
        "FAC-TERM-01": live_from
        + timedelta(
            days=int(
                balance_sheet.term_debt_years_remaining * 365
            )
        ),
        "FAC-REV-01": live_from
        + timedelta(days=REVOLVER_TERM_DAYS),
    }


def expired_facility_problem(
    balance_sheet: OpeningBalanceSheet, live_from: date
) -> str | None:
    stale = {
        facility: when
        for facility, when in debt_maturities(
            balance_sheet, live_from
        ).items()
        if when <= live_from
    }
    if not stale:
        return None
    detail = ", ".join(
        f"{facility} matures {when}"
        for facility, when in sorted(stale.items())
    )
    return (
        f"the company would open on {live_from} with debt that has "
        f"already come due: {detail}. Every facility has to mature "
        "after day one — raise term_debt_years_remaining, or drop "
        "the facility."
    )


def solvency_problem(
    position: OpeningPosition,
) -> str | None:
    if position.equity_ratio >= MIN_OPENING_EQUITY_RATIO:
        return None
    needed = (
        position.claims / (1.0 - MIN_OPENING_EQUITY_RATIO)
        - position.assets
    )
    verdict = (
        "insolvent"
        if position.equity <= 0
        else "too thinly capitalized to be a going concern"
    )
    return (
        f"the opening balance sheet is {verdict}: "
        f"${position.assets:,.0f} of assets "
        f"(${position.cash:,.0f} cash + "
        f"${position.inventory:,.0f} inventory + "
        f"${position.tooling_gross:,.0f} tooling) against "
        f"${position.claims:,.0f} of debt and accumulated "
        f"depreciation, leaving ${position.equity:,.0f} of equity. "
        f"Equity must be at least "
        f"{MIN_OPENING_EQUITY_RATIO:.0%} of assets, so about "
        f"${max(0.0, needed):,.0f} has to come from somewhere: "
        "reduce term_debt or revolver_drawn, or raise opening cash. "
        "Note that opening_days_of_stock drives the inventory "
        "figure — more cover is more assets, but it is also cash you "
        "have already spent."
    )


def build_company_profile(
    profile: GenesisProfile,
    scale: Scale,
    live_from: date | None = None,
) -> CompanyProfile:
    portfolio = profile.portfolio
    return CompanyProfile(
        brand=portfolio.company_name,
        category=portfolio.category,
        hq_city=portfolio.hq_city,
        founded_year=portfolio.founded_year,
        brand_voice=portfolio.brand_voice,
        backstory=portfolio.founding_backstory,
        sim_start_date=live_from,
        params=scale.params,
        purchasing=scale.purchasing,
        scale=scale.diagnostics,
        genesis=profile.model_dump(mode="json"),
    )


__all__ = [
    "MIN_OPENING_EQUITY_RATIO",
    "GROWTH_COMMITMENT_TERM_DAYS",
    "RETAIL_OPENING_WEEKS_OF_SUPPLY",
    "CompanyProfile",
    "OpeningPosition",
    "Scale",
    "build_company_profile",
    "debt_maturities",
    "derive_opening_department_plan",
    "derive_scale",
    "estimate_daily_dtc_orders",
    "estimate_daily_units",
    "expired_facility_problem",
    "mean_seasonality_index",
    "opening_cover_days",
    "opening_inventory_value",
    "opening_backoffice_workloads",
    "opening_position",
    "opening_stock_units",
    "peak_seasonality_ratio",
    "peak_wholesale_order_ratio",
    "replenishment_horizons",
    "solvency_problem",
    "supply_pipeline_days",
    "tooling_depreciation",
    "warehouse_capacity_problem",
]
