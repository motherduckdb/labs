"""Preflight diagnostics owned by the cross-functional growth loop."""

from __future__ import annotations

from datetime import date

import duckdb

from agentic_company.agents import (
    marketing_review,
    operating_policy,
    platform_governance,
    supply_completeness,
)
from agentic_company.agents.preflight_models import PreflightDiagnostic
from agentic_company.agents.schemas import MarketingPlan, ProductPlan, SupplyPlan
from agentic_company.config import Settings


def product_checks(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: ProductPlan,
) -> list[PreflightDiagnostic]:
    checks: list[PreflightDiagnostic] = []
    status = platform_governance.review_status(conn, sim_date)
    if status.due and plan.platform_review is None:
        checks.append(
            PreflightDiagnostic(
                "platform_review_required",
                "product",
                "material",
                "platform_review",
                "the quarterly platform review is due and cannot be omitted",
                evidence={
                    "due_reason": status.due_reason,
                    "last_review_date": (
                        status.last_review_date.isoformat()
                        if status.last_review_date
                        else None
                    ),
                    "last_decision": status.last_decision,
                    "revisit_date": (
                        status.revisit_date.isoformat()
                        if status.revisit_date
                        else None
                    ),
                },
                remediation=(
                    "Set platform_review to propose with at least one "
                    "platform_proposal, or defer with a reason and future "
                    "revisit_date."
                ),
            )
        )
    review = plan.platform_review
    if (
        review is not None
        and review.decision == "defer"
        and review.revisit_date is not None
        and review.revisit_date <= sim_date
    ):
        checks.append(
            PreflightDiagnostic(
                "platform_review_revisit_not_future",
                "product",
                "material",
                "platform_review.revisit_date",
                "a platform deferral must set a future revisit date",
                evidence={
                    "sim_date": sim_date.isoformat(),
                    "revisit_date": review.revisit_date.isoformat(),
                },
                remediation="Choose a revisit_date after this S&OP date.",
            )
        )
    return checks


