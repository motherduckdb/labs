"""Apply the four weekly department decisions to deterministic business state."""

from __future__ import annotations

import json
from datetime import date, timedelta
from hashlib import sha256
from typing import Any

import duckdb

from agentic_company.agents import (
    comms,
    marketing_budget,
    marketing_review,
    operating_policy,
    otb,
    supply_completeness,
    supply_purchasing,
)
from agentic_company.agents.schemas import (
    FinancePlan,
    FinancePolicyPlan,
    FinanceRulingPlan,
    MarketingPlan,
    ReorderPointUpdate,
    SupplyPlan,
    WarehousePlan,
)
from agentic_company.config import Settings
from agentic_company.engine.params import PAID_CHANNELS, resolve_params
from agentic_company.erp import (
    audit,
    commercial,
    crisis_actions,
    headcount,
    procure_to_pay,
    procure_to_pay_controls,
)
from agentic_company.erp import financing as financing_erp
from agentic_company.state import append_run_log, read_state

def _persist_effective_levers(
    conn: duckdb.DuckDBPyConnection,
    decision_id: str,
    levers: dict[str, Any],
) -> None:
    """Write a resolved lever back onto the decision row that carries it.

    `engine.params.resolve_params` reads standing levers straight out of the
    recorded decision JSON, so a formula-defaulted field is only in force once
    its effective value is on that row.
    """
    row = conn.execute(
        "SELECT payload FROM ground_truth.decisions WHERE decision_id = ?",
        [decision_id],
    ).fetchone()
    if row is None:
        return
    try:
        payload = json.loads(row[0]) if row[0] else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload.update(levers)
    conn.execute(
        "UPDATE ground_truth.decisions SET payload = ? WHERE decision_id = ?",
        [json.dumps(payload, default=str), decision_id],
    )


def apply_marketing(
    conn: duckdb.DuckDBPyConnection, sim_date: date, plan: MarketingPlan
) -> None:
    """Clamp spend to known channels/the CEO envelope and create promotions."""
    envelope = marketing_budget.marketing_budget_position(
        conn, sim_date
    ).weekly_ceiling
    applied = {
        channel: amount
        for channel, amount in plan.spend_by_channel.items()
        if channel in PAID_CHANNELS
    }
    unknown = sorted(set(plan.spend_by_channel) - set(applied))
    total = sum(applied.values())

    if envelope is not None and total > envelope:
        scale = envelope / total
        applied = {
            channel: amount * scale for channel, amount in applied.items()
        }
        append_run_log(
            conn,
            sim_date,
            "INFO",
            "agents.marketing",
            "weekly spend was scaled back to the CEO envelope",
            {"requested": round(total, 2), "envelope": round(envelope, 2)},
        )
    if unknown:
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.marketing",
            "spend for unknown channels was dropped",
            {"channels": unknown},
        )

    cadence = (
        operating_policy.email_cadence_target(conn, sim_date)
        if plan.email_sends_per_week is None
        else operating_policy.clamp_email_sends(plan.email_sends_per_week)
    )
    if (
        plan.email_sends_per_week is not None
        and cadence != plan.email_sends_per_week
    ):
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.marketing",
            "the email cadence override was clamped to an executable calendar",
            {"requested": plan.email_sends_per_week, "applied": cadence},
        )

    decision_id = f"DEC-{sim_date:%Y%m%d}-marketing"
    # Parameter resolution reads the stored payload, so persist the clamp and
    # the effective cadence. The unclamped ask rides alongside it, because the
    # effective figures overwrite the only other copy of it.
    _persist_effective_levers(
        conn,
        decision_id,
        {
            "spend_by_channel": {
                channel: round(amount, 2)
                for channel, amount in applied.items()
            },
            "requested_spend_by_channel": {
                channel: round(amount, 2)
                for channel, amount in plan.spend_by_channel.items()
            },
            "email_sends_per_week": cadence,
        },
    )
    marketing_review.persist(
        conn,
        sim_date,
        plan,
        applied_spend_by_channel=applied,
    )
    for index, promo in enumerate(plan.promos):
        campaign_id = f"CMP-{sim_date:%Y%m%d}-{index:02d}"
        commercial.create_campaign(
            conn,
            commercial.CreateCampaign(
                command_id=(
                    f"MARKETING-CAMPAIGN-{sim_date:%Y%m%d}-{index:04d}"
                ),
                campaign_id=campaign_id,
                sim_date=sim_date,
                decision_id=decision_id,
                actor_id="marketing",
                name=promo.promo_code or f"Promotion {sim_date:%b %d}",
                channel="dtc",
                start_date=promo.start_date,
                end_date=promo.end_date,
                sku_scope=tuple(promo.sku_scope),
                discount_pct=promo.discount_pct,
            ),
        )


