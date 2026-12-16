"""Genesis orchestration: invent, validate, seed, and backfill a company.

Public imports remain here for compatibility. Ownership is split across:

- :mod:`genesis_models` for the generated profile and identifiers;
- :mod:`genesis_scale` for economic calibration and opening-position math;
- :mod:`genesis_seed` for database persistence and opening accounting.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable

import duckdb

from agentic_company.agents.base import AgentRunner
from agentic_company.config import Settings
from agentic_company.genesis_models import (
    DEPARTMENT_SLOTS,
    AccountSpec,
    BrandPortfolio,
    CXPolicy,
    Catalog,
    CommercialPlan,
    CompanyProfile,
    DepartmentPlan,
    GenesisError,
    GenesisProfile,
    OpeningBalanceSheet,
    PlacementSpec,
    PlatformSpec,
    SkuSpec,
    SupplierSpec,
    ToolingSpec,
    assign_ids,
    load_profile_file,
    save_profile_file,
)
from agentic_company.genesis_scale import (
    GROWTH_COMMITMENT_TERM_DAYS,
    MIN_OPENING_EQUITY_RATIO,
    OpeningPosition,
    Scale,
    build_company_profile,
    derive_opening_department_plan,
    debt_maturities,
    derive_scale,
    estimate_daily_dtc_orders,
    estimate_daily_units,
    expired_facility_problem,
    mean_seasonality_index,
    opening_cover_days,
    opening_inventory_value,
    opening_position,
    opening_stock_units,
    replenishment_horizons,
    supply_pipeline_days,
    solvency_problem,
    tooling_depreciation,
    warehouse_capacity_problem,
)
from agentic_company.genesis_seed import SeedReport, seed_world
from agentic_company.genesis_validation import (
    assert_live_entry_health,
    call_with_cross_checks,
    cross_check_commercial,
    live_entry_health_problems,
)
from agentic_company.simulation import TickResult, run_tick
from agentic_company.state import (
    append_run_log,
    init_state,
    write_state,
)

HISTORY_DAYS = 540
DEFAULT_LIVE_FROM = date(2026, 1, 1)

GENESIS_SYSTEM = """
You are the founder and CEO of a fictional consumer-products brand, describing
the company you have spent years building. Everything you invent will be run
through a simulation of that company's operations, so it has to be a business
that could actually exist — not a pitch deck.

Hold these facts steady, they are the premise:
- Established mid-size, not a startup. $15-30M annual run-rate, profitable-ish,
  a few years of trading behind it.
- Physical goods, manufactured overseas, sold two ways: your own DTC site, and
  2-3 large retail accounts (fictional analogs of Walmart, Target, REI, Amazon).
- One owned warehouse, 40-70 people, some existing bank debt.
- Product platforms cost real tooling money; product variants on an existing tool
  have zero incremental capex. That asymmetry is why your catalog looks the way
  it does.

Invent freely inside those constraints: the category is yours, the brand voice
is yours, the mistakes in the company's past are yours. Concrete beats generic —
a specific city, a specific reason the second product line exists, a supplier you
took a chance on. Avoid the obvious defaults (no water bottles, no candles, no
"artisanal" anything unless you can make it interesting).

Every number you give is used as-is by an accounting engine. Prices, costs and
counts must be internally consistent, and you must respect the stated bounds.
"""

PORTFOLIO_TASK = """
# Task: the brand and the product portfolio

Invent the company and its catalog.

**Identity.** Name, market category, HQ city, founding year, brand voice (how
the brand talks to customers), and a founding backstory of roughly one solid
paragraph — how it started, the moment it stopped being a side project, and one
thing that went badly wrong along the way.

**Scale.** `target_annual_revenue` between $15M and $30M, and
`dtc_revenue_share`: the fraction of that revenue that comes through your own
site rather than retail. A brand that got its start on retail shelves sits near
0.2; a DTC-native brand that later won placements sits near 0.55.

