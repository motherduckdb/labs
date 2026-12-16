from __future__ import annotations

import json
import math
from datetime import date, timedelta

import pytest

from agentic_company.db import init_db
from agentic_company.agents.schemas import (
    RECEIVING_PRIORITY_MODE,
    CEODecision,
    FacilityActionResult,
    WarehousePlan,
)
from agentic_company.agents.dashboard_finance import render_finance
from agentic_company.agents.department_recording import record_decision
from agentic_company.agents.dashboard_supply_chain import render_supply_chain
from agentic_company.agents.dashboard_warehouse import render_warehouse
from agentic_company.engine import warehouse
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import procure_to_pay_daily
from agentic_company.simulation import run_tick
from agentic_company.state import read_state, write_state

from fixtures import seed_fixture_world


def test_facility_capacity_is_the_ceo_action_and_warehouse_only_replays_it():
    warehouse_plan = WarehousePlan(
        receiving_priority_policy={
            "mode": "sku_sequence",
            "sku_sequence": ["SKU-0102"],
        },
        rationale="Protect the launch receipt.",
        memo_summary="Space is tight; escalating for overflow.",
    )
    ceo_decision = CEODecision(
        facility_action="permanent_expansion",
        facility_action_pallets=100,
        quarterly_goal="Keep service levels stable.",
        cx_refund_leniency=0.5,
        rationale="Approve a durable bottleneck fix.",
        memo_summary="Capacity expansion approved.",
    )
    assert warehouse_plan.facility_action == "none"
    assert warehouse_plan.receiving_priority_policy.sku_sequence == [
        "SKU-0102"
    ]
    assert ceo_decision.facility_action == "permanent_expansion"

    warehouse_schema = WarehousePlan.model_json_schema()["properties"]
    assert "facility_action" not in warehouse_schema
    assert "facility_action_pallets" not in warehouse_schema
    assert "facility_action" in CEODecision.model_json_schema()["properties"]

    # A pre-migration warehouse payload still parses, so the engine can keep
    # honouring the commitment it already applied.
    legacy = WarehousePlan.model_validate(
        {
            "shifts": 1,
            "facility_action": "emergency_3pl",
            "facility_action_pallets": 12,
            "rationale": "Overflow the launch receipt.",
            "memo_summary": "Using short-term overflow.",
        }
    )
    assert legacy.facility_action_pallets == 12


def test_applier_enriched_facility_payloads_still_parse_on_replay(tmp_path):
    """Every branch the applier can write back must survive model_validate.

    `_apply_facility_action` persists its verdict onto the decision payload it
    acted on, so recorded CEO and warehouse decisions carry a field no provider
    ever emitted. Drive the applier rather than hand-writing the shape, so a
    new key in the result dict fails here instead of on a checkpoint replay.
    """
    conn = init_db(tmp_path / "facility-result-replay.duckdb")
    opening = seed_fixture_world(conn)
    cases = [
        ("warehouse_plan", "emergency_3pl", 10, False, "applied", ""),
        ("ceo_decision", "permanent_expansion", 10, False, "applied", ""),
        (
            "warehouse_plan",
            "permanent_expansion",
            100,
            True,
            "rejected",
            "unaffordable_after_commitments",
        ),
        ("ceo_decision", "emergency_3pl", 0, False, "rejected", "non_positive_pallets"),
    ]
    models = {"warehouse_plan": WarehousePlan, "ceo_decision": CEODecision}
    try:
        for offset, (
            decision_type,
            action,
            pallets,
            starve_cash,
            expected_status,
            expected_reason,
        ) in enumerate(cases):
            sim_date = opening + timedelta(days=1 + offset)
            decision_id = f"DEC-FACILITY-{offset}"
            payload = {
                "facility_action": action,
                "facility_action_pallets": pallets,
            }
            if decision_type == "ceo_decision":
                payload["cx_refund_leniency"] = 0.5
            _decision(conn, sim_date, decision_id, payload, decision_type)
            ctx = _context_for(conn, sim_date)
            if starve_cash:
                ctx.opening_cash = ctx.params.finance.min_cash_buffer + 1
            warehouse.plan_day(ctx)

            recorded = json.loads(
                conn.execute(
                    "SELECT payload FROM ground_truth.decisions "
                    "WHERE decision_id = ?",
                    [decision_id],
                ).fetchone()[0]
            )
            result = recorded["facility_action_result"]
            assert result["status"] == expected_status
            assert result.get("reason", "") == expected_reason
            # The typed contract must cover the applier's keys, not a subset.
            assert set(result) <= set(FacilityActionResult.model_fields)

            replayed = models[decision_type].model_validate(
                {**recorded, "rationale": "test", "memo_summary": "test"}
            )
            assert replayed.facility_action_result is not None
            assert replayed.facility_action_result.status == expected_status
    finally:
        conn.close()


def test_shift_prose_the_plan_does_not_schedule_lands_as_a_logged_warning(
    tmp_path,
):
    """A promised shift count the payload never executes must stay visible.

    `shifts` unset runs the derived schedule, so prose promising an exact count
    is a claim the plan does not carry out; an override naming a different
    count contradicts the memo outright. Both are warnings, not line stops.
    """
    promised = WarehousePlan(
        rationale="Backlog is heavy, so we are switching to 3 shifts this week.",
        memo_summary="The dock runs hot until the container queue clears.",
    )
    [mismatch] = promised.prose_action_mismatches()
    assert mismatch.fields == ("shifts",)
    assert mismatch.claimed == "switching to 3 shifts"
    assert "3 shift(s)" in mismatch.message
    assert "shifts is unset" in mismatch.message

    contradicted = promised.model_copy(update={"shifts": 1})
    [contradiction] = contradicted.prose_action_mismatches()
    assert "shifts=1" in contradiction.message

    honoured = promised.model_copy(update={"shifts": 3})
    assert honoured.prose_action_mismatches() == []

    hedged = WarehousePlan(
        rationale="We may move to 3 shifts if the container queue persists.",
        memo_summary="Watching dock throughput before committing labour.",
    )
    assert hedged.prose_action_mismatches() == []

    # Narrating the schedule the ERP derives is exactly what an unset override
    # is supposed to look like, so it must not warn.
    described = WarehousePlan(
        rationale="The derived schedule runs 2 shifts, which fits the backlog.",
        memo_summary="Leaving the shift count to the formula.",
    )
    assert described.prose_action_mismatches() == []

    # A spelled-out count is the same promise as a numeral.
    spelled = WarehousePlan(
        rationale="We are moving to three shifts to clear the backlog.",
        memo_summary="Labour ramps until the queue drains.",
    )
    [worded] = spelled.prose_action_mismatches()
    assert "3 shift(s)" in worded.message

    # A qualifier after the count still hedges it, and present-state narration
    # of the running schedule is a report, not a promise.
    conditional = WarehousePlan(
        rationale=(
            "The dock moves to 3 shifts if volume grows, but we are "
            "running 2 shifts now."
        ),
        memo_summary="Holding the current schedule while volume is flat.",
    )
    assert conditional.prose_action_mismatches() == []

    historical = WarehousePlan(
        rationale=(
            "Last quarter we moved to 3 shifts. This week we are running "
            "1 shift while inbound stays light."
        ),
        memo_summary="Shift history for context; no change planned.",
    )
    assert historical.prose_action_mismatches() == []

    # An explicit future keeps its time word, history in a neighbouring
    # proposition does not silence a commitment, and a hedge about adequacy
    # is not a hedge about the move.
    for committed_rationale in (
        "We will run 3 shifts today to clear the arrivals.",
        "We plan to schedule three shifts this week.",
        "We ran 2 shifts last quarter and are moving to 3 shifts this week.",
        "We are moving to 3 shifts, which may be enough.",
    ):
        committed = WarehousePlan(
            rationale=committed_rationale,
            memo_summary="Labour commitment for the coming week.",
        )
        [claim] = committed.prose_action_mismatches()
        assert "3 shift(s)" in claim.message, committed_rationale

    for narrated_rationale in (
        "Yesterday we moved to 3 shifts.",
        "We moved to 3 shifts in June.",
    ):
        narrated = WarehousePlan(
            rationale=narrated_rationale,
            memo_summary="Schedule history for context.",
        )
        assert narrated.prose_action_mismatches() == [], narrated_rationale

    conn = init_db(tmp_path / "shift-prose-warning.duckdb")
    try:
        record_decision(conn, date(2026, 1, 5), "warehouse", promised, None)
        message, detail = conn.execute(
            "SELECT message, detail FROM sim.run_log WHERE level = 'WARN' "
            "AND component = 'agents.prose_contract.warehouse'"
        ).fetchone()
        assert "prose commits to running 3 shift(s)" in message
        assert json.loads(detail)["fields"] == ["shifts"]
    finally:
        conn.close()


