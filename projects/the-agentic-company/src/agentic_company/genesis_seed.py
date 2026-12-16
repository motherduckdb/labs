"""Persistence of a generated company and its opening accounting position."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from zlib import crc32

import duckdb

from agentic_company.db.bulk import insert_rows
from agentic_company.engine.params import default_params
from agentic_company.engine.simtime import week_start
from agentic_company.genesis_models import (
    DEPARTMENT_SLOTS,
    Catalog,
    GenesisError,
    GenesisProfile,
)
from agentic_company.genesis_scale import (
    GROWTH_COMMITMENT_TERM_DAYS,
    RETAIL_OPENING_WEEKS_OF_SUPPLY,
    Scale,
    debt_maturities,
    expired_facility_problem,
    opening_stock_units,
    tooling_depreciation,
)
@dataclass
class SeedReport:
    opening_date: date
    inventory_value: float
    opening_equity: float
    sku_count: int
    placement_count: int
    headcount: int


def seed_world(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
    catalog: Catalog,
    scale: Scale,
    opening: date,
    live_from: date | None = None,
    *,
    preserve_llm_call_ids: Collection[str] = (),
) -> SeedReport:
    """Write a generated company and rewind any previous company state."""
    live_from = live_from or opening
    reset_for_genesis(
        conn,
        preserve_llm_call_ids=preserve_llm_call_ids,
    )
    _seed_suppliers(conn, profile, catalog, opening)
    _seed_catalog(conn, profile, catalog, opening)
    _seed_alternate_supplier_terms(conn, profile, catalog, opening)
    _seed_accounts_and_placements(
        conn, profile, catalog, opening
    )
    _seed_departments(conn, profile)
    inventory_value = _seed_opening_inventory(
        conn, profile, catalog, scale, opening
    )
    _seed_retailer_position(conn, profile, opening)
    tooling_cost, accumulated_depreciation = _seed_debt_and_capex(
        conn, profile, catalog, scale, opening, live_from
    )
    equity = _post_opening_balance_sheet(
        conn,
        profile,
        scale,
        opening,
        inventory_value,
        tooling_cost,
        accumulated_depreciation,
    )
    return SeedReport(
        opening_date=opening,
        inventory_value=inventory_value,
        opening_equity=equity,
        sku_count=len(catalog.skus),
        placement_count=sum(
            len(account.placements)
            for account in profile.commercial.accounts
        ),
        headcount=profile.commercial.departments.total,
    )


GENESIS_DATA_SCHEMAS = frozenset(
    {
        "catalog",
        "comms",
        "cx",
        "dtc",
        "finance",
        "ground_truth",
        "hr",
        "marketing",
        "ops",
        "sim",
        "wholesale",
        "workflow",
    }
)

# These are provider capability caches, not company or timeline state. Keeping
# them avoids relearning a model/schema incompatibility or output-token floor
# after every new company.
GENESIS_PRESERVED_TABLES = frozenset(
    {
        "sim.output_token_floors",
        "sim.schema_fallbacks",
    }
)


def _quoted_identifier(value: object) -> str:
    return '"' + str(value).replace('"', '""') + '"'


def reset_for_genesis(
    conn: duckdb.DuckDBPyConnection,
    *,
    preserve_llm_call_ids: Collection[str] = (),
) -> int:
    """Delete every prior company and timeline row before seeding Genesis.

    Table discovery is deliberate: a newly added lifecycle or runtime table is
    company state by default and cannot silently escape a Genesis rewind. The
    only row-level exception is the LLM audit produced by the current Genesis
    interview, which occurs before the new company can be seeded.
    """
    preserved_calls = tuple(sorted(set(preserve_llm_call_ids)))
    schemas = tuple(sorted(GENESIS_DATA_SCHEMAS))
    schema_placeholders = ", ".join("?" for _ in schemas)
    rows = conn.execute(
        f"""
        SELECT schema_name, table_name
        FROM duckdb_tables()
        WHERE database_name = current_database()
          AND schema_name IN ({schema_placeholders})
        ORDER BY schema_name, table_name
        """,
        list(schemas),
    ).fetchall()
    cleared = 0
    for schema_name, table_name in rows:
        qualified = f"{schema_name}.{table_name}"
        if qualified in GENESIS_PRESERVED_TABLES:
            continue
        quoted = (
            f"{_quoted_identifier(schema_name)}."
            f"{_quoted_identifier(table_name)}"
        )
        if qualified == "ground_truth.llm_calls" and preserved_calls:
            placeholders = ", ".join("?" for _ in preserved_calls)
            predicate = f" WHERE llm_call_id NOT IN ({placeholders})"
            cleared += int(
                conn.execute(
                    f"SELECT count(*) FROM {quoted}{predicate}",
                    list(preserved_calls),
                ).fetchone()[0]
            )
            conn.execute(
                f"DELETE FROM {quoted}{predicate}",
                list(preserved_calls),
            )
            continue
        cleared += int(
            conn.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
        )
        conn.execute(f"DELETE FROM {quoted}")
    return cleared


def _seed_suppliers(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
    catalog: Catalog,
    opening: date,
) -> None:
    rows = [
        (
            catalog.suppliers[supplier.name],
            supplier.name,
            supplier.country,
            supplier.moq_units,
            supplier.lead_time_days,
            supplier.ocean_transit_days,
            supplier.air_transit_days,
            supplier.deposit_pct,
            supplier.payment_terms_days,
            supplier.quality_score,
            supplier.reliability_score,
            opening
            - timedelta(days=int(supplier.relationship_years * 365)),
            True,
        )
        for supplier in profile.portfolio.suppliers
    ]
    insert_rows(
        conn,
        "catalog.suppliers",
        [
            "supplier_id",
            "name",
            "country",
            "moq_units",
            "lead_time_days",
            "ocean_transit_days",
            "air_transit_days",
            "deposit_pct",
            "payment_terms_days",
            "quality_score",
            "reliability_score",
            "relationship_start_date",
            "is_active",
        ],
        rows,
        or_replace=True,
    )


def _seed_catalog(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
    catalog: Catalog,
    opening: date,
) -> None:
    product_rows = []
    tooling_rows = []
    for product in catalog.products:
        spec = product.spec
        capitalized = opening - timedelta(
            days=int(
                spec.tooling.capitalized_months_ago * 30.4
            )
        )
        prices = [sku.list_price for sku in spec.skus]
        costs = [sku.unit_cost for sku in spec.skus]
        product_rows.append(
            (
                product.product_id,
                spec.name,
                spec.category,
                product.platform_id,
                product.tooling_id,
                capitalized,
                "active",
                round(sum(costs) / len(costs), 2),
                round(sum(prices) / len(prices), 2),
                spec.description,
                capitalized,
            )
        )
        tooling_rows.append(
            (
                product.tooling_id,
                product.platform_id,
                product.supplier_id,
                round(spec.tooling.cost, 2),
                capitalized,
                spec.tooling.useful_life_months,
                "in_service",
            )
        )
    insert_rows(
        conn,
        "catalog.products",
        [
            "product_id",
            "name",
            "category",
            "platform_id",
            "tooling_id",
            "launch_date",
            "status",
            "target_cost",
            "target_price",
            "rationale",
            "created_sim_date",
        ],
        product_rows,
        or_replace=True,
    )
    insert_rows(
        conn,
        "catalog.tooling_assets",
        [
            "tooling_id",
            "product_platform",
            "supplier_id",
            "cost",
            "capitalized_date",
            "useful_life_months",
            "status",
        ],
        tooling_rows,
        or_replace=True,
    )

    launch_by_product = {
        row[0]: row[5] for row in product_rows
    }
    sku_rows = []
    for row in catalog.skus:
        launch = launch_by_product[row.product_id]
        sku_rows.append(
            (
                row.sku,
                row.product_id,
                row.spec.colorway,
                f"0{crc32(row.sku.encode()) % 10**11:011d}",
                round(row.spec.unit_cost, 2),
                round(row.spec.list_price, 2),
                round(0.2 + (row.spec.unit_cost / 40.0), 2),
                row.spec.units_per_carton,
                row.spec.cartons_per_pallet,
                True,
                launch,
                None,
                launch,
                row.spec.demand_share,
                row.platform.seasonality_profile,
                row.supplier_id,
            )
        )
    insert_rows(
        conn,
        "catalog.skus",
        [
            "sku",
            "product_id",
            "colorway",
            "upc",
            "unit_cost",
            "list_price",
            "weight_kg",
            "units_per_carton",
            "cartons_per_pallet",
            "is_active",
            "launch_date",
            "discontinued_date",
            "created_sim_date",
            "demand_index",
            "seasonality_profile",
            "primary_supplier_id",
        ],
        sku_rows,
        or_replace=True,
    )


def _seed_alternate_supplier_terms(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
    catalog: Catalog,
    opening: date,
) -> None:
    """Give the highest-demand SKUs qualified resilience at live entry."""
    supplier_specs = {
        catalog.suppliers[item.name]: item
        for item in profile.portfolio.suppliers
    }
    material_count = max(3, (len(catalog.skus) + 2) // 3)
    material_skus = sorted(
        catalog.skus,
        key=lambda item: (-item.spec.demand_share, item.sku),
    )[:material_count]
    rows = []
    for item in material_skus:
        candidates = sorted(
            (
                (supplier_id, supplier)
                for supplier_id, supplier in supplier_specs.items()
                if supplier_id != item.supplier_id
            ),
            key=lambda pair: (-pair[1].reliability_score, pair[0]),
        )
        if not candidates:
            continue
        supplier_id, supplier = candidates[0]
        rows.append(
            (
                item.sku,
                supplier_id,
                f"GENESIS-ALT-{item.sku}-{supplier_id}",
                supplier.moq_units,
                supplier.lead_time_days,
                supplier.deposit_pct,
                supplier.payment_terms_days,
                opening - timedelta(days=180),
                "active",
                round(item.spec.unit_cost * 1.08, 2),
            )
        )
    insert_rows(
        conn,
        "catalog.sku_supplier_terms",
        [
            "sku",
            "supplier_id",
            "quote_id",
            "moq_units",
            "lead_time_days",
            "deposit_pct",
            "payment_terms_days",
            "effective_date",
            "status",
            "unit_cost",
        ],
        rows,
        or_replace=True,
    )


def _seed_accounts_and_placements(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
    catalog: Catalog,
    opening: date,
) -> None:
    prices = catalog.wholesale_prices()
    account_rows = []
    placement_rows = []
    for index, account in enumerate(
        profile.commercial.accounts, start=1
    ):
        account_id = f"ACC-{index:03d}"
        account_rows.append(
            (
                account_id,
                account.name,
                account.account_type,
                account.payment_terms_days,
                account.fill_rate_requirement,
                account.chargeback_rate,
                opening
                - timedelta(
                    days=int(account.relationship_years * 365)
                ),
                "active",
            )
        )
        for placement in account.placements:
            placement_rows.append(
                (
                    f"PLC-{account_id[-3:]}-{placement.sku[-4:]}",
                    account_id,
                    placement.sku,
                    opening
                    - timedelta(
                        days=int(
                            placement.months_on_shelf * 30.4
                        )
                    ),
                    None,
                    placement.doors,
                    round(
                        prices[placement.sku]
                        * placement.price_index,
                        2,
                    ),
                    round(
                        prices[placement.sku]
                        * placement.price_index,
                        2,
                    ),
                    placement.weekly_units,
                    "active",
                )
            )
    insert_rows(
        conn,
        "wholesale.retail_accounts",
        [
            "account_id",
            "name",
            "account_type",
            "payment_terms_days",
            "fill_rate_requirement",
            "chargeback_rate",
            "relationship_start_date",
            "status",
        ],
        account_rows,
        or_replace=True,
    )
    insert_rows(
        conn,
        "wholesale.placements",
        [
            "placement_id",
            "account_id",
            "sku",
            "start_date",
            "end_date",
            "doors",
            "wholesale_price",
            "base_wholesale_price",
            "weekly_sellthrough_target",
            "status",
        ],
        placement_rows,
        or_replace=True,
    )


def _seed_departments(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
) -> None:
    defaults = default_params(date(2026, 1, 1)).hr
    departments = profile.commercial.departments
    rows = []
    for (
        slot,
        department_id,
        name,
        unit,
        per_head,
    ) in DEPARTMENT_SLOTS:
        salary = departments.avg_salary.get(
            slot,
            defaults.salary_by_department.get(
                department_id, defaults.default_salary
            ),
        )
        rows.append(
            (
                department_id,
                name,
                department_id.replace("DEPT-", "CC-"),
                unit,
                per_head,
                departments.headcount(slot),
                round(salary, 2),
            )
        )
    insert_rows(
        conn,
        "hr.departments",
        [
            "department_id",
            "name",
            "cost_center",
            "throughput_unit",
            "throughput_per_head",
            "current_headcount",
            "avg_salary",
        ],
        rows,
        or_replace=True,
    )


def _seed_opening_inventory(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
    catalog: Catalog,
    scale: Scale,
    opening: date,
) -> float:
    cover_by_sku = scale.opening_cover_days_by_sku
    units = opening_stock_units(
        catalog, scale.daily_units_by_sku, cover_by_sku
    )
    rows = []
    total_value = 0.0
    for row in catalog.skus:
        days_of_stock = cover_by_sku.get(row.sku, 0.0)
        on_hand = units[row.sku]
        cost = round(row.spec.unit_cost, 2)
        value = round(on_hand * cost, 2)
        total_value += value
        per_pallet = max(
            1,
            row.spec.units_per_carton
            * row.spec.cartons_per_pallet,
        )
        rows.append(
            (
                opening,
                row.sku,
                on_hand,
                0,
                0,
                on_hand,
                round(on_hand / per_pallet, 3),
                cost,
                value,
                float(days_of_stock),
                on_hand <= 0,
                False,
            )
        )
    conn.execute(
        "DELETE FROM ops.inventory_snapshots WHERE sim_date = ?",
        [opening],
    )
    insert_rows(
        conn,
        "ops.inventory_snapshots",
        [
            "sim_date",
            "sku",
            "on_hand_units",
            "on_order_units",
            "allocated_units",
            "available_units",
            "pallets_occupied",
            "unit_cost",
            "inventory_value",
            "days_of_supply",
            "is_stocked_out",
            "is_dead_stock",
        ],
        rows,
    )
    return round(total_value, 2)


def _seed_retailer_position(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
    opening: date,
) -> None:
    """Stock each retailer's shelf before the first simulated week."""
    last_week = week_start(opening) - timedelta(days=7)
    rows = []
    for index, account in enumerate(
        profile.commercial.accounts, start=1
    ):
        account_id = f"ACC-{index:03d}"
        for placement in account.placements:
            weekly = placement.weekly_units
            rows.append(
                (
                    last_week,
                    account_id,
                    placement.sku,
                    weekly,
                    int(weekly * RETAIL_OPENING_WEEKS_OF_SUPPLY),
                    RETAIL_OPENING_WEEKS_OF_SUPPLY,
                    0.31,
                    placement.doors,
                )
            )
    insert_rows(
        conn,
        "wholesale.retail_sellthrough_weekly",
        [
            "week_start_date",
            "account_id",
            "sku",
            "units_sold",
            "units_on_hand",
            "weeks_of_supply",
            "sell_through_pct",
            "doors_reporting",
        ],
        rows,
        or_replace=True,
    )


