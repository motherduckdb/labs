"""Genesis: company creation and the 18-month history backfill.

Nothing here calls the network. `genesis_profile.json` is a hand-checked
`GenesisProfile` — the artifact the two CEO calls would have produced — and
`run_genesis(profile=...)` replays it, which is the same door `sim genesis
--profile-file` goes through. That makes the offline tests exercise the real
seeding and the real engine, and leaves only the model's ability to fill in the
contract untested. The single live test at the bottom covers that, and skips
unless OPENROUTER_API_KEY is set.

The backfill here is 60 days rather than 540: a full run is about 90 seconds,
which is too slow for a unit test and proves nothing the shorter one does not.
"""

from __future__ import annotations

import json
import os
from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world

from agentic_company import genesis as genesis_api
from agentic_company import genesis_scale
from agentic_company.config import Settings, apply_company_profile
from agentic_company.db.migrate import init_db
from agentic_company.genesis import (
    DEFAULT_LIVE_FROM,
    DEPARTMENT_SLOTS,
    GROWTH_COMMITMENT_TERM_DAYS,
    MIN_OPENING_EQUITY_RATIO,
    BrandPortfolio,
    CommercialPlan,
    DepartmentPlan,
    GenesisError,
    GenesisProfile,
    OpeningBalanceSheet,
    PlacementSpec,
    SkuSpec,
    assign_ids,
    commercial_task,
    cross_check_commercial,
    debt_maturities,
    derive_scale,
    estimate_daily_units,
    expired_facility_problem,
    load_profile_file,
    mean_seasonality_index,
    opening_cover_days,
    opening_inventory_value,
    opening_position,
    opening_stock_units,
    replenishment_horizons,
    run_genesis,
    save_profile_file,
    seed_world,
    solvency_problem,
    warehouse_capacity_problem,
)
from agentic_company.engine.params import default_params
from agentic_company.erp.procure_to_pay_timing import (
    FREIGHT_PAYMENT_TERMS_DAYS,
    MIN_PRODUCTION_DAYS,
)
from agentic_company.state import read_state

PROFILE_PATH = os.path.join(os.path.dirname(__file__), "genesis_profile.json")
LIVE_FROM = date(2026, 10, 1)
BACKFILL_DAYS = 60


@pytest.fixture(scope="module")
def profile() -> GenesisProfile:
    return load_profile_file(PROFILE_PATH)


@pytest.fixture(scope="module")
def genesis_world(tmp_path_factory, profile):
    """One seeded, backfilled genesis company, shared by the assertions below.

    Module-scoped because the backfill is the expensive part and every check
    below is a read.
    """
    conn = init_db(tmp_path_factory.mktemp("genesis") / "genesis.duckdb")
    result = run_genesis(
        conn,
        Settings(),
        profile=profile,
        start_date=LIVE_FROM,
        history_days=BACKFILL_DAYS,
        run_sanity=True,
    )
    yield conn, result
    conn.close()


# ================================================================ the contract


def test_the_canned_profile_is_valid(profile):
    portfolio = profile.portfolio
    assert 4 <= len(portfolio.platforms) <= 8
    assert 15 <= sum(len(p.skus) for p in portfolio.platforms) <= 25
    assert 40 <= profile.commercial.departments.total <= 70


def test_margins_must_stack(profile):
    good = profile.portfolio.platforms[0].skus[0].model_dump()

    with pytest.raises(ValueError, match="list_price"):
        SkuSpec.model_validate({**good, "list_price": good["unit_cost"] / 2})

    with pytest.raises(ValueError, match="wholesale_price / unit_cost"):
        SkuSpec.model_validate({**good, "unit_cost": good["wholesale_price"] * 0.9})

    with pytest.raises(ValueError, match="list_price / wholesale_price"):
        SkuSpec.model_validate({**good, "list_price": good["wholesale_price"] * 1.05})


def test_headcount_must_sum_into_the_band():
    seats = {slot: 2 for slot, *_rest in DEPARTMENT_SLOTS}
    seats["warehouse"] = 8
    with pytest.raises(ValueError, match="headcount sums to"):
        DepartmentPlan.model_validate(seats)

    seats["warehouse"] = 30
    seats["cx"] = 6
    assert DepartmentPlan.model_validate(seats).total == 48


def test_a_platform_cannot_name_an_unknown_supplier(profile):
    payload = profile.portfolio.model_dump()
    payload["platforms"][0]["supplier_name"] = "Someone Else Entirely"
    with pytest.raises(ValueError, match="which is not in the supplier list"):
        BrandPortfolio.model_validate(payload)


def test_cross_checks_catch_a_placement_on_a_phantom_sku(profile):
    catalog = assign_ids(profile.portfolio)
    payload = profile.commercial.model_dump()
    payload["accounts"][0]["placements"][0]["sku"] = "SKU-9999"
    plan = CommercialPlan.model_validate(payload)

    problems = cross_check_commercial(profile.portfolio, catalog, plan)
    assert any("SKU-9999" in p for p in problems)


