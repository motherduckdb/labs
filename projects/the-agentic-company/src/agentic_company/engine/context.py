"""The per-day mutable context passed between engine modules.

The generators are ordered and they cooperate: receiving adds units the DTC
generator can sell, DTC orders consume the ship capacity wholesale also wants,
and everything posts to one ledger. Rather than each module re-reading the same
state out of DuckDB, a `DayContext` is built once per day, mutated in sequence,
and written out at the end.

`TickContext` holds what survives across days within one `sim tick` — the
customer pool and the SKU catalog — so a 90-day run loads them once.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from random import Random
from typing import Any

import duckdb

from agentic_company.config import Settings, apply_company_profile
from agentic_company.engine.customers import CustomerPool
from agentic_company.engine.ledger import Ledger
from agentic_company.engine.params import WorldParams
from agentic_company.engine.rng import day_rng


@dataclass
class SkuInfo:
    sku: str
    product_id: str
    category: str
    unit_cost: float
    list_price: float
    units_per_carton: int
    cartons_per_pallet: int
    is_active: bool
    launch_date: date | None
    discontinued_date: date | None
    demand_index: float
    supplier_id: str | None = None

    def units_per_pallet(self, fallback: float) -> float:
        if self.units_per_carton and self.cartons_per_pallet:
            return float(self.units_per_carton * self.cartons_per_pallet)
        return fallback

    def sellable_on(self, d: date) -> bool:
        if not self.is_active:
            return False
        if self.launch_date and d < self.launch_date:
            return False
        if self.discontinued_date and d > self.discontinued_date:
            return False
        return True


@dataclass
class TickContext:
    """State reused across the days of a single tick."""

    conn: duckdb.DuckDBPyConnection
    seed: int
    company_profile: dict[str, Any]
    customers: CustomerPool
    skus: dict[str, SkuInfo]
    settings: Settings = field(default_factory=Settings)
    warnings: list[str] = field(default_factory=list)

    @classmethod
    def load(
        cls,
        conn: duckdb.DuckDBPyConnection,
        seed: int,
        company_profile: dict[str, Any] | None = None,
        settings: Settings | None = None,
    ) -> TickContext:
        profile = company_profile or {}
        return cls(
            conn=conn,
            seed=seed,
            company_profile=profile,
            customers=CustomerPool.load(conn),
            skus=load_skus(conn),
            settings=apply_company_profile(settings or Settings(), profile),
        )

    def refresh_skus(self) -> None:
        self.skus = load_skus(self.conn)

    def refresh_customers(self) -> None:
        """Reload the customer projection after a rewound day changed it."""
        self.customers = CustomerPool.load(self.conn)


def load_skus(conn: duckdb.DuckDBPyConnection) -> dict[str, SkuInfo]:
    rows = conn.execute(
        """
        SELECT s.sku, s.product_id, coalesce(p.category, 'accessories'),
               coalesce(s.unit_cost, 0), coalesce(s.list_price, 0),
               coalesce(s.units_per_carton, 12), coalesce(s.cartons_per_pallet, 40),
               coalesce(s.is_active, true), s.launch_date, s.discontinued_date,
               s.demand_index, s.primary_supplier_id
        FROM catalog.skus s
        LEFT JOIN catalog.products p ON p.product_id = s.product_id
        ORDER BY s.sku
        """
    ).fetchall()
    skus: dict[str, SkuInfo] = {}
    for row in rows:
        skus[row[0]] = SkuInfo(
            sku=row[0],
            product_id=row[1],
            category=row[2],
            unit_cost=float(row[3]),
            list_price=float(row[4]),
            units_per_carton=int(row[5]),
            cartons_per_pallet=int(row[6]),
            is_active=bool(row[7]),
            launch_date=row[8],
            discontinued_date=row[9],
            demand_index=float(row[10]) if row[10] is not None else 1.0,
            supplier_id=row[11],
        )
    return skus


@dataclass
class DayContext:
    """Everything one sim day needs, mutated in place by the generators."""

    conn: duckdb.DuckDBPyConnection
    sim_date: date
    params: WorldParams
    seed: int
    tick: TickContext
    ledger: Ledger

    on_hand: dict[str, int] = field(default_factory=dict)
    # Units already promised to open wholesale orders. Physically on the shelf,
    # but not sellable to anyone else.
    allocated: dict[str, int] = field(default_factory=dict)
    unit_cost: dict[str, float] = field(default_factory=dict)
    opening_cash: float = 0.0
    metrics: dict[str, Any] = field(default_factory=dict)

    ship_capacity_remaining: int = 0
    receive_capacity_remaining: int = 0
    units_shipped: int = 0
    units_received: int = 0
    labor_cost: float = 0.0
    shifts: int = 1
    scheduled_heads: int = 0

    stockout_skus: set[str] = field(default_factory=set)
    late_shipments: int = 0
    defect_units: int = 0
    ticket_seeds: list[dict[str, Any]] = field(default_factory=list)
    defer_o2c_journal_links: bool = False
    pending_o2c_journal_link_rows: list[tuple[Any, ...]] = field(
        default_factory=list
    )

    # ------------------------------------------------------------ helpers

    @property
    def customers(self) -> CustomerPool:
        return self.tick.customers

    @property
    def skus(self) -> dict[str, SkuInfo]:
        return self.tick.skus

    def rng(self, stream: str) -> Random:
        return day_rng(self.seed, self.sim_date, stream)

    def available(self, sku: str) -> int:
        """Units sellable to a new buyer — on the shelf and not already promised.

        This is the same quantity `inventory_snapshots.available_units` reports
        and that `is_stocked_out` is keyed on, so what the data says is out of
        stock is exactly what demand cannot buy.
        """
        return max(0, self.on_hand.get(sku, 0) - self.allocated.get(sku, 0))

    def on_shelf(self, sku: str) -> int:
        """Physical units, ignoring allocations — for whoever holds the claim."""
        return max(0, self.on_hand.get(sku, 0))

    def refresh_allocations(self) -> None:
        """Re-read first-class reservations across both sales channels."""
        rows = self.conn.execute(
            "SELECT sku, sum(qty) FROM ops.order_allocations "
            "WHERE status = 'reserved' "
            "GROUP BY sku"
        ).fetchall()
        self.allocated = {sku: max(0, int(units or 0)) for sku, units in rows}

    def consume(self, sku: str, qty: int) -> int:
        """Take up to `qty` units off the shelf. Returns what was actually taken."""
        have = self.on_hand.get(sku, 0)
        taken = max(0, min(have, qty))
        if taken:
            self.on_hand[sku] = have - taken
        return taken

    def receive(self, sku: str, qty: int, unit_cost: float) -> None:
        """Add units at a moving-average cost."""
        if qty <= 0:
            return
        prior_qty = self.on_hand.get(sku, 0)
        prior_cost = self.unit_cost.get(sku, unit_cost)
        total = prior_qty + qty
        self.on_hand[sku] = total
        if total > 0:
            self.unit_cost[sku] = (prior_qty * prior_cost + qty * unit_cost) / total

    def cost_of(self, sku: str) -> float:
        if sku in self.unit_cost:
            return self.unit_cost[sku]
        info = self.skus.get(sku)
        return info.unit_cost if info else 0.0

    def bump(self, key: str, amount: float = 1.0) -> None:
        self.metrics[key] = self.metrics.get(key, 0.0) + amount

    def get_metric(self, key: str, default: float = 0.0) -> float:
        return float(self.metrics.get(key, default))

    def pallets_used(self) -> float:
        fallback = self.params.warehouse.units_per_pallet
        total = 0.0
        for sku, qty in self.on_hand.items():
            if qty <= 0:
                continue
            info = self.skus.get(sku)
            per_pallet = info.units_per_pallet(fallback) if info else fallback
            total += qty / max(1.0, per_pallet)
        return total


def build_day_context(
    tick: TickContext,
    sim_date: date,
    params: WorldParams,
) -> DayContext:
    ctx = DayContext(
        conn=tick.conn,
        sim_date=sim_date,
        params=params,
        seed=tick.seed,
        tick=tick,
        ledger=Ledger(sim_date=sim_date),
    )
    _load_inventory(ctx)
    ctx.opening_cash = read_cash_balance(tick.conn, sim_date)
    return ctx


def _load_inventory(ctx: DayContext) -> None:
    """Carry yesterday's closing position forward."""
    rows = ctx.conn.execute(
        """
        SELECT sku, on_hand_units, unit_cost
        FROM ops.inventory_snapshots
        WHERE sim_date = (
            SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?
        )
        """,
        [ctx.sim_date],
    ).fetchall()
    for sku, on_hand, unit_cost in rows:
        ctx.on_hand[sku] = int(on_hand or 0)
        if unit_cost is not None:
            ctx.unit_cost[sku] = float(unit_cost)
    for sku, info in ctx.skus.items():
        ctx.on_hand.setdefault(sku, 0)
        ctx.unit_cost.setdefault(sku, info.unit_cost)


def read_cash_balance(conn: duckdb.DuckDBPyConnection, before: date) -> float:
    """Cash on hand at the start of `before`, straight from the GL."""
    row = conn.execute(
        "SELECT coalesce(sum(debit) - sum(credit), 0) FROM finance.gl_entries "
        "WHERE account_code = '1000' AND sim_date < ?",
        [before],
    ).fetchone()
    return float(row[0] or 0.0)
