from __future__ import annotations

import json
from datetime import timedelta

from fixtures import seed_fixture_world

from agentic_company.agents import (
    operating_policy,
    otb,
    preflight,
    supply_completeness,
    supply_purchasing,
)
from agentic_company.agents.dashboard_supply_chain import render_supply_chain
from agentic_company.agents.schemas import SupplyPlan
from agentic_company.agents.weekly_actions import apply_supply
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine import inventory, replenishment
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import procure_to_pay, procure_to_pay_catalog_policy
from agentic_company.state import read_state


def _short_world(tmp_path):
    conn = init_db(tmp_path / "supply-completeness.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = opening + timedelta(days=1)
    sku = "SKU-0101"
    conn.execute(
        "UPDATE ops.inventory_snapshots SET on_hand_units = 0, "
        "on_order_units = 0, allocated_units = 0, available_units = 0, "
        "days_of_supply = 0, is_stocked_out = true "
        "WHERE sim_date = ? AND sku = ?",
        [opening, sku],
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price) "
        "VALUES ('OI-SUPPLY-NEED', 'O-SUPPLY-NEED', ?, ?, 2800, 48)",
        [opening, sku],
    )
    return conn, sim_date, sku


def _plan(**updates) -> SupplyPlan:
    return SupplyPlan(
        rationale="Review every deterministic replenishment candidate.",
        memo_summary="Completed the replenishment review.",
        **updates,
    )


def _qualify_alternate(conn, sim_date, sku, supplier_id="SUP-002"):
    conn.execute(
        """
        INSERT OR REPLACE INTO catalog.sku_supplier_terms
        (sku, supplier_id, quote_id, moq_units, lead_time_days, deposit_pct,
         payment_terms_days, effective_date, status, unit_cost)
        VALUES (?, ?, 'QUAL-ROUTING-TEST', 750, 21, 0.30, 30, ?, 'active', 11.50)
        """,
        [sku, supplier_id, sim_date - timedelta(days=1)],
    )


def _record_short_close(conn, sim_date, sku, supplier_id="SUP-001"):
    completed = sim_date - timedelta(days=1)
    conn.execute(
        """
        INSERT INTO ops.purchase_orders
        (po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost,
         freight_mode, order_date, status)
        VALUES ('PO-ROUTING-SHORT', ?, ?, ?, 1000, 12, 12000,
                'ocean', ?, 'short_closed')
        """,
        [
            completed - timedelta(days=30),
            supplier_id,
            sku,
            completed - timedelta(days=30),
        ],
    )
    conn.execute(
        """
        INSERT INTO ops.inbound_containers
        (container_id, po_id, supplier_id, freight_mode, shipped_qty,
         depart_date, eta_date, arrival_date, discharge_date, status)
        VALUES ('CONT-ROUTING-SHORT', 'PO-ROUTING-SHORT', ?, 'ocean', 700,
                ?, ?, ?, ?, 'discharged')
        """,
        [
            supplier_id,
            completed - timedelta(days=20),
            completed,
            completed,
            completed,
        ],
    )
    conn.execute(
        """
        INSERT INTO ops.po_receipts
        (receipt_id, sim_date, po_id, sku, qty_expected, qty_received,
         qty_damaged, received_date)
        VALUES ('REC-ROUTING-SHORT', ?, 'PO-ROUTING-SHORT', ?, 1000, 700, 0, ?)
        """,
        [completed, sku, completed],
    )


def test_empty_supply_plan_cannot_silently_omit_replenishment(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        candidates = replenishment.replenishment_candidates(conn, sim_date)
        assert [candidate.sku for candidate in candidates] == [sku]
        assert candidates[0].recommended_qty > 0
        assert candidates[0].supplier_id is not None

        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(),
        )

        assert [(item.code, item.subject) for item in result.material] == [
            ("replenishment_candidate_omitted", sku)
        ]
    finally:
        conn.close()