**Suppliers.** 2 or 3 contract manufacturers. Give each one a country, what it
is good at, its MOQ, production lead time, ocean and air transit, deposit terms,
and honest quality and reliability scores — at least one of them should be
noticeably weaker than the other, because that is where the interesting
operational trouble comes from. Unless a supplier has a specific reason to
deviate, use the healthy importer defaults: **25% deposit and net-120 AP**.

**Platforms.** 4 to 8 product platforms. Each is one tool ($30k-$80k, already
 capitalized some months ago) and 2 to 5 product variants on it. Across the whole
catalog you must land between 15 and 25 SKUs total.

For every product variant give the factory unit cost, the wholesale price you charge
retailers, and the DTC list price. The arithmetic that will be checked:
`list_price > wholesale_price > unit_cost`, with `wholesale_price / unit_cost`
between 1.4 and 3.4 and `list_price / wholesale_price` between 1.5 and 2.7.
Also give `demand_share` — how much DTC pull each product variant has relative to
every other SKU in the catalog. Make it lopsided: real catalogs have two or three
variants doing most of the volume and a long tail that nobody buys.

`category` on each platform is used as a key, so keep it a short lowercase word
or two with no punctuation ("outdoor", "kitchen", "pet", "workshop").
"""


def _balance_sheet_brief(
    portfolio: BrandPortfolio, catalog: Catalog
) -> list[str]:
    """Describe the derived asset side before the CEO chooses debt."""
    daily_units = estimate_daily_units(portfolio, catalog)
    tooling = round(
        sum(p.spec.tooling.cost for p in catalog.products), 2
    )
    depreciation = round(
        sum(
            tooling_depreciation(p.spec.tooling)
            for p in catalog.products
        ),
        2,
    )
    reorder_days, target_days = replenishment_horizons(portfolio)
    covers = (60, 90, 120)
    inventory = {
        cover: opening_inventory_value(
            catalog,
            opening_stock_units(
                catalog,
                daily_units,
                opening_cover_days(
                    catalog,
                    daily_units,
                    cover,
                    reorder_point_days=reorder_days,
                    target_days_of_supply=target_days,
                ),
            ),
        )
        for cover in covers
    }
    example_cover = 90
    example_cash = _round_to(
        inventory[example_cover] * 0.9, 100_000.0
    )
    example_assets = (
        example_cash + inventory[example_cover] + tooling
    )
    example_max_debt = (
        example_assets * (1.0 - MIN_OPENING_EQUITY_RATIO)
        - depreciation
    )
    lines = [
        "",
        "## What the opening balance sheet has to clear",
        "",
        (
            "Two of your three opening assets are already fixed by "
            "the catalog above, and the third follows from the "
            "inventory cover you are about to choose:"
        ),
        "",
        "| | |",
        "| --- | --- |",
        f"| tooling, at cost | ${tooling:,.0f} |",
        (
            "| depreciation taken on it so far "
            "(a claim, not an asset) | "
            f"${depreciation:,.0f} |"
        ),
    ]
    for cover in covers:
        lines.append(
            f"| inventory at opening_days_of_stock = {cover} | "
            f"~${inventory[cover]:,.0f} |"
        )
    lines += [
        "",
        (
            f"Your suppliers' lead times mean a replenishment takes "
            f"{supply_pipeline_days(portfolio)} days to reach the shelf, so the "
            f"warehouse reorders at {reorder_days:.0f} days of cover and buys "
            f"back up to {target_days:.0f}. Opening stock is placed inside that "
            "band — `opening_days_of_stock` chooses where, not how much in "
            "absolute terms, which is why the figures above are larger than the "
            "number you pick."
        ),
        "",
        (
            "Assets are `cash + inventory + tooling at cost`. The "
            "claims against them are `term_debt + revolver_drawn + "
            "the depreciation above`. What is left over is equity, "
            f"and **it has to be at least "
            f"{MIN_OPENING_EQUITY_RATIO:.0%} of assets**. This is "
            "checked, and a balance sheet that fails comes back to "
            "you to redo."
        ),
        "",
        (
            f"Worked example at opening_days_of_stock = "
            f"{example_cover}: with "
            f"${example_cash:,.0f} of cash your assets are about "
            f"${example_assets:,.0f}, so "
            f"`term_debt + revolver_drawn` has to land under roughly "
            f"${example_max_debt:,.0f}. Borrow less than the ceiling "
            "— a company running at the limit has no room for the "
            "bad quarter that is coming."
        ),
        "",
        (
            "The inventory figures are estimates from the revenue "
            "plan; the real ones follow from the placements you are "
            "about to write, so leave yourself some margin."
        ),
    ]
    return lines


def commercial_task(
    portfolio: BrandPortfolio,
    catalog: Catalog,
    live_from: date | None = None,
) -> str:
    """Build the second interview brief from the first call's catalog."""
    lines = [
        (
            "# Task: retail accounts, the org chart, and the "
            "opening balance sheet"
        ),
        "",
        (
            f"You are building out **{portfolio.company_name}** "
            f"({portfolio.category}, {portfolio.hq_city}), a "
            f"${portfolio.target_annual_revenue / 1e6:.0f}M business "
            f"with {portfolio.dtc_revenue_share:.0%} of revenue "
            "coming through DTC and the rest through wholesale."
        ),
        "",
        "## Your catalog",
        "",
        (
            "| SKU | platform | product variant | unit cost | wholesale | "
            "list | DTC pull |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in catalog.skus:
        lines.append(
            f"| {row.sku} | {row.platform.name} | "
            f"{row.spec.colorway} | ${row.spec.unit_cost:,.2f} | "
            f"${row.spec.wholesale_price:,.2f} | "
            f"${row.spec.list_price:,.2f} | "
            f"{row.spec.demand_share:.2f} |"
        )

    wholesale_target = (
        portfolio.target_annual_revenue
        * (1.0 - portfolio.dtc_revenue_share)
    )
    lines += [
        "",
        "## Retail accounts",
        "",
        (
            "2 or 3 large accounts. For each: a fictional but "
            "recognizable name, its type (mass, club, specialty, "
            "grocery, department, ecommerce), payment terms, the "
            "fill-rate it holds you to, its chargeback rate, and "
            "how long you have been selling to it."
        ),
        "",
        (
            "Then the placements you currently hold there. A "
            "placement is one SKU in some number of doors, with a "
            "weekly sell-through per door and, if that account "
            "squeezed you on price, a `price_index` below 1.0 "
            "against the wholesale price above. Only place SKUs "
            "from the table — copy the SKU codes exactly."
        ),
        "",
        (
            f"The placements should add up to roughly "
            f"**${wholesale_target / 1e6:.1f}M of annual wholesale "
            "revenue** (doors x weekly units per door x 52 x price). "
            "A mass retailer runs thousands of doors at low units "
            "per door; a specialty retailer runs a few hundred "
            "doors that each sell more. Not every SKU is placed "
            "everywhere — the tail product variants are DTC-only."
        ),
        "",
        "## The org",
        "",
        (
            "Headcount by department, summing to between 40 and 70. "
            "Warehouse is the big one and it sets fulfillment "
            "throughput; CX sets ticket capacity. Optionally give "
            "average salaries."
        ),
        "",
        "## Opening balance sheet",
        "",
        (
            "Cash on hand, the revolver limit and how much of it is "
            "drawn, the term loan and its rate and remaining life, "
            "your lender's name, and the covenant that keeps you "
            "honest. `opening_days_of_stock` says where in its "
            "replenishment cycle the warehouse is sitting — a company "
            "that has just over-bought sits near 120, a tightly run "
            "one near 60."
        ),
        *(
            [
                "",
                (
                    f"`term_debt_years_remaining` is measured from "
                    f"**{live_from}**, the first day of the simulated "
                    "run — not from today. It has to be more than "
                    "zero: a company cannot open owing money on a "
                    "loan that already came due. A loan maturing a "
                    "year or two in is fine, and makes for a "
                    "refinancing you will have to negotiate."
                ),
            ]
            if live_from is not None
            else []
        ),
        *_balance_sheet_brief(portfolio, catalog),
        "",
        "## Returns policy",
        "",
        (
            "The return window, how lenient CX is about refunds "
            "(0 is strict, 1 waves everything through), what share "
            "of returned units are resellable, and a sentence of "
            "policy the auditor could read later."
        ),
    ]
    return "\n".join(lines)


def run_profile_calls(
    conn: duckdb.DuckDBPyConnection,
    runner: AgentRunner,
    sim_date: date,
    live_from: date | None = None,
) -> GenesisProfile:
    """Run the two invention calls and validate their shared contract."""
    portfolio = runner.call_structured(
        "ceo",
        "genesis",
        GENESIS_SYSTEM,
        PORTFOLIO_TASK,
        BrandPortfolio,
        sim_date,
        conn,
    )
    catalog = assign_ids(portfolio)
    commercial = call_with_cross_checks(
        conn,
        runner,
        sim_date,
        system_prompt=GENESIS_SYSTEM,
        task=commercial_task(portfolio, catalog, live_from),
        model=CommercialPlan,
        check=lambda plan: cross_check_commercial(
            portfolio, catalog, plan, live_from
        ),
    )
    return GenesisProfile(
        portfolio=portfolio, commercial=commercial
    )


def _round_to(value: float, step: float) -> float:
    return round(value / step) * step if step > 0 else value


@dataclass
class GenesisResult:
    """The generated company, seed report, and optional backfill result."""

    company: CompanyProfile
    seed_report: SeedReport
    history_days: int
    first_history_date: date
    live_from: date
    tick: TickResult | None


def run_genesis(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    *,
    client: AgentRunner | None = None,
    profile: GenesisProfile | None = None,
    start_date: date | None = None,
    history_days: int = HISTORY_DAYS,
    progress: Callable[[str], None] | None = None,
    run_sanity: bool = True,
) -> GenesisResult:
    """Create the company and backfill history to the eve of day one."""

    def say(message: str) -> None:
        if progress is not None:
            progress(message)

    live_from = start_date or DEFAULT_LIVE_FROM
    last_history_day = live_from - timedelta(days=1)
    first_history_day = last_history_day - timedelta(
        days=history_days - 1
    )
    opening = first_history_day - timedelta(days=1)

    prior_llm_call_ids = {
        str(row[0])
        for row in conn.execute(
            "SELECT llm_call_id FROM ground_truth.llm_calls"
        ).fetchall()
    }
    generated_profile = profile is None
    if profile is None:
        runner = client or AgentRunner(settings)
        say("Interviewing the CEO...")
        profile = run_profile_calls(
            conn, runner, opening, live_from
        )
        say(
            f"  {profile.portfolio.company_name} — "
            f"{profile.portfolio.category}"
        )
        catalog = assign_ids(profile.portfolio)
    else:
        catalog = assign_ids(profile.portfolio)
        problems = cross_check_commercial(
            profile.portfolio,
            catalog,
            profile.commercial,
            live_from,
        )
        if problems:
            raise GenesisError(
                "the supplied profile does not describe a runnable "
                "company:\n"
                + "\n".join(
                    f"  - {problem}" for problem in problems
                )
            )

    scale = derive_scale(profile, catalog)
    departments = derive_opening_department_plan(profile, catalog, scale)
    profile = profile.model_copy(
        update={
            "commercial": profile.commercial.model_copy(
                update={"departments": departments}
            )
        }
    )
    # Backoffice reallocation changes payroll and the cash buffer but not
    # Warehouse/CX operating calibration, so resolve the final scale once more.
    scale = derive_scale(profile, catalog)
    capacity_problem = warehouse_capacity_problem(
        profile, catalog, scale
    )
    if capacity_problem:
        raise GenesisError(
            "the supplied profile does not describe a runnable "
            f"company:\n  - {capacity_problem}"
        )
    company = build_company_profile(
        profile, scale, live_from=live_from
    )
    say("Seeding the opening position...")
    preserve_llm_call_ids = (
        {
            str(row[0])
            for row in conn.execute(
                "SELECT llm_call_id FROM ground_truth.llm_calls"
            ).fetchall()
        }
        - prior_llm_call_ids
        if generated_profile
        else set()
    )
    seed_report = seed_world(
        conn,
        profile,
        catalog,
        scale,
        opening,
        live_from,
        preserve_llm_call_ids=preserve_llm_call_ids,
    )

    init_state(
        conn,
        opening,
        settings.seed,
        phase="warmup",
        company_profile=company.to_state(),
    )
    append_run_log(
        conn,
        opening,
        "INFO",
        "genesis",
        f"genesis seeded {company.brand}",
        {
            "skus": seed_report.sku_count,
            "placements": seed_report.placement_count,
            "headcount": seed_report.headcount,
            "opening_equity": seed_report.opening_equity,
            "purchasing": company.purchasing,
        },
    )

    tick: TickResult | None = None
    if history_days > 0:
        say(
            f"Backfilling {history_days} days of history, "
            f"{first_history_day} .. {last_history_day}..."
        )

        def on_day(
            sim_date: date, index: int, total: int
        ) -> None:
            if index % 30 == 0 or index == total:
                say(f"  [{index:>4}/{total}] {sim_date}")

        tick = run_tick(
            conn,
            history_days,
            settings=settings,
            run_sanity=run_sanity,
            echo_sanity=run_sanity,
            progress=on_day,
        )

    if history_days > 0:
        assert_live_entry_health(conn)
    write_state(conn, phase="live")
    append_run_log(
        conn,
        last_history_day,
        "INFO",
        "genesis",
        f"backfill complete, live from {live_from}",
        {"history_days": history_days},
    )
    return GenesisResult(
        company=company,
        seed_report=seed_report,
        history_days=history_days,
        first_history_date=first_history_day,
        live_from=live_from,
        tick=tick,
    )


__all__ = [
    "DEPARTMENT_SLOTS",
    "DEFAULT_LIVE_FROM",
    "HISTORY_DAYS",
    "AccountSpec",
    "BrandPortfolio",
    "CXPolicy",
    "Catalog",
    "CommercialPlan",
    "CompanyProfile",
    "DepartmentPlan",
    "GenesisError",
    "GenesisProfile",
    "GenesisResult",
    "GROWTH_COMMITMENT_TERM_DAYS",
    "MIN_OPENING_EQUITY_RATIO",
    "OpeningBalanceSheet",
    "OpeningPosition",
    "PlacementSpec",
    "PlatformSpec",
    "Scale",
    "SeedReport",
    "SkuSpec",
    "SupplierSpec",
    "ToolingSpec",
    "assign_ids",
    "build_company_profile",
    "assert_live_entry_health",
    "commercial_task",
    "cross_check_commercial",
    "debt_maturities",
    "derive_opening_department_plan",
    "derive_scale",
    "expired_facility_problem",
    "estimate_daily_dtc_orders",
    "estimate_daily_units",
    "load_profile_file",
    "live_entry_health_problems",
    "mean_seasonality_index",
    "opening_cover_days",
    "opening_inventory_value",
    "opening_position",
    "opening_stock_units",
    "replenishment_horizons",
    "run_genesis",
    "save_profile_file",
    "seed_world",
    "solvency_problem",
    "supply_pipeline_days",
    "tooling_depreciation",
    "warehouse_capacity_problem",
]