def _world(tmp_path):
    conn = init_db(tmp_path / "warehouse.duckdb")
    opening = seed_fixture_world(conn)
    return conn, _context_for(conn, opening + timedelta(days=1))


def _context_for(conn, sim_date: date):
    state = read_state(conn)
    assert state is not None
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, sim_date, resolve_params(conn, sim_date, persist=False))
    return ctx


def _decision(
    conn,
    sim_date: date,
    decision_id: str,
    payload: dict,
    decision_type: str = "warehouse_plan",
):
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, ?, ?, ?, 'test', 'test')",
        [decision_id, sim_date, "warehouse" if decision_type == "warehouse_plan" else "ceo", decision_type, json.dumps(payload)],
    )


def _arrived_container(conn, sim_date: date, po_id: str, container_id: str, sku: str):
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, freight_mode, "
        "freight_cost, deposit_amount, balance_amount, order_date, expected_ship_date, "
        "expected_arrival_date, status, approved_by) "
        "VALUES (?, ?, 'SUP-001', ?, 5, 10, 50, 'ocean', 5, 15, 35, ?, ?, ?, 'in_transit', 'finance')",
        [po_id, sim_date, sku, sim_date, sim_date, sim_date],
    )
    conn.execute(
        "INSERT INTO ops.inbound_containers "
        "(container_id, po_id, supplier_id, freight_mode, shipped_qty, depart_date, eta_date, "
        "arrival_date, demurrage_days, demurrage_cost, status) "
        "VALUES (?, ?, 'SUP-001', 'ocean', 5, ?, ?, ?, 0, 0, 'arrived')",
        [container_id, po_id, sim_date, sim_date, sim_date],
    )


def test_receiving_priority_selects_container_and_records_result(tmp_path):
    conn, ctx = _world(tmp_path)
    try:
        _arrived_container(
            conn, ctx.sim_date, "PO-LOW", "CNT-A-LOW", "SKU-0101"
        )
        _arrived_container(
            conn, ctx.sim_date, "PO-HIGH", "CNT-Z-HIGH", "SKU-0102"
        )
        _decision(
            conn,
            ctx.sim_date,
            "DEC-RECEIVING-PRIORITY",
            {
                "receiving_priority_policy": {
                    "mode": "sku_sequence",
                    "sku_sequence": ["SKU-0102", "SKU-0101"],
                }
            },
        )

        ctx.receive_capacity_remaining = 5
        ctx.params.warehouse.pallet_capacity = ctx.pallets_used() + 5 / 240
        results = procure_to_pay_daily.receive_containers(ctx)

        assert len(results) == 1
        assert conn.execute(
            "SELECT container_id FROM ops.po_receipts WHERE sim_date = ?",
            [ctx.sim_date],
        ).fetchone()[0] == "CNT-Z-HIGH"
        outcome, reason, detail = conn.execute(
            "SELECT outcome, reason_code, detail FROM workflow.events "
            "WHERE event_type = 'receiving_priority_ruling'",
        ).fetchone()
        assert (outcome, reason) == (
            "accepted",
            "sku_sequence_applied",
        )
        persisted = json.loads(detail)
        assert persisted["requested_skus"] == ["SKU-0102", "SKU-0101"]
        assert persisted["applied_skus"][:2] == ["SKU-0102", "SKU-0101"]

        briefing = render_warehouse(
            conn, ctx.sim_date + timedelta(days=1)
        )
        assert "Prior receiving-priority outcomes" in briefing
        assert "accepted / sku_sequence_applied" in briefing
        assert "RECEIVING-PRIORITY-DEC-RECEIVING-PRIORITY" in briefing

        log_detail = conn.execute(
            "SELECT detail FROM sim.run_log WHERE component = 'engine.warehouse' "
            "AND sim_date = ? ORDER BY ts DESC LIMIT 1",
            [ctx.sim_date],
        ).fetchone()[0]
        assert json.loads(log_detail)["ordered_containers"][:2] == [
            "CNT-Z-HIGH",
            "CNT-A-LOW",
        ]
    finally:
        conn.close()