def test_live_purchase_request_prevents_duplicate_replenishment(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        candidate = replenishment.replenishment_candidates(conn, sim_date)[0]
        conn.execute(
            "INSERT INTO ops.po_requests "
            "(po_request_id, sim_date, sku, qty, status) "
            "VALUES ('POR-EXISTING', ?, ?, ?, 'approved')",
            [sim_date, sku, candidate.recommended_qty],
        )

        assert replenishment.replenishment_candidates(conn, sim_date) == ()

        conn.execute(
            "UPDATE ops.po_requests SET status = 'denied' "
            "WHERE po_request_id = 'POR-EXISTING'"
        )
        assert [
            item.sku
            for item in replenishment.replenishment_candidates(conn, sim_date)
        ] == [sku]
    finally:
        conn.close()


def test_token_purchase_does_not_complete_a_larger_replenishment_need(
    tmp_path,
) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        candidate = replenishment.replenishment_candidates(conn, sim_date)[0]
        assert candidate.recommended_qty > 1
        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(
                purchase_orders=[
                    {
                        "sku": sku,
                        "qty": 1,
                        "supplier_id": candidate.supplier_id,
                        "freight": "ocean",
                    }
                ]
            ),
        )

        issue = next(
            item
            for item in result.material
            if item.code == "unsupported_replenishment_disposition"
        )
        assert issue.evidence["covered_qty"] < candidate.recommended_qty
    finally:
        conn.close()


def test_order_multiple_rounding_does_not_create_false_partial_buy() -> None:
    """A full candidate buy must survive the plan-path quantity clamp."""
    assert supply_purchasing.clamp_qty(
        1260,
        1200,
        166.0,
        order_multiple=90,
    ) == 1260


def test_unqualified_supplier_purchase_does_not_complete_replenishment(
    tmp_path,
) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        candidate = replenishment.replenishment_candidates(conn, sim_date)[0]
        assert candidate.supplier_id != "SUP-002"
        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(
                purchase_orders=[
                    {
                        "sku": sku,
                        "qty": candidate.recommended_qty,
                        "supplier_id": "SUP-002",
                        "freight": "ocean",
                    }
                ]
            ),
        )

        assert any(
            item.code == "replenishment_candidate_omitted"
            for item in result.material
        )
    finally:
        conn.close()


def test_healthy_primary_remains_default_after_alternate_qualification(
    tmp_path,
) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        _qualify_alternate(conn, sim_date, sku)

        candidate = replenishment.replenishment_candidates(conn, sim_date)[0]

        assert candidate.supplier_id == "SUP-001"
        assert candidate.supplier_selection_reason == "healthy_primary"
    finally:
        conn.close()


def test_supplier_selection_uses_the_canonical_moq_fallback(tmp_path) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        conn.execute(
            "UPDATE catalog.suppliers SET moq_units = NULL "
            "WHERE supplier_id = 'SUP-001'"
        )

        selection = procure_to_pay_catalog_policy.select_supplier(
            conn, sku, sim_date
        )

        assert selection.moq_units == 500
    finally:
        conn.close()


def test_short_closing_primary_routes_replenishment_to_qualified_alternate(
    tmp_path,
) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        _qualify_alternate(conn, sim_date, sku)
        _record_short_close(conn, sim_date, sku)

        candidate = replenishment.replenishment_candidates(conn, sim_date)[0]

        assert candidate.supplier_id == "SUP-002"
        assert candidate.supplier_selection_reason == (
            "routed_from_same_sku_short_close"
        )
        assert candidate.unit_cost == 11.50
        assert candidate.moq_units >= 750
        wrong_source = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(
                purchase_orders=[
                    {
                        "sku": sku,
                        "qty": candidate.recommended_qty,
                        "supplier_id": "SUP-001",
                        "freight": "ocean",
                    }
                ]
            ),
        )
        assert any(
            issue.code == "replenishment_candidate_omitted"
            for issue in wrong_source.material
        )
        prepared, skipped = supply_purchasing.prepare_purchases(
            conn,
            sim_date,
            _plan(
                purchase_orders=[
                    {
                        "sku": sku,
                        "qty": candidate.recommended_qty,
                        "supplier_id": "SUP-002",
                        "freight": "ocean",
                    }
                ]
            ),
        )
        assert not skipped
        assert prepared[0].supplier_id == "SUP-002"
        assert prepared[0].unit_cost == 11.50
        briefing = render_supply_chain(conn, sim_date)
        assert "routed_from_same_sku_short_close" in briefing
        assert f"| {sku} | SUP-002 |" in briefing

        state = read_state(conn)
        assert state is not None
        params = resolve_params(
            conn,
            sim_date,
            company_profile=state.company_profile,
            persist=False,
        )
        tick = TickContext.load(conn, state.seed, state.company_profile)
        ctx = build_day_context(tick, sim_date, params)
        ctx.refresh_allocations()
        inventory.auto_replenish(ctx)

        assert conn.execute(
            "SELECT supplier_id, est_unit_cost FROM ops.po_requests "
            "WHERE sim_date = ? AND sku = ? AND request_type = 'auto_replenish'",
            [sim_date, sku],
        ).fetchone() == ("SUP-002", 11.50)
    finally:
        conn.close()