def supply_checks(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    plan: SupplyPlan,
) -> list[PreflightDiagnostic]:
    review = supply_completeness.review(conn, settings, sim_date, plan)
    checks: list[PreflightDiagnostic] = []
    for entry in review.entries:
        candidate = entry.candidate
        evidence = {
            "position_units": candidate.position_units,
            "reorder_threshold_units": candidate.reorder_threshold_units,
            "target_position_units": candidate.target_position_units,
            "recommended_qty": candidate.recommended_qty,
            "covered_qty": entry.covered_qty,
            "supplier_id": candidate.supplier_id,
            "expected_arrival_date": (
                candidate.expected_arrival_date.isoformat()
                if candidate.expected_arrival_date
                else None
            ),
        }
        if entry.outcome == "missing":
            checks.append(
                PreflightDiagnostic(
                    "replenishment_candidate_omitted",
                    "supply_chain",
                    "material",
                    candidate.sku,
                    (
                        f"{candidate.sku} is below its reorder point but the "
                        "plan neither buys it nor explicitly dispositions it"
                    ),
                    evidence=evidence,
                    remediation=(
                        "Add an exact purchase_orders row, or add one "
                        "replenishment_dispositions row for this SKU. Reasons "
                        "are checked against authoritative state, not against "
                        "your experience: if none of funding, supplier, "
                        "capacity, or forecast state holds, a deliberate "
                        "no-buy is action defer with reason "
                        "accepted_service_risk, which is always supported."
                    ),
                )
            )
        elif not entry.supported:
            # A partial buy is not a reason the plan chose — the review
            # synthesises `purchase_below_recommendation` for it — so say what
            # the plan did rather than quoting a reason back at its author.
            if entry.outcome == "partial_buy":
                detail = (
                    f"{candidate.sku} buys {entry.covered_qty:,} of the "
                    f"{candidate.recommended_qty:,} recommended units, and a "
                    "partial buy is not a supported disposition: cover the "
                    "line in full, or buy nothing and defer it explicitly"
                )
            else:
                detail = (
                    f"{candidate.sku} is dispositioned {entry.reason!r}, but "
                    "authoritative state does not support that reason"
                )
            checks.append(
                PreflightDiagnostic(
                    "unsupported_replenishment_disposition",
                    "supply_chain",
                    "material",
                    candidate.sku,
                    detail,
                    evidence={**evidence, "reason": entry.reason},
                    remediation=(
                        "Raise executable aggregate quantity to recommended_qty, "
                        "or remove the partial buy and file one disposition whose "
                        "reason authoritative state supports. Each is checked "
                        "against state, not against your experience: "
                        "funding_unavailable only if THIS line's own landed cost "
                        "exceeds the open-to-buy remaining in your briefing (a "
                        "total across lines you cannot afford does not qualify, "
                        "and a past Finance denial is not consulted); "
                        "supplier_unavailable only if the line shows no supplier; "
                        "capacity_unavailable only if Supply Chain load is "
                        "binding; forecast_override only with a same-SKU "
                        "reorder_point_updates row in this plan. A deliberate "
                        "no-buy that none of those fit is action defer with "
                        "reason accepted_service_risk, which is always supported "
                        "and is the reason to use when you judge the buy wrong "
                        "or unaffordable in aggregate."
                    ),
                )
            )
    for sku in review.unknown_disposition_skus:
        checks.append(
            PreflightDiagnostic(
                "unknown_replenishment_candidate",
                "supply_chain",
                "warning",
                sku,
                (
                    f"{sku} is dispositioned but is not a current "
                    "replenishment candidate; the no-op row will be ignored"
                ),
                remediation=(
                    "Remove the stale disposition or copy an exact candidate SKU "
                    "from the briefing."
                ),
            )
        )
    for sku in review.duplicate_disposition_skus:
        checks.append(
            PreflightDiagnostic(
                "duplicate_replenishment_disposition",
                "supply_chain",
                "material",
                sku,
                f"{sku} has more than one replenishment disposition",
                remediation="Return exactly one disposition for the candidate.",
            )
        )
    for sku in review.conflicting_skus:
        checks.append(
            PreflightDiagnostic(
                "conflicting_replenishment_action",
                "supply_chain",
                "material",
                sku,
                f"{sku} is both purchased and dispositioned",
                remediation="Choose the purchase or the disposition, not both.",
            )
        )
    warehouse_row = conn.execute(
        "SELECT pallets_used, pallet_capacity FROM ops.warehouse_shifts "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    warehouse_constrained = bool(
        warehouse_row
        and float(warehouse_row[0] or 0.0)
        >= 0.90 * max(1.0, float(warehouse_row[1] or 0.0))
    )
    liquidations = {
        item.sku.strip(): item for item in plan.liquidation_proposals
    }
    policy_updates = {
        item.sku.strip(): item for item in plan.reorder_point_updates
    }
    policy_formulas = (
        operating_policy.reorder_policy_formula(conn, sim_date)
        if policy_updates
        else {}
    )
    policy_ceilings = (
        operating_policy.override_ceilings(conn, sim_date)
        if policy_updates
        else {}
    )
    dead_dispositions = {
        item.subject.strip(): item
        for item in plan.exception_dispositions
        if item.category == "dead_inventory"
    }
    # Cancellations execute before liquidations within the same plan, so
    # inbound units on POs this plan cancels are already unwound by the time
    # the disposition runs. Only in-production POs can still be cancelled.
    cancelled_inbound: dict[str, int] = {}
    if liquidations and plan.cancel_purchase_order_ids:
        placeholders = ", ".join("?" for _ in plan.cancel_purchase_order_ids)
        for sku, units in conn.execute(
            "SELECT sku, coalesce(sum(qty), 0) FROM ops.purchase_orders "
            f"WHERE po_id IN ({placeholders}) AND status = 'in_production' "
            "GROUP BY sku",
            list(plan.cancel_purchase_order_ids),
        ).fetchall():
            cancelled_inbound[str(sku)] = int(units or 0)
    for candidate in operating_policy.dead_stock_liquidation_candidates(
        conn, sim_date
    ):
        liquidation = liquidations.get(candidate.sku)
        # A zero envelope with no proposal needs no diagnostic, but a proposal
        # against a zero envelope must be flagged here rather than sail through
        # preflight and be rejected at execution.
        if candidate.max_liquidatable_units <= 0 and liquidation is None:
            continue
        if liquidation is not None:
            remaining_inbound = max(
                0,
                candidate.inbound_pipeline_units
                - cancelled_inbound.get(candidate.sku, 0),
            )
            if remaining_inbound > 0:
                safe_qty = 0
            else:
                # With the pipeline closed (or cancelled by this same plan),
                # the envelope is what the reserve arithmetic releases — and
                # the handler never releases open wholesale backlog, whatever
                # reserve the submitted policy works out to.
                reserve = candidate.baseline_reserve_units
                update = policy_updates.get(candidate.sku)
                if update is not None:
                    applied_reorder, applied_safety = (
                        operating_policy.clamp_reorder_point(
                            int(update.reorder_point_units),
                            int(update.safety_stock_units),
                            policy_formulas.get(candidate.sku),
                            ceiling=policy_ceilings.get(candidate.sku, 0),
                        )
                    )
                    reserve = applied_reorder + applied_safety
                safe_qty = min(
                    max(
                        0,
                        candidate.on_hand_units - candidate.allocated_units,
                    ),
                    max(
                        0,
                        candidate.on_hand_units
                        - max(
                            reserve,
                            candidate.open_wholesale_backlog_units,
                        ),
                    ),
                )
            if int(liquidation.qty) > safe_qty:
                checks.append(
                    PreflightDiagnostic(
                        "liquidation_exceeds_executable_excess",
                        "supply_chain",
                        "material",
                        candidate.sku,
                        (
                            f"{candidate.sku} proposes liquidating "
                            f"{int(liquidation.qty):,} units but "
                            + (
                                f"{remaining_inbound:,} inbound units are "
                                "still committed, so the ERP will refuse "
                                "the entire disposition"
                                if remaining_inbound > 0
                                else (
                                    "the submitted reserve policy releases "
                                    f"only {safe_qty:,}"
                                )
                            )
                        ),
                        evidence={
                            "liquidatable_at_baseline": candidate.liquidatable_units,
                            "max_liquidatable_with_exception": (
                                candidate.max_liquidatable_units
                            ),
                            "minimum_reorder_point_units": (
                                candidate.minimum_reorder_point_units
                            ),
                            "minimum_safety_stock_units": (
                                candidate.minimum_safety_stock_units
                            ),
                            "inbound_pipeline_units": (
                                candidate.inbound_pipeline_units
                            ),
                            "open_wholesale_backlog_units": (
                                candidate.open_wholesale_backlog_units
                            ),
                        },
                        remediation=(
                            "Cancel the inbound purchase order in this plan "
                            "before disposing, or drop the proposal."
                            if remaining_inbound > 0
                            else (
                                "Reduce liquidation_proposals.qty to the "
                                "executable quantity, or pair it with the exact "
                                "minimum reorder point and safety stock shown "
                                "in Dead-stock actions."
                            )
                        ),
                    )
                )
            continue
        if not warehouse_constrained:
            continue
        disposition = dead_dispositions.get(candidate.sku)
        if disposition is not None and disposition.disposition == "accepted_failure":
            continue
        checks.append(
            PreflightDiagnostic(
                "dead_inventory_local_action_available",
                "supply_chain",
                "material",
                candidate.sku,
                (
                    f"{candidate.sku} can release up to "
                    f"{candidate.max_liquidatable_units:,} dead-stock units "
                    f"({candidate.max_pallets_freed:,.1f} pallets) while the "
                    "warehouse is constrained, but the plan does not liquidate it"
                ),
                evidence={
                    "liquidatable_at_baseline": candidate.liquidatable_units,
                    "max_liquidatable_with_exception": (
                        candidate.max_liquidatable_units
                    ),
                    "minimum_reorder_point_units": (
                        candidate.minimum_reorder_point_units
                    ),
                    "minimum_safety_stock_units": (
                        candidate.minimum_safety_stock_units
                    ),
                    "pallets_freed": round(candidate.max_pallets_freed, 2),
                },
                remediation=(
                    "Liquidate the displayed executable quantity. If baseline "
                    "liquidatable units are zero, pair it with the displayed "
                    "minimum reorder_point_updates row. Use accepted_failure "
                    "only to explicitly retain the dead stock and its pallet cost."
                ),
            )
        )
    return checks


def marketing_checks(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: MarketingPlan,
) -> list[PreflightDiagnostic]:
    review = marketing_review.review(conn, sim_date, plan)
    projection = review.projection
    evidence = {
        "current_weekly_spend": round(review.current_weekly_spend, 2),
        "requested_weekly_spend": round(review.requested_weekly_spend, 2),
        "weekly_ceiling": review.budget.weekly_ceiling,
        "modeled_marginal_roas": (
            projection.modeled_marginal_roas if projection else None
        ),
        "scale_candidate_weekly": (
            projection.candidate_weekly_spend if projection else None
        ),
        "marginal_roas_hurdle": marketing_review.MARGINAL_ROAS_HURDLE,
        "realized_roas": review.acquisition_performance.realized_roas,
        "stockout_adjusted_roas": (
            review.acquisition_performance.stockout_adjusted_roas
        ),
        "weighted_stockout_share": (
            review.acquisition_performance.weighted_stockout_share
        ),
    }
    if review.scale_opportunity and review.action is None:
        return [
            PreflightDiagnostic(
                "marketing_scale_opportunity_undispositioned",
                "marketing",
                "material",
                "paid_spend_disposition",
                (
                    "the shadow model shows profitable room inside the CEO "
                    "envelope, but the plan neither scales nor explicitly holds"
                ),
                evidence=evidence,
                remediation=(
                    "Increase spend_by_channel and choose action='scale', or "
                    "choose action='hold' with the exact reason and opportunity "
                    "cost the company is accepting."
                ),
            )
        ]
    if review.envelope_reduction_required and review.action is None:
        return [
            PreflightDiagnostic(
                "marketing_envelope_reduction_undispositioned",
                "marketing",
                "material",
                "paid_spend_disposition",
                (
                    "the CEO envelope is below standing paid spend, but the "
                    "plan does not acknowledge the required reduction"
                ),
                evidence=evidence,
                remediation=(
                    "Set action='reduce' with reason='ceo_envelope' and a plan "
                    "that executes at or below the weekly ceiling."
                ),
            )
        ]
    if review.action is not None and not review.disposition_supported:
        return [
            PreflightDiagnostic(
                "unsupported_paid_spend_disposition",
                "marketing",
                "material",
                "paid_spend_disposition",
                (
                    f"the {review.action!r} disposition with reason "
                    f"{review.reason_code!r} contradicts the executable "
                    "spend or authoritative planning evidence"
                ),
                evidence=evidence,
                remediation=(
                    "Make spend_by_channel move in the declared direction and "
                    "use a reason supported by the envelope, capacity, inventory, "
                    "or modeled marginal return."
                ),
            )
        ]
    return []


__all__ = ["marketing_checks", "product_checks", "supply_checks"]
