from __future__ import annotations

import json
import re
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from agentic_company.action_surface_purchasing import (
    detect_otb_stockout_observations,
)
from agentic_company.agents import (
    crisis_negotiations,
    otb,
    preflight,
    supply_purchasing,
    weekly_actions,
)
from agentic_company.agents.negotiation import (
    CompanyOpening,
    CompanyResponse,
    DMCounter,
)
from agentic_company.agents.dm_schemas import CommitmentChangeOutcome
from agentic_company.agents.schemas import (
    AccountCommitment,
    CommitmentRenegotiation,
    FinancePolicyPlan,
    PlannedPO,
    SalesPlan,
    SupplyPlan,
)
from agentic_company.config import Settings
from agentic_company.db import init_db
from agentic_company.erp import commercial, crisis_actions
from agentic_company.state import read_state, write_state
from fixtures import seed_fixture_world


pytestmark = pytest.mark.action_surface_acceptance


def _world(tmp_path, name: str):
    conn = init_db(tmp_path / name)
    opening = seed_fixture_world(conn, date(2026, 1, 1))
    return conn, opening + timedelta(days=1)


def _seed_replenishment_need(
    conn,
    sim_date: date,
    skus: tuple[str, ...],
    *,
    stockout: bool = False,
) -> None:
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    ).fetchone()[0]
    for index, sku in enumerate(skus):
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 0, "
            "on_order_units = 0, allocated_units = 0, available_units = 0, "
            "days_of_supply = 0, is_stocked_out = ? "
            "WHERE sim_date = ? AND sku = ?",
            [stockout, snapshot_date, sku],
        )
        conn.execute(
            "INSERT INTO dtc.order_items "
            "(order_item_id, order_id, sim_date, sku, qty, unit_price) "
            "VALUES (?, ?, ?, ?, 2800, 48)",
            [
                f"OI-DEMAND-BACKED-{index}",
                f"O-DEMAND-BACKED-{index}",
                sim_date - timedelta(days=1),
                sku,
            ],
        )

def _decision_payload(**fields):
    return {
        **fields,
        "rationale": "Use only the typed actions in this decision.",
        "memo_summary": "The typed plan is authoritative.",
    }