def test_repeat_buy_from_short_closing_primary_is_blocked_when_backup_exists(
    tmp_path,
) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        _qualify_alternate(conn, sim_date, sku)
        _record_short_close(conn, sim_date, sku)

        result = procure_to_pay.request_purchase(
            conn,
            procure_to_pay.RequestPurchase(
                command_id="REQUEST-RISKY-PRIMARY",
                sim_date=sim_date,
                request_id="POR-RISKY-PRIMARY",
                sku=sku,
                qty=1000,
                supplier_id="SUP-001",
                freight_mode="ocean",
                needed_by=None,
                requested_by="supply_chain",
                est_unit_cost=12.0,
                est_freight_cost=100.0,
                est_total_cost=12_100.0,
                request_type="within_otb",
            ),
        )

        assert not result.accepted
        assert (
            result.reason_code
            is procure_to_pay.ReasonCode.SUPPLIER_SHORT_CLOSE
        )
        assert conn.execute(
            "SELECT count(*) FROM ops.po_requests "
            "WHERE po_request_id = 'POR-RISKY-PRIMARY'"
        ).fetchone() == (0,)
    finally:
        conn.close()


def test_short_close_does_not_deadlock_a_sku_without_an_alternate(
    tmp_path,
) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        _record_short_close(conn, sim_date, sku)

        candidate = replenishment.replenishment_candidates(conn, sim_date)[0]
        result = procure_to_pay.request_purchase(
            conn,
            procure_to_pay.RequestPurchase(
                command_id="REQUEST-ONLY-SOURCE",
                sim_date=sim_date,
                request_id="POR-ONLY-SOURCE",
                sku=sku,
                qty=1000,
                supplier_id="SUP-001",
                freight_mode="ocean",
                needed_by=None,
                requested_by="supply_chain",
                est_unit_cost=12.0,
                est_freight_cost=100.0,
                est_total_cost=12_100.0,
                request_type="within_otb",
            ),
        )

        assert candidate.supplier_id == "SUP-001"
        assert candidate.supplier_selection_reason.startswith(
            "risky_primary_no_healthy_alternate"
        )
        assert result.accepted
    finally:
        conn.close()


def test_prelaunch_sku_is_candidate_and_mechanical_fallback_can_order_it(
    tmp_path,
) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        launch_date = sim_date + timedelta(days=30)
        conn.execute(
            "UPDATE catalog.skus SET launch_date = ? WHERE sku = ?",
            [launch_date, sku],
        )
        candidates = replenishment.replenishment_candidates(conn, sim_date)
        assert [candidate.sku for candidate in candidates] == [sku]

        state = read_state(conn)
        assert state is not None
        params = resolve_params(
            conn,
            sim_date,
            company_profile=state.company_profile,
            persist=False,
        )
        tick = TickContext.load(conn, state.seed, state.company_profile)
        ctx = build_day_context(tick, sim_date, params)
        ctx.refresh_allocations()
        inventory.auto_replenish(ctx)

        assert conn.execute(
            "SELECT count(*) FROM ops.po_requests "
            "WHERE sim_date = ? AND sku = ? AND request_type = 'auto_replenish'",
            [sim_date, sku],
        ).fetchone()[0] == 1
    finally:
        conn.close()
