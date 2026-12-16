"""Effective engine parameters for one sim day.

`WorldParams` is the single object every generator reads. It is assembled fresh
each day by `resolve_params`:

    defaults  ->  company profile (sim.state)  ->  policy levers (decisions)
              ->  active DM events (ground_truth.dm_events)  ->  params_daily

Events and levers both address parameters by **dotted path** (`dtc.base_conversion`,
`channels.paid_social.daily_spend`, `suppliers.SUP-001.lead_time_delta_days`), so
the DM's typed event models can be translated into generic modifiers without the
engine knowing anything about a specific event type. See `engine/events.py`.

Nothing in here reaches for randomness: the same inputs always resolve to the
same params, and the day's variance comes from the seeded RNG streams instead.
"""

from __future__ import annotations

import json
import math
from datetime import date
from typing import Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentic_company.db.bulk import insert_rows
from agentic_company.engine.simtime import (
    black_friday,
    cyber_monday,
    day_of_year_fraction,
    thanksgiving,
)

Op = Literal["set", "mul", "add"]

# Default supplier terms model the credit a healthy importer should negotiate,
# rather than the short-term cash trap used by the original fixture.
DEFAULT_SUPPLIER_DEPOSIT_PCT = 0.25
DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS = 120

# Marketing channels the DTC model knows about. Paid channels respond to spend
# through an adstock + Hill-saturation curve; the rest have a flat base.
PAID_CHANNELS = ("paid_search", "paid_social", "affiliate")


class _P(BaseModel):
    model_config = ConfigDict(extra="forbid")

# ---------------------------------------------------------------- sections


class ChannelParams(_P):
    """One DTC acquisition channel."""

    kind: Literal["paid", "organic", "email", "direct"] = "paid"
    base_sessions: float = 500.0
    daily_spend: float = 0.0
    cpm: float = 16.0
    ctr: float = 0.011
    adstock_decay: float = 0.6
    saturation_spend: float = 6000.0
    max_lift: float = 2.5
    conversion_index: float = 1.0
    new_visitor_share: float = 0.55
    cpm_multiplier: float = 1.0
    demand_multiplier: float = 1.0


class DTCParams(_P):
    base_conversion: float = 0.025
    conversion_floor: float = 0.006
    conversion_ceiling: float = 0.060
    price_elasticity: float = -1.5
    # The market's reference price, expressed as a multiple of the catalog's
    # own weighted-average list price. 1.0 means "priced at par"; a competitor
    # price cut pushes it below 1.0 and our unchanged prices read as expensive.
    reference_price_index: float = 1.0
    # Urgency lift on top of the pure price-elasticity response: a limited-time
    # promo converts better than a permanent price cut of the same depth.
    promo_conversion_lift: float = 0.6
    stockout_drag: float = 0.9  # share of out-of-stock demand that leaves entirely
    units_per_order_mean: float = 1.7
    lines_per_order_p2: float = 0.28  # P(second distinct SKU on the order)
    lines_per_order_p3: float = 0.07
    shipping_revenue_per_order: float = 6.95
    free_shipping_threshold: float = 75.0
    tax_rate: float = 0.072
    payment_fee_pct: float = 0.029
    outbound_ship_cost_per_order: float = 7.40
    pre_shipment_cancellation_rate: float = 0.012
    demand_multiplier: float = 1.0
    sitewide_discount_pct: float = 0.0
    daily_noise_sigma: float = 0.07


class SeasonalityParams(_P):
    # Index by weekday (Mon=0). DTC skews to Sun/Mon evenings.
    weekday: list[float] = Field(
        default_factory=lambda: [1.08, 1.02, 1.00, 0.99, 0.93, 0.85, 1.03]
    )
    # Annual sine plus an explicit Q4 ramp, both applied in `seasonality_index`.
    annual_amplitude: float = 0.16
    annual_peak_doy_fraction: float = 0.87  # mid-November
    q4_ramp: float = 0.55  # extra lift at the December peak
    holiday_index: dict[str, float] = Field(default_factory=dict)


class SupplierOverlay(_P):
    capacity_multiplier: float = 1.0
    lead_time_delta_days: float = 0.0
    quality_multiplier: float = 1.0
    unit_cost_multiplier: float = 1.0


class AccountOverlay(_P):
    demand_multiplier: float = 1.0
    fill_rate_requirement: float = -1.0  # <0 means "use the account's own value"
    chargeback_rate: float = -1.0