def _seed_debt_and_capex(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
    catalog: Catalog,
    scale: Scale,
    opening: date,
    live_from: date,
) -> tuple[float, float]:
    balance_sheet = profile.commercial.balance_sheet
    revolver_limit = float(
        scale.params.get("finance.revolver_limit", balance_sheet.revolver_limit)
    )
    growth_term_debt_target = round(
        max(0.0, float(scale.params.get("finance.growth_term_debt_target", 0.0))),
        2,
    )
    maturities = debt_maturities(balance_sheet, live_from)
    facilities = [
        (
            "FAC-TERM-01",
            balance_sheet.lender_name,
            "term_loan",
            round(balance_sheet.term_debt, 2),
            balance_sheet.term_debt_rate,
            opening - timedelta(days=730),
            maturities["FAC-TERM-01"],
            round(balance_sheet.term_debt, 2),
            round(balance_sheet.term_debt, 2),
            balance_sheet.covenant_notes,
        ),
        (
            "FAC-REV-01",
            balance_sheet.lender_name,
            "revolver",
            round(revolver_limit, 2),
            round(balance_sheet.term_debt_rate + 0.01, 4),
            opening - timedelta(days=730),
            maturities["FAC-REV-01"],
            round(balance_sheet.revolver_drawn, 2),
            round(balance_sheet.revolver_drawn, 2),
            (
                "Borrowing base 80% of eligible AR plus 50% "
                "of eligible inventory."
            ),
        ),
    ]
    if growth_term_debt_target > 0:
        facilities.append(
            (
                "FAC-TERM-GROWTH-01",
                balance_sheet.lender_name,
                "term_loan",
                growth_term_debt_target,
                balance_sheet.term_debt_rate,
                opening - timedelta(days=730),
                live_from + timedelta(days=GROWTH_COMMITMENT_TERM_DAYS),
                0.0,
                0.0,
                (
                    "Undrawn growth commitment sized at 20% of "
                    "opening tooling capacity."
                ),
            )
        )
    expired = expired_facility_problem(balance_sheet, live_from)
    if expired:
        raise GenesisError(expired)
    insert_rows(
        conn,
        "finance.debt_facilities",
        [
            "facility_id",
            "lender",
            "facility_type",
            "principal",
            "interest_rate",
            "origination_date",
            "maturity_date",
            "drawn_amount",
            "outstanding_balance",
            "covenant_notes",
        ],
        facilities,
        or_replace=True,
    )
    if growth_term_debt_target > 0:
        conn.execute(
            "UPDATE finance.debt_facilities "
            "SET committed_amount = ?, origination_fee = 0 "
            "WHERE facility_id = 'FAC-TERM-GROWTH-01'",
            [growth_term_debt_target],
        )
    conn.execute(
        "UPDATE finance.debt_facilities SET status = 'active'"
    )

    capex_rows = []
    gross = 0.0
    accumulated = 0.0
    for product in catalog.products:
        tooling = product.spec.tooling
        capitalized = opening - timedelta(
            days=int(tooling.capitalized_months_ago * 30.4)
        )
        depreciation = tooling_depreciation(tooling)
        gross += tooling.cost
        accumulated += depreciation
        capex_rows.append(
            (
                f"CPX-{product.tooling_id}",
                capitalized,
                "tooling",
                (
                    f"{product.spec.name}: "
                    f"{tooling.description}"
                ),
                product.tooling_id,
                round(tooling.cost, 2),
                capitalized,
                tooling.useful_life_months,
                depreciation,
                round(tooling.cost - depreciation, 2),
            )
        )
    insert_rows(
        conn,
        "finance.capex",
        [
            "capex_id",
            "sim_date",
            "asset_type",
            "description",
            "ref_id",
            "amount",
            "capitalized_date",
            "useful_life_months",
            "accumulated_depreciation",
            "net_book_value",
        ],
        capex_rows,
        or_replace=True,
    )
    return round(gross, 2), round(accumulated, 2)