def test_demand_backed_lot_releases_without_open_to_buy(tmp_path) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        state = read_state(conn)
        assert state is not None
        params = resolve_params(
            conn,
            sim_date,
            company_profile=state.company_profile,
            persist=False,
        )
        tick = TickContext.load(conn, state.seed, state.company_profile)
        ctx = build_day_context(tick, sim_date, params)
        ctx.tick.settings.purchasing.default_monthly_otb = 1.0
        ctx.refresh_allocations()

        qty = 2_000
        unit_cost = float(
            conn.execute(
                "SELECT unit_cost FROM catalog.skus WHERE sku = ?", [sku]
            ).fetchone()[0]
        )
        freight = inventory.freight_cost_for(ctx, "ocean", qty)
        landed = round(unit_cost * qty + freight, 2)
        request = procure_to_pay.RequestPurchase(
            command_id="DEMAND-BACKED-REQUEST",
            sim_date=sim_date,
            request_id="POR-DEMAND-BACKED",
            sku=sku,
            qty=qty,
            supplier_id="SUP-001",
            freight_mode="ocean",
            needed_by=None,
            requested_by="replenishment_policy",
            est_unit_cost=unit_cost,
            est_freight_cost=freight,
            est_total_cost=landed,
            request_type="auto_replenish",
            demand_backed_qty=qty,
            demand_backed_landed=landed,
            causation_type="policy",
            causation_id="reorder_point_policy",
        )
        assert procure_to_pay.request_purchase(conn, request).accepted
        assert procure_to_pay.approve_purchase_request(
            conn,
            procure_to_pay.ApprovePurchaseRequest(
                command_id="DEMAND-BACKED-APPROVE",
                sim_date=sim_date,
                request_id=request.request_id,
                actor_id="replenishment_policy",
                causation_type="policy",
                causation_id="reorder_point_policy",
            ),
        ).accepted

        results = procure_to_pay.release_approved_requests(ctx)
        assert [result.reason_code.value for result in results] == ["applied"]
        assert conn.execute(
            "SELECT count(*) FROM ops.purchase_orders WHERE po_id = ?",
            [f"PO-{sim_date:%Y%m%d}-0001"],
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_explicit_service_risk_completes_the_review(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        plan = _plan(
            replenishment_dispositions=[
                {
                    "sku": sku,
                    "action": "defer",
                    "reason": "accepted_service_risk",
                    "explanation": "Carry the visible service risk this week.",
                }
            ]
        )
        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            plan,
        )
        assert not any(
            item.code.startswith("replenishment_")
            or item.code.startswith("unsupported_replenishment")
            for item in result.material
        )

        decision_id = f"DEC-{sim_date:%Y%m%d}-supply_chain"
        conn.execute(
            "INSERT INTO ground_truth.decisions "
            "(decision_id, sim_date, agent_role, decision_type, payload, "
            "rationale, memo_summary) VALUES (?, ?, 'supply_chain', "
            "'supply_plan', ?, ?, ?)",
            [
                decision_id,
                sim_date,
                json.dumps(plan.model_dump(mode="json")),
                plan.rationale,
                plan.memo_summary,
            ],
        )
        apply_supply(conn, Settings(), sim_date, plan)
        payload = json.loads(
            conn.execute(
                "SELECT payload FROM ground_truth.decisions WHERE decision_id = ?",
                [decision_id],
            ).fetchone()[0]
        )
        assert payload["replenishment_review_complete"] is True
        assert payload["replenishment_review_version"] == 1
        assert resolve_params(conn, sim_date, persist=False).supply.auto_replenish_enabled is False
        assert (
            resolve_params(conn, sim_date + timedelta(days=7), persist=False)
            .supply.auto_replenish_enabled
            is True
        )
    finally:
        conn.close()


def test_exposure_ceiling_supports_funding_unavailable_disposition(
    tmp_path,
    monkeypatch,
) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        candidate = replenishment.replenishment_candidates(conn, sim_date)[0]

        def breached_exposure(
            _conn,
            _sim_date,
            *,
            candidate_landed,
            available_liquidity,
            revenue_multiple,
            horizon_days,
            demand_backed_landed=0.0,
        ):
            return otb.PurchaseExposure(
                trailing_28d_net_revenue=0.0,
                monthly_released=0.0,
                forward_balance_obligations=0.0,
                forward_freight_obligations=0.0,
                candidate_landed=candidate_landed,
                aggregate_exposure=candidate_landed,
                revenue_ceiling=None,
                liquidity_ceiling=candidate_landed - 0.01,
                ceiling=candidate_landed - 0.01,
            )

        monkeypatch.setattr(
            supply_completeness.otb,
            "purchase_exposure",
            breached_exposure,
        )
        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(
                replenishment_dispositions=[
                    {
                        "sku": candidate.sku,
                        "action": "escalate",
                        "reason": "funding_unavailable",
                        "explanation": (
                            "The aggregate exposure ceiling blocks release."
                        ),
                    }
                ]
            ),
        )

        assert not any(
            item.code == "unsupported_replenishment_disposition"
            for item in result.material
        )
    finally:
        conn.close()