class FreightModeParams(_P):
    transit_days: float = 30.0
    transit_delta_days: float = 0.0
    cost_per_unit: float = 1.10
    cost_multiplier: float = 1.0


class SupplyParams(_P):
    auto_replenish_enabled: bool = True  # rules-only stand-in for the planner agent
    # Both must clear the full production + ocean lead time (~68 days) or the
    # reorder fires too late to ever land before the shelf empties.
    target_days_of_supply: float = 165.0
    reorder_point_days: float = 100.0
    min_order_units: float = 500.0
    order_multiple_units: float = 100.0
    production_jitter_days: float = 6.0
    deposit_pct: float = DEFAULT_SUPPLIER_DEPOSIT_PCT
    balance_terms_days: float = DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS
    # Baseline latent defect rate independent of who made the units. Supplier
    # quality is added on top; inbound QC catches half of the total and the rest
    # reaches customers. See engine/supplier_quality.py.
    defect_rate: float = 0.012
    max_open_pos_per_sku: float = 3.0
    review_weekday: float = 0.0  # Monday
    expedite_air_threshold_days: float = 10.0
    reorder_point_units_by_sku: dict[str, float] = Field(default_factory=dict)
    safety_stock_units_by_sku: dict[str, float] = Field(default_factory=dict)


class InventoryParams(_P):
    dead_stock_days_of_supply: float = 240.0
    dead_stock_min_units: float = 250.0
    # Agents decide what true excess to dispose of; ERP policy owns the price.
    # A 25% recovery is deliberately conservative for dead/discontinued stock.
    liquidation_recovery_pct: float = Field(default=0.25, ge=0.0, le=1.0)
    shrinkage_rate_daily: float = 0.00002


class WarehouseParams(_P):
    shifts: float = 1.0
    heads_per_shift: float = 30.0
    hours_per_shift: float = 8.0
    ship_units_per_head_per_shift: float = 190.0
    receive_units_per_head_per_shift: float = 420.0
    receiving_share_of_labor: float = 0.30
    labor_cost_per_hour: float = 24.0
    shift_premium: list[float] = Field(default_factory=lambda: [1.0, 1.15, 1.30])
    pallet_capacity: float = 4200.0
    units_per_pallet: float = 240.0
    overtime_threshold_utilization: float = 0.95
    overtime_cost_multiplier: float = 1.5
    demurrage_per_container_per_day: float = 285.0
    fixed_daily_cost: float = 2200.0
    capacity_expansion_pallets: float = 0.0
    emergency_3pl_cost_per_pallet_day: float = 18.0
    # Rent is only the cheap half of overflow. Every pallet that spills out of
    # the owned building is drayed across town, then received, put away, and
    # system-located by somebody else's crew; when the space comes back it is
    # picked, loaded, and drayed home again. Owned space carries no synthetic
    # carrying charge — the lease and fixed daily cost already pay for it, and
    # its scarcity is the real constraint — so this is deliberately where
    # holding extra inventory becomes expensive. Inbound is the dearer leg
    # (drayage plus receipt and put-away); outbound is drayage plus a pick and
    # load. Together ~$83/pallet round trip, about 4.6 days of rent, which is
    # what makes a short bridge cheap and an indefinite one ruinous.
    emergency_3pl_inbound_handling_per_pallet: float = 45.0
    emergency_3pl_outbound_handling_per_pallet: float = 38.0
    capacity_expansion_cost_per_pallet: float = 750.0
    # Racking, sprinkler re-engineering, permits, and a dock cut do not land the
    # afternoon they are approved. Approved pallets arrive in one step this many
    # days later, which is what makes a one-month 3PL contract the bridge while
    # building rather than a strictly worse deal.
    capacity_expansion_lead_days: float = 90.0
    capacity_expansion_useful_life_months: float = 120.0
    ship_speed_target_days: float = 3.0


class WholesaleParams(_P):
    order_weekday: float = 0.0  # Mondays
    target_weeks_of_supply: float = 4.0
    min_order_units: float = 120.0
    base_weekly_sellthrough_per_door: float = 1.35
    sellthrough_noise_sigma: float = 0.22
    ship_lag_days: float = 3.0
    on_time_window_days: float = 7.0
    chargeback_pct_of_shortfall: float = 0.09
    late_ship_chargeback_pct: float = 0.03
    default_terms_days: float = 60.0
    demand_multiplier: float = 1.0
    # Wholesale ships first (retail POs have hard dates) but may not take the
    # whole dock: this is the share left over for the DTC queue behind it.
    max_capacity_share: float = 0.78