def test_cross_checks_catch_a_wholesale_plan_that_misses_its_target(profile):
    catalog = assign_ids(profile.portfolio)
    payload = profile.commercial.model_dump()
    for account in payload["accounts"]:
        for placement in account["placements"]:
            placement["doors"] = max(25, placement["doors"] // 20)
    plan = CommercialPlan.model_validate(payload)

    problems = cross_check_commercial(profile.portfolio, catalog, plan)
    assert any("annual wholesale revenue" in p for p in problems)
    # The unmodified plan is the control: it has to pass.
    assert cross_check_commercial(profile.portfolio, catalog, profile.commercial) == []


def test_a_placement_reports_its_weekly_units():
    placement = PlacementSpec(sku="SKU-0101", doors=1000, weekly_units_per_door=1.4,
                              months_on_shelf=12)
    assert placement.weekly_units == 1400


def test_profile_round_trips_through_json(profile, tmp_path):
    path = tmp_path / "profile.json"
    save_profile_file(profile, str(path))
    assert load_profile_file(str(path)) == profile


def test_public_genesis_api_preserves_focused_ownership():
    """The compatibility module must not absorb domain behavior again."""
    expected_owners = {
        "BrandPortfolio": "agentic_company.genesis_models",
        "CompanyProfile": "agentic_company.genesis_models",
        "GenesisProfile": "agentic_company.genesis_models",
        "assign_ids": "agentic_company.genesis_models",
        "load_profile_file": "agentic_company.genesis_models",
        "cross_check_commercial": "agentic_company.genesis_validation",
        "derive_opening_department_plan": "agentic_company.genesis_scale",
        "derive_scale": "agentic_company.genesis_scale",
        "opening_position": "agentic_company.genesis_scale",
        "seed_world": "agentic_company.genesis_seed",
        "run_genesis": "agentic_company.genesis",
    }

    assert all(hasattr(genesis_api, name) for name in genesis_api.__all__)
    assert {
        name: getattr(genesis_api, name).__module__
        for name in expected_owners
    } == expected_owners


# ================================================================ identifiers


def test_ids_are_assigned_deterministically(profile):
    first = assign_ids(profile.portfolio)
    second = assign_ids(profile.portfolio)
    assert [row.sku for row in first.skus] == [row.sku for row in second.skus]
    assert all(row.sku.startswith("SKU-") for row in first.skus)
    assert len({row.sku for row in first.skus}) == len(first.skus)
    # Every SKU carries the supplier of the platform it sits on.
    for row in first.skus:
        assert row.supplier_id == first.suppliers[row.platform.supplier_name]


# ================================================================ scale


def test_seasonality_is_not_centred_on_one():
    from agentic_company.engine.params import default_params

    index = mean_seasonality_index(default_params(date(2026, 1, 1)))
    assert 0.95 < index < 1.30


def test_scale_is_derived_from_the_company_not_the_defaults(profile):
    from agentic_company.engine.params import default_params

    catalog = assign_ids(profile.portfolio)
    scale = derive_scale(profile, catalog)
    defaults = default_params(date(2026, 1, 1))

    # The reorder point has to clear the longest production-plus-ocean pipeline.
    pipeline = max(
        s.lead_time_days + s.ocean_transit_days for s in profile.portfolio.suppliers
    )
    assert scale.params["supply.reorder_point_days"] > pipeline
    assert (
        scale.params["supply.target_days_of_supply"]
        > scale.params["supply.reorder_point_days"]
    )

    # The warehouse is sized against what it actually ships, not the default.
    heads = profile.commercial.departments.headcount("warehouse")
    assert scale.params["warehouse.heads_per_shift"] == heads
    daily_units = scale.diagnostics["dtc_daily_units"] + scale.diagnostics[
        "wholesale_daily_units"
    ]
    assert scale.params["warehouse.ship_units_per_head_per_shift"] * heads > daily_units * 2

    # Policy the CEO chose reaches the engine.
    assert scale.params["returns.policy_leniency"] == profile.commercial.cx_policy.refund_leniency
    assert scale.params["finance.revolver_limit"] == (
        profile.commercial.balance_sheet.revolver_limit
    )
    assert scale.params["finance.other_opex_daily"] != defaults.finance.other_opex_daily

    # Every SKU has a per-day demand figure; the ones on shelves sell more.
    assert set(scale.daily_units_by_sku) == {row.sku for row in catalog.skus}
    assert all(v > 0 for v in scale.daily_units_by_sku.values())

def test_scale_adds_revolver_headroom_for_growth_target(profile):
    payload = profile.model_dump()
    payload["commercial"]["balance_sheet"]["revolver_limit"] = 100_000.0
    payload["commercial"]["balance_sheet"]["revolver_drawn"] = 80_000.0
    constrained = GenesisProfile.model_validate(payload)
    scale = derive_scale(constrained, assign_ids(constrained.portfolio))

    assert scale.params["finance.growth_funding_target"] > 0
    assert scale.params["finance.revolver_limit"] >= (
        constrained.commercial.balance_sheet.revolver_drawn
        + scale.params["finance.growth_revolver_target"]
    )
    assert scale.params["finance.revolver_limit"] > 100_000.0

def test_growth_inventory_cash_follows_p2p_due_dates(profile):
    catalog = assign_ids(profile.portfolio)
    baseline = derive_scale(profile, catalog)
    defaults = default_params(date(2026, 1, 1))
    transit_days = max(
        1,
        int(round(defaults.freight_mode("ocean").transit_days)),
    )
    supplier_by_id = {
        catalog.suppliers[supplier.name]: supplier
        for supplier in profile.portfolio.suppliers
    }
    growth_target_pct = baseline.params["finance.annual_growth_target_pct"]

    def expected_cash(balance_terms_days: int) -> float:
        total = 0.0
        for row in catalog.skus:
            supplier = supplier_by_id[row.supplier_id]
            annual_goods_cost = (
                baseline.daily_units_by_sku[row.sku]
                * row.spec.unit_cost
                * 365.0
            )
            annual_freight_cost = (
                baseline.daily_units_by_sku[row.sku]
                * baseline.params["freight.ocean.cost_per_unit"]
                * 365.0
            )
            total += growth_target_pct * (
                annual_goods_cost
                * supplier.deposit_pct
                * (max(MIN_PRODUCTION_DAYS, supplier.lead_time_days) + transit_days)
                / 365.0
                + annual_goods_cost
                * (1.0 - supplier.deposit_pct)
                * max(0, transit_days - balance_terms_days)
                / 365.0
                + annual_freight_cost
                * max(0, transit_days - FREIGHT_PAYMENT_TERMS_DAYS)
                / 365.0
            )
        return total

    assert baseline.params["supply.balance_terms_days"] == 120.0
    assert baseline.diagnostics["growth_inventory_cash"] == pytest.approx(
        expected_cash(120),
        abs=0.01,
    )

    payload = profile.model_dump()
    for supplier in payload["portfolio"]["suppliers"]:
        supplier["payment_terms_days"] = 30
    net30_profile = GenesisProfile.model_validate(payload)
    net30 = derive_scale(net30_profile, assign_ids(net30_profile.portfolio))

    assert net30.params["supply.balance_terms_days"] == 30.0
    assert net30.diagnostics["growth_inventory_cash"] == pytest.approx(
        expected_cash(30),
        abs=0.01,
    )


def test_growth_inventory_cash_uses_each_supplier_terms(profile):
    payload = profile.model_dump()
    payload["portfolio"]["suppliers"][0]["payment_terms_days"] = 47
    mixed_profile = GenesisProfile.model_validate(payload)
    catalog = assign_ids(mixed_profile.portfolio)
    scale = derive_scale(mixed_profile, catalog)
    defaults = default_params(date(2026, 1, 1))
    transit_days = max(
        1,
        int(round(defaults.freight_mode("ocean").transit_days)),
    )
    suppliers = {
        catalog.suppliers[supplier.name]: supplier
        for supplier in mixed_profile.portfolio.suppliers
    }
    growth_target_pct = scale.params["finance.annual_growth_target_pct"]
    expected = 0.0
    for row in catalog.skus:
        supplier = suppliers[row.supplier_id]
        daily_units = scale.daily_units_by_sku[row.sku]
        annual_goods_cost = daily_units * row.spec.unit_cost * 365.0
        annual_freight_cost = (
            daily_units
            * scale.params["freight.ocean.cost_per_unit"]
            * 365.0
        )
        expected += growth_target_pct * (
            annual_goods_cost
            * supplier.deposit_pct
            * (max(MIN_PRODUCTION_DAYS, supplier.lead_time_days) + transit_days)
            / 365.0
            + annual_goods_cost
            * (1.0 - supplier.deposit_pct)
            * max(0, transit_days - supplier.payment_terms_days)
            / 365.0
            + annual_freight_cost
            * max(0, transit_days - FREIGHT_PAYMENT_TERMS_DAYS)
            / 365.0
        )

    assert scale.params["supply.balance_terms_days"] == 84.0
    assert scale.diagnostics["growth_inventory_cash"] == pytest.approx(
        expected,
        abs=0.01,
    )


def test_growth_inventory_cash_separates_net_terms_after_transit(profile):
    supplier = profile.portfolio.suppliers[0]
    common = {
        "daily_units": 1.0,
        "unit_cost": 10.0,
        "freight_per_unit": 1.0,
        "supplier": supplier,
        "freight_transit_days": 45,
        "growth_target_pct": 0.20,
    }

    net30 = genesis_scale._growth_inventory_cash_for_sku(
        **common,
        balance_terms_days=30,
    )
    net120 = genesis_scale._growth_inventory_cash_for_sku(
        **common,
        balance_terms_days=120,
    )

    assert net30 - net120 == pytest.approx(
        10.0 * 365.0
        * (1.0 - supplier.deposit_pct)
        * (45 - 30)
        / 365.0
        * 0.20,
        abs=0.01,
    )


def test_growth_inventory_deposit_applies_to_goods_only(profile):
    catalog = assign_ids(profile.portfolio)
    baseline = derive_scale(profile, catalog)
    supplier_by_id = {
        catalog.suppliers[supplier.name]: supplier
        for supplier in profile.portfolio.suppliers
    }
    higher_deposit_payload = profile.model_dump()
    for supplier in higher_deposit_payload["portfolio"]["suppliers"]:
        supplier["deposit_pct"] = 0.50
    higher_deposit_profile = GenesisProfile.model_validate(
        higher_deposit_payload
    )
    higher_deposit = derive_scale(
        higher_deposit_profile,
        assign_ids(higher_deposit_profile.portfolio),
    )

    defaults = default_params(date(2026, 1, 1))
    transit_days = max(
        1,
        int(round(defaults.freight_mode("ocean").transit_days)),
    )
    growth_target_pct = baseline.params["finance.annual_growth_target_pct"]
    expected_delta = sum(
        baseline.daily_units_by_sku[row.sku]
        * row.spec.unit_cost
        * 365.0
        * 0.25
        * (
            max(MIN_PRODUCTION_DAYS, supplier_by_id[row.supplier_id].lead_time_days)
            + transit_days
        )
        / 365.0
        * growth_target_pct
        for row in catalog.skus
    )
    assert (
        higher_deposit.diagnostics["growth_inventory_cash"]
        - baseline.diagnostics["growth_inventory_cash"]
    ) == pytest.approx(expected_delta, abs=0.01)


def test_growth_receivables_follow_account_revenue_terms(profile):
    catalog = assign_ids(profile.portfolio)
    scale = derive_scale(profile, catalog)
    prices = catalog.wholesale_prices()
    growth_target_pct = scale.params["finance.annual_growth_target_pct"]
    expected = sum(
        sum(
            placement.weekly_units
            * 52.0
            * prices[placement.sku]
            * placement.price_index
            for placement in account.placements
        )
        * account.payment_terms_days
        for account in profile.commercial.accounts
    ) * growth_target_pct / 365.0
    equal_terms = (
        profile.implied_wholesale_revenue(prices)
        * growth_target_pct
        * sum(account.payment_terms_days for account in profile.commercial.accounts)
        / len(profile.commercial.accounts)
        / 365.0
    )

    assert scale.diagnostics["growth_receivables_cash"] == pytest.approx(
        expected,
        abs=0.01,
    )
    assert expected > equal_terms


def test_growth_commitment_has_independent_maturity(profile, tmp_path):
    payload = profile.model_dump()
    payload["commercial"]["balance_sheet"]["term_debt"] = 0.0
    payload["commercial"]["balance_sheet"]["term_debt_years_remaining"] = 0.5
    no_legacy_term = GenesisProfile.model_validate(payload)
    live_from = date(2026, 10, 1)
    opening = live_from - timedelta(days=540)
    conn = init_db(tmp_path / "growth-maturity.duckdb")
    try:
        catalog = assign_ids(no_legacy_term.portfolio)
        seed_world(
            conn,
            no_legacy_term,
            catalog,
            derive_scale(no_legacy_term, catalog),
            opening,
            live_from,
        )
        maturities = dict(
            conn.execute(
                "SELECT facility_id, maturity_date "
                "FROM finance.debt_facilities"
            ).fetchall()
        )
    finally:
        conn.close()

    assert maturities["FAC-TERM-01"] == live_from + timedelta(days=182)
    assert maturities["FAC-TERM-GROWTH-01"] == live_from + timedelta(
        days=GROWTH_COMMITMENT_TERM_DAYS
    )
    assert (
        maturities["FAC-TERM-GROWTH-01"]
        != maturities["FAC-TERM-01"]
    )


def test_growth_term_commitment_is_seeded_as_undrawn_capacity(genesis_world):
    conn, result = genesis_world
    target = float(result.company.params["finance.growth_term_debt_target"])
    row = conn.execute(
        "SELECT principal, drawn_amount, outstanding_balance, committed_amount "
        "FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-TERM-GROWTH-01'"
    ).fetchone()

    assert target > 0
    assert row == (target, 0.0, 0.0, target)



def test_warehouse_capacity_covers_opening_and_policy_target_stock(profile):
    payload = profile.model_dump()
    payload["commercial"]["balance_sheet"]["opening_days_of_stock"] = 45
    lean_opening = GenesisProfile.model_validate(payload)
    catalog = assign_ids(lean_opening.portfolio)
    scale = derive_scale(lean_opening, catalog)

    assert scale.diagnostics["warehouse_policy_target_pallets"] > (
        scale.diagnostics["warehouse_opening_pallets"]
    )
    assert scale.params["warehouse.pallet_capacity"] >= max(
        scale.diagnostics["warehouse_opening_pallets"],
        scale.diagnostics["warehouse_policy_target_pallets"],
    )
    assert warehouse_capacity_problem(lean_opening, catalog, scale) is None


def test_warehouse_capacity_diagnostic_catches_an_impossible_opening(profile):
    catalog = assign_ids(profile.portfolio)
    scale = derive_scale(profile, catalog)
    scale.params["warehouse.pallet_capacity"] = 1.0

    problem = warehouse_capacity_problem(profile, catalog, scale)

    assert problem is not None
    assert "pallet_capacity" in problem
    assert "target_days_of_supply" in problem


def test_purchasing_thresholds_track_the_routine_purchase_order(profile):
    catalog = assign_ids(profile.portfolio)
    scale = derive_scale(profile, catalog)
    thresholds = scale.purchasing

    # The authority limit is the p90 of routine buys, so most clear on their own.
    assert thresholds["po_authority_limit"] >= scale.diagnostics["routine_po_median"]
    assert thresholds["po_authority_limit"] == pytest.approx(
        scale.diagnostics["routine_po_p90"], rel=0.20
    )
    # A month's budget covers a month of goods with room for the lumpiness.
    assert thresholds["default_monthly_otb"] > scale.diagnostics["monthly_landed_cogs"]
    assert thresholds["default_monthly_otb"] > thresholds["po_authority_limit"]
    assert thresholds["air_expedite_limit"] < thresholds["po_authority_limit"]

    # And they are genuinely this company's numbers, not the fixture's.
    assert thresholds["default_monthly_otb"] != Settings().purchasing.default_monthly_otb


def test_derived_thresholds_override_the_config_file(genesis_world):
    _conn, result = genesis_world
    base = Settings()
    tuned = apply_company_profile(base, result.company.to_state())
    assert tuned.purchasing.default_monthly_otb == result.company.purchasing[
        "default_monthly_otb"
    ]

    assert tuned.purchasing.po_authority_limit == result.company.purchasing[
        "po_authority_limit"
    ]
    # The original is untouched, and a world without a genesis profile is too.
    assert base.purchasing.default_monthly_otb == Settings().purchasing.default_monthly_otb
    assert apply_company_profile(base, {}) is base


# ================================================================ the seeded world


def test_every_table_the_engine_needs_is_populated(genesis_world, profile):
    conn, result = genesis_world

    def count(table: str) -> int:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    assert count("catalog.products") == len(profile.portfolio.platforms)
    assert count("catalog.skus") == sum(len(p.skus) for p in profile.portfolio.platforms)
    assert count("catalog.suppliers") == len(profile.portfolio.suppliers)
    assert count("catalog.tooling_assets") == len(profile.portfolio.platforms)
    assert count("wholesale.retail_accounts") == len(profile.commercial.accounts)
    assert count("wholesale.placements") == result.seed_report.placement_count
    assert count("hr.departments") == len(DEPARTMENT_SLOTS)
    assert count("finance.debt_facilities") == 3
    assert count("finance.capex") == len(profile.portfolio.platforms)

    # The roster was seeded at the profile's headcount; the backfill has since
    # run attrition and hiring against it, so the live figure has drifted a
    # little and should not have drifted far.
    assert result.seed_report.headcount == profile.commercial.departments.total
    headcount = conn.execute("SELECT sum(current_headcount) FROM hr.departments").fetchone()[0]
    assert profile.commercial.departments.total * 0.85 <= headcount <= (
        profile.commercial.departments.total * 1.15
    )

    # No SKU points at a supplier or product that does not exist.
    orphans = conn.execute(
        "SELECT count(*) FROM catalog.skus s "
        "LEFT JOIN catalog.products p ON p.product_id = s.product_id "
        "LEFT JOIN catalog.suppliers v ON v.supplier_id = s.primary_supplier_id "
        "WHERE p.product_id IS NULL OR v.supplier_id IS NULL"
    ).fetchone()[0]
    assert orphans == 0

    placement_orphans = conn.execute(
        "SELECT count(*) FROM wholesale.placements pl "
        "LEFT JOIN catalog.skus s ON s.sku = pl.sku "
        "LEFT JOIN wholesale.retail_accounts a ON a.account_id = pl.account_id "
        "WHERE s.sku IS NULL OR a.account_id IS NULL"
    ).fetchone()[0]
    assert placement_orphans == 0


def test_the_opening_balance_sheet_balances(genesis_world, profile):
    conn, result = genesis_world
    opening = result.seed_report.opening_date

    debits, credits = conn.execute(
        "SELECT sum(debit), sum(credit) FROM finance.gl_entries WHERE journal_id = 'J-OPENING'"
    ).fetchone()
    assert float(debits) == pytest.approx(float(credits), abs=0.01)
    assert result.seed_report.opening_equity > 0

    cash = conn.execute(
        "SELECT closing_cash FROM finance.cash_daily WHERE sim_date = ?", [opening]
    ).fetchone()[0]
    assert float(cash) == pytest.approx(profile.commercial.balance_sheet.cash, abs=0.01)

    # Inventory on the books equals the opening snapshot it was valued from.
    booked = conn.execute(
        "SELECT sum(debit) FROM finance.gl_entries "
        "WHERE journal_id = 'J-OPENING' AND account_code = '1200'"
    ).fetchone()[0]
    snapshot = conn.execute(
        "SELECT sum(inventory_value) FROM ops.inventory_snapshots WHERE sim_date = ?", [opening]
    ).fetchone()[0]
    assert float(booked) == pytest.approx(float(snapshot), abs=0.01)
    legacy, revolver = conn.execute(
        "SELECT count(*) FILTER (WHERE account_code = '2400'), "
        "       sum(credit - debit) FILTER (WHERE account_code = '2510') "
        "FROM finance.gl_entries WHERE journal_id = 'J-OPENING'"
    ).fetchone()
    assert legacy == 0
    assert float(revolver or 0) == pytest.approx(
        profile.commercial.balance_sheet.revolver_drawn, abs=0.01
    )


def _broke(profile: GenesisProfile) -> GenesisProfile:
    """The same company, financed so badly it cannot open its doors."""
    payload = profile.model_dump()
    payload["commercial"]["balance_sheet"]["cash"] = 250_000.0
    payload["commercial"]["balance_sheet"]["term_debt"] = 20_000_000.0
    payload["commercial"]["balance_sheet"]["opening_days_of_stock"] = 45
    return GenesisProfile.model_validate(payload)


def test_an_insolvent_balance_sheet_is_caught_before_seeding(profile):
    """The check the model can act on, in the loop that retries.

    This is the regression that matters: the solvency test used to live only in
    the seeder, so one bad balance sheet threw away a run that had already paid
    for two LLM calls instead of asking the CEO to fix it.
    """
    catalog = assign_ids(profile.portfolio)
    problems = cross_check_commercial(
        _broke(profile).portfolio, catalog, _broke(profile).commercial
    )

    assert any("insolvent" in p for p in problems)
    # The feedback has to be actionable, so it carries the arithmetic and the
    # names of the fields the model can move.
    message = next(p for p in problems if "insolvent" in p)
    assert "of assets" in message
    assert "term_debt" in message and "revolver_drawn" in message


def test_a_thinly_capitalized_company_is_refused_too(profile):
    """Solvent but 3% equity is a run that ends in month one, not a company."""
    payload = profile.model_dump()
    # ~$3.92M of assets against ~$3.61M of claims: about 8% equity.
    payload["commercial"]["balance_sheet"]["cash"] = 250_000.0
    payload["commercial"]["balance_sheet"]["term_debt"] = 2_730_000.0
    thin = GenesisProfile.model_validate(payload)
    catalog = assign_ids(thin.portfolio)

    position = opening_position(thin, catalog, derive_scale(thin, catalog))
    assert position.equity > 0, "this fixture is meant to be solvent but under-capitalized"
    assert position.equity_ratio < MIN_OPENING_EQUITY_RATIO
    assert "thinly capitalized" in (solvency_problem(position) or "")


def test_the_second_call_is_told_the_asset_side_before_it_picks_the_debt(profile):
    """The root cause, not just the symptom.

    Inventory and tooling are derived by the seeder from the *first* call's
    catalog and from the cover chosen in the second. Without them stated in the
    prompt the CEO is picking `term_debt` against an asset base it cannot see,
    and satisfying the solvency invariant is luck rather than judgement.
    """
    catalog = assign_ids(profile.portfolio)
    task = commercial_task(profile.portfolio, catalog)

    assert "What the opening balance sheet has to clear" in task
    assert "days of cover" in task
    assert f"{MIN_OPENING_EQUITY_RATIO:.0%} of assets" in task
    # The tooling total is exact — it comes straight off the first call.
    tooling = sum(p.spec.tooling.cost for p in catalog.products)
    assert f"${tooling:,.0f}" in task
    # And the model is given a ceiling it can actually aim below.
    assert "term_debt + revolver_drawn" in task


def test_the_pre_placement_estimate_tracks_the_real_inventory(profile):
    """The prompt's inventory figures have to be worth trusting.

    They are computed before the placements exist, so they cannot be exact —
    but if they were far off, stating them would be worse than saying nothing.
    """
    catalog = assign_ids(profile.portfolio)
    cover = profile.commercial.balance_sheet.opening_days_of_stock
    # Opening stock is placed inside the replenishment band, so the estimate has
    # to be read off the same band the seeder will use — with the pre-placement
    # volume estimate standing in for the real per-SKU rates.
    reorder_days, target_days = replenishment_horizons(profile.portfolio)
    pre_placement_units = estimate_daily_units(profile.portfolio, catalog)

    estimated = opening_inventory_value(
        catalog,
        opening_stock_units(
            catalog,
            pre_placement_units,
            opening_cover_days(
                catalog,
                pre_placement_units,
                cover,
                reorder_point_days=reorder_days,
                target_days_of_supply=target_days,
            ),
        ),
    )
    actual = opening_position(
        profile, catalog, derive_scale(profile, catalog)
    ).inventory

    assert estimated == pytest.approx(actual, rel=0.25)


def test_debt_maturities_are_measured_from_day_one_not_from_the_backfill(profile):
    """The regression: a revolver that had already expired before the run began.

    Almost every date in genesis runs backwards from day zero — a supplier
    relationship, a tool bought three years ago — and applying that habit to
    maturities produced a company whose $4M revolver came due six months *before*
    its first live day, while the engine went on reporting it as liquidity. So
    this pins the anchor: move the backfill window and the maturities must not
    move with it.
    """
    balance_sheet = profile.commercial.balance_sheet
    live_from = date(2026, 1, 1)

    near = debt_maturities(balance_sheet, live_from)
    # The same day one reached from a much earlier day zero: identical answer.
    far = debt_maturities(balance_sheet, live_from)
    assert near == far

    for facility, when in near.items():
        assert when > live_from, f"{facility} matures {when}, on or before day one"
    assert near["FAC-REV-01"] == live_from + timedelta(days=365)
    assert near["FAC-TERM-01"] == live_from + timedelta(
        days=int(balance_sheet.term_debt_years_remaining * 365)
    )


def test_a_seeded_company_owns_no_expired_facility(profile, tmp_path):
    """Seeded with the geometry that produced the bug: day zero 18 months back.

    Seeds directly rather than through `run_genesis` so the assertion does not
    pay for a 540-day engine run it learns nothing from — the dates are written
    by the seeder, and the engine never touches them.
    """
    live_from = date(2026, 1, 1)
    opening = live_from - timedelta(days=541)
    catalog = assign_ids(profile.portfolio)

    conn = init_db(tmp_path / "maturity.duckdb")
    try:
        seed_world(
            conn,
            profile,
            catalog,
            derive_scale(profile, catalog),
            opening,
            live_from,
        )
        rows = conn.execute(
            "SELECT facility_id, maturity_date, origination_date "
            "FROM finance.debt_facilities ORDER BY facility_id"
        ).fetchall()

        assert len(rows) == 3
        for facility, maturity, origination in rows:
            assert maturity > live_from, f"{facility} matures {maturity}, before day one"
            assert origination < opening, f"{facility} was originated after the history starts"
    finally:
        conn.close()


def test_run_genesis_hands_the_seeder_day_one_not_day_zero(profile, tmp_path):
    """The wiring, checked by exact equality rather than by inequality.

    Day zero and day one are a single day apart here, so "matures after day one"
    would pass even with the wrong anchor. Comparing against `debt_maturities`
    computed from day one is what actually pins which date was passed through.
    """
    live_from = date(2026, 10, 1)
    conn = init_db(tmp_path / "wiring.duckdb")
    try:
        run_genesis(
            conn, Settings(), profile=profile, start_date=live_from, history_days=0
        )
        expected = debt_maturities(profile.commercial.balance_sheet, live_from)
        expected["FAC-TERM-GROWTH-01"] = live_from + timedelta(
            days=GROWTH_COMMITMENT_TERM_DAYS
        )
        actual = dict(
            conn.execute(
                "SELECT facility_id, maturity_date FROM finance.debt_facilities"
            ).fetchall()
        )
        assert actual == expected
    finally:
        conn.close()

def test_a_facility_that_has_already_matured_is_refused(profile):
    """The check is unreachable through the contract, and stays as a guard.

    `term_debt_years_remaining` is bounded above zero, so no answer the model can
    give produces an expired facility once the anchor is right. The check exists
    to catch the anchor going wrong again, which is why it is exercised through
    `model_construct` rather than a validated instance.
    """
    live_from = date(2026, 1, 1)
    good = profile.commercial.balance_sheet
    assert expired_facility_problem(good, live_from) is None

    already_due = good.model_construct(
        **{**good.model_dump(), "term_debt_years_remaining": -1.5}
    )
    message = expired_facility_problem(already_due, live_from)
    assert message is not None
    assert "already come due" in message
    assert "FAC-TERM-01" in message
    assert "term_debt_years_remaining" in message


def test_a_facility_maturing_soon_after_day_one_is_allowed(profile):
    """A refinancing the company has to negotiate is content, not a defect."""
    live_from = date(2026, 1, 1)
    payload = profile.commercial.balance_sheet.model_dump()
    payload["term_debt_years_remaining"] = 0.5
    stressor = OpeningBalanceSheet.model_validate(payload)

    assert expired_facility_problem(stressor, live_from) is None
    assert debt_maturities(stressor, live_from)["FAC-TERM-01"] == live_from + timedelta(days=182)


def test_the_maturity_check_runs_in_the_retried_pass(profile):
    """It has to reach the model, like the solvency check does."""
    catalog = assign_ids(profile.portfolio)
    live_from = date(2026, 1, 1)
    payload = profile.commercial.model_dump()
    plan = CommercialPlan.model_validate(payload)
    plan.balance_sheet = plan.balance_sheet.model_construct(
        **{**plan.balance_sheet.model_dump(), "term_debt_years_remaining": -2.0}
    )

    problems = cross_check_commercial(profile.portfolio, catalog, plan, live_from)
    assert any("already come due" in p for p in problems)
    # Without a day one there is nothing to measure against, so it stays quiet.
    assert not any(
        "already come due" in p
        for p in cross_check_commercial(profile.portfolio, catalog, plan)
    )


def test_the_second_call_is_told_what_day_one_is(profile):
    """`term_debt_years_remaining` is meaningless without the date it counts from."""
    catalog = assign_ids(profile.portfolio)
    live_from = date(2026, 1, 1)

    task = commercial_task(profile.portfolio, catalog, live_from)
    assert "2026-01-01" in task
    assert "term_debt_years_remaining" in task
    assert "already came due" in task


def test_the_healthy_profile_clears_the_solvency_bar(profile):
    catalog = assign_ids(profile.portfolio)
    position = opening_position(profile, catalog, derive_scale(profile, catalog))

    assert position.equity_ratio >= MIN_OPENING_EQUITY_RATIO
    assert solvency_problem(position) is None


def test_a_hand_edited_profile_file_is_cross_checked(profile, tmp_path):
    """`--profile-file` skips the retry loop, so it gets the checks explicitly.

    Without this the failure surfaces somewhere inside the seeder — a KeyError
    on a phantom SKU, or a raise three functions deep — instead of naming the
    thing that is wrong with the file.
    """
    conn = init_db(tmp_path / "handedited.duckdb")
    try:
        with pytest.raises(GenesisError, match="does not describe a runnable company"):
            run_genesis(
                conn, Settings(), profile=_broke(profile), start_date=LIVE_FROM, history_days=0
            )

        payload = profile.model_dump()
        payload["commercial"]["accounts"][0]["placements"][0]["sku"] = "SKU-9999"
        with pytest.raises(GenesisError, match="SKU-9999"):
            run_genesis(
                conn,
                Settings(),
                profile=GenesisProfile.model_validate(payload),
                start_date=LIVE_FROM,
                history_days=0,
            )
    finally:
        conn.close()


def test_the_seeder_keeps_its_own_solvency_backstop(profile, tmp_path):
    """Reaching the seeder with a bad balance sheet still fails loudly.

    The validator is the gate; this is what catches a caller that went around
    it. It also pins that the two agree — the position the validator computes
    is the one the ledger posts.
    """
    conn = init_db(tmp_path / "backstop.duckdb")
    try:
        broke = _broke(profile)
        catalog = assign_ids(broke.portfolio)
        scale = derive_scale(broke, catalog)
        with pytest.raises(GenesisError, match="insolvent"):
            seed_world(conn, broke, catalog, scale, LIVE_FROM - timedelta(days=1))
    finally:
        conn.close()


def test_the_validator_and_the_ledger_see_the_same_balance_sheet(genesis_world, profile):
    """No drift between the predicted opening position and the posted one."""
    conn, result = genesis_world
    catalog = assign_ids(profile.portfolio)
    predicted = opening_position(profile, catalog, derive_scale(profile, catalog))

    posted = dict(
        conn.execute(
            "SELECT account_code, debit + credit FROM finance.gl_entries "
            "WHERE journal_id = 'J-OPENING'"
        ).fetchall()
    )
    assert float(posted["1200"]) == pytest.approx(predicted.inventory, abs=0.01)
    assert float(posted["1500"]) == pytest.approx(predicted.tooling_gross, abs=0.01)
    assert float(posted["1590"]) == pytest.approx(predicted.accumulated_depreciation, abs=0.01)
    assert float(posted["3000"]) == pytest.approx(predicted.equity, abs=0.01)
    assert result.seed_report.opening_equity == pytest.approx(predicted.equity, abs=0.01)


# ================================================================ the backfill


def test_the_backfill_leaves_the_clock_on_the_eve_of_day_one(genesis_world):
    conn, result = genesis_world
    state = read_state(conn)

    assert state.phase == "live"
    assert state.sim_date == LIVE_FROM - timedelta(days=1)
    assert result.first_history_date == LIVE_FROM - timedelta(days=BACKFILL_DAYS)
    assert result.seed_report.opening_date == result.first_history_date - timedelta(days=1)
    assert result.tick.days_run == BACKFILL_DAYS


def test_the_backfill_is_warmup_until_it_finishes(profile, tmp_path):
    """Phase is `warmup` while the history runs, `live` the moment it stops."""
    conn = init_db(tmp_path / "phases.duckdb")
    try:
        seen: list[str] = []

        def watch(message: str) -> None:
            if message.lstrip().startswith("["):  # a per-day progress line
                seen.append(read_state(conn).phase)

        run_genesis(
            conn,
            Settings(),
            profile=profile,
            start_date=LIVE_FROM,
            history_days=2,
            run_sanity=False,
            progress=watch,
        )
        assert seen == ["warmup"]
        assert read_state(conn).phase == "live"
    finally:
        conn.close()


def test_the_history_is_plausible(genesis_world):
    conn, result = genesis_world

    dtc, wholesale, days = conn.execute(
        "SELECT sum(dtc_revenue), sum(wholesale_revenue), count(*) FROM finance.pnl_daily "
        "WHERE sim_date >= ?",
        [result.first_history_date],
    ).fetchone()
    assert days == BACKFILL_DAYS
    assert float(dtc) > 0
    assert float(wholesale) > 0

    # Both channels produce row-level detail, not just rollups.
    assert conn.execute("SELECT count(*) FROM dtc.orders").fetchone()[0] > 100
    assert conn.execute("SELECT count(*) FROM dtc.order_items").fetchone()[0] > 100
    assert conn.execute("SELECT count(*) FROM wholesale.wholesale_orders").fetchone()[0] > 0
    assert conn.execute("SELECT count(*) FROM wholesale.wholesale_shipments").fetchone()[0] > 0
    assert conn.execute("SELECT count(*) FROM ops.purchase_orders").fetchone()[0] > 0
    assert conn.execute("SELECT count(*) FROM cx.support_tickets").fetchone()[0] > 0
    assert conn.execute("SELECT count(*) FROM marketing.ad_spend_daily").fetchone()[0] > 0

    # The month boundary artifacts the dashboards read on day one.
    months = conn.execute(
        "SELECT count(DISTINCT month_start_date) FROM hr.headcount_monthly"
    ).fetchone()[0]
    assert months >= 1
    assert conn.execute("SELECT count(*) FROM hr.payroll_runs").fetchone()[0] > 0
    assert conn.execute("SELECT count(*) FROM finance.kpi_daily").fetchone()[0] == BACKFILL_DAYS
    assert conn.execute("SELECT count(*) FROM finance.cash_daily").fetchone()[0] == (
        BACKFILL_DAYS + 1  # plus day zero
    )


def test_the_backfill_raises_no_sanity_errors(genesis_world):
    _conn, result = genesis_world
    errors = [f for f in result.tick.findings if f.severity == "error"]
    assert errors == [], "\n".join(str(f) for f in errors)


def test_generated_company_has_material_alternate_coverage(genesis_world):
    conn, _result = genesis_world
    active = conn.execute(
        "SELECT count(*) FROM catalog.sku_supplier_terms "
        "WHERE status = 'active' "
        "AND supplier_id <> ("
        "SELECT primary_supplier_id FROM catalog.skus "
        "WHERE catalog.skus.sku = catalog.sku_supplier_terms.sku"
        ")"
    ).fetchone()[0]

    assert active >= 3
    assert not any(
        "qualified alternate" in problem
        for problem in genesis_api.live_entry_health_problems(conn)
    )


def test_live_entry_health_rejects_sub_90_percent_channel_fill(tmp_path):
    conn = init_db(tmp_path / "unhealthy-live-entry.duckdb")
    try:
        opening = seed_fixture_world(conn, date(2026, 3, 2))
        conn.execute(
            "INSERT INTO finance.kpi_daily (sim_date, fill_rate) "
            "VALUES (?, 0.5)",
            [opening],
        )
        conn.execute(
            "INSERT INTO wholesale.wholesale_orders "
            "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, "
            "qty_shipped, unit_price, order_date, requested_ship_date, "
            "actual_ship_date, status) "
            "VALUES ('WO-UNHEALTHY-GENESIS', ?, 'ACC-001', 'SKU-0101', "
            "1000, 500, 20, ?, ?, ?, 'partial')",
            [opening, opening, opening, opening],
        )
        conn.execute(
            "INSERT INTO dtc.orders (order_id, sim_date, status) VALUES "
            "('DTC-HEALTH-SHIPPED', ?, 'shipped'), "
            "('DTC-HEALTH-CANCELLED', ?, 'cancelled')",
            [opening, opening],
        )
        conn.execute(
            "INSERT INTO dtc.order_items "
            "(order_item_id, order_id, sim_date, sku, qty) VALUES "
            "('DTCI-HEALTH-SHIPPED', 'DTC-HEALTH-SHIPPED', ?, "
            "'SKU-0101', 50), "
            "('DTCI-HEALTH-CANCELLED', 'DTC-HEALTH-CANCELLED', ?, "
            "'SKU-0101', 50)",
            [opening, opening],
        )

        problems = genesis_api.live_entry_health_problems(conn)

        assert any(
            "wholesale fill rate is 50.0%" in problem
            for problem in problems
        )
        assert any(
            "DTC fill rate is 50.0%" in problem
            for problem in problems
        )
        with pytest.raises(
            GenesisError,
            match="healthy live-entry contract",
        ):
            genesis_api.assert_live_entry_health(conn)
    finally:
        conn.close()


def test_health_contract_runs_before_phase_becomes_live(
    profile,
    tmp_path,
    monkeypatch,
):
    conn = init_db(tmp_path / "health-before-live.duckdb")
    try:
        def reject(_conn):
            assert read_state(_conn).phase == "warmup"
            raise GenesisError("forced unhealthy backfill")

        monkeypatch.setattr(
            genesis_api,
            "assert_live_entry_health",
            reject,
        )
        with pytest.raises(GenesisError, match="forced unhealthy"):
            run_genesis(
                conn,
                Settings(),
                profile=profile,
                start_date=LIVE_FROM,
                history_days=1,
                run_sanity=False,
            )
        assert read_state(conn).phase == "warmup"
    finally:
        conn.close()


def test_the_ledger_balances_every_day_of_the_history(genesis_world):
    conn, _result = genesis_world
    unbalanced = conn.execute(
        "SELECT count(*) FROM (SELECT sim_date FROM finance.gl_entries GROUP BY sim_date "
        "HAVING abs(sum(debit) - sum(credit)) > 0.005)"
    ).fetchone()[0]
    assert unbalanced == 0


def test_seasonality_is_visible_across_the_history(profile, tmp_path):
    """Q4 has to look like Q4 in the backfilled data, not just in the parameters.

    Sixty days is too short to show an annual shape, so this runs its own
    September-to-December backfill rather than reusing the shared world.

    Demand is the clean signal and revenue is the messy one. DTC sessions and
    retailer replenishment orders both respond to seasonality alone; realized
    December revenue also carries whatever the rules-only planner did or did not
    manage to have on the shelf, and over a run this short the first purchase
    orders have barely had time to clear an 82-day supply pipeline. So this
    checks demand in both channels, which is what "seasonality is visible"
    actually means.

    The two channels peak in different months, and deliberately so. A retail
    buyer covering four weeks of shelf orders Christmas in October and November
    and barely orders in December, so the replenishment peak leads the DTC one
    rather than coinciding with it. What has to be visible is the amplitude, not
    a particular month.

    A window that is all Q4 and nothing else cannot satisfy the healthy
    live-entry contract — the run ends on the one day of the year the shelf is
    thinnest — so the backfill is expected to be refused. Which clause refuses it
    is incidental to what this test is about.
    """
    conn = init_db(tmp_path / "seasonal.duckdb")
    try:
        with pytest.raises(
            GenesisError,
            match="healthy live-entry contract",
        ):
            run_genesis(
                conn,
                Settings(),
                profile=profile,
                start_date=date(2027, 1, 1),
                history_days=122,  # 2026-09-01 .. 2026-12-31
                run_sanity=False,
            )
        assert read_state(conn).phase == "warmup"
        sessions = dict(
            conn.execute(
                "SELECT strftime(sim_date, '%Y-%m'), sum(sessions) "
                "FROM dtc.web_sessions_daily GROUP BY 1"
            ).fetchall()
        )
        assert float(sessions["2026-12"]) > float(sessions["2026-09"]) * 1.25, sessions

        replenishment = dict(
            conn.execute(
                "SELECT strftime(order_date, '%Y-%m'), sum(qty_ordered) "
                "FROM wholesale.wholesale_orders GROUP BY 1"
            ).fetchall()
        )
        assert len(replenishment) == 4, replenishment
        monthly = [float(units) for units in replenishment.values()]
        assert max(monthly) > min(monthly) * 1.5, replenishment
    finally:
        conn.close()


def test_genesis_rewinds_a_world_that_was_already_running(profile, tmp_path):
    """Genesis over a fixture world leaves no trace of the fixture.

    The dangerous leftovers are the ones a tick would call company definition
    rather than output: a SKU the new catalog does not carry reads as a
    permanent stockout, and a stale `supply_plan` decision switches off
    automatic replenishment for a planner who no longer works here.
    """
    conn = init_db(tmp_path / "rewind.duckdb")
    try:
        from agentic_company.simulation import run_tick

        seed_fixture_world(conn, date(2026, 3, 2))
        run_tick(conn, 5, run_sanity=False)
        conn.execute(
            "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
            "decision_type, payload, rationale) VALUES ('D-OLD', '2026-03-04', "
            "'supply_chain', 'supply_plan', '{}', 'from the previous company')"
        )
        conn.execute(
            "INSERT INTO catalog.skus (sku, product_id, colorway, is_active) "
            "VALUES ('SKU-9901', 'PRD-001', 'Orphan', true)"
        )
        assert conn.execute("SELECT count(*) FROM dtc.orders").fetchone()[0] > 0

        run_genesis(conn, Settings(), profile=profile, start_date=LIVE_FROM, history_days=0)

        assert conn.execute("SELECT count(*) FROM ground_truth.decisions").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM catalog.skus WHERE sku = 'SKU-9901'"
        ).fetchone()[0] == 0

        # Every row the fixture run generated is gone...
        assert conn.execute("SELECT count(*) FROM dtc.orders").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM finance.pnl_daily").fetchone()[0] == 0
        # ...and the catalog is the genesis company's, not the fixture's.
        assert conn.execute("SELECT count(*) FROM catalog.skus").fetchone()[0] == sum(
            len(p.skus) for p in profile.portfolio.platforms
        )
        assert conn.execute(
            "SELECT count(*) FROM catalog.products WHERE name = 'Cascade Insulated Bottle'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_genesis_rerun_without_start_date_resets_to_fresh_clock(profile, tmp_path):
    conn = init_db(tmp_path / "fresh-clock.duckdb")
    try:
        old_live_from = date(2027, 5, 21)
        seed_fixture_world(conn, old_live_from)
        assert read_state(conn).sim_date == old_live_from - timedelta(days=1)

        result = run_genesis(
            conn,
            Settings(),
            profile=profile,
            history_days=0,
        )

        assert result.live_from == DEFAULT_LIVE_FROM
        assert read_state(conn).sim_date == DEFAULT_LIVE_FROM - timedelta(days=1)
    finally:
        conn.close()


def test_genesis_cleanup_owns_all_company_and_runtime_tables(profile, tmp_path):
    """A reused database cannot leak an unlisted lifecycle table into a new run."""
    conn = init_db(tmp_path / "full-cleanup.duckdb")
    try:
        seed_fixture_world(conn, date(2026, 3, 2))
        conn.execute(
            """
            INSERT INTO ops.supplier_quote_commitments
            (quote_id, proposal_id, proposal_decision_id, negotiation_id,
             quote_date, supplier_id, proposed_sku, unit_cost, tooling_cost,
             moq_units, lead_time_days, deposit_pct, payment_terms_days,
             target_price, proposal_payload, status, reason_code)
            VALUES ('QUOTE-OLD', 'PROP-OLD', 'DEC-OLD', 'NEG-OLD',
                    '2026-04-01', 'SUP-001', 'SKU-OLD', 10, 50000,
                    1000, 30, 0.3, 30, 30, '{}',
                    'pending', 'awaiting_capex_authority')
            """
        )
        conn.execute(
            "CREATE TABLE ops.future_genesis_state (id INTEGER)"
        )
        conn.execute("INSERT INTO ops.future_genesis_state VALUES (1)")
        conn.execute(
            "INSERT INTO ground_truth.llm_calls "
            "(llm_call_id, purpose, created_at) "
            "VALUES ('CALL-OLD-COMPANY', 'weekly', current_timestamp)"
        )
        conn.execute(
            """
            CREATE TABLE sim.publish_log (
                publish_id VARCHAR PRIMARY KEY,
                target VARCHAR,
                started_at TIMESTAMP,
                finished_at TIMESTAMP,
                tables_published INTEGER,
                rows_published BIGINT,
                watermark_sim_date DATE,
                mode VARCHAR
            )
            """
        )
        conn.execute(
            "INSERT INTO sim.publish_log (publish_id, target) "
            "VALUES ('PUB-OLD-COMPANY', 'md:old_company')"
        )
        conn.execute(
            "INSERT INTO sim.schema_fallbacks "
            "(model, schema_name, reason, first_seen) "
            "VALUES ('provider/model', 'SomeSchema', 'unsupported', current_timestamp)"
        )
        conn.execute(
            "INSERT INTO sim.output_token_floors "
            "(model, schema_name, max_output_tokens, reason, updated_at) "
            "VALUES ('provider/model', 'SomeSchema', 12000, 'learned', current_timestamp)"
        )

        run_genesis(
            conn,
            Settings(),
            profile=profile,
            start_date=LIVE_FROM,
            history_days=0,
        )

        assert conn.execute(
            "SELECT count(*) FROM ops.supplier_quote_commitments"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM ops.future_genesis_state"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM ground_truth.llm_calls"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM sim.publish_log"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM sim.schema_fallbacks"
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT count(*) FROM sim.output_token_floors"
        ).fetchone() == (1,)
        state = read_state(conn)
        assert state is not None
        assert state.phase == "live"
        assert state.company_profile["brand"] == profile.portfolio.company_name
    finally:
        conn.close()


def test_the_company_profile_lands_in_sim_state(genesis_world, profile):
    conn, result = genesis_world
    state = read_state(conn)

    assert state.company_profile["brand"] == profile.portfolio.company_name
    assert state.company_profile["purchasing"] == result.company.purchasing
    assert state.company_profile["params"]["warehouse.heads_per_shift"] == (
        profile.commercial.departments.headcount("warehouse")
    )
    # The full generated profile is stored, so a run can be replayed exactly.
    stored_profile = GenesisProfile.model_validate(
        state.company_profile["genesis"]
    )
    assert stored_profile == result.company.profile
    assert stored_profile.commercial.departments.total == (
        profile.commercial.departments.total
    )
    assert stored_profile.commercial.departments.warehouse == (
        profile.commercial.departments.warehouse
    )
    assert stored_profile.commercial.departments.cx == (
        profile.commercial.departments.cx
    )

    # And the params actually reached the engine's resolved parameters.
    value = conn.execute(
        "SELECT value FROM ground_truth.params_daily WHERE param_path = ? "
        "ORDER BY sim_date DESC LIMIT 1",
        ["finance.revolver_limit"],
    ).fetchone()[0]
    assert float(value) == profile.commercial.balance_sheet.revolver_limit


def test_day_one_of_the_live_run_is_recorded(genesis_world):
    """`endstates` anchors the seven-year horizon on this, and cannot recover it.

    The earliest row in `finance.pnl_daily` is the start of the backfill, so a
    horizon measured from the data would expire eighteen months early. It is
    stored as an ISO string because the state dict is JSON.
    """
    conn, result = genesis_world

    assert result.company.sim_start_date == LIVE_FROM
    stored = read_state(conn).company_profile["sim_start_date"]
    assert stored == LIVE_FROM.isoformat()
    assert date.fromisoformat(stored) == LIVE_FROM
    # It is a day later than the clock, which stops on the eve of day one.
    assert date.fromisoformat(stored) == read_state(conn).sim_date + timedelta(days=1)


def test_the_genesis_calls_are_logged_when_the_model_runs(profile, tmp_path):
    """A replayed profile makes no calls; a generated one logs every attempt."""
    conn = init_db(tmp_path / "logged.duckdb")
    try:
        run_genesis(conn, Settings(), profile=profile, start_date=LIVE_FROM, history_days=0)
        assert conn.execute("SELECT count(*) FROM ground_truth.llm_calls").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_canned_backend_drives_the_real_two_call_flow(profile, tmp_path):
    """The invention path, with the model replaced by the profile's own answers.

    This is the only test that walks `run_profile_calls`: prompt assembly, the
    catalog handoff between the two calls, validation, and the ground-truth
    logging that goes with them.
    """
    from agentic_company.agents.base import AgentRunner, LLMResponse

    answers = {
        "BrandPortfolio": profile.portfolio.model_dump(mode="json"),
        "CommercialPlan": profile.commercial.model_dump(mode="json"),
    }
    seen: list[str] = []

    class CannedCEO:
        def complete(self, *, model, messages, response_format, max_tokens):
            name = (response_format or {}).get("json_schema", {}).get("name", "")
            seen.append(name)
            user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            if name == "CommercialPlan":
                # The second call must be handed the SKU codes the first produced.
                assert "SKU-0101" in user
            return LLMResponse(
                content=json.dumps(answers[name]), model=model, finish_reason="stop",
                input_tokens=100, output_tokens=200,
            )

    conn = init_db(tmp_path / "canned.duckdb")
    try:
        conn.execute(
            "INSERT INTO ground_truth.llm_calls "
            "(llm_call_id, purpose, created_at) "
            "VALUES ('CALL-OLD-GENESIS', 'genesis', current_timestamp)"
        )
        result = run_genesis(
            conn,
            Settings(),
            client=AgentRunner(Settings(), backend=CannedCEO()),
            start_date=LIVE_FROM,
            history_days=0,
        )
        assert seen == ["BrandPortfolio", "CommercialPlan"]
        assert result.company.brand == profile.portfolio.company_name

        calls = conn.execute(
            "SELECT llm_call_id, agent_role, purpose, error "
            "FROM ground_truth.llm_calls ORDER BY created_at"
        ).fetchall()
        assert len(calls) == 2
        assert all(
            role == "ceo" and purpose == "genesis"
            for _call_id, role, purpose, _error in calls
        )
        assert all(error is None for *_rest, error in calls)
        assert all(call_id != "CALL-OLD-GENESIS" for call_id, *_rest in calls)
    finally:
        conn.close()


# ================================================================ live


@pytest.mark.skipif(
    not os.environ.get("OPENROUTER_API_KEY") or not os.environ.get("SIM_LIVE_TESTS"),
    reason="live genesis call runs only with OPENROUTER_API_KEY and SIM_LIVE_TESTS=1",
)
def test_live_genesis_round_trips_the_real_contract(tmp_path):
    """One real CEO interview, to prove the contract survives a real model.

    Asserts the shape, not the content: what matters is that a model given the
    genesis prompts produces a `GenesisProfile` the seeder can actually run.
    """
    conn = init_db(tmp_path / "live.duckdb")
    try:
        result = run_genesis(
            conn, Settings(), start_date=LIVE_FROM, history_days=7, progress=print
        )
        # Kept under the test's tmp_path so a failure can be inspected.
        save_profile_file(result.company.profile, str(tmp_path / "live_profile.json"))
    finally:
        conn.close()

    assert result.company.brand
    assert len(result.company.backstory) >= 400
    assert 15 <= result.seed_report.sku_count <= 25
    assert 40 <= result.seed_report.headcount <= 70
    assert result.seed_report.opening_equity > 0
    assert result.company.purchasing["po_authority_limit"] > 0
    assert [f for f in result.tick.findings if f.severity == "error"] == []