def test_stale_disposition_is_a_warning_and_does_not_invalidate_review(
    tmp_path,
) -> None:
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        plan = _plan(
            replenishment_dispositions=[
                {
                    "sku": sku,
                    "action": "defer",
                    "reason": "accepted_service_risk",
                    "explanation": "Carry the visible service risk this week.",
                },
                {
                    "sku": "SKU-0102",
                    "action": "defer",
                    "reason": "accepted_service_risk",
                    "explanation": "Stale row from the prior review.",
                },
                {
                    "sku": "SKU-0102",
                    "action": "defer",
                    "reason": "accepted_service_risk",
                    "explanation": "Duplicate stale row from the prior review.",
                },
            ]
        )

        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            plan,
        )
        review = supply_completeness.review(
            conn,
            Settings(),
            sim_date,
            plan,
        )

        assert result.material == ()
        assert [
            (item.code, item.severity, item.subject)
            for item in result.diagnostics
            if item.code == "unknown_replenishment_candidate"
        ] == [
            ("unknown_replenishment_candidate", "warning", "SKU-0102")
        ]
        assert review.complete is True
        assert review.unknown_disposition_skus == ("SKU-0102",)
        assert review.duplicate_disposition_skus == ()
    finally:
        conn.close()


def test_false_missing_supplier_disposition_is_rejected(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(
                replenishment_dispositions=[
                    {
                        "sku": sku,
                        "action": "escalate",
                        "reason": "supplier_unavailable",
                        "explanation": "Claim the supplier is unavailable.",
                    }
                ]
            ),
        )
        assert [item.code for item in result.material] == [
            "unsupported_replenishment_disposition"
        ]
    finally:
        conn.close()


def test_recorded_draft_cannot_edit_away_the_candidate_it_was_shown(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        assert [
            item.sku
            for item in replenishment.replenishment_candidates(conn, sim_date)
        ] == [sku]
        draft = _plan(
            reorder_point_updates=[
                {
                    "sku": sku,
                    "reorder_point_units": 0,
                    "safety_stock_units": 0,
                }
            ]
        )
        conn.execute(
            "INSERT INTO ground_truth.decisions "
            "(decision_id, sim_date, agent_role, decision_type, payload, "
            " rationale, memo_summary) VALUES (?, ?, 'supply_chain', "
            " 'supply_plan', ?, ?, ?)",
            [
                f"DEC-{sim_date:%Y%m%d}-supply_chain",
                sim_date,
                draft.model_dump_json(),
                draft.rationale,
                draft.memo_summary,
            ],
        )

        # Coordinated preflight and apply run after this row exists. They must
        # still review the pre-decision candidate surface rendered to Supply.
        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            draft,
        )
        assert [(item.code, item.subject) for item in result.material] == [
            ("replenishment_candidate_omitted", sku)
        ]
    finally:
        conn.close()