class ReturnsParams(_P):
    base_rate: float = 0.085
    rate_by_category: dict[str, float] = Field(default_factory=dict)
    discount_buyer_uplift: float = 0.45  # multiplier on the discount depth
    policy_leniency: float = 0.5  # CEO lever, 0..1
    leniency_rate_span: float = 0.05  # rate swing across the leniency range
    lag_days_mean: float = 13.0
    lag_days_spread: float = 8.0
    restock_share: float = 0.62
    # There is deliberately no `defect_return_share` knob: the defective share of
    # returns is derived from the supplier quality behind each SKU's on-shelf
    # units. See engine/supplier_quality.py.


class SupportParams(_P):
    tickets_per_order: float = 0.055
    tickets_per_return: float = 0.55
    tickets_per_late_shipment: float = 0.32
    tickets_per_defect_unit: float = 0.75
    tickets_per_agent_per_day: float = 26.0
    base_resolution_hours: float = 7.0
    backlog_hours_per_ticket: float = 0.85
    csat_response_rate: float = 0.28
    csat_base: float = 4.45
    csat_hours_penalty: float = 0.030  # points lost per resolution hour
    csat_delta: float = 0.0  # DM ReviewWave hook
    refund_share_of_tickets: float = 0.10


class HRParams(_P):
    monthly_attrition_rate: float = 0.021
    hire_lead_time_days: float = 35.0
    auto_backfill: bool = True
    benefits_load_pct: float = 0.24
    payroll_period_days: float = 14.0
    payroll_anchor_weekday: float = 4.0  # Friday
    default_salary: float = 82_000.0
    salary_by_department: dict[str, float] = Field(default_factory=dict)


class FinanceParams(_P):
    min_cash_buffer: float = 750_000.0
    # Keep a full-year growth plan financeable without treating equity as a
    # substitute for ordinary working-capital debt.
    annual_growth_target_pct: float = Field(default=0.20, ge=0.0, le=1.0)
    revolver_limit: float = 5_000_000.0
    revolver_rate: float = 0.095
    revolver_draw_increment: float = 250_000.0
    ar_payment_jitter_days: float = 6.0
    ar_late_probability: float = 0.22
    ap_terms_days: float = DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS
    # Per-company scale derivation fills these three planning signals. They
    # stay zero for the generic fixture world where no profile is available.
    growth_funding_target: float = Field(default=0.0, ge=0.0)
    growth_revolver_target: float = Field(default=0.0, ge=0.0)
    growth_term_debt_target: float = Field(default=0.0, ge=0.0)
    depreciation_days_per_month: float = 30.4
    other_opex_daily: float = 3_800.0
    tax_remittance_day: float = 20.0


class BackofficeParams(_P):
    """Daily capacity and consequence thresholds for non-physical teams."""

    finance_items_per_head_day: float = Field(default=5.0, gt=0.0)
    finance_revolver_fte: float = Field(default=1.0, ge=0.0)
    finance_term_debt_fte: float = Field(default=1.0, ge=0.0)
    finance_equity_relationship_fte: float = Field(default=2.0, ge=0.0)
    supplier_payment_grace_days: float = Field(default=10.0, ge=0.0)
    supplier_late_payment_penalty: float = Field(
        default=0.025, ge=0.0, le=1.0
    )
    supplier_on_time_payment_recovery: float = Field(
        default=0.01, ge=0.0, le=1.0
    )
    supplier_credit_hold_threshold: float = Field(
        default=0.4, ge=0.0, le=1.0
    )
    supplier_credit_hold_cooldown_days: float = Field(
        default=7.0, ge=0.0
    )

    supply_capacity_per_head: float = Field(default=10.0, gt=0.0)
    supply_sku_load: float = Field(default=0.5, ge=0.0)
    supply_po_load: float = Field(default=1.0, ge=0.0)
    supply_container_load: float = Field(default=1.5, ge=0.0)

    sales_capacity_per_head: float = Field(default=1.0, gt=0.0)
    sales_cell_load: float = Field(default=0.08, ge=0.0)
    sales_base_acquisition_cooldown_days: int = Field(default=90, ge=0)
    sales_min_acquisition_cooldown_days: int = Field(default=45, ge=0)
    sales_cooldown_reduction_per_spare_head_days: int = Field(
        default=15, ge=0
    )
    marketing_spend_per_head_month: float = Field(
        default=50_000.0, gt=0.0
    )
    marketing_overflow_efficiency: float = Field(
        default=0.4, ge=0.0, le=1.0
    )
    product_skus_per_head: float = Field(default=6.0, gt=0.0)
    product_platform_development_days: float = Field(default=56.0, gt=0.0)
    product_variant_development_days: float = Field(default=21.0, gt=0.0)
    product_min_lead_time_factor: float = Field(
        default=0.6, gt=0.0, le=1.0
    )

    @model_validator(mode="after")
    def validate_sales_cooldown_bounds(self) -> "BackofficeParams":
        if (
            self.sales_min_acquisition_cooldown_days
            > self.sales_base_acquisition_cooldown_days
        ):
            raise ValueError(
                "sales_min_acquisition_cooldown_days cannot exceed "
                "sales_base_acquisition_cooldown_days"
            )
        return self


