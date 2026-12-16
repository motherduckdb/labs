"""Fast contract matrix for every material action-surface category.

These tests do not simulate business physics.  They pin the gate's semantic
contract: each material exception category has at least one typed capability,
an ERP outcome plus next-briefing feedback counts as progress even when the
business action is rejected, and intent without feedback remains unexplained.
The observation detector and real handlers are exercised by the integration
files selected by the deterministic acceptance marker.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta

import pytest

from agentic_company.action_surface_chains import _build_chains
from agentic_company.action_surface_models import Attempt, Observation
from agentic_company.action_surface_observations import (
    DETECTED_EXCEPTION_CATEGORIES,
)


pytestmark = pytest.mark.action_surface_acceptance


WEEKLY = date(2026, 4, 6)
MONTHLY = date(2026, 4, 6)


@dataclass(frozen=True)
class CapabilityCase:
    category: str
    owner: str
    cadence: str
    subject: str
    action_kind: str

    @property
    def first(self) -> date:
        return WEEKLY if self.cadence == "weekly" else MONTHLY

    @property
    def second(self) -> date:
        return self.first + (
            timedelta(days=7)
            if self.cadence == "weekly"
            else timedelta(days=28)
        )


CASES = (
    CapabilityCase("stockout", "supply_chain", "weekly", "SKU-0101", "purchase"),
    CapabilityCase(
        "unfilled_demand",
        "supply_chain",
        "weekly",
        "SKU-0101",
        "explicit_escalation",
    ),
    CapabilityCase(
        "receiving_congestion",
        "warehouse",
        "weekly",
        "main-dock",
        "receiving_priority",
    ),
    CapabilityCase(
        "pallet_capacity",
        "warehouse",
        "weekly",
        "main-warehouse",
        "facility_capacity",
    ),
    CapabilityCase(
        "labor_capacity",
        "warehouse",
        "weekly",
        "main-warehouse",
        "labor_capacity",
    ),
    CapabilityCase(
        "idle_shift_capacity",
        "warehouse",
        "weekly",
        "main-warehouse",
        "labor_capacity",
    ),
    CapabilityCase(
        "backoffice_overload",
        "ceo",
        "monthly",
        "DEPT-FINANCE",
        "headcount",
    ),
    CapabilityCase(
        "payroll_burn_vs_runway",
        "ceo",
        "monthly",
        "company-payroll",
        "headcount_reduction",
    ),
    CapabilityCase(
        "dead_inventory",
        "supply_chain",
        "weekly",
        "SKU-0503",
        "liquidation",
    ),
    CapabilityCase(
        "discontinued_inbound",
        "supply_chain",
        "weekly",
        "SKU-0503",
        "po_cancellation",
    ),
    CapabilityCase(
        "purchase_block",
        "finance",
        "weekly",
        "POR-0001",
        "purchase_denial",
    ),
    CapabilityCase(
        "aggregate_exposure_breach",
        "finance",
        "weekly",
        "POR-EXPOSURE-0001",
        "exposure_override",
    ),
    CapabilityCase(
        "late_arrival_expedite",
        "supply_chain",
        "weekly",
        "POR-LATE-0001",
        "expedite",
    ),
    CapabilityCase(
        "otb_below_moq_with_stockouts",
        "finance",
        "weekly",
        "SKU-0101",
        "recovery_otb",
    ),
    CapabilityCase(
        "liquidity_stress",
        "finance",
        "weekly",
        "company-liquidity",
        "financing",
    ),
    CapabilityCase(
        "ap_stress",
        "finance",
        "weekly",
        "overdue-ap",
        "liquidity_policy",
    ),
    CapabilityCase(
        "supplier_credit_hold",
        "finance",
        "weekly",
        "SUP-001",
        "explicit_escalation",
    ),
    CapabilityCase(
        "single_sourced_sku",
        "supply_chain",
        "weekly",
        "SKU-0101",
        "second_source",
    ),
    CapabilityCase(
        "unhedged_supplier_concentration",
        "supply_chain",
        "weekly",
        "SUP-001",
        "second_source",
    ),
    CapabilityCase(
        "covenant_exposure",
        "finance",
        "weekly",
        "FAC-TERM-01",
        "explicit_escalation",
    ),
    CapabilityCase(
        "wholesale_deterioration",
        "sales",
        "monthly",
        "ACC-001",
        "account_remediation",
    ),
    CapabilityCase(
        "commitment_vs_supply_gap",
        "sales",
        "monthly",
        "ACC-001:SKU-0101",
        "commitment_change",
    ),
    CapabilityCase(
        "material_chargebacks",
        "sales",
        "monthly",
        "ACC-001",
        "account_remediation",
    ),
    CapabilityCase(
        "launch_governance",
        "ceo",
        "monthly",
        "Trail Kettle",
        "launch_rejection",
    ),
    CapabilityCase(
        "launch_underperformance",
        "product",
        "monthly",
        "SKU-NEW1",
        "discontinuation",
    ),
)


def test_detector_category_census_matches_capability_matrix():
    assert {case.category for case in CASES} == DETECTED_EXCEPTION_CATEGORIES


def _observation(case: CapabilityCase, sim_date: date) -> Observation:
    return Observation(
        exception_id=f"{case.category}:{case.subject}",
        sim_date=sim_date,
        category=case.category,
        owner_role=case.owner,
        cadence=case.cadence,
        subject=case.subject,
        materiality=100_000,
        summary=f"material {case.category}",
        evidence={"fixture": True},
        visible_to_owner=True,
    )


def _attempt(case: CapabilityCase, *, feedback: bool) -> Attempt:
    return Attempt(
        attempt_id=f"ATTEMPT-{case.category}",
        sim_date=case.first,
        role=case.owner,
        field="typed_fixture_field",
        kind=case.action_kind,
        subjects=[case.subject],
        decision_id=f"DEC-{case.first:%Y%m%d}-{case.owner}",
        summary=f"{case.action_kind}: {case.subject}",
        outcome="rejected",
        outcome_reason="fixture_reason_code",
        outcome_ref=f"workflow.events:EVT-{case.category}",
        outcome_event_type="fixture_ruling",
        outcome_document_id=f"DOC-{case.category}",
        next_briefing_date=case.second,
        feedback_visible=feedback,
    )


@pytest.mark.action_surface_acceptance
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.category)
def test_every_material_exception_has_a_typed_progress_chain(
    case: CapabilityCase,
):
    observations = [
        _observation(case, case.first),
        _observation(case, case.second),
    ]

    [chain] = _build_chains(
        observations,
        [_attempt(case, feedback=True)],
        case.first,
        case.second,
    )

    assert chain.attempts, (
        f"{case.category} has no recognized typed capability; a visible "
        "exception would be unactionable"
    )
    assert chain.invisible is False
    assert chain.unexplained is False
    assert chain.deadlocked is False
    assert chain.consecutive_cadences_without_progress == 1


@pytest.mark.action_surface_acceptance
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.category)
def test_outcome_without_next_briefing_feedback_is_not_a_complete_chain(
    case: CapabilityCase,
):
    observation = _observation(case, case.first)
    attempt = _attempt(case, feedback=False)

    [chain] = _build_chains(
        [observation, replace(observation, sim_date=case.second)],
        [attempt],
        case.first,
        case.second,
    )

    assert chain.attempts
    assert chain.unexplained is True


@pytest.mark.action_surface_acceptance
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.category)
def test_two_applicable_cadences_without_a_new_attempt_deadlock(
    case: CapabilityCase,
):
    observation = _observation(case, case.first)

    [chain] = _build_chains(
        [observation, replace(observation, sim_date=case.second)],
        [],
        case.first,
        case.second,
    )

    assert chain.unexplained is True
    assert chain.deadlocked is True
    assert chain.consecutive_cadences_without_progress == 2