def test_recorded_draft_cannot_shrink_the_purchase_it_was_shown(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        candidate = replenishment.replenishment_candidates(conn, sim_date)[0]
        draft = _plan(
            purchase_orders=[
                {
                    "sku": sku,
                    "qty": candidate.recommended_qty,
                    "supplier_id": candidate.supplier_id,
                    "freight": "ocean",
                }
            ],
            reorder_point_updates=[
                {
                    "sku": sku,
                    "reorder_point_units": 0,
                    "safety_stock_units": 0,
                }
            ],
        )
        conn.execute(
            "INSERT INTO ground_truth.decisions "
            "(decision_id, sim_date, agent_role, decision_type, payload, "
            " rationale, memo_summary) VALUES (?, ?, 'supply_chain', "
            " 'supply_plan', ?, ?, ?)",
            [
                f"DEC-{sim_date:%Y%m%d}-supply_chain",
                sim_date,
                draft.model_dump_json(),
                draft.rationale,
                draft.memo_summary,
            ],
        )

        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            draft,
        )
        assert not any(
            item.code == "unsupported_replenishment_disposition"
            for item in result.material
        )
    finally:
        conn.close()


def test_supply_briefing_exposes_every_replenishment_candidate(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        briefing = render_supply_chain(conn, sim_date, settings=Settings())
        assert "## Reorders due" in briefing
        assert sku in briefing
        assert "Buy each or answer it in `replenishment_dispositions`" in briefing
    finally:
        conn.close()


def test_constrained_supply_sees_and_can_execute_dead_stock_envelope(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        snapshot = sim_date - timedelta(days=1)
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 100000, "
            "allocated_units = 0, available_units = 100000, "
            "is_stocked_out = false, is_dead_stock = true "
            "WHERE sim_date = ? AND sku = ?",
            [snapshot, sku],
        )
        initial = operating_policy.dead_stock_liquidation_candidates(
            conn, sim_date
        )[0]
        on_hand = (
            initial.baseline_reserve_units + initial.minimum_reserve_units
        ) // 2
        assert (
            initial.minimum_reserve_units
            < on_hand
            <= initial.baseline_reserve_units
        )
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = ?, "
            "available_units = ?, pallets_occupied = ? "
            "WHERE sim_date = ? AND sku = ?",
            [
                on_hand,
                on_hand,
                on_hand / initial.units_per_pallet,
                snapshot,
                sku,
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO ops.warehouse_shifts "
            "(sim_date, shifts, pallet_capacity, pallets_used) "
            "VALUES (?, 1, 100, 100)",
            [snapshot],
        )

        candidate = operating_policy.dead_stock_liquidation_candidates(
            conn, sim_date
        )[0]
        assert candidate.liquidatable_units == 0
        assert candidate.max_liquidatable_units > 0
        briefing = render_supply_chain(conn, sim_date, settings=Settings())
        assert "## Dead-stock actions" in briefing
        assert f"| {sku} |" in briefing
        assert f"{candidate.max_liquidatable_units:,}" in briefing

        omitted = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(),
        )
        assert any(
            item.code == "dead_inventory_local_action_available"
            and item.subject == sku
            for item in omitted.material
        )

        executable = _plan(
            reorder_point_updates=[
                {
                    "sku": sku,
                    "reorder_point_units": candidate.minimum_reorder_point_units,
                    "safety_stock_units": candidate.minimum_safety_stock_units,
                }
            ],
            liquidation_proposals=[
                {
                    "sku": sku,
                    "qty": candidate.max_liquidatable_units,
                    "rationale": "Clear dead stock to release constrained pallets.",
                }
            ],
            replenishment_dispositions=[
                {
                    "sku": sku,
                    "action": "defer",
                    "reason": "accepted_service_risk",
                    "explanation": (
                        "Accept the bounded service risk while clearing dead stock."
                    ),
                }
            ],
        )
        accepted = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            executable,
        )
        assert not any(
            item.code.startswith("dead_inventory")
            or item.code.startswith("liquidation_")
            for item in accepted.material
        )
    finally:
        conn.close()


