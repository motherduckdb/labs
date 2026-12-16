"""TEST SCAFFOLDING — a minimal deterministic company for exercising the engine.

This is **not** genesis. The real genesis (Milestone 3) runs a CEO interview,
invents the brand, and backfills 18 months of synthetic history. This module
just hand-writes the smallest coherent opening balance sheet the daily engine
needs in order to run: a catalog, two factories, two retail accounts with
placements, a warehouse-sized headcount, opening stock, cash, and debt.

Everything here is deterministic — no RNG — so two fresh fixture worlds are
byte-identical and reproducibility tests mean something.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from zlib import crc32

import duckdb

from agentic_company.db.bulk import insert_rows
from agentic_company.engine.params import (
    DEFAULT_SUPPLIER_DEPOSIT_PCT,
    DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS,
)
from agentic_company.engine.simtime import week_start
from agentic_company.simulation import reset_engine_output
from agentic_company.state import init_state

BRAND = "Northwind Goods"
OPENING_CASH = 3_500_000.00
TERM_DEBT = 4_500_000.00
TERM_DEBT_RATE = 0.085
REVOLVER_LIMIT = 4_000_000.00
TOOLING_COST = 420_000.00
TOOLING_ACCUMULATED_DEPRECIATION = 145_000.00
OPENING_DAYS_OF_STOCK = 80
OPENING_STOCK_STAGGER_DAYS = 11

# (product_id, name, category, platform, tooling_id)
PRODUCTS = [
    ("PRD-001", "Cascade Insulated Bottle", "outdoor", "PLT-BOTTLE", "TOOL-001"),
    ("PRD-002", "Harbor Weekender Duffel", "accessories", "PLT-SOFTGOODS", "TOOL-002"),
    ("PRD-003", "Alder Pour-Over Set", "kitchen", "PLT-CERAMIC", "TOOL-003"),
]

# (sku, product_id, colorway, list_price, demand_index, units_per_carton)
SKUS = [
    ("SKU-0101", "PRD-001", "Slate", 38.00, 2.40, 12),
    ("SKU-0102", "PRD-001", "Sage", 38.00, 1.80, 12),
    ("SKU-0103", "PRD-001", "Clay", 38.00, 0.90, 12),
    ("SKU-0104", "PRD-001", "Midnight", 42.00, 1.10, 12),
    ("SKU-0201", "PRD-002", "Charcoal", 96.00, 1.40, 6),
    ("SKU-0202", "PRD-002", "Field Tan", 96.00, 0.70, 6),
    ("SKU-0203", "PRD-002", "Ink", 104.00, 0.45, 6),
    ("SKU-0301", "PRD-003", "White", 54.00, 0.55, 8),
    ("SKU-0302", "PRD-003", "Speckled", 58.00, 0.40, 8),
    ("SKU-0303", "PRD-003", "Matte Black", 58.00, 0.30, 8),
]

UNIT_COST_RATIO = 0.34
WHOLESALE_PRICE_RATIO = 0.55

# (supplier_id, name, country, moq, lead_time, ocean, air)
SUPPLIERS = [
    ("SUP-001", "Fujian Precision Works", "CN", 2000, 38, 30, 6),
    ("SUP-002", "Bac Ninh Softgoods Co", "VN", 1200, 44, 34, 7),
]

SKU_SUPPLIER = {
    "SKU-0101": "SUP-001",
    "SKU-0102": "SUP-001",
    "SKU-0103": "SUP-001",
    "SKU-0104": "SUP-001",
    "SKU-0201": "SUP-002",
    "SKU-0202": "SUP-002",
    "SKU-0203": "SUP-002",
    "SKU-0301": "SUP-001",
    "SKU-0302": "SUP-001",
    "SKU-0303": "SUP-001",
}

# (account_id, name, type, terms, fill_rate_requirement, chargeback_rate)
ACCOUNTS = [
    ("ACC-001", "Meridian Mart", "mass", 60, 0.96, 0.03),
    ("ACC-002", "Summit Outfitters", "specialty", 45, 0.92, 0.02),
]

# account_id -> [(sku, doors)]
PLACEMENTS: dict[str, list[tuple[str, int]]] = {
    "ACC-001": [
        ("SKU-0101", 1400),
        ("SKU-0102", 1400),
        ("SKU-0104", 900),
        ("SKU-0201", 620),
        ("SKU-0301", 700),
        ("SKU-0302", 480),
    ],
    "ACC-002": [
        ("SKU-0101", 400),
        ("SKU-0103", 340),
        ("SKU-0201", 400),
        ("SKU-0203", 260),
        ("SKU-0303", 220),
    ],
}

# (department_id, name, headcount, throughput_unit, throughput_per_head)
DEPARTMENTS = [
    ("DEPT-WAREHOUSE", "Warehouse & Fulfillment", 28, "units_per_shift", 190.0),
    ("DEPT-CX", "Customer Experience", 6, "tickets_per_day", 26.0),
    ("DEPT-MARKETING", "Marketing", 4, "campaigns", 2.0),
    ("DEPT-SALES", "Sales", 5, "accounts", 2.0),
    ("DEPT-PRODUCT", "Product", 4, "dev_slots", 1.5),
    ("DEPT-SUPPLYCHAIN", "Supply Chain & Planning", 4, "skus_planned", 12.0),
    ("DEPT-FINANCE", "Finance", 3, "closes", 1.0),
    ("DEPT-GA", "General & Administrative", 3, "n/a", 0.0),
]

# Fixture-specific physical constraints, layered on the engine defaults.
COMPANY_PROFILE: dict[str, Any] = {
    "brand": BRAND,
    "note": "test fixture world — replaced by genesis in Milestone 3",
    "params": {
        "warehouse.pallet_capacity": 1600.0,
        "warehouse.heads_per_shift": 30.0,
        "finance.revolver_limit": REVOLVER_LIMIT,
        "finance.min_cash_buffer": 750_000.0,
    },
}


def unit_cost(list_price: float) -> float:
    return round(list_price * UNIT_COST_RATIO, 2)


def seed_fixture_world(
    conn: duckdb.DuckDBPyConnection,
    start_date: date = date(2026, 3, 2),
    seed: int = 20260727,
) -> date:
    """Seed a runnable company. Returns the opening `sim_date` (day zero).

    Day zero is the day *before* the first simulated day: it carries the opening
    balance sheet and the opening inventory snapshot the first tick reads.

    Seeding is a rewind, so any simulation output already in the database is
    cleared first — otherwise the clock says day one while the customer pool,
    receivables and open POs still carry a previous run's history.
    """
    opening = start_date - timedelta(days=1)

    reset_engine_output(conn)
    _seed_catalog(conn, opening)
    _seed_suppliers(conn, opening)
    _seed_accounts_and_placements(conn, opening)
    _seed_departments(conn)
    inventory_value = _seed_opening_inventory(conn, opening)
    _seed_retailer_position(conn, opening)
    _seed_debt_and_capex(conn, opening)
    _post_opening_balance_sheet(conn, opening, inventory_value)

    init_state(
        conn,
        opening,
        seed,
        phase="live",
        company_profile=COMPANY_PROFILE,
    )
    return opening


# ---------------------------------------------------------------- catalog


def _seed_catalog(conn: duckdb.DuckDBPyConnection, opening: date) -> None:
    launch = opening - timedelta(days=540)
    conn.executemany(
        "INSERT OR REPLACE INTO catalog.products (product_id, name, category, platform_id, "
        "tooling_id, launch_date, status, target_cost, target_price, rationale, created_sim_date) "
        "VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
        [
            (
                product_id,
                name,
                category,
                platform,
                tooling_id,
                launch,
                unit_cost(48.0),
                48.0,
                "Fixture catalog line.",
                launch,
            )
            for product_id, name, category, platform, tooling_id in PRODUCTS
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO catalog.tooling_assets (tooling_id, product_platform, "
        "supplier_id, cost, capitalized_date, useful_life_months, status) "
        "VALUES (?, ?, ?, ?, ?, ?, 'in_service')",
        [
            (tooling_id, platform, "SUP-001", round(TOOLING_COST / len(PRODUCTS), 2), launch, 60)
            for _pid, _name, _cat, platform, tooling_id in PRODUCTS
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO catalog.skus (sku, product_id, colorway, upc, unit_cost, "
        "list_price, weight_kg, units_per_carton, cartons_per_pallet, is_active, launch_date, "
        "discontinued_date, created_sim_date, demand_index, seasonality_profile, "
        "primary_supplier_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, true, ?, NULL, ?, ?, ?, ?)",
        [
            (
                sku,
                product_id,
                colorway,
                f"0{crc32(sku.encode()) % 10**11:011d}",
                unit_cost(list_price),
                list_price,
                0.55,
                units_per_carton,
                20,
                launch,
                launch,
                demand_index,
                "holiday_q4",
                SKU_SUPPLIER[sku],
            )
            for sku, product_id, colorway, list_price, demand_index, units_per_carton in SKUS
        ],
    )


def _seed_suppliers(conn: duckdb.DuckDBPyConnection, opening: date) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO catalog.suppliers (supplier_id, name, country, moq_units, "
        "lead_time_days, ocean_transit_days, air_transit_days, deposit_pct, payment_terms_days, "
        "quality_score, reliability_score, relationship_start_date, is_active) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0.94, 0.91, ?, true)",
        [
            (
                sid,
                name,
                country,
                moq,
                lead,
                ocean,
                air,
                DEFAULT_SUPPLIER_DEPOSIT_PCT,
                DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS,
                opening - timedelta(days=900),
            )
            for sid, name, country, moq, lead, ocean, air in SUPPLIERS
        ],
    )


def _seed_accounts_and_placements(conn: duckdb.DuckDBPyConnection, opening: date) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO wholesale.retail_accounts (account_id, name, account_type, "
        "payment_terms_days, fill_rate_requirement, chargeback_rate, relationship_start_date, "
        "status) VALUES (?, ?, ?, ?, ?, ?, ?, 'active')",
        [
            (aid, name, kind, terms, fill, chargeback, opening - timedelta(days=1100))
            for aid, name, kind, terms, fill, chargeback in ACCOUNTS
        ],
    )

    list_prices = {sku: price for sku, _p, _c, price, _d, _u in SKUS}
    rows = []
    for account_id, placements in PLACEMENTS.items():
        for sku, doors in placements:
            rows.append(
                (
                    f"PLC-{account_id[-3:]}-{sku[-4:]}",
                    account_id,
                    sku,
                    opening - timedelta(days=400),
                    None,
                    doors,
                    round(list_prices[sku] * WHOLESALE_PRICE_RATIO, 2),
                    round(list_prices[sku] * WHOLESALE_PRICE_RATIO, 2),
                    0,
                    "active",
                )
            )
    insert_rows(
        conn,
        "wholesale.placements",
        [
            "placement_id", "account_id", "sku", "start_date", "end_date", "doors",
            "wholesale_price", "base_wholesale_price",
            "weekly_sellthrough_target", "status",
        ],
        rows,
        or_replace=True,
    )


def _seed_departments(conn: duckdb.DuckDBPyConnection) -> None:
    from agentic_company.engine.params import default_params

    salaries = default_params(date(2026, 1, 1)).hr.salary_by_department
    conn.executemany(
        "INSERT OR REPLACE INTO hr.departments (department_id, name, cost_center, "
        "throughput_unit, throughput_per_head, current_headcount, avg_salary) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (dept_id, name, dept_id.replace("DEPT-", "CC-"), unit, per_head, headcount,
             salaries.get(dept_id, 82_000.0))
            for dept_id, name, headcount, unit, per_head in DEPARTMENTS
        ],
    )


# ---------------------------------------------------------------- opening position


def _daily_demand_estimate() -> dict[str, float]:
    """Rough units/day per SKU, used only to size the opening stock sensibly."""
    dtc_units_per_day = 480.0
    total_index = sum(row[4] for row in SKUS)
    demand = {sku: dtc_units_per_day * index / total_index for sku, _p, _c, _l, index, _u in SKUS}

    for placements in PLACEMENTS.values():
        for sku, doors in placements:
            demand[sku] = demand.get(sku, 0.0) + doors * 1.35 / 7.0
    return demand


def _seed_opening_inventory(conn: duckdb.DuckDBPyConnection, opening: date) -> float:
    demand = _daily_demand_estimate()
    rows = []
    total_value = 0.0
    for i, (sku, _pid, _colorway, list_price, _index, units_per_carton) in enumerate(SKUS):
        cost = unit_cost(list_price)
        # Stagger cover across the catalog. A real book of business has POs at
        # every stage of a 68-day pipeline; give every SKU the same cover and
        # they all cross their reorder point in week one, then a single wave of
        # containers hits a dock that can only discharge a few thousand a day.
        days_of_stock = OPENING_DAYS_OF_STOCK + i * OPENING_STOCK_STAGGER_DAYS
        on_hand = int(round(demand[sku] * days_of_stock / 100.0) * 100)
        value = round(on_hand * cost, 2)
        total_value += value
        per_pallet = units_per_carton * 20
        rows.append(
            (
                opening,
                sku,
                on_hand,
                0,
                0,
                on_hand,
                round(on_hand / per_pallet, 3),
                cost,
                value,
                float(days_of_stock),
                False,
                False,
            )
        )
    conn.execute("DELETE FROM ops.inventory_snapshots WHERE sim_date = ?", [opening])
    insert_rows(
        conn,
        "ops.inventory_snapshots",
        [
            "sim_date", "sku", "on_hand_units", "on_order_units", "allocated_units",
            "available_units", "pallets_occupied", "unit_cost", "inventory_value",
            "days_of_supply", "is_stocked_out", "is_dead_stock",
        ],
        rows,
    )
    return round(total_value, 2)


def _seed_retailer_position(conn: duckdb.DuckDBPyConnection, opening: date) -> None:
    """Give each retailer a stocked shelf so week one replenishes normally."""
    last_week = week_start(opening) - timedelta(days=7)
    rows = []
    for account_id, placements in PLACEMENTS.items():
        for sku, doors in placements:
            weekly = doors * 1.35
            rows.append(
                (
                    last_week,
                    account_id,
                    sku,
                    int(weekly),
                    int(weekly * 3.2),
                    3.2,
                    0.31,
                    doors,
                )
            )
    insert_rows(
        conn,
        "wholesale.retail_sellthrough_weekly",
        [
            "week_start_date", "account_id", "sku", "units_sold", "units_on_hand",
            "weeks_of_supply", "sell_through_pct", "doors_reporting",
        ],
        rows,
        or_replace=True,
    )


def _seed_debt_and_capex(conn: duckdb.DuckDBPyConnection, opening: date) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO finance.debt_facilities (facility_id, lender, facility_type, "
        "principal, interest_rate, origination_date, maturity_date, drawn_amount, "
        "outstanding_balance, covenant_notes, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
        [
            (
                "FAC-TERM-01",
                "Anchor Commercial Bank",
                "term_loan",
                TERM_DEBT,
                TERM_DEBT_RATE,
                opening - timedelta(days=730),
                opening + timedelta(days=1095),
                TERM_DEBT,
                TERM_DEBT,
                "Minimum fixed-charge coverage 1.15x, tested quarterly.",
            ),
            (
                "FAC-REV-01",
                "Anchor Commercial Bank",
                "revolver",
                REVOLVER_LIMIT,
                0.095,
                opening - timedelta(days=730),
                opening + timedelta(days=365),
                0.0,
                0.0,
                "Borrowing base 80% of eligible AR plus 50% of eligible inventory.",
            ),
        ],
    )
    conn.execute(
        "INSERT OR REPLACE INTO finance.capex (capex_id, sim_date, asset_type, description, "
        "ref_id, amount, capitalized_date, useful_life_months, accumulated_depreciation, "
        "net_book_value) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            "CPX-TOOL-001",
            opening - timedelta(days=540),
            "tooling",
            "Injection tooling across three platforms",
            "TOOL-001",
            TOOLING_COST,
            opening - timedelta(days=540),
            60,
            TOOLING_ACCUMULATED_DEPRECIATION,
            round(TOOLING_COST - TOOLING_ACCUMULATED_DEPRECIATION, 2),
        ],
    )


def _post_opening_balance_sheet(
    conn: duckdb.DuckDBPyConnection, opening: date, inventory_value: float
) -> None:
    """One balanced opening journal, so day one's cash traces to something.

    Written directly rather than through `Ledger`, which requires every
    cash-touching journal to declare a daily cash-flow bucket — an opening
    balance is not a cash flow.
    """
    lines = [
        ("1000", "Cash", "asset", OPENING_CASH, 0.0),
        ("1200", "Inventory", "asset", inventory_value, 0.0),
        ("1500", "Tooling & Equipment", "asset", TOOLING_COST, 0.0),
        ("1590", "Accumulated Depreciation", "contra_asset", 0.0, TOOLING_ACCUMULATED_DEPRECIATION),
        ("2500", "Long-Term Debt", "liability", 0.0, TERM_DEBT),
    ]
    debits = sum(row[3] for row in lines)
    credits = sum(row[4] for row in lines)
    equity = round(debits - credits, 2)
    lines.append(("3000", "Common Stock", "equity", 0.0, equity))

    conn.execute("DELETE FROM finance.gl_entries WHERE journal_id = 'J-OPENING'")
    conn.executemany(
        "INSERT INTO finance.gl_entries (entry_id, sim_date, journal_id, account_code, "
        "account_name, account_type, debit, credit, memo, ref_type, ref_id, "
        "causation_type, causation_id, correlation_id) "
        "VALUES (?, ?, 'J-OPENING', ?, ?, ?, ?, ?, 'Opening balance sheet', "
        "'opening_balance', 'FIXTURE-OPENING', 'opening_state', "
        "'FIXTURE-OPENING', 'FIXTURE-OPENING')",
        [
            (f"J-OPENING-{i:02d}", opening, code, name, acct_type, round(debit, 2), round(credit, 2))
            for i, (code, name, acct_type, debit, credit) in enumerate(lines)
        ],
    )

    conn.execute("DELETE FROM finance.cash_daily WHERE sim_date = ?", [opening])
    conn.execute(
        "INSERT INTO finance.cash_daily (sim_date, opening_cash, cash_in_dtc, "
        "cash_in_wholesale_ar, cash_in_financing, cash_out_ap, cash_out_payroll, "
        "cash_out_marketing, cash_out_deposits, cash_out_debt_service, cash_out_capex, "
        "net_change, closing_cash, credit_line_limit, credit_line_drawn, available_liquidity) "
        "VALUES (?, 0, 0, 0, ?, 0, 0, 0, 0, 0, 0, ?, ?, ?, 0, ?)",
        [
            opening,
            OPENING_CASH,
            OPENING_CASH,
            OPENING_CASH,
            REVOLVER_LIMIT,
            OPENING_CASH + REVOLVER_LIMIT,
        ],
    )


def fixture_summary(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    def scalar(sql: str) -> Any:
        return conn.execute(sql).fetchone()[0]

    return {
        "skus": scalar("SELECT count(*) FROM catalog.skus"),
        "suppliers": scalar("SELECT count(*) FROM catalog.suppliers"),
        "accounts": scalar("SELECT count(*) FROM wholesale.retail_accounts"),
        "placements": scalar("SELECT count(*) FROM wholesale.placements"),
        "headcount": scalar("SELECT sum(current_headcount) FROM hr.departments"),
        "opening_inventory_value": scalar(
            "SELECT round(sum(inventory_value), 2) FROM ops.inventory_snapshots"
        ),
        "opening_cash": OPENING_CASH,
    }