class MacroParams(_P):
    consumer_spend_multiplier: float = 1.0
    interest_rate_delta: float = 0.0
    freight_index_multiplier: float = 1.0


class WorldParams(_P):
    """Every effective knob for one sim day."""

    sim_date: date
    dtc: DTCParams = Field(default_factory=DTCParams)
    seasonality: SeasonalityParams = Field(default_factory=SeasonalityParams)
    channels: dict[str, ChannelParams] = Field(default_factory=dict)
    supply: SupplyParams = Field(default_factory=SupplyParams)
    suppliers: dict[str, SupplierOverlay] = Field(default_factory=dict)
    freight: dict[str, FreightModeParams] = Field(default_factory=dict)
    inventory: InventoryParams = Field(default_factory=InventoryParams)
    warehouse: WarehouseParams = Field(default_factory=WarehouseParams)
    wholesale: WholesaleParams = Field(default_factory=WholesaleParams)
    accounts: dict[str, AccountOverlay] = Field(default_factory=dict)
    returns: ReturnsParams = Field(default_factory=ReturnsParams)
    support: SupportParams = Field(default_factory=SupportParams)
    hr: HRParams = Field(default_factory=HRParams)
    finance: FinanceParams = Field(default_factory=FinanceParams)
    backoffice: BackofficeParams = Field(default_factory=BackofficeParams)
    macro: MacroParams = Field(default_factory=MacroParams)
    email_sends_per_week: float = 2.0
    sku_demand_multiplier: dict[str, float] = Field(default_factory=dict)
    # Version-2 launch receptions are absolute DTC demand contracts rather than
    # relative catalog weights.  The weekly figure is the current point on the
    # reception curve; incremental_share says how much grows the portfolio
    # instead of replacing an existing checkout opportunity.
    sku_launch_weekly_demand: dict[str, float] = Field(default_factory=dict)
    sku_launch_incremental_share: dict[str, float] = Field(default_factory=dict)
    promo_by_sku: dict[str, float] = Field(default_factory=dict)

    # ---------------------------------------------------------- accessors

    def channel(self, name: str) -> ChannelParams:
        if name not in self.channels:
            self.channels[name] = ChannelParams(
                kind="paid" if name in PAID_CHANNELS else "organic"
            )
        return self.channels[name]

    def supplier(self, supplier_id: str) -> SupplierOverlay:
        if supplier_id not in self.suppliers:
            self.suppliers[supplier_id] = SupplierOverlay()
        return self.suppliers[supplier_id]

    def account(self, account_id: str) -> AccountOverlay:
        if account_id not in self.accounts:
            self.accounts[account_id] = AccountOverlay()
        return self.accounts[account_id]

    def freight_mode(self, mode: str) -> FreightModeParams:
        if mode not in self.freight:
            self.freight[mode] = FreightModeParams()
        return self.freight[mode]

    def sku_multiplier(self, sku: str) -> float:
        return self.sku_demand_multiplier.get(sku, 1.0)

    def launch_weekly_demand(self, sku: str) -> float:
        return max(0.0, self.sku_launch_weekly_demand.get(sku, 0.0))

    def launch_incremental_share(self, sku: str) -> float:
        return min(
            1.0,
            max(0.0, self.sku_launch_incremental_share.get(sku, 0.0)),
        )

    def discount_for(self, sku: str) -> float:
        """Deepest discount applying to a SKU today, 0..0.9."""
        return min(0.9, max(self.dtc.sitewide_discount_pct, self.promo_by_sku.get(sku, 0.0)))

    # ---------------------------------------------------------- seasonality

    def seasonality_index(self, d: date) -> float:
        s = self.seasonality
        weekday = s.weekday[d.weekday()]
        phase = 2 * math.pi * (day_of_year_fraction(d) - s.annual_peak_doy_fraction)
        annual = 1.0 + s.annual_amplitude * math.cos(phase)
        q4 = 1.0 + s.q4_ramp * _q4_ramp_shape(d)
        holiday = s.holiday_index.get(_holiday_key(d), 1.0)
        return weekday * annual * q4 * holiday

    # ---------------------------------------------------------- path access

    def apply(self, path: str, value: Any, op: Op = "set") -> None:
        """Apply a modifier addressed by dotted path.

        Missing per-entity overlay keys (a supplier, a channel) are created on
        demand, so a DM event can target an entity the defaults never mentioned.
        """
        target, attr = self._resolve(path)
        if isinstance(target, dict):
            current = target.get(attr, 0.0 if op == "add" else 1.0)
            target[attr] = _combine(current, value, op)
            return
        current = getattr(target, attr)
        setattr(target, attr, _combine(current, value, op))

    def get(self, path: str) -> Any:
        target, attr = self._resolve(path)
        if isinstance(target, dict):
            return target.get(attr)
        return getattr(target, attr)

    def _resolve(self, path: str) -> tuple[Any, str]:
        segments = path.split(".")
        node: Any = self
        container = ""
        for seg in segments[:-1]:
            if isinstance(node, dict):
                if seg not in node:
                    factory = _OVERLAY_FACTORY_BY_CONTAINER.get(container)
                    if factory is None:
                        raise KeyError(f"unknown key {seg!r} in path {path!r}")
                    node[seg] = factory()
                node = node[seg]
            elif isinstance(node, BaseModel):
                if not hasattr(node, seg):
                    raise KeyError(f"unknown path segment {seg!r} in {path!r}")
                node = getattr(node, seg)
                container = seg
            else:
                raise KeyError(f"cannot descend into {seg!r} for {path!r}")
        leaf = segments[-1]
        if isinstance(node, dict) and leaf not in node:
            factory = _OVERLAY_FACTORY_BY_CONTAINER.get(container)
            if factory is not None:
                node[leaf] = factory()
        elif isinstance(node, BaseModel) and not hasattr(node, leaf):
            raise KeyError(f"unknown parameter {leaf!r} in {path!r}")
        return node, leaf

    # ---------------------------------------------------------- flattening

    def flatten(self) -> dict[str, Any]:
        """Dotted-path view of every scalar, for ground_truth.params_daily."""
        out: dict[str, Any] = {}
        _flatten(self.model_dump(exclude={"sim_date"}), "", out)
        return out