def _post_opening_balance_sheet(
    conn: duckdb.DuckDBPyConnection,
    profile: GenesisProfile,
    scale: Scale,
    opening: date,
    inventory_value: float,
    tooling_cost: float,
    accumulated_depreciation: float,
) -> float:
    """Post the balanced journal and opening liquidity snapshot."""
    balance_sheet = profile.commercial.balance_sheet
    revolver_limit = float(
        scale.params.get("finance.revolver_limit", balance_sheet.revolver_limit)
    )
    lines = [
        (
            "1000",
            "Cash",
            "asset",
            balance_sheet.cash,
            0.0,
        ),
        (
            "1200",
            "Inventory",
            "asset",
            inventory_value,
            0.0,
        ),
        (
            "1500",
            "Tooling & Equipment",
            "asset",
            tooling_cost,
            0.0,
        ),
        (
            "1590",
            "Accumulated Depreciation",
            "contra_asset",
            0.0,
            accumulated_depreciation,
        ),
        (
            "2510",
            "Revolving Credit Line",
            "liability",
            0.0,
            balance_sheet.revolver_drawn,
        ),
        (
            "2500",
            "Long-Term Debt",
            "liability",
            0.0,
            balance_sheet.term_debt,
        ),
    ]
    debits = sum(row[3] for row in lines)
    credits = sum(row[4] for row in lines)
    equity = round(debits - credits, 2)
    if equity <= 0:
        raise GenesisError(
            "the opening balance sheet is insolvent: "
            f"${debits:,.0f} of assets against "
            f"${credits:,.0f} of debt and accumulated "
            "depreciation. Reduce term_debt or revolver_drawn, "
            "or raise opening cash."
        )
    lines.append(
        ("3000", "Common Stock", "equity", 0.0, equity)
    )

    conn.execute(
        "DELETE FROM finance.gl_entries "
        "WHERE journal_id = 'J-OPENING'"
    )
    insert_rows(
        conn,
        "finance.gl_entries",
        [
            "entry_id",
            "sim_date",
            "journal_id",
            "account_code",
            "account_name",
            "account_type",
            "debit",
            "credit",
            "memo",
            "ref_type",
            "ref_id",
            "causation_type",
            "causation_id",
            "correlation_id",
        ],
        [
            (
                f"J-OPENING-{i:02d}",
                opening,
                "J-OPENING",
                code,
                name,
                account_type,
                round(debit, 2),
                round(credit, 2),
                "Opening balance sheet",
                "opening_balance",
                "GENESIS-OPENING",
                "opening_state",
                "GENESIS-OPENING",
                "GENESIS-OPENING",
            )
            for (
                i,
                (
                    code,
                    name,
                    account_type,
                    debit,
                    credit,
                ),
            ) in enumerate(lines)
        ],
    )

    available = balance_sheet.cash + max(
        0.0,
        revolver_limit - balance_sheet.revolver_drawn,
    )
    conn.execute(
        "DELETE FROM finance.cash_daily WHERE sim_date = ?",
        [opening],
    )
    conn.execute(
        "INSERT INTO finance.cash_daily "
        "(sim_date, opening_cash, cash_in_dtc, cash_in_inventory_liquidation, "
        "cash_in_wholesale_ar, cash_in_financing, cash_in_windfall, cash_out_ap, "
        "cash_out_opex, cash_out_tax, "
        "cash_out_payroll, cash_out_marketing, cash_out_deposits, "
        "cash_out_debt_service, cash_out_capex, net_change, "
        "closing_cash, credit_line_limit, credit_line_drawn, "
        "available_liquidity) "
        "VALUES (?, 0, 0, 0, 0, ?, 0, 0, 0, 0, 0, 0, 0, 0, 0, ?, ?, ?, ?, ?)",
        [
            opening,
            balance_sheet.cash,
            balance_sheet.cash,
            balance_sheet.cash,
            revolver_limit,
            balance_sheet.revolver_drawn,
            available,
        ],
    )
    return equity


__all__ = ["SeedReport", "seed_world"]