def _record_decision(
    conn,
    sim_date: date,
    *,
    decision_id: str,
    role: str,
    decision_type: str,
    payload: dict,
) -> None:
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload, rationale,
         memo_summary)
        VALUES (?, ?, ?, ?, ?, '', '')
        """,
        [decision_id, sim_date, role, decision_type, json.dumps(payload)],
    )


@pytest.mark.parametrize(
    ("commitment_sku", "renegotiation_sku", "subject"),
    [
        ("SKU-0101", "SKU-0101", "ACC-001:SKU-0101"),
        (None, "SKU-0101", "ACC-001:SKU-0101"),
        ("SKU-0101", None, "ACC-001:SKU-0101"),
        (None, None, "ACC-001:*"),
    ],
)
def test_sales_plan_rejects_same_cadence_commitment_renegotiation(
    commitment_sku,
    renegotiation_sku,
    subject,
):
    with pytest.raises(ValidationError, match=re.escape(subject)):
        SalesPlan(
            account_commitments=[
                {
                    "account_id": "ACC-001",
                    "sku": commitment_sku,
                    "committed_units": 4_000,
                }
            ],
            commitment_renegotiations=[
                {
                    "account_id": "ACC-001",
                    "sku": renegotiation_sku,
                    "new_committed_units": 1_000,
                    "reason": "Supply is constrained.",
                }
            ],
            **_decision_payload(),
        )


def test_sales_plan_allows_disjoint_commitment_and_renegotiation():
    plan = SalesPlan(
        account_commitments=[
            {
                "account_id": "ACC-001",
                "sku": "SKU-0101",
                "committed_units": 4_000,
            }
        ],
        commitment_renegotiations=[
            {
                "account_id": "ACC-001",
                "sku": "SKU-0201",
                "new_committed_units": 1_000,
                "reason": "Supply is constrained.",
            },
            {
                "account_id": "ACC-002",
                "sku": "SKU-0101",
                "new_committed_units": 1_000,
                "reason": "Supply is constrained.",
            },
        ],
        **_decision_payload(),
    )

    assert plan.commitment_scope_conflicts() == ()


def test_preflight_catches_legacy_conflicting_sales_payload(tmp_path):
    conn, sim_date = _world(tmp_path, "legacy-sales-conflict.duckdb")
    plan = SalesPlan.model_construct(
        account_commitments=[
            AccountCommitment(
                account_id="ACC-001",
                sku="SKU-0101",
                committed_units=4_000,
            )
        ],
        commitment_renegotiations=[
            CommitmentRenegotiation(
                account_id="ACC-001",
                sku="SKU-0101",
                new_committed_units=1_000,
                reason="Supply is constrained.",
            )
        ],
        account_pursuits=[],
        channel_forecasts=[],
        at_risk_accounts=[],
        rationale="Legacy payload.",
        memo_summary="Legacy payload.",
        journal="",
    )

    result = preflight.preflight_plan(
        conn,
        Settings(),
        sim_date,
        "sales",
        plan,
    )

    assert [
        (item.code, item.role, item.subject)
        for item in result.material
        if item.code == "sales_commitment_conflicts_with_renegotiation"
    ] == [
        (
            "sales_commitment_conflicts_with_renegotiation",
            "sales",
            "ACC-001:SKU-0101",
        )
    ]


def test_role_preflight_rejects_foreign_material_diagnostic(
    tmp_path,
    monkeypatch,
):
    conn, sim_date = _world(tmp_path, "foreign-preflight-owner.duckdb")
    foreign = preflight.PreflightDiagnostic(
        "wrong_owner",
        "finance",
        "material",
        "recovery_otb",
        "Supply cannot repair this field.",
    )
    monkeypatch.setattr(
        preflight,
        "_supply_checks",
        lambda *_args, **_kwargs: [foreign],
    )

    with pytest.raises(
        preflight.PreflightOwnershipError,
        match="supply_chain preflight.*finance:recovery_otb",
    ):
        preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            SupplyPlan(**_decision_payload()),
        )


def test_sales_preflight_aggregates_commitments_across_accounts(tmp_path):
    conn, sim_date = _world(tmp_path, "aggregate-sales-commitments.duckdb")
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    ).fetchone()[0]
    available = int(
        conn.execute(
            "SELECT available_units + on_order_units "
            "FROM ops.inventory_snapshots WHERE sim_date = ? AND sku = ?",
            [snapshot_date, "SKU-0101"],
        ).fetchone()[0]
    )
    each = available * 3 // 5
    plan = SalesPlan(
        account_commitments=[
            AccountCommitment(
                account_id=account_id,
                sku="SKU-0101",
                committed_units=each,
            )
            for account_id in ("ACC-001", "ACC-002")
        ],
        **_decision_payload(),
    )

    result = preflight.preflight_plan(
        conn,
        Settings(),
        sim_date,
        "sales",
        plan,
    )

    diagnostic = next(
        item
        for item in result.material
        if item.code == "commitment_exceeds_supply"
    )
    assert diagnostic.subject == "SKU-0101"
    assert diagnostic.evidence["committed_units"] == 2 * each
    assert diagnostic.evidence["available_plus_inbound"] == available
    assert diagnostic.evidence["account_ids"] == ["ACC-001", "ACC-002"]


def test_sales_preflight_expands_account_wide_commitment(tmp_path):
    conn, sim_date = _world(tmp_path, "account-wide-overcommit.duckdb")
    plan = SalesPlan(
        account_commitments=[
            AccountCommitment(
                account_id="ACC-001",
                sku=None,
                committed_units=100_000_000,
            )
        ],
        **_decision_payload(),
    )

    result = preflight.preflight_plan(
        conn,
        Settings(),
        sim_date,
        "sales",
        plan,
    )

    diagnostics = [
        item
        for item in result.material
        if item.code == "commitment_exceeds_supply"
    ]
    assert diagnostics
    assert sum(
        int(item.evidence["committed_units"]) for item in diagnostics
    ) == 100_000_000
    assert {
        account_id
        for item in diagnostics
        for account_id in item.evidence["account_ids"]
    } == {"ACC-001"}


def test_coordinated_preflight_sums_duplicate_purchase_rows(tmp_path):
    conn, sim_date = _world(tmp_path, "aggregate-proposed-buys.duckdb")
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inventory_snapshots SET available_units = 0, "
        "on_order_units = 0 WHERE sim_date = ? AND sku = 'SKU-0101'",
        [snapshot_date],
    )
    sales = SalesPlan(
        account_commitments=[
            AccountCommitment(
                account_id="ACC-001",
                sku="SKU-0101",
                committed_units=3_000,
            )
        ],
        **_decision_payload(),
    )
    supply = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku="SKU-0101",
                qty=2_000,
                supplier_id="SUP-001",
                freight="ocean",
            ),
            PlannedPO(
                sku="SKU-0101",
                qty=2_000,
                supplier_id="SUP-001",
                freight="ocean",
            ),
        ],
        **_decision_payload(),
    )

    result = preflight.preflight_plans(
        conn,
        Settings(),
        sim_date,
        {"sales": sales, "supply_chain": supply},
    )

    assert not any(
        item.code == "commitment_exceeds_new_purchase"
        for item in result.material
    )


def test_coordinated_preflight_counts_current_supply_before_new_buys(tmp_path):
    conn, sim_date = _world(tmp_path, "current-plus-proposed-supply.duckdb")
    sales = SalesPlan(
        account_commitments=[
            AccountCommitment(
                account_id="ACC-001",
                sku="SKU-0101",
                committed_units=1_000,
            )
        ],
        **_decision_payload(),
    )
    supply = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku="SKU-0101",
                qty=1,
                supplier_id="SUP-001",
                freight="ocean",
            )
        ],
        **_decision_payload(),
    )

    result = preflight.preflight_plans(
        conn,
        Settings(),
        sim_date,
        {"sales": sales, "supply_chain": supply},
    )

    assert not any(
        item.code in {
            "commitment_exceeds_supply",
            "commitment_exceeds_new_purchase",
        }
        for item in result.material
    )


def test_supply_preflight_uses_expedited_mode_for_arrival(tmp_path):
    conn, sim_date = _world(tmp_path, "expedited-preflight-arrival.duckdb")
    plan = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku="SKU-0101",
                qty=2_000,
                supplier_id="SUP-001",
                freight="air",
                needed_by=sim_date + timedelta(days=7),
            )
        ],
        **_decision_payload(),
    )

    result = preflight.preflight_plan(
        conn,
        Settings(),
        sim_date,
        "supply_chain",
        plan,
    )

    assert not any(
        item.code == "arrival_misses_needed_by"
        for item in result.material
    )


def test_supply_preflight_reports_unknown_supplier_when_primary_is_inactive(
    tmp_path,
):
    conn, sim_date = _world(tmp_path, "inactive-primary-unknown-supplier.duckdb")
    conn.execute(
        "UPDATE catalog.suppliers SET is_active = false "
        "WHERE supplier_id = 'SUP-001'"
    )
    plan = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku="SKU-0101",
                qty=2_000,
                supplier_id="SUP-NEVER-SEEN",
                freight="ocean",
            )
        ],
        **_decision_payload(),
    )

    result = preflight.preflight_plan(
        conn,
        Settings(),
        sim_date,
        "supply_chain",
        plan,
    )

    diagnostics = [
        item for item in result.material if item.code == "unknown_supplier"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0].subject == "SKU-0101:0"


def test_same_day_commitment_resize_is_rejected_before_drift(tmp_path):
    conn, sim_date = _world(tmp_path, "same-day-resize.duckdb")
    command = commercial.ApplySalesCommitment(
        command_id="SALES-COMMIT-SAME-DAY",
        sim_date=sim_date,
        decision_id="DEC-SALES",
        actor_id="sales",
        account_id="ACC-001",
        sku="SKU-0101",
        requested_monthly_units=4_000,
    )
    assert commercial.apply_sales_commitment(conn, command).changed is True
    after_commitment = conn.execute(
        "SELECT weekly_sellthrough_target FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()[0]

    change_id = crisis_actions.apply_commitment_change(
        conn,
        sim_date=sim_date,
        negotiation_id="NEG-SAME-DAY",
        account_id="ACC-001",
        sku="SKU-0101",
        reason="Supply is constrained.",
        outcome=CommitmentChangeOutcome(
            approved=True,
            new_committed_units=1_000,
            narrative="Accepted.",
        ),
    )

    assert conn.execute(
        "SELECT status FROM wholesale.commitment_changes WHERE change_id = ?",
        [change_id],
    ).fetchone() == ("rejected",)
    assert conn.execute(
        "SELECT reason_code FROM workflow.events "
        "WHERE event_id = ?",
        [f"EVT-COMMITMENT-CHANGE-{change_id}"],
    ).fetchone() == ("same_day_commitment_conflict",)
    assert conn.execute(
        "SELECT weekly_sellthrough_target FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone() == (after_commitment,)
    commercial.assert_day_commit_consistent(conn, sim_date)


def test_same_day_conflict_does_not_call_buyer_agent(tmp_path):
    conn, sim_date = _world(tmp_path, "same-day-no-buyer-call.duckdb")
    commercial.apply_sales_commitment(
        conn,
        commercial.ApplySalesCommitment(
            command_id="SALES-COMMIT-NO-BUYER",
            sim_date=sim_date,
            decision_id="DEC-SALES",
            actor_id="sales",
            account_id="ACC-001",
            sku="SKU-0101",
            requested_monthly_units=4_000,
        ),
    )
    _record_decision(
        conn,
        sim_date,
        decision_id="DEC-RENEGOTIATE",
        role="sales",
        decision_type="sales_plan",
        payload={
            "commitment_renegotiations": [
                {
                    "account_id": "ACC-001",
                    "sku": "SKU-0101",
                    "new_committed_units": 1_000,
                    "reason": "Supply is constrained.",
                }
            ]
        },
    )

    class NoCallsExpected:
        def call_structured_logged(self, *args, **kwargs):
            raise AssertionError("same-day conflict must not reach the buyer agent")

    assert crisis_negotiations.run_pending_defensive_negotiations(
        conn,
        Settings(),
        sim_date,
        NoCallsExpected(),
    ) == []
    assert conn.execute(
        "SELECT reason_code FROM workflow.events "
        "WHERE event_id LIKE 'EVT-CRISIS-REQUEST-REJECTED-%'"
    ).fetchone() == ("same_day_commitment_conflict",)


def _set_commitment_gap(
    conn,
    sim_date: date,
    *,
    account_id: str = "ACC-001",
    sku: str = "SKU-0101",
) -> tuple[int, float, int]:
    conn.execute(
        "UPDATE wholesale.placements "
        "SET weekly_sellthrough_target = 1000 "
        "WHERE account_id = ? AND sku = ?",
        [account_id, sku],
    )
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inventory_snapshots SET on_hand_units = 0, "
        "available_units = 0, on_order_units = 0, is_stocked_out = true "
        "WHERE sim_date = ? AND sku = ?",
        [snapshot_date, sku],
    )
    conn.execute(
        "DELETE FROM ops.purchase_orders WHERE sku = ? "
        "AND status IN ('in_production', 'in_transit')",
        [sku],
    )
    return conn.execute(
        "SELECT weekly_sellthrough_target, wholesale_price::DOUBLE, doors "
        "FROM wholesale.placements WHERE account_id = ? AND sku = ?",
        [account_id, sku],
    ).fetchone()


@pytest.mark.parametrize(
    ("with_prior", "reason_code"),
    [
        (False, "no_prior_commitment"),
        (True, "no_commitment_supply_gap"),
    ],
)
def test_unsupported_commitment_change_does_not_call_buyer(
    tmp_path,
    with_prior,
    reason_code,
):
    conn, sim_date = _world(
        tmp_path,
        f"unsupported-commitment-{reason_code}.duckdb",
    )
    if with_prior:
        conn.execute(
            "UPDATE wholesale.placements SET weekly_sellthrough_target = 1 "
            "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
        )
    _record_decision(
        conn,
        sim_date,
        decision_id=f"DEC-{reason_code}",
        role="sales",
        decision_type="sales_plan",
        payload={
            "commitment_renegotiations": [
                {
                    "account_id": "ACC-001",
                    "sku": "SKU-0101",
                    "new_committed_units": 1,
                    "reason": "Supply is constrained.",
                }
            ]
        },
    )

    class NoCallsExpected:
        def call_structured_logged(self, *args, **kwargs):
            raise AssertionError("unsupported request must not reach the buyer")

    assert crisis_negotiations.run_pending_defensive_negotiations(
        conn,
        Settings(),
        sim_date,
        NoCallsExpected(),
    ) == []
    assert conn.execute(
        "SELECT reason_code FROM workflow.events "
        "WHERE event_id LIKE 'EVT-CRISIS-REQUEST-REJECTED-%'"
    ).fetchone() == (reason_code,)


def test_later_evidence_backed_resize_is_audited_and_rewindable(tmp_path):
    conn, sim_date = _world(tmp_path, "evidence-backed-resize.duckdb")
    before = _set_commitment_gap(conn, sim_date)
    _record_decision(
        conn,
        sim_date,
        decision_id="DEC-EVIDENCE-BACKED",
        role="sales",
        decision_type="sales_plan",
        payload={
            "commitment_renegotiations": [
                {
                    "account_id": "ACC-001",
                    "sku": "SKU-0101",
                    "new_committed_units": 1_000,
                    "reason": "The current allocable supply gap is material.",
                }
            ]
        },
    )

    class CannedRunner:
        payloads = {
            CompanyOpening: {
                "public_message": "Resize the unsupported commitment.",
                "headline_ask": "Match the promise to allocable supply.",
            },
            DMCounter: {
                "public_message": "We will accept with bounded terms.",
                "private_reasoning": "The supply evidence is current.",
            },
            CompanyResponse: {
                "accept": True,
                "public_message": "Accepted.",
            },
            CommitmentChangeOutcome: {
                "approved": True,
                "new_committed_units": 1_000,
                "shortfall_chargeback_pct": 0.15,
                "price_concession_pct": 0.02,
                "lost_doors": 5,
                "narrative": "Accepted against the measured gap.",
            },
        }

        def call_structured_logged(
            self,
            role,
            purpose,
            system,
            content,
            response_model,
            call_date,
            connection,
        ):
            return (
                response_model.model_validate(self.payloads[response_model]),
                f"CALL-{response_model.__name__}",
            )

    results = crisis_negotiations.run_pending_defensive_negotiations(
        conn,
        Settings(),
        sim_date,
        CannedRunner(),
    )
    assert len(results) == 1
    assert conn.execute(
        "SELECT status FROM wholesale.commitment_changes"
    ).fetchone() == ("accepted",)
    crisis_actions.assert_day_commit_consistent(conn, sim_date)
    detail = conn.execute(
        "SELECT detail FROM workflow.events "
        "WHERE event_type = 'commitment_renegotiation' "
        "AND outcome = 'accepted'"
    ).fetchone()[0]
    target = json.loads(detail)["previous_targets"][0]
    assert target["previous_weekly_units"] == before[0]
    assert target["applied_weekly_units"] < before[0]
    conn.execute(
        "UPDATE wholesale.placements SET weekly_sellthrough_target = "
        "weekly_sellthrough_target + 1 WHERE placement_id = ?",
        [target["placement_id"]],
    )
    with pytest.raises(
        RuntimeError,
        match="commitment change lifecycle is inconsistent",
    ):
        crisis_actions.assert_day_commit_consistent(conn, sim_date)
    conn.execute(
        "UPDATE wholesale.placements SET weekly_sellthrough_target = ? "
        "WHERE placement_id = ?",
        [target["applied_weekly_units"], target["placement_id"]],
    )

    crisis_actions.rewind_day(conn, sim_date, delete_events=True)

    assert conn.execute(
        "SELECT weekly_sellthrough_target, wholesale_price::DOUBLE, doors "
        "FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone() == pytest.approx(before)
    assert conn.execute(
        "SELECT count(*) FROM wholesale.commitment_changes"
    ).fetchone() == (0,)


def test_account_wide_resize_records_each_placement_image(tmp_path):
    conn, sim_date = _world(tmp_path, "account-wide-resize.duckdb")
    conn.execute(
        "UPDATE wholesale.placements SET weekly_sellthrough_target = 500 "
        "WHERE account_id = 'ACC-001'"
    )
    before = {
        row[0]: tuple(row[1:])
        for row in conn.execute(
            "SELECT placement_id, weekly_sellthrough_target, "
            "wholesale_price::DOUBLE, doors "
            "FROM wholesale.placements WHERE account_id = 'ACC-001'"
        ).fetchall()
    }

    crisis_actions.apply_commitment_change(
        conn,
        sim_date=sim_date,
        negotiation_id="NEG-ACCOUNT-WIDE",
        account_id="ACC-001",
        sku=None,
        reason="Account-wide supply gap.",
        outcome=CommitmentChangeOutcome(
            approved=True,
            new_committed_units=1_000,
            price_concession_pct=0.01,
            lost_doors=10,
            narrative="Accepted.",
        ),
    )

    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_id = "
            "'EVT-COMMITMENT-CHANGE-CCR-NEG-ACCOUNT-WIDE'"
        ).fetchone()[0]
    )
    assert {
        target["placement_id"] for target in detail["previous_targets"]
    } == set(before)
    crisis_actions.assert_day_commit_consistent(conn, sim_date)
    crisis_actions.rewind_day(conn, sim_date, delete_events=True)
    after = {
        row[0]: tuple(row[1:])
        for row in conn.execute(
            "SELECT placement_id, weekly_sellthrough_target, "
            "wholesale_price::DOUBLE, doors "
            "FROM wholesale.placements WHERE account_id = 'ACC-001'"
        ).fetchall()
    }
    assert after == before


def _minimum_ocean_buy(conn, sim_date: date, sku: str) -> float:
    supplier_id, sku_cost = conn.execute(
        "SELECT primary_supplier_id, unit_cost FROM catalog.skus WHERE sku = ?",
        [sku],
    ).fetchone()
    term = conn.execute(
        "SELECT moq_units, unit_cost FROM catalog.sku_supplier_terms "
        "WHERE sku = ? AND supplier_id = ? AND status = 'active' "
        "AND effective_date <= ? ORDER BY effective_date DESC LIMIT 1",
        [sku, supplier_id, sim_date],
    ).fetchone()
    if term is None:
        moq = conn.execute(
            "SELECT moq_units FROM catalog.suppliers WHERE supplier_id = ?",
            [supplier_id],
        ).fetchone()[0]
        unit_cost = sku_cost
    else:
        moq, unit_cost = term
    return otb.landed_cost(
        int(moq),
        float(unit_cost),
        otb.freight_cost_per_unit(conn, sim_date, "ocean"),
    )[1]


def _depleted_recovery_world(tmp_path, name: str = "depleted-recovery.duckdb"):
    conn, sim_date = _world(tmp_path, name)
    skus = ("SKU-0101", "SKU-0201")
    minimums = [_minimum_ocean_buy(conn, sim_date, sku) for sku in skus]
    budget = round(max(minimums) * 2, 2)
    remaining = round(min(minimums) / 2, 2)
    committed = round(budget - remaining, 2)
    _record_decision(
        conn,
        sim_date,
        decision_id="DEC-FINANCE-POLICY",
        role="finance",
        decision_type="finance_plan",
        payload={
            "inventory_otb": 0.0,
            "recovery_otb": {
                "amount": budget,
                "sku_allowlist": list(skus),
            },
        },
    )
    conn.execute(
        """
        INSERT INTO ops.po_requests
        (po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
         est_unit_cost, est_freight_cost, est_total_cost, request_type,
         status, approved_date, approved_by)
        VALUES
        ('POR-RECOVERY-CONSUMED', ?, 'SKU-0101', 1, 'SUP-001', 'ocean',
         0, 0, ?, 'recovery_otb', 'approved', ?, 'finance')
        """,
        [sim_date, committed, sim_date],
    )
    return conn, sim_date, skus, remaining, minimums


def test_depleted_finance_envelope_does_not_block_empty_supply_plan(tmp_path):
    conn, sim_date, skus, remaining, minimums = _depleted_recovery_world(
        tmp_path
    )
    position = otb.recovery_position(conn, sim_date, standard_budget=0.0)
    assert position.remaining == pytest.approx(remaining)
    assert all(position.remaining < minimum for minimum in minimums)

    result = preflight.preflight_plan(
        conn,
        Settings(),
        sim_date,
        "supply_chain",
        SupplyPlan(**_decision_payload()),
    )

    assert result.material == ()
    assert not any(item.code == "recovery_below_moq" for item in result.diagnostics)
    assert set(position.sku_allowlist) == set(skus)


def test_depleted_recovery_envelope_is_a_finance_observation(tmp_path):
    conn, sim_date, skus, remaining, minimums = _depleted_recovery_world(
        tmp_path
    )
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inventory_snapshots SET on_hand_units = 0, "
        "available_units = 0, is_stocked_out = true "
        "WHERE sim_date = ? AND sku = ?",
        [snapshot_date, skus[0]],
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, "
        "discount_amount, line_total, unit_cost, tax_amount) "
        "VALUES ('OI-DEPLETED-OTB', 'ORD-DEPLETED-OTB', ?, ?, "
        "150, 20, 0, 3000, 10, 0)",
        [sim_date - timedelta(days=1), skus[0]],
    )

    observation = next(
        item
        for item in detect_otb_stockout_observations(conn, sim_date)
        if item.subject == skus[0]
    )

    assert observation.owner_role == "finance"
    assert observation.evidence["combined_remaining"] == pytest.approx(
        remaining
    )
    assert observation.evidence["minimum_buy"] == pytest.approx(minimums[0])
    assert observation.evidence["underfunded_amount"] == pytest.approx(
        minimums[0] - remaining
    )


def test_stockout_detector_uses_company_profile_otb(tmp_path):
    conn, sim_date = _world(tmp_path, "profile-specific-otb.duckdb")
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inventory_snapshots SET on_hand_units = 0, "
        "available_units = 0, is_stocked_out = true "
        "WHERE sim_date = ? AND sku = 'SKU-0101'",
        [snapshot_date],
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, "
        "discount_amount, line_total, unit_cost, tax_amount) "
        "VALUES ('OI-PROFILE-OTB', 'ORD-PROFILE-OTB', ?, 'SKU-0101', "
        "150, 20, 0, 3000, 10, 0)",
        [sim_date - timedelta(days=1)],
    )
    state = read_state(conn)
    assert state is not None
    company_profile = dict(state.company_profile)
    company_profile["purchasing"] = {"default_monthly_otb": 1.0}
    write_state(conn, company_profile=company_profile)

    observation = next(
        item
        for item in detect_otb_stockout_observations(conn, sim_date)
        if item.subject == "SKU-0101"
    )

    assert observation.evidence["standard_budget"] == 1.0
    assert observation.evidence["combined_remaining"] == 1.0


def test_demand_backed_recovery_purchase_bypasses_otb_without_blocking(tmp_path):
    conn, sim_date, skus, _remaining, _minimums = _depleted_recovery_world(
        tmp_path
    )
    _seed_replenishment_need(conn, sim_date, (skus[0],), stockout=True)
    supplier_id, moq = conn.execute(
        "SELECT s.primary_supplier_id, sup.moq_units "
        "FROM catalog.skus s JOIN catalog.suppliers sup "
        "ON sup.supplier_id = s.primary_supplier_id WHERE s.sku = ?",
        [skus[0]],
    ).fetchone()
    plan = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku=skus[0],
                qty=int(moq),
                supplier_id=supplier_id,
                freight="ocean",
            )
        ],
        **_decision_payload(),
    )

    result = preflight.preflight_plan(
        conn,
        Settings(),
        sim_date,
        "supply_chain",
        plan,
    )

    assert result.material == ()
    assert not any(
        item.code == "purchase_unfunded" for item in result.diagnostics
    )


def test_an_advisory_envelope_leaves_no_unfunded_warning_to_repair(tmp_path):
    """The same depleted world, with the envelope advisory instead of binding.

    A warning saying the buy routes to Finance would be wrong in this mode, and
    telling the planner to reduce it is the behaviour advisory mode exists to
    remove.
    """
    conn, sim_date, skus, _remaining, _minimums = _depleted_recovery_world(
        tmp_path, "advisory-preflight.duckdb"
    )
    supplier_id, moq = conn.execute(
        "SELECT s.primary_supplier_id, sup.moq_units "
        "FROM catalog.skus s JOIN catalog.suppliers sup "
        "ON sup.supplier_id = s.primary_supplier_id WHERE s.sku = ?",
        [skus[0]],
    ).fetchone()
    plan = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku=skus[0],
                qty=int(moq),
                supplier_id=supplier_id,
                freight="ocean",
            )
        ],
        **_decision_payload(),
    )
    advisory = Settings()
    advisory.purchasing.otb_mode = "advisory"

    result = preflight.preflight_plan(
        conn,
        advisory,
        sim_date,
        "supply_chain",
        plan,
    )

    assert result.material == ()
    assert not any(
        item.code == "purchase_unfunded" for item in result.diagnostics
    )


def test_demand_backed_exposure_still_enforces_full_liquidity(tmp_path):
    conn, sim_date = _world(tmp_path, "demand-backed-liquidity.duckdb")
    try:
        horizon_days = Settings().purchasing.exposure_horizon_days
        revenue_multiple = Settings().purchasing.exposure_revenue_multiple
        base = otb.purchase_exposure(
            conn,
            sim_date,
            candidate_landed=0.0,
            available_liquidity=1_000_000_000.0,
            revenue_multiple=revenue_multiple,
            horizon_days=horizon_days,
        )
        candidate = 10_000_000.0
        available = base.liquidity_exposure + candidate / 2
        backed = otb.purchase_exposure(
            conn,
            sim_date,
            candidate_landed=candidate,
            demand_backed_landed=candidate,
            available_liquidity=available,
            revenue_multiple=revenue_multiple,
            horizon_days=horizon_days,
        )
        speculative = otb.purchase_exposure(
            conn,
            sim_date,
            candidate_landed=candidate,
            available_liquidity=available,
            revenue_multiple=revenue_multiple,
            horizon_days=horizon_days,
        )

        assert backed.candidate_speculative_landed == pytest.approx(0.0)
        assert backed.aggregate_exposure == pytest.approx(base.aggregate_exposure)
        assert speculative.aggregate_exposure == pytest.approx(
            base.aggregate_exposure + candidate
        )
        assert backed.liquidity_exposure > backed.liquidity_ceiling
        assert backed.breached
    finally:
        conn.close()


def test_preflight_blocks_fully_backed_buy_when_revenue_ledger_is_breached(
    tmp_path,
    monkeypatch,
):
    conn, sim_date = _world(tmp_path, "revenue-breach-preflight.duckdb")
    try:
        _seed_replenishment_need(conn, sim_date, ("SKU-0101",))
        supplier_id, moq = conn.execute(
            "SELECT s.primary_supplier_id, sup.moq_units "
            "FROM catalog.skus s JOIN catalog.suppliers sup "
            "ON sup.supplier_id = s.primary_supplier_id "
            "WHERE s.sku = 'SKU-0101'"
        ).fetchone()
        plan = SupplyPlan(
            purchase_orders=[
                PlannedPO(
                    sku="SKU-0101",
                    qty=moq,
                    supplier_id=supplier_id,
                    freight="ocean",
                )
            ],
            **_decision_payload(),
        )
        settings = Settings()
        settings.purchasing.otb_mode = "advisory"
        settings.purchasing.po_authority_limit = 1_000_000_000.0
        observed_headrooms: list[float | None] = []

        def headroom_stub(
            _conn,
            _settings,
            _sim_date,
            *,
            revenue_multiple,
        ):
            observed_headrooms.append(revenue_multiple)
            return (
                -50.0
                if revenue_multiple is not None
                else 1_000_000.0
            )

        monkeypatch.setattr(otb, "purchase_exposure_headroom", headroom_stub)
        monkeypatch.setattr(
            preflight.growth_preflight,
            "supply_checks",
            lambda *_args, **_kwargs: [],
        )

        result = preflight.preflight_plan(
            conn,
            settings,
            sim_date,
            "supply_chain",
            plan,
        )

        assert settings.purchasing.exposure_revenue_multiple in observed_headrooms
        assert None in observed_headrooms
        assert any(
            item.code == "purchase_unfunded" for item in result.diagnostics
        )
        assert not any(
            item.code == "cash_exposure_breach" for item in result.diagnostics
        )
    finally:
        conn.close()


def test_cash_exposure_preflight_excludes_demand_backed_purchases(
    tmp_path,
    monkeypatch,
):
    conn, sim_date = _world(tmp_path, "finance-routed-exposure.duckdb")
    _seed_replenishment_need(conn, sim_date, ("SKU-0101",))
    supplier_id, moq = conn.execute(
        "SELECT s.primary_supplier_id, sup.moq_units "
        "FROM catalog.skus s JOIN catalog.suppliers sup "
        "ON sup.supplier_id = s.primary_supplier_id "
        "WHERE s.sku = 'SKU-0101'"
    ).fetchone()
    plan = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku="SKU-0101",
                qty=moq,
                supplier_id=supplier_id,
                freight="air",
            ),
            PlannedPO(
                sku="SKU-0101",
                qty=moq,
                supplier_id=supplier_id,
                freight="ocean",
            ),
        ],
        **_decision_payload(),
    )
    settings = Settings()
    settings.purchasing.otb_mode = "advisory"
    settings.purchasing.po_authority_limit = 1_000_000_000.0
    settings.purchasing.air_expedite_limit = 0.0
    prepared, _skipped = supply_purchasing.prepare_purchases(
        conn,
        sim_date,
        plan,
    )
    assert [item.mode for item in prepared] == ["air", "ocean"]
    auto_release_landed = prepared[1].landed
    observed_multiples: list[float | None] = []
    observed: list[float] = []
    observed_backed: list[float] = []
    def exposure_stub(
        _conn,
        _sim_date,
        *,
        candidate_landed,
        available_liquidity,
        revenue_multiple,
        horizon_days,
        demand_backed_landed=0.0,
    ):
        observed.append(candidate_landed)
        observed_backed.append(demand_backed_landed)
        observed_multiples.append(revenue_multiple)
        return otb.PurchaseExposure(
            trailing_28d_net_revenue=0.0,
            monthly_released=0.0,
            forward_balance_obligations=0.0,
            forward_freight_obligations=0.0,
            candidate_landed=candidate_landed,
            aggregate_exposure=0.0,
            revenue_ceiling=None,
            liquidity_ceiling=auto_release_landed + 0.01,
            ceiling=auto_release_landed + 0.01,
            liquidity_exposure=candidate_landed,
        )

    monkeypatch.setattr(otb, "purchase_exposure", exposure_stub)
    monkeypatch.setattr(
        preflight.growth_preflight,
        "supply_checks",
        lambda *_args, **_kwargs: [],
    )

    result = preflight.preflight_plan(
        conn,
        settings,
        sim_date,
        "supply_chain",
        plan,
    )

    assert observed[-1] == pytest.approx(auto_release_landed)
    assert observed_backed[-1] == pytest.approx(auto_release_landed)
    assert prepared[1].speculative_landed == pytest.approx(0.0)
    assert observed_multiples[-1] is None
    assert not any(
        item.code == "cash_exposure_breach" for item in result.diagnostics
    )


def test_cash_exposure_preflight_ignores_demand_backed_batch(
    tmp_path,
    monkeypatch,
):
    conn, sim_date = _world(tmp_path, "auto-cleared-exposure.duckdb")
    _seed_replenishment_need(conn, sim_date, ("SKU-0101",))
    supplier_id, moq = conn.execute(
        "SELECT s.primary_supplier_id, sup.moq_units "
        "FROM catalog.skus s JOIN catalog.suppliers sup "
        "ON sup.supplier_id = s.primary_supplier_id "
        "WHERE s.sku = 'SKU-0101'"
    ).fetchone()
    plan = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku="SKU-0101",
                qty=moq,
                supplier_id=supplier_id,
                freight="ocean",
            )
        ],
        **_decision_payload(),
    )
    settings = Settings()
    settings.purchasing.otb_mode = "advisory"
    settings.purchasing.po_authority_limit = 1_000_000_000.0
    prepared, _skipped = supply_purchasing.prepare_purchases(
        conn,
        sim_date,
        plan,
    )
    auto_release_landed = prepared[0].landed
    observed: list[float] = []
    observed_backed: list[float] = []

    def exposure_stub(
        _conn,
        _sim_date,
        *,
        candidate_landed,
        available_liquidity,
        revenue_multiple,
        horizon_days,
        demand_backed_landed=0.0,
    ):
        observed.append(candidate_landed)
        observed_backed.append(demand_backed_landed)
        return otb.PurchaseExposure(
            trailing_28d_net_revenue=0.0,
            monthly_released=2.0,
            forward_balance_obligations=0.0,
            forward_freight_obligations=0.0,
            candidate_landed=candidate_landed,
            aggregate_exposure=2.0,
            revenue_ceiling=None,
            liquidity_ceiling=2.0 + auto_release_landed + 0.01,
            ceiling=2.0 + auto_release_landed + 0.01,
            liquidity_exposure=2.0 + candidate_landed,
        )

    monkeypatch.setattr(otb, "purchase_exposure", exposure_stub)
    monkeypatch.setattr(
        preflight.growth_preflight,
        "supply_checks",
        lambda *_args, **_kwargs: [],
    )
    result = preflight.preflight_plan(
        conn,
        settings,
        sim_date,
        "supply_chain",
        plan,
    )
    assert observed
    assert observed[-1] == pytest.approx(auto_release_landed)
    assert observed_backed[-1] == pytest.approx(auto_release_landed)
    assert not any(
        item.code == "purchase_unfunded" for item in result.diagnostics
    )
    assert not any(
        item.code == "cash_exposure_breach" for item in result.diagnostics
    )


def test_underfunded_new_recovery_policy_is_repaired_by_finance(tmp_path):
    conn, sim_date = _world(tmp_path, "finance-recovery-preflight.duckdb")
    minimum = _minimum_ocean_buy(conn, sim_date, "SKU-0101")
    plan = FinancePolicyPlan(
        recovery_otb={
            "amount": minimum - 1,
            "sku_allowlist": ["SKU-0101"],
        },
        **_decision_payload(),
    )

    result = preflight.preflight_plan(
        conn,
        Settings(),
        sim_date,
        "finance",
        plan,
    )

    assert [
        (item.code, item.role, item.subject)
        for item in result.material
    ] == [("recovery_below_moq", "finance", "SKU-0101")]


def test_recovery_funded_purchase_is_not_reported_as_unfunded(tmp_path):
    conn, sim_date = _world(tmp_path, "funded-recovery-preflight.duckdb")
    supplier_id, moq = conn.execute(
        "SELECT s.primary_supplier_id, sup.moq_units "
        "FROM catalog.skus s JOIN catalog.suppliers sup "
        "ON sup.supplier_id = s.primary_supplier_id "
        "WHERE s.sku = 'SKU-0101'"
    ).fetchone()
    minimum = _minimum_ocean_buy(conn, sim_date, "SKU-0101")
    _record_decision(
        conn,
        sim_date,
        decision_id="DEC-FUNDED-RECOVERY",
        role="finance",
        decision_type="finance_plan",
        payload={
            "recovery_otb": {
                "amount": minimum,
                "sku_allowlist": ["SKU-0101"],
            }
        },
    )
    plan = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku="SKU-0101",
                qty=moq,
                supplier_id=supplier_id,
                freight="ocean",
            )
        ],
        **_decision_payload(),
    )

    result = preflight.preflight_plan(
        conn,
        Settings(),
        sim_date,
        "supply_chain",
        plan,
    )

    assert not any(
        item.code == "purchase_unfunded"
        for item in result.diagnostics
    )


@pytest.mark.parametrize(
    "purchase_skus",
    [
        ("SKU-0101", "SKU-0201"),
        ("SKU-0201", "SKU-0101"),
    ],
)
def test_demand_backed_buys_do_not_consume_otb(
    tmp_path,
    purchase_skus,
):
    conn, sim_date = _world(
        tmp_path,
        f"order-independent-otb-{'-'.join(purchase_skus)}.duckdb",
    )
    _seed_replenishment_need(conn, sim_date, purchase_skus)
    purchase_specs = {}
    for sku in purchase_skus:
        supplier_id, moq, unit_cost = conn.execute(
            "SELECT s.primary_supplier_id, sup.moq_units, s.unit_cost::DOUBLE "
            "FROM catalog.skus s JOIN catalog.suppliers sup "
            "ON sup.supplier_id = s.primary_supplier_id WHERE s.sku = ?",
            [sku],
        ).fetchone()
        freight = otb.freight_cost_per_unit(conn, sim_date, "ocean")
        _freight, landed = otb.landed_cost(moq, unit_cost, freight)
        purchase_specs[sku] = (supplier_id, moq, landed)
    recovery_sku = "SKU-0101"
    ordinary_sku = "SKU-0201"
    _record_decision(
        conn,
        sim_date,
        decision_id="DEC-OTB-BATCH",
        role="finance",
        decision_type="finance_plan",
        payload={
            "inventory_otb": purchase_specs[ordinary_sku][2],
            "recovery_otb": {
                "amount": purchase_specs[recovery_sku][2],
                "sku_allowlist": [recovery_sku],
            },
        },
    )
    plan = SupplyPlan(
        purchase_orders=[
            PlannedPO(
                sku=sku,
                qty=purchase_specs[sku][1],
                supplier_id=purchase_specs[sku][0],
                freight="ocean",
            )
            for sku in purchase_skus
        ],
        **_decision_payload(),
    )

    weekly_actions.apply_supply(
        conn,
        Settings(),
        sim_date,
        plan,
    )

    request_types = dict(
        conn.execute(
            "SELECT sku, request_type FROM ops.po_requests "
            "WHERE sim_date = ?",
            [sim_date],
        ).fetchall()
    )
    assert request_types == {
        ordinary_sku: otb.DEMAND_BACKED,
        recovery_sku: otb.DEMAND_BACKED,
    }