def test_invalid_exact_receiving_priority_is_rejected_without_partial_fallback(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    try:
        _arrived_container(
            conn, ctx.sim_date, "PO-LOW", "CNT-A-LOW", "SKU-0101"
        )
        _arrived_container(
            conn, ctx.sim_date, "PO-HIGH", "CNT-Z-HIGH", "SKU-0102"
        )
        _decision(
            conn,
            ctx.sim_date,
            "DEC-INVALID-RECEIVING-PRIORITY",
            {
                "receiving_priority_policy": {
                    "mode": "sku_sequence",
                    "sku_sequence": ["SKU-9999", "SKU-0102"],
                }
            },
        )

        ctx.receive_capacity_remaining = 5
        ctx.params.warehouse.pallet_capacity = ctx.pallets_used() + 5 / 240
        procure_to_pay_daily.receive_containers(ctx)

        # The invalid policy does not partially promote the one valid SKU.
        assert conn.execute(
            "SELECT container_id FROM ops.po_receipts WHERE sim_date = ?",
            [ctx.sim_date],
        ).fetchone()[0] == "CNT-A-LOW"
        outcome, reason, detail = conn.execute(
            "SELECT outcome, reason_code, detail FROM workflow.events "
            "WHERE event_type = 'receiving_priority_ruling'",
        ).fetchone()
        assert (outcome, reason) == (
            "rejected",
            "unknown_or_inactive_sku",
        )
        persisted = json.loads(detail)
        assert persisted["fallback_mode"] == "fifo_oldest"
        assert persisted["satisfied_skus"] == []
        assert persisted["applied_skus"] == ["SKU-0101", "SKU-0102"]
        assert persisted["ordered_container_ids"] == [
            "CNT-A-LOW",
            "CNT-Z-HIGH",
        ]
    finally:
        conn.close()


def test_completed_sequence_sku_is_satisfied_and_remaining_order_stays_explicit(
    tmp_path,
):
    conn, first_ctx = _world(tmp_path)
    try:
        _arrived_container(
            conn,
            first_ctx.sim_date,
            "PO-FIRST",
            "CNT-FIRST",
            "SKU-0102",
        )
        _arrived_container(
            conn,
            first_ctx.sim_date,
            "PO-SECOND",
            "CNT-SECOND",
            "SKU-0101",
        )
        decision_id = "DEC-SATISFIED-RECEIVING-PRIORITY"
        _decision(
            conn,
            first_ctx.sim_date,
            decision_id,
            {
                "receiving_priority_policy": {
                    "mode": "sku_sequence",
                    "sku_sequence": ["SKU-0102", "SKU-0101"],
                }
            },
        )
        first_ctx.receive_capacity_remaining = 5
        first_ctx.params.warehouse.pallet_capacity = (
            first_ctx.pallets_used() + 10 / 240
        )
        procure_to_pay_daily.receive_containers(first_ctx)
        assert conn.execute(
            "SELECT status FROM ops.inbound_containers "
            "WHERE container_id = 'CNT-FIRST'"
        ).fetchone() == ("discharged",)

        second_date = first_ctx.sim_date + timedelta(days=1)
        second_ctx = _context_for(conn, second_date)
        second_ctx.receive_capacity_remaining = 5
        second_ctx.params.warehouse.pallet_capacity = (
            second_ctx.pallets_used() + 5 / 240
        )
        procure_to_pay_daily.receive_containers(second_ctx)

        assert conn.execute(
            "SELECT container_id FROM ops.po_receipts WHERE sim_date = ?",
            [second_date],
        ).fetchone() == ("CNT-SECOND",)
        outcome, reason, detail = conn.execute(
            "SELECT outcome, reason_code, detail FROM workflow.events "
            "WHERE event_type = 'receiving_priority_ruling' "
            "AND sim_date = ?",
            [second_date],
        ).fetchone()
        assert (outcome, reason) == (
            "accepted",
            "sku_sequence_applied",
        )
        persisted = json.loads(detail)
        assert persisted["requested_skus"] == ["SKU-0102", "SKU-0101"]
        assert persisted["satisfied_skus"] == ["SKU-0102"]
        assert persisted["fallback_mode"] is None
        assert persisted["applied_skus"] == ["SKU-0101"]
        assert persisted["ordered_container_ids"] == ["CNT-SECOND"]

        briefing = render_warehouse(conn, second_date + timedelta(days=1))
        assert "Requested mode / fallback" in briefing
        assert '["SKU-0102"]' in briefing
        assert "accepted / sku_sequence_applied" in briefing
    finally:
        conn.close()


def test_known_but_never_arrived_sequence_sku_uses_visible_fifo_fallback(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    try:
        _arrived_container(
            conn, ctx.sim_date, "PO-LOW", "CNT-A-LOW", "SKU-0101"
        )
        _arrived_container(
            conn, ctx.sim_date, "PO-HIGH", "CNT-Z-HIGH", "SKU-0102"
        )
        _decision(
            conn,
            ctx.sim_date,
            "DEC-NOT-ARRIVED-RECEIVING-PRIORITY",
            {
                "receiving_priority_policy": {
                    "mode": "sku_sequence",
                    "sku_sequence": ["SKU-0103", "SKU-0102"],
                }
            },
        )
        ctx.receive_capacity_remaining = 5
        ctx.params.warehouse.pallet_capacity = ctx.pallets_used() + 5 / 240
        procure_to_pay_daily.receive_containers(ctx)

        assert conn.execute(
            "SELECT container_id FROM ops.po_receipts WHERE sim_date = ?",
            [ctx.sim_date],
        ).fetchone() == ("CNT-A-LOW",)
        outcome, reason, detail = conn.execute(
            "SELECT outcome, reason_code, detail FROM workflow.events "
            "WHERE event_type = 'receiving_priority_ruling'"
        ).fetchone()
        assert (outcome, reason) == ("rejected", "sku_not_arrived")
        persisted = json.loads(detail)
        assert persisted["fallback_mode"] == "fifo_oldest"
        assert persisted["satisfied_skus"] == []
        assert persisted["applied_skus"] == ["SKU-0101", "SKU-0102"]
    finally:
        conn.close()


def test_hidden_legacy_receiving_priority_is_rejected_visibly(tmp_path):
    conn, ctx = _world(tmp_path)
    try:
        _arrived_container(conn, ctx.sim_date, "PO-LOW", "CNT-LOW", "SKU-0101")
        _decision(
            conn,
            ctx.sim_date,
            "DEC-LEGACY-RECEIVING-PRIORITY",
            {"receiving_priority": ["oldest containers first"]},
        )

        ctx.receive_capacity_remaining = 5
        ctx.params.warehouse.pallet_capacity = ctx.pallets_used() + 5 / 240
        procure_to_pay_daily.receive_containers(ctx)

        assert conn.execute(
            "SELECT outcome, reason_code FROM workflow.events "
            "WHERE event_type = 'receiving_priority_ruling'",
        ).fetchone() == ("rejected", "legacy_untyped_priority")
    finally:
        conn.close()


def test_receiving_priority_records_each_daily_application_after_initial_skip(
    tmp_path,
):
    conn, first_ctx = _world(tmp_path)
    try:
        _decision(
            conn,
            first_ctx.sim_date,
            "DEC-STICKY-RECEIVING-PRIORITY",
            {"receiving_priority_policy": {"mode": "free_time_risk"}},
        )
        procure_to_pay_daily.receive_containers(first_ctx)

        second_date = first_ctx.sim_date + timedelta(days=1)
        _arrived_container(
            conn,
            second_date,
            "PO-LATER",
            "CNT-LATER",
            "SKU-0101",
        )
        second_ctx = _context_for(conn, second_date)
        second_ctx.receive_capacity_remaining = 5
        second_ctx.params.warehouse.pallet_capacity = (
            second_ctx.pallets_used() + 5 / 240
        )
        procure_to_pay_daily.receive_containers(second_ctx)

        assert conn.execute(
            "SELECT sim_date, outcome, reason_code FROM workflow.events "
            "WHERE event_type = 'receiving_priority_ruling' "
            "ORDER BY sim_date, event_id",
        ).fetchall() == [
            (
                first_ctx.sim_date,
                "skipped",
                "no_arrived_containers",
            ),
            (
                second_date,
                "accepted",
                "free_time_risk_applied",
            ),
        ]
        assert conn.execute(
            "SELECT count(DISTINCT event_id), count(DISTINCT correlation_id) "
            "FROM workflow.events "
            "WHERE event_type = 'receiving_priority_ruling'",
        ).fetchone() == (2, 1)
    finally:
        conn.close()


def test_receiving_priority_schema_rejects_prose_and_incoherent_modes():
    with pytest.raises(ValueError, match="exact SKU ids only"):
        WarehousePlan(
            receiving_priority_policy={
                "mode": "sku_sequence",
                "sku_sequence": ["oldest containers first"],
            },
            rationale="Prioritize the oldest container.",
            memo_summary="Prioritize the oldest container.",
        )
    with pytest.raises(ValueError, match="must be empty"):
        WarehousePlan(
            receiving_priority_policy={
                "mode": "fifo_oldest",
                "sku_sequence": ["SKU-0101"],
            },
            rationale="Use FIFO.",
            memo_summary="Use FIFO.",
        )


def test_receiving_priority_is_a_constant_no_provider_can_restate():
    schema = WarehousePlan.model_json_schema()

    assert "receiving_priority_policy" not in schema["properties"]
    assert "receiving_priority" not in schema["properties"]
    # The constant still rides on every recorded payload, because the dock
    # scheduler reads the mode out of the decision row.
    plan = WarehousePlan(rationale="Steady week.", memo_summary="Steady week.")
    assert plan.model_dump(mode="json")["receiving_priority_policy"] == {
        "mode": RECEIVING_PRIORITY_MODE,
        "sku_sequence": [],
    }


@pytest.mark.parametrize(
    ("sim_date", "weekend_factor"),
    [
        (date(2026, 3, 2), 1.0),
        (date(2026, 3, 7), 0.45),
    ],
)
@pytest.mark.parametrize("shifts", [1, 2, 3])
def test_shift_count_changes_bounded_daily_capacity_and_labor_economics(
    tmp_path,
    sim_date,
    weekend_factor,
    shifts,
):
    conn = init_db(
        tmp_path / f"shift-{sim_date:%Y%m%d}-{shifts}.duckdb"
    )
    seed_fixture_world(conn)
    try:
        decision_id = f"DEC-SHIFT-{sim_date:%Y%m%d}-{shifts}"
        _decision(
            conn,
            sim_date,
            decision_id,
            {"shifts": shifts},
        )
        ctx = _context_for(conn, sim_date)
        warehouse.plan_day(ctx)
        warehouse.close_day(ctx)

        live_headcount = conn.execute(
            "SELECT current_headcount FROM hr.departments "
            "WHERE department_id = 'DEPT-WAREHOUSE'"
        ).fetchone()[0]
        heads = min(
            int(live_headcount),
            int(ctx.params.warehouse.heads_per_shift),
        )
        expected_hours = (
            heads
            * ctx.params.warehouse.hours_per_shift
            * shifts
            * weekend_factor
        )
        expected_ship = int(
            heads
            * shifts
            * weekend_factor
            * (1.0 - ctx.params.warehouse.receiving_share_of_labor)
            * ctx.params.warehouse.ship_units_per_head_per_shift
        )
        expected_receive = int(
            heads
            * shifts
            * weekend_factor
            * ctx.params.warehouse.receiving_share_of_labor
            * ctx.params.warehouse.receive_units_per_head_per_shift
        )
        expected_cost = round(
            heads
            * ctx.params.warehouse.hours_per_shift
            * weekend_factor
            * ctx.params.warehouse.labor_cost_per_hour
            * sum(ctx.params.warehouse.shift_premium[:shifts]),
            2,
        )

        stored = conn.execute(
            "SELECT shifts, headcount_scheduled, units_ship_capacity, "
            "units_receive_capacity, labor_cost "
            "FROM ops.warehouse_shifts WHERE sim_date = ?",
            [sim_date],
        ).fetchone()
        assert (*stored[:4], float(stored[4])) == (
            shifts,
            heads,
            expected_ship,
            expected_receive,
            expected_cost,
        )
        assert heads <= live_headcount

        outcome, reason, causation_id, document_id, detail = conn.execute(
            "SELECT outcome, reason_code, causation_id, document_id, detail "
            "FROM workflow.events "
            "WHERE event_type = 'warehouse_shift_plan'"
        ).fetchone()
        assert (outcome, reason, causation_id) == (
            "accepted",
            "applied",
            decision_id,
        )
        assert document_id == (
            f"WAREHOUSE-SHIFT-{decision_id}-{sim_date:%Y%m%d}"
        )
        persisted = json.loads(detail)
        assert persisted == {
            "applied_shifts": shifts,
            "labor_cost": expected_cost,
            "labor_hours": round(expected_hours, 2),
            "receive_capacity": expected_receive,
            "requested_shifts": shifts,
            "scheduled_heads": heads,
            "ship_capacity": expected_ship,
            "weekend_factor": weekend_factor,
        }
    finally:
        conn.close()


def test_zero_headcount_rejects_shift_plan_and_next_briefing_shows_reason(
    tmp_path,
):
    conn = init_db(tmp_path / "zero-headcount-shift.duckdb")
    seed_fixture_world(conn)
    sim_date = date(2026, 3, 2)
    try:
        conn.execute(
            "UPDATE hr.departments SET current_headcount = 0 "
            "WHERE department_id = 'DEPT-WAREHOUSE'"
        )
        _decision(
            conn,
            sim_date,
            "DEC-SHIFT-NO-HEADS",
            {"shifts": 3},
        )
        ctx = _context_for(conn, sim_date)
        warehouse.plan_day(ctx)
        warehouse.close_day(ctx)

        assert conn.execute(
            "SELECT shifts, headcount_scheduled, units_ship_capacity, "
            "units_receive_capacity, labor_cost "
            "FROM ops.warehouse_shifts WHERE sim_date = ?",
            [sim_date],
        ).fetchone() == (0, 0, 0, 0, 0.0)
        outcome, reason, detail = conn.execute(
            "SELECT outcome, reason_code, detail FROM workflow.events "
            "WHERE event_type = 'warehouse_shift_plan'"
        ).fetchone()
        assert (outcome, reason) == (
            "rejected",
            "no_warehouse_headcount",
        )
        assert json.loads(detail)["applied_shifts"] == 0

        briefing = render_warehouse(conn, sim_date + timedelta(days=7))
        assert "Prior shift-plan outcomes" in briefing
        assert "WAREHOUSE-SHIFT-DEC-SHIFT-NO-HEADS-20260302" in briefing
        assert "rejected / no_warehouse_headcount" in briefing
        assert "3 / 0" in briefing
    finally:
        conn.close()


def test_one_month_contract_clamps_at_month_end():
    assert warehouse._one_month_after(date(2027, 1, 31)) == date(2027, 2, 28)
    assert warehouse._one_month_after(date(2028, 1, 31)) == date(2028, 2, 29)
    assert warehouse._one_month_after(date(2027, 12, 31)) == date(2028, 1, 31)


def test_emergency_3pl_action_adds_headroom_cost_and_audit_result(tmp_path):
    conn, ctx = _world(tmp_path)
    try:
        _decision(
            conn,
            ctx.sim_date,
            "DEC-3PL",
            {"facility_action": "emergency_3pl", "facility_action_pallets": 10},
        )
        base = ctx.params.warehouse.pallet_capacity
        warehouse.plan_day(ctx)

        assert ctx.metrics["warehouse_pallet_capacity"] == base + 10
        result = json.loads(
            conn.execute(
                "SELECT payload FROM ground_truth.decisions WHERE decision_id = 'DEC-3PL'"
            ).fetchone()[0]
        )["facility_action_result"]
        assert result["status"] == "applied"
        assert result["contract_start_date"] == ctx.sim_date.isoformat()
        contract_end = date.fromisoformat(result["contract_end_date"])
        assert contract_end.month != ctx.sim_date.month
        assert result["contract_days"] == (contract_end - ctx.sim_date).days
        assert result["daily_cost"] == 180.0
        expected_cost = 180.0 * result["contract_days"]
        assert result["cost"] == expected_cost
        assert ctx.metrics["warehouse_action_cost"] == expected_cost
        expected_3pl_units = round(
            10
            * ctx.params.warehouse.units_per_pallet
            / result["contract_days"]
        )
        assert ctx.metrics["warehouse_3pl_receive_capacity"] == expected_3pl_units
        assert ctx.metrics["warehouse_3pl_ship_capacity"] == expected_3pl_units
        ctx.ledger.flush(conn)
        assert conn.execute(
            "SELECT sum(debit) FROM finance.gl_entries WHERE ref_id = 'DEC-3PL'"
        ).fetchone()[0] == expected_cost

        # The paid space and included labor remain available without another
        # CEO decision until the exclusive contract end date.
        second = _context_for(conn, ctx.sim_date + timedelta(days=1))
        warehouse.plan_day(second)
        assert second.metrics["warehouse_pallet_capacity"] == base + 10
        assert (
            second.metrics["warehouse_3pl_receive_capacity"]
            == expected_3pl_units
        )
        expired = _context_for(conn, contract_end)
        warehouse.plan_day(expired)
        assert expired.metrics["warehouse_pallet_capacity"] == base
        assert expired.metrics["warehouse_3pl_receive_capacity"] == 0
        briefing = render_warehouse(conn, ctx.sim_date + timedelta(days=7))
        assert "Prior facility-action outcomes" in briefing
        assert "emergency_3pl" in briefing
        assert "applied" in briefing
    finally:
        conn.close()


def test_overlapping_3pl_contracts_keep_all_paid_space_and_labor(tmp_path):
    conn, first = _world(tmp_path)
    try:
        _decision(
            conn,
            first.sim_date,
            "DEC-3PL-FIRST",
            {"facility_action": "emergency_3pl", "facility_action_pallets": 10},
            "ceo_decision",
        )
        base = first.params.warehouse.pallet_capacity
        warehouse.plan_day(first)
        first_result = json.loads(
            conn.execute(
                "SELECT payload FROM ground_truth.decisions "
                "WHERE decision_id = 'DEC-3PL-FIRST'"
            ).fetchone()[0]
        )["facility_action_result"]

        renewal_date = first.sim_date + timedelta(days=28)
        first_end = date.fromisoformat(first_result["contract_end_date"])
        assert renewal_date < first_end
        _decision(
            conn,
            renewal_date,
            "DEC-3PL-RENEWAL",
            {"facility_action": "emergency_3pl", "facility_action_pallets": 7},
            "ceo_decision",
        )
        renewal = _context_for(conn, renewal_date)
        warehouse.plan_day(renewal)
        renewal_result = json.loads(
            conn.execute(
                "SELECT payload FROM ground_truth.decisions "
                "WHERE decision_id = 'DEC-3PL-RENEWAL'"
            ).fetchone()[0]
        )["facility_action_result"]

        units_per_pallet = renewal.params.warehouse.units_per_pallet
        expected_overlap_units = round(
            units_per_pallet
            * (
                10 / first_result["contract_days"]
                + 7 / renewal_result["contract_days"]
            )
        )
        assert renewal.metrics["warehouse_pallet_capacity"] == base + 17
        assert renewal.metrics["warehouse_3pl_contract_count"] == 2
        assert (
            renewal.metrics["warehouse_3pl_receive_capacity"]
            == expected_overlap_units
        )
        assert renewal.metrics["warehouse_3pl_ship_capacity"] == expected_overlap_units

        after_first_expires = _context_for(conn, first_end)
        warehouse.plan_day(after_first_expires)
        expected_renewal_units = round(
            7 * units_per_pallet / renewal_result["contract_days"]
        )
        assert after_first_expires.metrics["warehouse_pallet_capacity"] == base + 7
        assert after_first_expires.metrics["warehouse_3pl_contract_count"] == 1
        assert (
            after_first_expires.metrics["warehouse_3pl_receive_capacity"]
            == expected_renewal_units
        )
    finally:
        conn.close()


def test_3pl_charges_rent_for_space_and_handling_for_pallets_that_move(tmp_path):
    """A month is prepaid; handling is per pallet actually shuttled.

    Owned pallets are free to hold — the lease already paid for the building —
    so the whole cost of overflowing is here: a round trip per pallet plus rent
    for the contracted month.
    """
    conn, ctx = _world(tmp_path)
    try:
        wp = ctx.params.warehouse
        on_floor = ctx.pallets_used()
        assert on_floor > 40, on_floor
        overflow = 20.0
        # Shrink the owned building so the floor genuinely spills over.
        wp.pallet_capacity = on_floor - overflow
        rented = 30
        _decision(
            conn,
            ctx.sim_date,
            "DEC-3PL-MOVES",
            {
                "facility_action": "emergency_3pl",
                "facility_action_pallets": rented,
            },
        )
        warehouse.plan_day(ctx)
        warehouse.close_day(ctx)
        ctx.ledger.flush(conn)

        result = json.loads(
            conn.execute(
                "SELECT payload FROM ground_truth.decisions "
                "WHERE decision_id = 'DEC-3PL-MOVES'"
            ).fetchone()[0]
        )["facility_action_result"]
        contract_end = date.fromisoformat(result["contract_end_date"])
        # The full month is charged on the space committed, not on what fits.
        assert ctx.metrics["warehouse_action_cost"] == round(
            rented
            * wp.emergency_3pl_cost_per_pallet_day
            * result["contract_days"],
            2,
        )
        # Handling is charged only on the pallets the building could not hold.
        assert ctx.metrics["warehouse_3pl_pallets"] == pytest.approx(overflow)
        expected_inbound = round(
            overflow * wp.emergency_3pl_inbound_handling_per_pallet, 2
        )
        assert ctx.metrics["warehouse_3pl_handling_cost"] == pytest.approx(
            expected_inbound
        )
        assert conn.execute(
            "SELECT sum(debit) FROM finance.gl_entries "
            "WHERE ref_id = ?",
            [f"WAREHOUSE-3PL-HANDLING-{ctx.sim_date:%Y%m%d}"],
        ).fetchone()[0] == pytest.approx(expected_inbound)
        assert conn.execute(
            "SELECT pallets_at_3pl FROM ops.warehouse_shifts WHERE sim_date = ?",
            [ctx.sim_date],
        ).fetchone()[0] == pytest.approx(overflow)

        # Holding the same pallets a second day needs no renewal and no handling.
        second = ctx.sim_date + timedelta(days=1)
        held = _context_for(conn, second)
        held.params.warehouse.pallet_capacity = on_floor - overflow
        warehouse.plan_day(held)
        warehouse.close_day(held)
        assert held.metrics["warehouse_pallet_capacity"] == pytest.approx(
            on_floor - overflow + rented
        )
        assert held.metrics["warehouse_3pl_handling_cost"] == 0.0
        assert held.metrics["warehouse_3pl_pallets"] == pytest.approx(overflow)

        # At expiry the full owned floor cannot take the pallets home, so they
        # stay away and begin daily holdover rent rather than teleporting back.
        lapsed = _context_for(conn, contract_end)
        lapsed.params.warehouse.pallet_capacity = on_floor - overflow
        warehouse.plan_day(lapsed)
        warehouse.close_day(lapsed)
        lapsed.ledger.flush(conn)
        assert lapsed.metrics["warehouse_3pl_pallets"] == pytest.approx(overflow)
        assert lapsed.metrics["warehouse_3pl_handling_cost"] == 0.0
        assert conn.execute(
            "SELECT sum(debit) FROM finance.gl_entries WHERE ref_id = ?",
            [f"WAREHOUSE-3PL-CARRIED-RENT-{contract_end:%Y%m%d}"],
        ).fetchone()[0] == pytest.approx(
            overflow * wp.emergency_3pl_cost_per_pallet_day
        )

        # Restore the owned floor; only now can the pallets come home.
        home_date = contract_end + timedelta(days=1)
        home = _context_for(conn, home_date)
        warehouse.plan_day(home)
        warehouse.close_day(home)
        home.ledger.flush(conn)
        expected_outbound = round(
            overflow * wp.emergency_3pl_outbound_handling_per_pallet, 2
        )
        assert home.metrics["warehouse_3pl_pallets"] == 0.0
        assert home.metrics["warehouse_3pl_handling_cost"] == pytest.approx(
            expected_outbound
        )
        assert conn.execute(
            "SELECT sum(debit) FROM finance.gl_entries WHERE ref_id = ?",
            [f"WAREHOUSE-3PL-HANDLING-{home_date:%Y%m%d}"],
        ).fetchone()[0] == pytest.approx(expected_outbound)

        briefing = render_warehouse(conn, second + timedelta(days=1))
        assert "pallet(s) are away at the 3PL" in briefing
    finally:
        conn.close()


def test_a_lapsed_rental_cannot_move_pallets_into_a_building_that_is_full(tmp_path):
    """Space is finite on the way home too, not only on the way in.

    Occupancy was capped at the space rented *today*, so the day a rental lapsed
    the overflow read as zero: twenty pallets the owned floor still could not hold
    were booked home, charged an outbound handling fee for a trip that could not
    have happened, and then carried rent-free while the building sat over
    capacity. Receiving honours the same finite floor, and returning has to.
    """
    conn, ctx = _world(tmp_path)
    try:
        wp = ctx.params.warehouse
        on_floor = ctx.pallets_used()
        assert on_floor > 40, on_floor
        overflow = 20.0
        wp.pallet_capacity = on_floor - overflow
        _decision(
            conn,
            ctx.sim_date,
            "DEC-3PL-LAPSE",
            {"facility_action": "emergency_3pl", "facility_action_pallets": 20},
        )
        warehouse.plan_day(ctx)
        warehouse.close_day(ctx)
        ctx.ledger.flush(conn)
        assert ctx.metrics["warehouse_3pl_pallets"] == pytest.approx(overflow)
        result = json.loads(
            conn.execute(
                "SELECT payload FROM ground_truth.decisions "
                "WHERE decision_id = 'DEC-3PL-LAPSE'"
            ).fetchone()[0]
        )["facility_action_result"]
        contract_end = date.fromisoformat(result["contract_end_date"])

        # The first day after the paid month: nobody renews, and the floor is
        # still short.
        lapsed = _context_for(conn, contract_end)
        lapsed.params.warehouse.pallet_capacity = on_floor - overflow
        warehouse.plan_day(lapsed)
        warehouse.close_day(lapsed)
        lapsed.ledger.flush(conn)

        assert lapsed.metrics["warehouse_3pl_pallets"] == pytest.approx(overflow), (
            "the pallets came home into a building with no room for them"
        )
        assert lapsed.metrics["warehouse_3pl_handling_cost"] == 0.0, (
            "an outbound handling fee was charged for a move that cannot happen"
        )
        assert lapsed.metrics["warehouse_3pl_unresolved_overflow_pallets"] == 0.0
        # Space held past the day it was rented is still somebody's space.
        expected_rent = round(
            overflow * wp.emergency_3pl_cost_per_pallet_day, 2
        )
        assert conn.execute(
            "SELECT sum(debit) FROM finance.gl_entries WHERE ref_id = ?",
            [f"WAREHOUSE-3PL-CARRIED-RENT-{contract_end:%Y%m%d}"],
        ).fetchone()[0] == pytest.approx(expected_rent)

        # Next day the owned floor comes back, and only now do they come home
        # — paying the outbound handling for the trip they actually make.
        third = contract_end + timedelta(days=1)
        home = _context_for(conn, third)
        warehouse.plan_day(home)
        warehouse.close_day(home)
        home.ledger.flush(conn)
        assert home.metrics["warehouse_3pl_pallets"] == 0.0
        assert home.metrics["warehouse_3pl_handling_cost"] == pytest.approx(
            round(overflow * wp.emergency_3pl_outbound_handling_per_pallet, 2)
        )
        assert conn.execute(
            "SELECT sum(debit) FROM finance.gl_entries WHERE ref_id = ?",
            [f"WAREHOUSE-3PL-CARRIED-RENT-{third:%Y%m%d}"],
        ).fetchone()[0] is None
    finally:
        conn.close()


def test_overflow_versus_building_now_turns_on_how_long_the_space_is_needed(
    tmp_path,
):
    """A 30-day spike is cheaper rented; a standing shortfall is cheaper owned.

    Before capacity had a build lead time and 3PL had a handling charge,
    expansion dominated outright: same-day space that paid for itself in about
    six weeks. The two costs now cross over, and where they cross depends on
    how many days of space the company actually needs.
    """
    conn, ctx = _world(tmp_path)
    try:
        wp = ctx.params.warehouse
        round_trip = (
            wp.emergency_3pl_inbound_handling_per_pallet
            + wp.emergency_3pl_outbound_handling_per_pallet
        )
        lead_days = int(wp.capacity_expansion_lead_days)
        assert lead_days > 0

        def rent_for(days: int) -> float:
            return round_trip + days * wp.emergency_3pl_cost_per_pallet_day

        def build_for(days: int) -> float:
            # Building buys nothing for the whole lead time, so the bridge is
            # part of the price of choosing to build.
            return wp.capacity_expansion_cost_per_pallet + rent_for(
                min(days, lead_days)
            )

        # A month-long spike: renting is the cheaper answer, decisively.
        assert rent_for(30) < build_for(30)
        # A structural shortfall the company will carry for a year: owning is.
        assert build_for(365) < rent_for(365)
        # And the crossover is a duration, not a constant. Because building
        # cannot avoid the bridge, the capex is only recovered out of the rent
        # saved *after* it lands, which is the figure the CEO briefing quotes.
        crossover = next(
            days for days in range(1, 3_650) if build_for(days) < rent_for(days)
        )
        assert 30 < crossover < 365
        assert crossover == lead_days + math.ceil(
            wp.capacity_expansion_cost_per_pallet
            / wp.emergency_3pl_cost_per_pallet_day
        )
    finally:
        conn.close()


def test_permanent_expansion_persists_and_unaffordable_action_is_rejected(tmp_path):
    conn, ctx = _world(tmp_path)
    try:
        _decision(
            conn,
            ctx.sim_date,
            "DEC-EXPANSION",
            {"facility_action": "permanent_expansion", "facility_action_pallets": 10},
        )
        base = ctx.params.warehouse.pallet_capacity
        lead_days = int(ctx.params.warehouse.capacity_expansion_lead_days)
        warehouse.plan_day(ctx)
        # Approval buys nothing today; the racking is a quarter out.
        assert ctx.metrics["warehouse_pallet_capacity"] == base
        assert resolve_params(
            conn,
            ctx.sim_date + timedelta(days=lead_days - 1),
            persist=False,
        ).warehouse.capacity_expansion_pallets == 0
        assert resolve_params(
            conn,
            ctx.sim_date + timedelta(days=lead_days),
            persist=False,
        ).warehouse.capacity_expansion_pallets == 10
        # The cash and the capex document are still dated the approval day.
        assert conn.execute(
            "SELECT amount, capitalized_date FROM finance.capex "
            "WHERE capex_id = 'CPX-WH-DEC-EXPANSION'"
        ).fetchone() == (7_500.0, ctx.sim_date + timedelta(days=lead_days))

        unaffordable_date = ctx.sim_date + timedelta(days=1)
        _decision(
            conn,
            unaffordable_date,
            "DEC-UNAFFORDABLE",
            {"facility_action": "permanent_expansion", "facility_action_pallets": 100},
        )
        next_ctx = build_day_context(
            ctx.tick,
            unaffordable_date,
            resolve_params(conn, unaffordable_date, persist=False),
        )
        next_ctx.opening_cash = next_ctx.params.finance.min_cash_buffer + 1
        warehouse.plan_day(next_ctx)
        rejected = json.loads(
            conn.execute(
                "SELECT payload FROM ground_truth.decisions WHERE decision_id = 'DEC-UNAFFORDABLE'"
            ).fetchone()[0]
        )["facility_action_result"]
        assert rejected["status"] == "rejected"
        assert rejected["reason"] == "unaffordable_after_commitments"
        assert next_ctx.metrics["warehouse_pallet_capacity"] == base
    finally:
        conn.close()


def test_permanent_expansion_is_single_posted_replay_safe_and_briefed(
    tmp_path,
):
    conn = init_db(tmp_path / "warehouse-expansion-replay.duckdb")
    opening = seed_fixture_world(conn)
    expansion_date = opening + timedelta(days=1)
    next_date = expansion_date + timedelta(days=1)
    decision_id = "DEC-EXPANSION-REPLAY"
    requested_pallets = 10
    try:
        _decision(
            conn,
            expansion_date,
            decision_id,
            {
                "shifts": 2,
                "facility_action": "permanent_expansion",
                "facility_action_pallets": requested_pallets,
            },
        )
        state = read_state(conn)
        assert state is not None
        base_capacity = resolve_params(
            conn,
            expansion_date,
            company_profile=state.company_profile,
            persist=False,
        ).warehouse.pallet_capacity
        resolved = resolve_params(
            conn,
            expansion_date,
            company_profile=state.company_profile,
            persist=False,
        ).warehouse
        unit_cost = resolved.capacity_expansion_cost_per_pallet
        lead_days = int(resolved.capacity_expansion_lead_days)
        in_service = expansion_date + timedelta(days=lead_days)
        expected_cost = requested_pallets * unit_cost
        expected_capacity = base_capacity + requested_pallets

        run_tick(conn, 1, run_sanity=False)

        def persisted_expansion_facts():
            payload = json.loads(
                conn.execute(
                    "SELECT payload FROM ground_truth.decisions "
                    "WHERE decision_id = ?",
                    [decision_id],
                ).fetchone()[0]
            )
            return {
                "result": payload["facility_action_result"],
                "params_daily": conn.execute(
                    "SELECT value, source FROM ground_truth.params_daily "
                    "WHERE sim_date = ? AND param_path = "
                    "'warehouse.capacity_expansion_pallets'",
                    [expansion_date],
                ).fetchone(),
                "shift_capacity": conn.execute(
                    "SELECT pallet_capacity FROM ops.warehouse_shifts "
                    "WHERE sim_date = ?",
                    [expansion_date],
                ).fetchone()[0],
                "capex": conn.execute(
                    "SELECT count(*), sum(amount) FROM finance.capex "
                    "WHERE ref_id = ?",
                    [decision_id],
                ).fetchone(),
                "journal": conn.execute(
                    "SELECT count(DISTINCT journal_id), count(*), "
                    "sum(debit), sum(credit) FROM finance.gl_entries "
                    "WHERE ref_id = ?",
                    [f"CPX-WH-{decision_id}"],
                ).fetchone(),
                "cash_out_capex": conn.execute(
                    "SELECT cash_out_capex FROM finance.cash_daily "
                    "WHERE sim_date = ?",
                    [expansion_date],
                ).fetchone()[0],
                "audit_logs": conn.execute(
                    "SELECT count(*) FROM sim.run_log "
                    "WHERE sim_date = ? "
                    "AND message = 'facility action applied' "
                    "AND json_extract_string(detail, '$.decision_id') = ?",
                    [expansion_date, decision_id],
                ).fetchone()[0],
            }

        first_execution = persisted_expansion_facts()
        assert first_execution["result"]["status"] == "applied"
        assert first_execution["result"]["pallets"] == requested_pallets
        assert first_execution["result"]["cost"] == expected_cost
        assert first_execution["result"]["effective_date"] == in_service.isoformat()
        assert first_execution["result"]["lead_days"] == lead_days
        # Cash left on approval; the pallets are not space yet, so neither the
        # day's parameter snapshot nor its physical close may show them.
        assert first_execution["params_daily"] == (0.0, "default")
        assert first_execution["shift_capacity"] == base_capacity
        assert first_execution["capex"] == (1, expected_cost)
        assert first_execution["journal"] == (
            1,
            2,
            expected_cost,
            expected_cost,
        )
        assert first_execution["cash_out_capex"] == -expected_cost
        assert first_execution["audit_logs"] == 1

        # Rewind only the state clock, as the resumable engine does when it
        # detects an already-closed day, and prove the replay replaces rather
        # than compounds every durable fact.
        write_state(conn, sim_date=opening)
        run_tick(conn, 1, run_sanity=False)
        assert persisted_expansion_facts() == first_execution

        run_tick(conn, 1, run_sanity=False)
        # The day after approval is still inside the build lead time.
        assert resolve_params(
            conn,
            next_date,
            company_profile=state.company_profile,
            persist=False,
        ).warehouse.capacity_expansion_pallets == 0
        assert conn.execute(
            "SELECT pallet_capacity FROM ops.warehouse_shifts "
            "WHERE sim_date = ?",
            [next_date],
        ).fetchone()[0] == base_capacity
        # It is the in-service date, not the approval date, that adds space.
        assert resolve_params(
            conn,
            in_service,
            company_profile=state.company_profile,
            persist=False,
        ).warehouse.capacity_expansion_pallets == requested_pallets
        assert conn.execute(
            "SELECT count(*) FROM finance.capex WHERE ref_id = ?",
            [decision_id],
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM finance.gl_entries "
            "WHERE ref_id = ?",
            [f"CPX-WH-{decision_id}"],
        ).fetchone()[0] == 2
        assert conn.execute(
            "SELECT cash_out_capex FROM finance.cash_daily "
            "WHERE sim_date = ?",
            [next_date],
        ).fetchone()[0] == 0

        briefing_date = next_date + timedelta(days=1)
        warehouse_briefing = render_warehouse(conn, briefing_date)
        supply_briefing = render_supply_chain(conn, briefing_date)
        assert (
            f"- Pallet capacity {base_capacity:,.0f};"
            in warehouse_briefing
        )
        assert (
            f"- Warehouse pallet capacity {base_capacity:,.0f};"
            in supply_briefing
        )
        assert "permanent_expansion" in warehouse_briefing
        assert "applied" in warehouse_briefing
        # Warehouse must see that space is already bought and on its way,
        # instead of escalating the same shortfall again.
        assert "not usable space yet" in warehouse_briefing
        assert (
            f"in service {in_service:%Y-%m-%d} "
            f"({(in_service - briefing_date).days} day(s) out)"
            in warehouse_briefing
        )
        assert expected_capacity == base_capacity + requested_pallets
    finally:
        conn.close()


def test_platform_capex_reservation_blocks_collectively_unaffordable_facility(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    try:
        available_above_buffer = (
            ctx.opening_cash - ctx.params.finance.min_cash_buffer
        )
        unit_cost = (
            ctx.params.warehouse.capacity_expansion_cost_per_pallet
        )
        requested = max(
            1, int(available_above_buffer * 0.6 // unit_cost)
        )
        facility_cost = requested * unit_cost
        tooling_commitment = (
            available_above_buffer - facility_cost + 1.0
        )
        assert 0 < facility_cost <= available_above_buffer
        assert 0 < tooling_commitment <= available_above_buffer

        conn.execute(
            "INSERT INTO finance.capex "
            "(capex_id, sim_date, asset_type, description, ref_id, amount, "
            "capitalized_date, useful_life_months, accumulated_depreciation, "
            "net_book_value) VALUES "
            "('CPX-PLT-RESERVED', ?, 'tooling', 'Reserved tooling', "
            "'TOOL-RESERVED', ?, ?, 60, 0, ?)",
            [
                ctx.sim_date,
                tooling_commitment,
                ctx.sim_date,
                tooling_commitment,
            ],
        )
        _decision(
            conn,
            ctx.sim_date,
            "DEC-COLLECTIVELY-UNAFFORDABLE",
            {
                "facility_action": "permanent_expansion",
                "facility_action_pallets": requested,
            },
        )

        base = ctx.params.warehouse.pallet_capacity
        warehouse.plan_day(ctx)

        result = json.loads(
            conn.execute(
                "SELECT payload FROM ground_truth.decisions "
                "WHERE decision_id = 'DEC-COLLECTIVELY-UNAFFORDABLE'"
            ).fetchone()[0]
        )["facility_action_result"]
        assert result["status"] == "rejected"
        assert result["reason"] == "unaffordable_after_commitments"
        assert result["committed_spend"] == pytest.approx(
            tooling_commitment
        )
        assert result["remaining_liquidity"] < (
            ctx.params.finance.min_cash_buffer
        )
        assert ctx.metrics["warehouse_pallet_capacity"] == base
        assert conn.execute(
            "SELECT count(*) FROM finance.capex "
            "WHERE capex_id = 'CPX-WH-DEC-COLLECTIVELY-UNAFFORDABLE'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_finance_briefing_exposes_binding_covenant_text(tmp_path):
    conn, ctx = _world(tmp_path)
    try:
        briefing = render_finance(conn, ctx.sim_date)
        covenant = conn.execute(
            "SELECT covenant_notes FROM finance.debt_facilities "
            "WHERE length(trim(coalesce(covenant_notes, ''))) > 0 LIMIT 1"
        ).fetchone()[0]
        assert covenant in briefing
        assert "Covenants:" in briefing
    finally:
        conn.close()