def test_dead_stock_preflight_uses_the_appliers_per_field_clamp(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        snapshot = sim_date - timedelta(days=1)
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 100000, "
            "allocated_units = 0, available_units = 100000, "
            "is_stocked_out = false, is_dead_stock = true "
            "WHERE sim_date = ? AND sku = ?",
            [snapshot, sku],
        )
        formula = operating_policy.reorder_policy_formula(conn, sim_date)[sku]
        ceiling = operating_policy.override_ceilings(conn, sim_date)[sku]
        initial = operating_policy.dead_stock_liquidation_candidates(
            conn, sim_date
        )[0]
        requested_reorder = 0
        requested_safety = formula.safety_stock_units
        applied_reorder, applied_safety = operating_policy.clamp_reorder_point(
            requested_reorder,
            requested_safety,
            formula,
            ceiling=ceiling,
        )
        applied_reserve = applied_reorder + applied_safety
        old_sum_only_reserve = max(
            initial.minimum_reserve_units,
            requested_reorder + requested_safety,
        )
        assert applied_reserve > old_sum_only_reserve

        on_hand = applied_reserve + 100
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = ?, "
            "available_units = ?, pallets_occupied = ? "
            "WHERE sim_date = ? AND sku = ?",
            [
                on_hand,
                on_hand,
                on_hand / initial.units_per_pallet,
                snapshot,
                sku,
            ],
        )
        plan = _plan(
            reorder_point_updates=[
                {
                    "sku": sku,
                    "reorder_point_units": requested_reorder,
                    "safety_stock_units": requested_safety,
                }
            ],
            liquidation_proposals=[
                {
                    "sku": sku,
                    "qty": 101,
                    "rationale": "Liquidate one unit beyond the applied policy.",
                }
            ],
        )

        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            plan,
        )

        issue = next(
            item
            for item in result.material
            if item.code == "liquidation_exceeds_executable_excess"
        )
        assert issue.subject == sku
        assert "releases only 100" in issue.message
    finally:
        conn.close()


def test_dead_stock_envelope_is_zero_while_inbound_units_are_committed(tmp_path):
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        snapshot = sim_date - timedelta(days=1)
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 100000, "
            "allocated_units = 0, available_units = 100000, "
            "is_stocked_out = false, is_dead_stock = true "
            "WHERE sim_date = ? AND sku = ?",
            [snapshot, sku],
        )
        conn.execute(
            "INSERT INTO ops.purchase_orders "
            "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
            "freight_mode, freight_cost, deposit_amount, balance_amount, "
            "order_date, expected_ship_date, expected_arrival_date, status, "
            "approved_by) "
            "VALUES ('PO-DEAD-INBOUND', ?, 'SUP-001', ?, 10000, 10, 100000, "
            "'ocean', 1000, 30000, 71000, ?, ?, ?, 'in_production', 'finance')",
            [
                snapshot,
                sku,
                snapshot,
                sim_date + timedelta(days=14),
                sim_date + timedelta(days=44),
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO ops.warehouse_shifts "
            "(sim_date, shifts, pallet_capacity, pallets_used) "
            "VALUES (?, 1, 100, 100)",
            [snapshot],
        )

        candidate = operating_policy.dead_stock_liquidation_candidates(
            conn, sim_date
        )[0]
        assert candidate.inbound_pipeline_units == 10000
        assert candidate.liquidatable_units == 0
        assert candidate.max_liquidatable_units == 0

        briefing = render_supply_chain(conn, sim_date, settings=Settings())
        assert "## Dead-stock actions" in briefing
        assert f"| {sku} |" in briefing
        assert "10,000" in briefing

        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(),
        )
        assert not any(
            item.code == "dead_inventory_local_action_available"
            for item in result.material
        )
    finally:
        conn.close()


def _dead_sku_with_inbound_po(conn, sim_date, sku):
    snapshot = sim_date - timedelta(days=1)
    conn.execute(
        "UPDATE ops.inventory_snapshots SET on_hand_units = 100000, "
        "allocated_units = 0, available_units = 100000, "
        "is_stocked_out = false, is_dead_stock = true "
        "WHERE sim_date = ? AND sku = ?",
        [snapshot, sku],
    )
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
        "freight_mode, freight_cost, deposit_amount, balance_amount, "
        "order_date, expected_ship_date, expected_arrival_date, status, "
        "approved_by) "
        "VALUES ('PO-DEAD-INBOUND', ?, 'SUP-001', ?, 10000, 10, 100000, "
        "'ocean', 1000, 30000, 71000, ?, ?, ?, 'in_production', 'finance')",
        [
            snapshot,
            sku,
            snapshot,
            sim_date + timedelta(days=14),
            sim_date + timedelta(days=44),
        ],
    )


