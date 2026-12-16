"""Deterministic opening staffing for the published backoffice load model."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from agentic_company.agents.personas import persona_for
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine.params import default_params
from agentic_company.genesis import (
    assign_ids,
    derive_opening_department_plan,
    derive_scale,
    load_profile_file,
    run_genesis,
)
from agentic_company.genesis_scale import opening_backoffice_workloads


pytestmark = pytest.mark.action_surface_acceptance

PROFILE_PATH = Path(__file__).with_name("genesis_profile.json")
LIVE_FROM = date(2026, 10, 1)


def _profile():
    return load_profile_file(str(PROFILE_PATH))


def test_opening_workload_formulas_and_staffing_are_deterministic():
    profile = _profile()
    catalog = assign_ids(profile.portfolio)
    scale = derive_scale(profile, catalog)
    workload = opening_backoffice_workloads(profile, catalog, scale)
    policy = default_params(date(2026, 1, 1)).backoffice
    skus = len(catalog.skus)
    accounts = len(profile.commercial.accounts)
    placements = sum(
        len(account.placements) for account in profile.commercial.accounts
    )
    suppliers = len(catalog.suppliers)

    assert workload["sales"][0] == pytest.approx(
        placements * policy.sales_cell_load
    )
    assert workload["product"][0] == skus
    # The SKU and purchase-order terms are exact. The container term is not one
    # per supplier: an ocean pipeline keeps several shipments per supplier on the
    # water at once, and staffing Supply Chain as though it did not opens the team
    # over 100% utilization, which leaves the release gate no capacity to hand out
    # and starves replenishment. It stays bounded by the catalog, since a SKU
    # cannot have more than one open replenishment container in this model.
    fixed_terms = skus * policy.supply_sku_load + skus * policy.supply_po_load
    containers = (
        workload["supply_chain"][0] - fixed_terms
    ) / policy.supply_container_load
    assert suppliers * 2 < containers <= skus
    expected_finance_admin_fte = (
        policy.finance_revolver_fte
        + policy.finance_term_debt_fte
        + (
            policy.finance_term_debt_fte
            if scale.params["finance.growth_term_debt_target"] > 0
            else 0.0
        )
    )
    assert workload["finance"][0] == pytest.approx(
        skus / 2.5
        + accounts
        + expected_finance_admin_fte * policy.finance_items_per_head_day
    )

    first = derive_opening_department_plan(profile, catalog, scale)
    second = derive_opening_department_plan(profile, catalog, scale)
    original = profile.commercial.departments

    assert first == second
    assert first.total == original.total
    assert first.warehouse == original.warehouse
    assert first.cx == original.cx
    assert 40 <= first.total <= 70
    assert first.marketing == 3
    assert first.sales == 2
    assert first.product == 4
    assert first.supply_chain == 5
    assert first.finance == 6
    assert first.general_admin == 4


def test_low_spend_marketing_no_longer_opens_near_twenty_two_percent():
    profile = _profile()
    low_portfolio = profile.portfolio.model_copy(
        update={
            "target_annual_revenue": 15_000_000.0,
            "dtc_revenue_share": 0.25,
        }
    )
    original_departments = profile.commercial.departments
    low_departments = original_departments.model_copy(
        update={"marketing": 4, "general_admin": 4}
    )
    low_profile = profile.model_copy(
        update={
            "portfolio": low_portfolio,
            "commercial": profile.commercial.model_copy(
                update={"departments": low_departments}
            ),
        }
    )
    catalog = assign_ids(low_profile.portfolio)
    scale = derive_scale(low_profile, catalog)
    workload = opening_backoffice_workloads(low_profile, catalog, scale)
    marketing_workload, per_head = workload["marketing"]
    before = marketing_workload / (low_departments.marketing * per_head)

    adjusted = derive_opening_department_plan(low_profile, catalog, scale)
    after = marketing_workload / (adjusted.marketing * per_head)

    assert before == pytest.approx(0.22, abs=0.04)
    assert adjusted.marketing == 2  # DepartmentPlan's validated minimum.
    assert after >= before * 1.9
    assert adjusted.total == low_departments.total


def test_genesis_applies_adjusted_plan_before_profile_and_seed(tmp_path):
    profile = _profile()
    catalog = assign_ids(profile.portfolio)
    expected = derive_opening_department_plan(
        profile,
        catalog,
        derive_scale(profile, catalog),
    )
    conn = init_db(tmp_path / "genesis-staffing.duckdb")
    try:
        result = run_genesis(
            conn,
            Settings(),
            profile=profile,
            start_date=LIVE_FROM,
            history_days=0,
            run_sanity=False,
        )
        seeded = dict(
            conn.execute(
                "SELECT department_id, current_headcount "
                "FROM hr.departments"
            ).fetchall()
        )
    finally:
        conn.close()

    actual = result.company.profile.commercial.departments
    assert actual == expected
    assert result.seed_report.headcount == profile.commercial.departments.total
    assert seeded["DEPT-WAREHOUSE"] == expected.warehouse
    assert seeded["DEPT-CX"] == expected.cx
    assert seeded["DEPT-MARKETING"] == expected.marketing
    assert seeded["DEPT-GA"] == expected.general_admin


def test_personas_state_real_capacity_and_exemptions():
    assert "CEO and General &" in persona_for("ceo")
    assert "explicitly exempt" in persona_for("ceo")
    assert "active SKUs × active retail accounts" in persona_for("sales")
    assert "active-SKU portfolio" in persona_for("product")
    assert "$50,000 of paid spend" in persona_for("marketing")
    assert "excess PO requests wait" in persona_for("supply_chain")
    assert "AP oldest-first, then AR" in persona_for("finance")
    assert "payroll is deliberately outside this queue" in persona_for("finance")