def apply_warehouse(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: WarehousePlan,
) -> None:
    """Resolve the shift schedule; parameter resolution applies the levers."""
    shifts = (
        operating_policy.shift_target(conn, sim_date)
        if plan.shifts is None
        else operating_policy.clamp_shifts(plan.shifts)
    )
    if plan.shifts is not None and shifts != plan.shifts:
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.warehouse",
            "the shift override was clamped to what the building can schedule",
            {"requested": plan.shifts, "applied": shifts},
        )
    _persist_effective_levers(
        conn,
        f"DEC-{sim_date:%Y%m%d}-warehouse",
        {"shifts": shifts},
    )
    if plan.escalations:
        append_run_log(
            conn,
            sim_date,
            "INFO",
            "agents.warehouse",
            "warehouse raised escalations",
            {"escalations": plan.escalations[:10]},
        )


def apply_supply(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    plan: SupplyPlan,
) -> None:
    """Route planned buys against OTB and apply typed inventory controls."""
    decision_id = f"DEC-{sim_date:%Y%m%d}-supply_chain"
    replenishment_review = supply_completeness.review(
        conn,
        settings,
        sim_date,
        plan,
    )
    _persist_effective_levers(
        conn,
        decision_id,
        {
            "replenishment_review_complete": replenishment_review.complete,
            "replenishment_review_version": supply_completeness.REVIEW_VERSION,
        },
    )
    supply_completeness.record_review_events(
        conn,
        sim_date,
        decision_id,
        replenishment_review,
    )
    capacity_state = _latest_supply_capacity(conn, sim_date)
    approved_work_ahead = int(
        conn.execute(
            "SELECT count(*) FROM ops.po_requests "
            "WHERE status = 'approved' AND po_id IS NULL"
        ).fetchone()[0]
    )
    state = read_state(conn)
    supply_po_load = resolve_params(
        conn,
        sim_date,
        company_profile=(
            state.company_profile if state is not None else None
        ),
        persist=False,
    ).backoffice.supply_po_load
    spare_work_slots = (
        int(
            max(
                0.0,
                capacity_state["capacity"] - capacity_state["workload"],
            )
            / max(0.000001, supply_po_load)
        )
        if capacity_state
        else None
    )
    fifo_rank = approved_work_ahead
    for ordinal, disposition in enumerate(
        plan.exception_dispositions, start=1
    ):
        exception_id = (
            f"{disposition.category}:{disposition.subject.strip()}"
        )
        audit.record_event(
            conn,
            event_id=(
                f"EVT-SUPPLY-DISPOSITION-{sim_date:%Y%m%d}-{ordinal:04d}"
            ),
            sim_date=sim_date,
            workflow="procure_to_pay",
            event_type="business_exception_disposition",
            actor_type="agent",
            actor_id="supply_chain",
            causation_type="decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="business_exception",
            document_id=exception_id,
            from_status="observed",
            to_status=disposition.disposition,
            outcome="accepted",
            reason_code=disposition.disposition,
        )

    for ordinal, po_id in enumerate(
        plan.expedite_purchase_order_ids, start=1
    ):
        fifo_rank += 1
        event_id = f"EVT-P2P-EXPEDITE-{sim_date:%Y%m%d}-{ordinal:04d}"
        defer_for_capacity = bool(
            capacity_state is not None
            and (
                capacity_state["binding"]
                or fifo_rank > int(spare_work_slots or 0)
            )
        )
        row = conn.execute(
            "SELECT qty, expected_ship_date FROM ops.purchase_orders "
            "WHERE po_id = ?",
            [po_id],
        ).fetchone()
        qty = int(row[0] or 0) if row else 0
        expected_ship = row[1] if row else sim_date
        air_cost = round(
            qty * otb.freight_cost_per_unit(conn, sim_date, "air"),
            2,
        )
        target_arrival = expected_ship + timedelta(
            days=otb.freight_transit_days(conn, sim_date, "air")
        )
        request_fingerprint = sha256(
            json.dumps(
                {
                    "decision_id": decision_id,
                    "po_id": po_id,
                    "target_arrival_date": str(target_arrival),
                    "target_freight_cost": air_cost,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        replay = conn.execute(
            "SELECT event_type, document_type, document_id, correlation_id, "
            "json_extract_string(detail, '$.request_fingerprint') "
            "FROM workflow.events WHERE event_id = ?",
            [event_id],
        ).fetchone()
        if replay is not None:
            if replay != (
                "purchase_order_expedited",
                "purchase_order",
                po_id,
                decision_id,
                request_fingerprint,
            ):
                raise ValueError(
                    f"workflow event ID collision with different payload: "
                    f"{event_id}"
                )
            continue
        available = max(
            0.0, otb.position(conn, settings, sim_date).remaining
        )
        procure_to_pay_controls.expedite_purchase_order(
            conn,
            procure_to_pay.ExpeditePurchaseOrder(
                event_id=event_id,
                sim_date=sim_date,
                po_id=po_id,
                target_freight_cost=air_cost,
                target_arrival_date=target_arrival,
                available_open_to_buy=available,
                delegated_air_premium_limit=(
                    settings.purchasing.air_expedite_limit
                ),
                correlation_id=decision_id,
                defer_for_capacity=defer_for_capacity,
                capacity_fifo_rank=(
                    fifo_rank if defer_for_capacity else None
                ),
                capacity_workload=(
                    capacity_state["workload"]
                    if defer_for_capacity and capacity_state
                    else None
                ),
                capacity=(
                    capacity_state["capacity"]
                    if defer_for_capacity and capacity_state
                    else None
                ),
                capacity_utilization_pct=(
                    capacity_state["utilization_pct"]
                    if defer_for_capacity and capacity_state
                    else None
                ),
                request_fingerprint=request_fingerprint,
            ),
            settings=settings,
        )

    formula = operating_policy.reorder_policy_formula(conn, sim_date)
    overrides = _clamped_reorder_overrides(conn, sim_date, plan, formula)
    # The baseline covers every SKU the formula has an opinion on, including the
    # overridden ones. Parameter resolution applies it first, so an accepted
    # override wins and an override that planning capacity deferred falls back
    # to the derived figure rather than to the engine's days-of-supply default.
    # The clamped figures replace the ask on the row, so the ask is kept beside
    # them.
    _persist_effective_levers(
        conn,
        decision_id,
        {
            "reorder_point_updates": [
                update.model_dump(mode="json") for update in overrides
            ],
            "requested_reorder_point_updates": [
                update.model_dump(mode="json")
                for update in plan.reorder_point_updates
            ],
            "reorder_point_baseline": [
                policy.as_payload()
                for _sku, policy in sorted(formula.items())
            ],
        },
    )

    for ordinal, update in enumerate(overrides, start=1):
        fifo_rank += 1
        defer_for_capacity = bool(
            capacity_state is not None
            and (
                capacity_state["binding"]
                or fifo_rank > int(spare_work_slots or 0)
            )
        )
        procure_to_pay_controls.apply_inventory_policy_update(
            conn,
            procure_to_pay.InventoryPolicyUpdate(
                event_id=(
                    f"EVT-P2P-REORDER-CAPACITY-"
                    f"{sim_date:%Y%m%d}-{ordinal:04d}"
                ),
                sim_date=sim_date,
                sku=update.sku,
                reorder_point_units=update.reorder_point_units,
                safety_stock_units=update.safety_stock_units,
                correlation_id=decision_id,
                defer_for_capacity=defer_for_capacity,
                capacity_fifo_rank=(
                    fifo_rank if capacity_state is not None else None
                ),
                capacity_workload=(
                    capacity_state["workload"] if capacity_state else None
                ),
                capacity=(
                    capacity_state["capacity"] if capacity_state else None
                ),
                capacity_utilization_pct=(
                    capacity_state["utilization_pct"]
                    if capacity_state
                    else None
                ),
            ),
        )

    supply_purchasing.apply_planned_purchases(
        conn,
        settings,
        sim_date,
        plan,
        decision_id=decision_id,
    )


def _clamped_reorder_overrides(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: SupplyPlan,
    formula: dict[str, operating_policy.ReorderPolicy],
) -> list[ReorderPointUpdate]:
    """Hold each named exception within a band around its derived figure."""
    clamped: list[ReorderPointUpdate] = []
    ceilings = (
        operating_policy.override_ceilings(conn, sim_date)
        if plan.reorder_point_updates
        else {}
    )
    for update in plan.reorder_point_updates:
        sku = update.sku.strip()
        reorder_point, safety_stock = operating_policy.clamp_reorder_point(
            update.reorder_point_units,
            update.safety_stock_units,
            formula.get(sku),
            ceiling=ceilings.get(sku, 0),
        )
        if (reorder_point, safety_stock) != (
            update.reorder_point_units,
            update.safety_stock_units,
        ):
            append_run_log(
                conn,
                sim_date,
                "WARN",
                "agents.supply_chain",
                "a reorder-point override was clamped to its derived band",
                {
                    "sku": sku,
                    "requested_reorder_point_units": (
                        update.reorder_point_units
                    ),
                    "requested_safety_stock_units": (
                        update.safety_stock_units
                    ),
                    "applied_reorder_point_units": reorder_point,
                    "applied_safety_stock_units": safety_stock,
                },
            )
        clamped.append(
            ReorderPointUpdate(
                sku=sku,
                reorder_point_units=reorder_point,
                safety_stock_units=safety_stock,
            )
        )
    return clamped


def _latest_supply_capacity(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT sim_date, workload::DOUBLE, capacity::DOUBLE,
               utilization_pct::DOUBLE, binding
        FROM hr.department_load_daily
        WHERE department_id = 'DEPT-SUPPLYCHAIN' AND sim_date < ?
        ORDER BY sim_date DESC
        LIMIT 1
        """,
        [sim_date],
    ).fetchone()
    if row is None:
        return None
    return {
        "as_of_date": row[0],
        "workload": float(row[1] or 0),
        "capacity": float(row[2] or 0),
        "utilization_pct": float(row[3] or 0),
        "binding": bool(row[4]),
    }


def apply_finance(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: FinancePlan,
    *,
    settings: Settings | None = None,
    decision_id: str | None = None,
) -> None:
    """Rule on pending purchasing and headcount exceptions."""
    # The optional id lets the two-pass cadence use distinct, auditable
    # decisions (``...-finance-policy`` and ``...-finance-rulings``) while the
    # legacy one-pass call keeps its historical identifier exactly.
    decision_id = decision_id or f"DEC-{sim_date:%Y%m%d}-finance"
    # Imported lazily to keep action_surface_models -> agents cycle-free.
    from agentic_company.action_surface_purchasing import (
        detect_otb_stockout_observations,
        detect_release_guardrail_observations,
    )

    needs_guardrail_lookup = any(
        item.category != "supplier_credit_hold"
        for item in plan.exception_dispositions
    )
    guardrail_ids = (
        {
            item.exception_id
            for item in [
                *detect_release_guardrail_observations(
                    conn, sim_date, owner_role="finance"
                ),
                *detect_otb_stockout_observations(conn, sim_date),
            ]
        }
        if needs_guardrail_lookup
        else set()
    )
    for ordinal, disposition in enumerate(
        plan.exception_dispositions, start=1
    ):
        subject = disposition.subject.strip()
        exception_id = f"{disposition.category}:{subject}"
        if disposition.category == "supplier_credit_hold":
            supplier = conn.execute(
                "SELECT coalesce(credit_hold, false) "
                "FROM catalog.suppliers WHERE supplier_id = ?",
                [subject],
            ).fetchone()
            accepted = bool(supplier and supplier[0])
        else:
            accepted = exception_id in guardrail_ids
        audit.record_event(
            conn,
            event_id=(
                f"EVT-FINANCE-DISPOSITION-"
                f"{sim_date:%Y%m%d}-{ordinal:04d}"
            ),
            sim_date=sim_date,
            workflow="finance_controls",
            event_type="business_exception_disposition",
            actor_type="agent",
            actor_id="finance",
            causation_type="agent_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="business_exception",
            document_id=exception_id,
            from_status="observed" if accepted else "not_observed",
            to_status=(
                disposition.disposition if accepted else "rejected"
            ),
            outcome="accepted" if accepted else "rejected",
            reason_code=(
                disposition.disposition
                if accepted
                else "no_matching_active_exception"
            ),
        )
    for ordinal, disposition in enumerate(
        plan.covenant_dispositions, start=1
    ):
        facility_id = disposition.facility_id.strip()
        facility = conn.execute(
            "SELECT coalesce(outstanding_balance, 0), "
            "coalesce(status, 'active') FROM finance.debt_facilities "
            "WHERE facility_id = ?",
            [facility_id],
        ).fetchone()
        accepted = bool(
            facility
            and facility[1] == "active"
            and float(facility[0] or 0) > 0
        )
        reason_code = (
            disposition.disposition
            if accepted
            else "no_active_covenant_exposure"
        )
        audit.record_event(
            conn,
            event_id=(
                f"EVT-FINANCE-COVENANT-{sim_date:%Y%m%d}-{ordinal:04d}"
            ),
            sim_date=sim_date,
            workflow="finance_controls",
            event_type="business_exception_disposition",
            actor_type="agent",
            actor_id="finance",
            causation_type="agent_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="business_exception",
            document_id=f"covenant_exposure:{facility_id}",
            from_status="observed",
            to_status=disposition.disposition if accepted else "rejected",
            outcome="accepted" if accepted else "rejected",
            reason_code=reason_code,
            detail={"facility_id": facility_id},
        )
    approved = [
        pid
        for pid in plan.approved_po_ids
        if pid not in set(plan.denied_po_ids)
    ]
    for pid in approved:
        procure_to_pay.approve_purchase_request(
            conn,
            procure_to_pay.ApprovePurchaseRequest(
                command_id=f"APPROVE-{pid}-{sim_date:%Y%m%d}",
                sim_date=sim_date,
                request_id=pid,
                actor_id="finance",
                correlation_id=decision_id,
                causation_type="agent_decision",
                causation_id=decision_id,
            ),
        )
        comms.resolve_handoff(
            conn,
            f"HO-{sim_date:%Y%m%d}-supply-finance-{pid}",
            status="accepted",
            resolution_note="Finance approved the purchase exception.",
            resolving_decision_id=decision_id,
        )
    for pid in plan.denied_po_ids:
        procure_to_pay.deny_purchase_request(
            conn,
            procure_to_pay.DenyPurchaseRequest(
                command_id=f"DENY-{pid}-{sim_date:%Y%m%d}",
                sim_date=sim_date,
                request_id=pid,
                actor_id="finance",
                reason=(
                    plan.cash_notes or "Denied by Finance on cash grounds."
                ),
                correlation_id=decision_id,
                causation_type="agent_decision",
                causation_id=decision_id,
            ),
        )
        comms.resolve_handoff(
            conn,
            f"HO-{sim_date:%Y%m%d}-supply-finance-{pid}",
            status="rejected",
            resolution_note="Finance denied the purchase exception.",
            resolving_decision_id=decision_id,
        )

    lead_time = _hire_lead_time_days(conn, sim_date)
    approved_reqs = [
        rid
        for rid in plan.approved_req_ids
        if rid not in set(plan.denied_req_ids)
    ]
    for ordinal, request_id in enumerate(approved_reqs, start=1):
        headcount.rule_requisition(
            conn,
            headcount.RuleHeadcountRequisition(
                command_id=(
                    f"FINANCE-APPROVE-{sim_date:%Y%m%d}-{ordinal:03d}-"
                    f"{request_id}"
                ),
                sim_date=sim_date,
                request_id=request_id,
                ruling="approved",
                actor_id="finance",
                decision_id=decision_id,
                expected_start_date=sim_date + timedelta(days=lead_time),
            ),
        )
    for ordinal, request_id in enumerate(plan.denied_req_ids, start=1):
        headcount.rule_requisition(
            conn,
            headcount.RuleHeadcountRequisition(
                command_id=(
                    f"FINANCE-DENY-{sim_date:%Y%m%d}-{ordinal:03d}-"
                    f"{request_id}"
                ),
                sim_date=sim_date,
                request_id=request_id,
                ruling="denied",
                actor_id="finance",
                decision_id=decision_id,
                denial_reason=plan.cash_notes or "Denied by Finance.",
            ),
        )

    approved_reductions = [
        reduction_id
        for reduction_id in plan.approved_reduction_ids
        if reduction_id not in set(plan.denied_reduction_ids)
    ]
    for ordinal, reduction_id in enumerate(approved_reductions, start=1):
        crisis_actions.rule_headcount_reduction(
            conn,
            crisis_actions.RuleHeadcountReduction(
                command_id=(
                    f"FINANCE-RIF-APPROVE-{sim_date:%Y%m%d}-"
                    f"{ordinal:03d}-{reduction_id}"
                ),
                sim_date=sim_date,
                reduction_id=reduction_id,
                approved=True,
                decision_id=decision_id,
            ),
        )
    for ordinal, reduction_id in enumerate(
        plan.denied_reduction_ids, start=1
    ):
        crisis_actions.rule_headcount_reduction(
            conn,
            crisis_actions.RuleHeadcountReduction(
                command_id=(
                    f"FINANCE-RIF-DENY-{sim_date:%Y%m%d}-"
                    f"{ordinal:03d}-{reduction_id}"
                ),
                sim_date=sim_date,
                reduction_id=reduction_id,
                approved=False,
                decision_id=decision_id,
            ),
        )

    if plan.inventory_otb is not None:
        baseline = otb.inventory_otb_baseline(
            conn, settings or Settings(), sim_date
        )
        applied = otb.clamp_inventory_otb(float(plan.inventory_otb), baseline)
        if applied != float(plan.inventory_otb):
            append_run_log(
                conn,
                sim_date,
                "WARN",
                "agents.finance",
                "the inventory OTB override was clamped to its derived band",
                {
                    "requested": round(float(plan.inventory_otb), 2),
                    "applied": round(applied, 2),
                    "baseline": round(baseline, 2),
                },
            )
        # `otb.envelope` reads the recorded decision, so the override is only in
        # force at the value written back onto the row.
        _persist_effective_levers(conn, decision_id, {"inventory_otb": applied})
        audit.record_event(
            conn,
            event_id=f"EVT-FINANCE-OTB-{sim_date:%Y%m%d}",
            sim_date=sim_date,
            workflow="finance_controls",
            event_type="inventory_otb_policy",
            actor_type="agent",
            actor_id="finance",
            causation_type="agent_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="inventory_otb_policy",
            document_id=f"INVENTORY-OTB-{sim_date:%Y%m%d}",
            from_status="standing",
            to_status="in_force",
            outcome="accepted",
            reason_code="applied",
            detail={
                "inventory_otb": applied,
                "requested_inventory_otb": float(plan.inventory_otb),
                "inventory_otb_baseline": round(baseline, 2),
            },
        )

    if plan.recovery_otb is not None:
        audit.record_event(
            conn,
            event_id=f"EVT-FINANCE-RECOVERY-OTB-{sim_date:%Y%m%d}",
            sim_date=sim_date,
            workflow="finance_controls",
            event_type="recovery_otb_policy",
            actor_type="agent",
            actor_id="finance",
            causation_type="agent_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="inventory_otb_policy",
            document_id=f"RECOVERY-OTB-{sim_date:%Y%m%d}",
            from_status="standing",
            to_status="in_force",
            outcome="accepted",
            reason_code="applied",
            detail={
                "recovery_otb": float(plan.recovery_otb.amount),
                "recovery_sku_allowlist": plan.recovery_otb.sku_allowlist,
            },
        )

    for ordinal, override in enumerate(plan.exposure_overrides, start=1):
        audit.record_event(
            conn,
            event_id=(
                f"EVT-FINANCE-EXPOSURE-OVERRIDE-"
                f"{sim_date:%Y%m%d}-{ordinal:03d}"
            ),
            sim_date=sim_date,
            workflow="finance_controls",
            event_type="purchase_exposure_override",
            actor_type="agent",
            actor_id="finance",
            causation_type="agent_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="purchase_exposure_override",
            document_id=f"EXPOSURE-OVERRIDE-{sim_date:%Y%m%d}-{ordinal:03d}",
            from_status="proposed",
            to_status="acknowledged",
            outcome="accepted",
            reason_code="applied",
            detail={
                "override_po_ids": override.po_ids,
                "override_reasons": override.reasons,
                "acknowledged_total": float(override.acknowledged_total),
            },
        )

    for ordinal, prepayment in enumerate(plan.principal_prepayments, start=1):
        result = financing_erp.authorize_prepayment(
            conn,
            financing_erp.AuthorizePrepayment(
                command_id=f"{sim_date:%Y%m%d}-{ordinal:03d}",
                sim_date=sim_date,
                decision_id=decision_id,
                facility_id=prepayment.facility_id.strip(),
                amount=float(prepayment.amount),
                actor_id="finance",
            ),
        )
        if not result.applied:
            append_run_log(
                conn, sim_date, "INFO", "agents.finance",
                "the principal prepayment was not authorized",
                {
                    "facility_id": prepayment.facility_id,
                    "requested_amount": round(float(prepayment.amount), 2),
                    "reason_code": result.reason_code.value,
                },
            )

    if plan.loan_request is not None:
        append_run_log(
            conn,
            sim_date,
            "INFO",
            "agents.finance",
            "Finance requested a loan from the bank",
            plan.loan_request.model_dump(mode="json"),
        )


def _finance_plan_from_phase(
    plan: FinancePolicyPlan | FinanceRulingPlan | FinancePlan,
) -> FinancePlan:
    """Adapt a phase-specific contract to the legacy deterministic applier.

    The adapter is intentionally local to the action layer. It means old
    checkpoints and callers can continue using ``FinancePlan`` while a caller
    that opts into the split cadence gets narrow schemas and the exact same ERP
    effects. Missing phase fields are filled with their inert defaults.
    """
    if isinstance(plan, FinancePlan):
        return plan
    # ``model_dump`` recursively converts nested Pydantic models to dicts, and
    # the legacy plan is built with ``model_construct`` below, so passing that
    # dumped payload through would leave fields such as ``recovery_otb`` as a
    # plain dict.  Keep the already-validated field values instead; this
    # preserves their concrete types while still allowing the phase contracts
    # to omit unrelated legacy fields.
    payload = {
        key: getattr(plan, key)
        for key in FinancePlan.model_fields
        if hasattr(plan, key)
    }
    defaults = FinancePlan.model_construct(
        rationale="",
        memo_summary="",
    ).model_dump(mode="python")
    for key, value in defaults.items():
        payload.setdefault(key, value)
    # The phase-specific contract has already validated its own fields, and the
    # inert defaults filled in above are not the phase's authorship. Construct
    # rather than re-validate so the adapter cannot invent a legacy-only
    # constraint the phase contract never asked its author to satisfy.
    return FinancePlan.model_construct(**payload)


def apply_finance_policy(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: FinancePolicyPlan | FinancePlan,
    *,
    settings: Settings | None = None,
    decision_id: str | None = None,
) -> None:
    """Apply Finance's pre-operating policy pass.

    Only policy fields are accepted by the phase contract.  A complete legacy
    ``FinancePlan`` is also accepted for migration callers, in which case its
    policy subset is applied and its ruling subset is ignored.
    """
    normalized = _finance_plan_from_phase(plan)
    policy_id = decision_id or f"DEC-{sim_date:%Y%m%d}-finance-policy"
    apply_finance(
        conn,
        sim_date,
        FinancePlan.model_construct(
            inventory_otb=normalized.inventory_otb,
            recovery_otb=normalized.recovery_otb,
            payables_terms_requests=normalized.payables_terms_requests,
            capital_raise_request=normalized.capital_raise_request,
            loan_request=normalized.loan_request,
            principal_prepayments=normalized.principal_prepayments,
            rationale=normalized.rationale,
            memo_summary=normalized.memo_summary,
            journal=normalized.journal,
        ),
        settings=settings,
        decision_id=policy_id,
    )


def apply_finance_rulings(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: FinanceRulingPlan | FinancePlan,
    *,
    decision_id: str | None = None,
) -> None:
    """Apply Finance's post-operating exception/ruling pass.

    The function only commits typed rulings.  It does not alter policy fields,
    so the policy pass can remain the source of truth for the OTB visible to
    Supply on the same cadence.
    """
    normalized = _finance_plan_from_phase(plan)
    ruling_id = decision_id or f"DEC-{sim_date:%Y%m%d}-finance-rulings"
    apply_finance(
        conn,
        sim_date,
        FinancePlan.model_construct(
            exposure_overrides=normalized.exposure_overrides,
            approved_po_ids=normalized.approved_po_ids,
            denied_po_ids=normalized.denied_po_ids,
            approved_req_ids=normalized.approved_req_ids,
            denied_req_ids=normalized.denied_req_ids,
            approved_reduction_ids=normalized.approved_reduction_ids,
            denied_reduction_ids=normalized.denied_reduction_ids,
            covenant_dispositions=normalized.covenant_dispositions,
            exception_dispositions=normalized.exception_dispositions,
            cash_notes=normalized.cash_notes,
            rationale=normalized.rationale,
            memo_summary=normalized.memo_summary,
            journal=normalized.journal,
        ),
        decision_id=ruling_id,
    )


def _hire_lead_time_days(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> int:
    row = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'hr.hire_lead_time_days' AND sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return int(row[0]) if row and row[0] else 35


__all__ = [
    "apply_finance",
    "apply_finance_policy",
    "apply_finance_rulings",
    "apply_marketing",
    "apply_supply",
    "apply_warehouse",
]