_OVERLAY_FACTORY_BY_CONTAINER = {
    "channels": ChannelParams,
    "suppliers": SupplierOverlay,
    "accounts": AccountOverlay,
    "freight": FreightModeParams,
}


def _combine(current: Any, value: Any, op: Op) -> Any:
    if op == "set":
        return value
    if current is None:
        current = 0.0 if op == "add" else 1.0
    if op == "mul":
        return current * value
    return current + value


def _flatten(node: Any, prefix: str, out: dict[str, Any]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            _flatten(value, f"{prefix}.{key}" if prefix else str(key), out)
    elif isinstance(node, list):
        out[prefix] = json.dumps(node)
    else:
        out[prefix] = node


def _q4_ramp_shape(d: date) -> float:
    """0 outside Oct–Dec, rising to 1.0 in the second week of December."""
    if d.month == 10:
        return 0.15 + 0.10 * (d.day / 31)
    if d.month == 11:
        return 0.35 + 0.45 * (d.day / 30)
    if d.month == 12:
        if d.day <= 18:
            return 0.80 + 0.20 * (d.day / 18)
        return max(0.0, 1.0 - (d.day - 18) / 10)
    if d.month == 1:
        return -0.35 * (1 - d.day / 31)
    return 0.0


def _holiday_key(d: date) -> str:
    return f"{d.month:02d}-{d.day:02d}"


def default_holiday_index(year: int) -> dict[str, float]:
    """Fixed + floating retail holidays, keyed MM-DD for the given year."""
    index = {
        "01-01": 0.72,
        "02-14": 1.12,
        "05-12": 1.18,  # approximate Mother's Day window
        "07-04": 0.68,
        "11-11": 1.15,
        "12-24": 0.55,
        "12-25": 0.30,
        "12-26": 0.85,
        "12-31": 0.70,
    }
    index[_holiday_key(thanksgiving(year))] = 0.55
    index[_holiday_key(black_friday(year))] = 3.10
    index[_holiday_key(cyber_monday(year))] = 2.70
    return index

# ---------------------------------------------------------------- defaults


def default_params(sim_date: date) -> WorldParams:
    """DTC/CPG defaults sized for a ~$20M run-rate consumer products business."""
    p = WorldParams(sim_date=sim_date)

    p.channels = {
        "paid_search": ChannelParams(
            kind="paid",
            base_sessions=1200.0,
            daily_spend=1800.0,
            cpm=14.0,
            ctr=0.021,
            adstock_decay=0.55,
            saturation_spend=5000.0,
            max_lift=2.2,
            conversion_index=1.25,
            new_visitor_share=0.62,
        ),
        "paid_social": ChannelParams(
            kind="paid",
            base_sessions=900.0,
            daily_spend=2000.0,
            cpm=19.0,
            ctr=0.009,
            adstock_decay=0.70,
            saturation_spend=6000.0,
            max_lift=3.0,
            conversion_index=0.72,
            new_visitor_share=0.80,
        ),
        "affiliate": ChannelParams(
            kind="paid",
            base_sessions=700.0,
            daily_spend=300.0,
            cpm=11.0,
            ctr=0.026,
            adstock_decay=0.40,
            saturation_spend=1200.0,
            max_lift=1.5,
            conversion_index=1.05,
            new_visitor_share=0.58,
        ),
        "organic_search": ChannelParams(
            kind="organic",
            base_sessions=3200.0,
            conversion_index=0.95,
            new_visitor_share=0.66,
        ),
        "email": ChannelParams(
            kind="email",
            base_sessions=1500.0,
            conversion_index=1.65,
            new_visitor_share=0.06,
        ),
        "direct": ChannelParams(
            kind="direct",
            base_sessions=2000.0,
            conversion_index=1.30,
            new_visitor_share=0.30,
        ),
    }

    p.freight = {
        "ocean": FreightModeParams(transit_days=30.0, cost_per_unit=1.05),
        "air": FreightModeParams(transit_days=6.0, cost_per_unit=4.30),
    }

    p.seasonality.holiday_index = default_holiday_index(sim_date.year)

    p.returns.rate_by_category = {
        "apparel": 0.19,
        "accessories": 0.10,
        "home": 0.075,
        "outdoor": 0.085,
        "kitchen": 0.070,
        "toys": 0.065,
        "wellness": 0.060,
    }

    p.hr.salary_by_department = {
        "DEPT-WAREHOUSE": 48_000.0,
        "DEPT-CX": 52_000.0,
        "DEPT-MARKETING": 95_000.0,
        "DEPT-SALES": 105_000.0,
        "DEPT-PRODUCT": 118_000.0,
        "DEPT-SUPPLYCHAIN": 96_000.0,
        "DEPT-FINANCE": 108_000.0,
        "DEPT-GA": 125_000.0,
    }

    return p

# ---------------------------------------------------------------- resolution


def resolve_params(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    company_profile: dict[str, Any] | None = None,
    persist: bool = True,
    exclude_decision_ids: tuple[str, ...] = (),
    include_private_events: bool = True,
) -> WorldParams:
    """Build the effective parameters for `sim_date` and record them.

    Layering order (later wins): defaults, company profile, standing policy
    levers from `ground_truth.decisions`, active promos from
    `marketing.campaigns`, then active DM events from `ground_truth.dm_events`.
    Role-facing counterfactuals disable private DM events so future ground-truth
    changes cannot leak into an agent's planning evidence.
    """
    from agentic_company.engine.events import active_events, event_modifiers

    params = default_params(sim_date)
    params.seasonality.holiday_index = default_holiday_index(sim_date.year)

    if company_profile:
        _apply_overrides(params, company_profile.get("params", {}))

    sources: dict[str, str] = {}

    for path, value, op in _lever_modifiers(
        conn,
        sim_date,
        exclude_decision_ids=exclude_decision_ids,
    ):
        params.apply(path, value, op)
        sources[path] = "lever"

    for path, value, op in _promo_modifiers(conn, sim_date):
        params.apply(path, value, op)
        sources[path] = "promo"

    event_ids: dict[str, str] = {}
    if include_private_events:
        for event in active_events(conn, sim_date):
            for path, value, op in event_modifiers(event, sim_date):
                try:
                    params.apply(path, value, op)
                except KeyError:
                    continue
                sources[path] = "dm_event"
                event_ids[path] = event.event_id

    if persist:
        _persist_params(conn, sim_date, params, sources, event_ids)
    return params


def _apply_overrides(params: WorldParams, overrides: dict[str, Any]) -> None:
    for path, value in overrides.items():
        try:
            params.apply(path, value, "set")
        except KeyError:
            continue


def _lever_modifiers(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    exclude_decision_ids: tuple[str, ...] = (),
) -> list[tuple[str, Any, Op]]:
    """Standing policy levers, read from the most recent decision of each type.

    Decisions are stored by the agent layer (Milestone 3). Until then this is a
    no-op, but the plumbing is exercised by the param-override tests.
    """
    excluded = tuple(dict.fromkeys(exclude_decision_ids))
    exclusion_sql = ""
    query_params: list[Any] = [sim_date]
    if excluded:
        exclusion_sql = (
            " AND decision_id NOT IN ("
            + ", ".join("?" for _ in excluded)
            + ")"
        )
        query_params.extend(excluded)
    rows = conn.execute(
        """
        SELECT decision_id, decision_type, sim_date, payload
        FROM ground_truth.decisions
        WHERE sim_date <= ?
        """
        + exclusion_sql
        + """
        QUALIFY row_number() OVER (
            PARTITION BY decision_type ORDER BY sim_date DESC, decision_id DESC
        ) = 1
        """,
        query_params,
    ).fetchall()

    mods: list[tuple[str, Any, Op]] = []
    for decision_id, decision_type, decision_date, payload_json in rows:
        payload = json.loads(payload_json) if payload_json else {}
        if decision_type == "supply_plan":
            deferred_skus = {
                str(row[0])
                for row in conn.execute(
                    """
                    SELECT document_id
                    FROM workflow.events
                    WHERE correlation_id = ?
                      AND event_type = 'inventory_policy_updated'
                      AND outcome IN ('deferred', 'rejected')
                    """,
                    [decision_id],
                ).fetchall()
            }
            if deferred_skus:
                payload["reorder_point_updates"] = [
                    update
                    for update in payload.get(
                        "reorder_point_updates"
                    ) or []
                    if str(update.get("sku") or "") not in deferred_skus
                ]
        mods.extend(
            _levers_from_payload(
                decision_type,
                payload,
                decision_date=decision_date,
                resolve_date=sim_date,
            )
        )

    # Permanent facility actions are CEO commitments, not weekly operating
    # settings. Their result is written onto the originating decision by the
    # warehouse engine, so only actions that cleared validation and
    # affordability become part of future headroom. Checkpoints written before
    # the CEO became the single owner carry the same commitment on a warehouse
    # plan, so those payloads stay readable here.
    expansion_rows = conn.execute(
        """
        SELECT sim_date, payload
        FROM ground_truth.decisions
        WHERE sim_date <= ?
          AND decision_type IN ('ceo_decision', 'warehouse_plan')
        ORDER BY sim_date, decision_id
        """,
        [sim_date],
    ).fetchall()
    for approved_on, payload_json in expansion_rows:
        payload = json.loads(payload_json) if payload_json else {}
        result = payload.get("facility_action_result") or {}
        if (
            payload.get("facility_action") == "permanent_expansion"
            and result.get("status") == "applied"
            # Racking a building takes a quarter. An accepted expansion is a
            # cash commitment on its approval day and usable space only on the
            # date the applier stamped on the result.
            and expansion_effective_date(result, approved_on) <= sim_date
        ):
            mods.append(
                (
                    "warehouse.capacity_expansion_pallets",
                    float(result.get("pallets", 0.0)),
                    "add",
                )
            )
    return mods


def expansion_effective_date(result: dict[str, Any], approved_on: date) -> date:
    """When an accepted expansion's pallets actually become usable space.

    Results recorded before capacity had a build lead time carry no
    `effective_date`. Those pallets were applied the day they were approved and
    a resume must keep them applied, so an absent stamp means the approval date.
    """
    raw = result.get("effective_date")
    if not raw:
        return approved_on
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        return approved_on


def _levers_from_payload(
    decision_type: str,
    payload: dict[str, Any],
    *,
    decision_date: date | None = None,
    resolve_date: date | None = None,
) -> list[tuple[str, Any, Op]]:
    mods: list[tuple[str, Any, Op]] = []
    if decision_type == "marketing_plan":
        weekly = payload.get("spend_by_channel", {})
        for channel, amount in weekly.items():
            mods.append((f"channels.{channel}.daily_spend", float(amount) / 7.0, "set"))
        # A formula-defaulted lever is null on the row until its applier
        # resolves it. Reaching here with a null means the day halted between
        # recording and applying, so emit nothing rather than crash on
        # `float(None)`; the lever falls back to its standing default.
        if payload.get("email_sends_per_week") is not None:
            mods.append(("email_sends_per_week", float(payload["email_sends_per_week"]), "set"))
    elif decision_type == "supply_plan":
        # Only a complete review authored for this exact reorder day supersedes
        # the mechanical policy.  A stale prior-week plan or an empty/incomplete
        # current plan must not turn replenishment off indefinitely.  Legacy
        # plans predate the completeness marker; a non-empty buy list retains
        # their historical same-day behavior.
        current_review = (
            decision_date is None
            or resolve_date is None
            or decision_date == resolve_date
        )
        review_version = int(payload.get("replenishment_review_version") or 0)
        complete = bool(payload.get("replenishment_review_complete"))
        legacy_complete = review_version == 0 and bool(
            payload.get("purchase_orders")
        )
        if current_review and (complete or legacy_complete):
            mods.append(("supply.auto_replenish_enabled", False, "set"))
        # Order is the precedence rule: the deterministic baseline lands first
        # so an accepted exception override wins, and an override the deferral
        # filter above removed leaves the derived figure in force.
        for update in [
            *(payload.get("reorder_point_baseline") or []),
            *(payload.get("reorder_point_updates") or []),
        ]:
            sku = str(update.get("sku") or "").strip()
            if not sku:
                continue
            mods.append(
                (
                    f"supply.reorder_point_units_by_sku.{sku}",
                    float(update.get("reorder_point_units") or 0),
                    "set",
                )
            )
            mods.append(
                (
                    f"supply.safety_stock_units_by_sku.{sku}",
                    float(update.get("safety_stock_units") or 0),
                    "set",
                )
            )
    elif decision_type == "warehouse_plan":
        if payload.get("shifts") is not None:
            mods.append(("warehouse.shifts", float(payload["shifts"]), "set"))
        if "ship_speed_target_days" in payload:
            mods.append(
                (
                    "warehouse.ship_speed_target_days",
                    float(payload["ship_speed_target_days"]),
                    "set",
                )
            )
    elif decision_type == "ceo_decision":
        if "cx_refund_leniency" in payload:
            mods.append(("returns.policy_leniency", float(payload["cx_refund_leniency"]), "set"))
    elif decision_type == "param_override":
        # Escape hatch used by tests and the causal spot-checks.
        for path, spec in payload.items():
            if isinstance(spec, dict):
                mods.append((path, spec.get("value"), spec.get("op", "set")))
            else:
                mods.append((path, spec, "set"))
    return mods


def _promo_modifiers(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> list[tuple[str, Any, Op]]:
    rows = conn.execute(
        """
        SELECT sku_scope, discount_pct
        FROM marketing.campaigns
        WHERE start_date <= ? AND (end_date IS NULL OR end_date >= ?)
          AND coalesce(status, 'active') = 'active'
          AND coalesce(discount_pct, 0) > 0
        """,
        [sim_date, sim_date],
    ).fetchall()

    mods: list[tuple[str, Any, Op]] = []
    for scope_json, discount in rows:
        skus = json.loads(scope_json) if scope_json else []
        if not skus:
            mods.append(("dtc.sitewide_discount_pct", float(discount), "set"))
            continue
        for sku in skus:
            mods.append((f"promo_by_sku.{sku}", float(discount), "set"))
    return mods


def _persist_params(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    params: WorldParams,
    sources: dict[str, str],
    event_ids: dict[str, str],
) -> None:
    flat = params.flatten()
    rows = []
    for path, value in flat.items():
        source = sources.get(path, "default")
        event_id = event_ids.get(path)
        if isinstance(value, bool):
            rows.append((sim_date, path, 1.0 if value else 0.0, str(value), source, event_id))
        elif isinstance(value, (int, float)):
            rows.append((sim_date, path, float(value), None, source, event_id))
        else:
            rows.append((sim_date, path, None, str(value), source, event_id))

    conn.execute("DELETE FROM ground_truth.params_daily WHERE sim_date = ?", [sim_date])
    insert_rows(
        conn,
        "ground_truth.params_daily",
        [
            "sim_date", "param_path", "value", "value_text", "source", "event_id",
        ],
        rows,
    )