def test_a_liquidation_proposal_for_an_inbound_open_sku_fails_preflight(
    tmp_path,
):
    # Before the preflight covered zero-envelope candidates, this proposal
    # sailed through and was rejected at execution with inbound_pipeline_open.
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        _dead_sku_with_inbound_po(conn, sim_date, sku)
        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(
                liquidation_proposals=[
                    {
                        "sku": sku,
                        "qty": 1_000,
                        "rationale": "Dispose while the pipeline is open.",
                    }
                ],
            ),
        )
        issue = next(
            item
            for item in result.material
            if item.code == "liquidation_exceeds_executable_excess"
            and item.subject == sku
        )
        assert "inbound units are still committed" in issue.message
        assert issue.evidence["inbound_pipeline_units"] == 10000
    finally:
        conn.close()


def test_cancelling_the_inbound_po_in_the_same_plan_satisfies_preflight(
    tmp_path,
):
    # Cancellations execute before liquidations within one plan, so the
    # coherent cancel-then-dispose plan must not be flagged as inexecutable.
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        _dead_sku_with_inbound_po(conn, sim_date, sku)
        result = preflight.preflight_plan(
            conn,
            Settings(),
            sim_date,
            "supply_chain",
            _plan(
                cancel_purchase_order_ids=["PO-DEAD-INBOUND"],
                liquidation_proposals=[
                    {
                        "sku": sku,
                        "qty": 1_000,
                        "rationale": "Cancel the inbound PO, then dispose.",
                    }
                ],
            ),
        )
        assert not any(
            item.code == "liquidation_exceeds_executable_excess"
            for item in result.material
        )
    finally:
        conn.close()


def test_dead_stock_envelope_is_floored_at_open_wholesale_backlog(tmp_path):
    # The handler never releases units a retailer has already bought, so the
    # published envelope cannot exceed on-hand minus the open backlog.
    conn, sim_date, sku = _short_world(tmp_path)
    try:
        snapshot = sim_date - timedelta(days=1)
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 100000, "
            "allocated_units = 0, available_units = 100000, "
            "is_stocked_out = false, is_dead_stock = true "
            "WHERE sim_date = ? AND sku = ?",
            [snapshot, sku],
        )
        before = operating_policy.dead_stock_liquidation_candidates(
            conn, sim_date
        )[0]
        backlog = before.max_liquidatable_units - 5_000
        assert backlog > before.baseline_reserve_units
        # Dated outside every trailing demand window (the reserve formula reads
        # 56 days) so the order is pure open backlog: it must floor the
        # envelope without inflating the measured reserve formula.
        order_day = sim_date - timedelta(days=70)
        conn.execute(
            "INSERT INTO wholesale.wholesale_orders "
            "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, "
            " qty_shipped, unit_price, order_date, requested_ship_date, "
            " status) VALUES ('WO-DEAD-BACKLOG', ?, 'ACC-001', ?, ?, 0, 24.0, "
            "?, ?, 'pending')",
            [
                order_day,
                sku,
                backlog,
                order_day,
                sim_date + timedelta(days=14),
            ],
        )
        conn.execute(
            "INSERT INTO wholesale.wholesale_order_items "
            "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, "
            " qty, unit_price) "
            "VALUES ('WO-DEAD-BACKLOG-00', 'WO-DEAD-BACKLOG', ?, ?, ?, 24.0)",
            [order_day, sku, backlog],
        )

        after = operating_policy.dead_stock_liquidation_candidates(
            conn, sim_date
        )[0]
        assert after.open_wholesale_backlog_units == backlog
        assert after.max_liquidatable_units == 100000 - backlog
        assert after.liquidatable_units <= after.max_liquidatable_units
    finally:
        conn.close()
